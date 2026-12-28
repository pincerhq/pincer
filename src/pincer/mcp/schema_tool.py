"""
Register a ``**kwargs`` function as an MCP tool that advertises a registry tool's JSON Schema.

The MCP SDK derives a tool's input schema and argument validation from the function's
signature, so a ``**kwargs`` wrapper would advertise one required ``kwargs`` parameter
and reject the tool's real arguments (mcp 2.4 warns about such a function, 3.0 refuses
it). Registry tools already carry their JSON Schema, so the wrapper advertises that,
checks each call's arguments against it, and receives them as keyword arguments.

SDK coupling: the SDK has no public way to give a tool a schema, so ``add_schema_tool``
registers a wrapper whose ``__signature__`` declares no parameters, then sets
``Tool.parameters`` (what ``tools/list`` serves) and ``Tool.fn_metadata.arg_model``
(what ``Tool.run`` validates with) on the tool ``add_tool`` created. The SDK-contract
tests in ``tests/test_mcp_schema_tool.py`` fail if a new SDK release stops reading them.

Needs the optional ``mcp`` package (and ``jsonschema``); every SDK import is local so
``pincer.mcp`` stays importable without it.
"""

from __future__ import annotations

import copy
import functools
import inspect
import json
import logging
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.tools.tool_manager import ToolManager
    from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase

    from pincer.tools.registry import ToolDef

logger = logging.getLogger("pincer.mcp.schema_tool")

_BASE_URI = "urn:pincer:tool-schema"
_MAX_ERROR_CHARS = 200
_MAX_SHOWN_VALUE_CHARS = 40
_INTEGER_TEXT = re.compile(r"[+-]?\d+")


class InvalidToolSchema(ValueError):
    """A registry tool's JSON Schema cannot be served as an MCP tool input schema."""


def add_schema_tool(
    server: MCPServer,
    fn: Callable[..., Awaitable[str]],
    *,
    name: str,
    tool: ToolDef,
) -> bool:
    """Register *fn* on *server* as the MCP tool *name*, advertising ``tool.parameters``.

    Each call's arguments are checked against the schema before *fn* runs; a mismatch
    reaches the client as a tool error naming the argument. Top-level arguments are
    first read the way the SDK reads its own tools': array/object values sent as JSON
    text are decoded, integer/number/boolean values sent as text are converted, and a
    ``null`` for an optional parameter that does not accept null counts as omitted.

    Args:
        server: The server to register on.
        fn: ``async def fn(**kwargs) -> str``; called with the checked arguments.
        name: The MCP tool name.
        tool: The registry tool whose description and JSON Schema are advertised.

    Returns:
        True if registered; False if *server* already has a tool called *name*
        (that tool is left as it is).

    Raises:
        InvalidToolSchema: ``tool.parameters`` is not an object schema, is not valid
            JSON Schema, has a ``$ref`` that does not resolve, or carries an invalid
            ``x-mcp-header`` annotation.
    """
    manager = _tool_manager(server)
    if manager.get_tool(name) is not None:
        logger.warning("MCP tool '%s' is already registered — keeping the first one", name)
        return False

    schema = copy.deepcopy(tool.parameters)  # the registry's copy may change; this tool's must not
    arguments = _ArgumentReader(name, schema)

    async def _checked(**kwargs: Any) -> str:
        return await fn(**arguments.read(kwargs))

    # The SDK reads parameters from the signature; the real ones are set from the schema below.
    _checked.__signature__ = inspect.Signature(return_annotation=str)  # type: ignore[attr-defined]
    server.add_tool(_checked, name=name, description=tool.description)
    registered = manager.get_tool(name)
    if registered is None:  # pragma: no cover — add_tool just registered it
        raise RuntimeError(f"MCP tool '{name}' was not registered")
    registered.parameters = schema
    registered.fn_metadata = registered.fn_metadata.model_copy(update={"arg_model": _passthrough_args()})
    return True


def _tool_manager(server: MCPServer) -> ToolManager:
    """The server's tool manager: the SDK offers no public way to set a tool's schema."""
    manager: ToolManager | None = getattr(server, "_tool_manager", None)
    if manager is None:
        raise RuntimeError("MCPServer has no _tool_manager: the MCP SDK changed, update pincer.mcp.schema_tool")
    return manager


@functools.cache
def _passthrough_args() -> type[ArgModelBase]:
    """An argument model with no fields: the SDK hands every argument to the function as is."""
    from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase
    from pydantic import ConfigDict

    class PassthroughArguments(ArgModelBase):
        model_config = ConfigDict(extra="allow", arbitrary_types_allowed=True)

        def model_dump_one_level(self) -> dict[str, Any]:
            return dict(self.model_extra or {})

    return PassthroughArguments


class _ArgumentReader:
    """Checks one tool's schema at registration, then reads and validates each call's arguments."""

    def __init__(self, name: str, schema: dict[str, Any]) -> None:
        from jsonschema.exceptions import SchemaError
        from jsonschema.validators import validator_for
        from mcp.shared.inbound import find_invalid_x_mcp_header
        from referencing import Registry, Resource
        from referencing.exceptions import Unresolvable
        from referencing.jsonschema import DRAFT202012

        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise InvalidToolSchema(f"tool '{name}': input schema must have type 'object'")
        if (reason := find_invalid_x_mcp_header(schema)) is not None:
            raise InvalidToolSchema(f"tool '{name}': invalid x-mcp-header annotation: {reason}")
        validator_cls = validator_for(schema)
        try:
            validator_cls.check_schema(schema)
        except SchemaError as exc:
            raise InvalidToolSchema(f"tool '{name}': invalid JSON Schema: {exc.message}") from exc

        resource = Resource.from_contents(schema, default_specification=DRAFT202012)
        registry: Registry[Any] = Registry().with_resource(_BASE_URI, resource)
        resolver = registry.resolver(base_uri=_BASE_URI)
        for ref in _refs(schema):
            try:
                resolver.lookup(ref)
            except Unresolvable as exc:
                raise InvalidToolSchema(f"tool '{name}': $ref {ref!r} does not resolve") from exc

        self._validator = validator_cls(schema, registry=registry)
        self._required = set(schema.get("required", ()))
        self._types = {param: _accepted_types(spec, resolver) for param, spec in schema.get("properties", {}).items()}

    def read(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """*arguments* read as described in `add_schema_tool`; raises ``ToolError`` if they do not match."""
        from jsonschema.exceptions import best_match
        from mcp.server.mcpserver.exceptions import ToolError

        read = {}
        for param, value in arguments.items():
            types = self._types.get(param)
            if value is None and types and "null" not in types and param not in self._required:
                continue
            read[param] = _from_text(value, types) if isinstance(value, str) and types else value
        if (error := best_match(self._validator.iter_errors(read))) is not None:
            raise ToolError(_describe(error))
        return read


def _refs(node: Any) -> Iterator[str]:
    """Every ``$ref`` value in a schema."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                yield value
            else:
                yield from _refs(value)
    elif isinstance(node, list):
        for item in node:
            yield from _refs(item)


def _accepted_types(spec: Any, resolver: Any, depth: int = 0) -> frozenset[str] | None:
    """The JSON types a property schema accepts, through local ``$ref`` and ``anyOf``/``oneOf``.

    None when the schema does not say (no ``type`` anywhere), meaning any value is left as sent.
    """
    if not isinstance(spec, dict) or depth > 16:
        return None
    if isinstance(ref := spec.get("$ref"), str):
        return _accepted_types(resolver.lookup(ref).contents, resolver, depth + 1)
    declared = spec.get("type")
    if isinstance(declared, str):
        return frozenset({declared})
    if isinstance(declared, list):
        return frozenset(declared)
    branches = [*spec.get("anyOf", ()), *spec.get("oneOf", ())]
    if not branches:
        return None
    accepted: set[str] = set()
    for branch in branches:
        branch_types = _accepted_types(branch, resolver, depth + 1)
        if branch_types is None:
            return None
        accepted |= branch_types
    return frozenset(accepted)


def _from_text(value: str, types: frozenset[str]) -> Any:
    """A text argument for a parameter that does not take text, converted when it reads as one of *types*."""
    if "string" in types:
        return value
    text = value.strip()
    if types & {"array", "object"}:
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, list | dict):
            return parsed
    if "boolean" in types and text.lower() in ("true", "false"):
        return text.lower() == "true"
    if types & {"integer", "number"} and _INTEGER_TEXT.fullmatch(text):
        return int(text)
    if "number" in types:
        try:
            return float(text)
        except ValueError:
            pass
    return value


def _describe(error: Any) -> str:
    """A short message naming the argument; never echoes a long value back."""
    where = "/".join(str(part) for part in error.absolute_path) or "arguments"
    expected = _expected_types(error)
    if expected:
        return f"{where}: expected {' or '.join(expected)}"
    message = error.message
    shown = repr(error.instance)
    if len(shown) > _MAX_SHOWN_VALUE_CHARS:
        message = message.replace(shown, "the value")
    if len(message) > _MAX_ERROR_CHARS:
        message = message[: _MAX_ERROR_CHARS - 1] + "…"
    return f"{where}: {message}"


def _expected_types(error: Any) -> list[str]:
    """The types a ``type`` error, or an ``anyOf``/``oneOf`` error made only of those, asked for."""
    if error.validator == "type":
        value = error.validator_value
        return list(value) if isinstance(value, list) else [value]
    if error.validator not in ("anyOf", "oneOf") or not error.context:
        return []
    expected: list[str] = []
    for branch_error in error.context:
        if branch_error.validator != "type" or branch_error.relative_path:
            return []
        expected += [t for t in _expected_types(branch_error) if t not in expected]
    return expected
