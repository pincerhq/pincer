"""
Register a ``**kwargs`` function as an MCP tool that advertises a registry tool's JSON Schema.

The MCP SDK derives a tool's input schema and argument validation from the function's
signature, so a ``**kwargs`` wrapper would advertise one required ``kwargs`` parameter
and reject the tool's real arguments. Registry tools already carry their JSON Schema,
so the wrapper advertises that, checks the client's arguments against it, and receives
them as keyword arguments.

Needs the optional ``mcp`` package (and ``jsonschema``, which ``mcp`` depends on); every
SDK import is local so ``pincer.mcp`` stays importable without it.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.tools.tool_manager import ToolManager
    from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase

    from pincer.tools.registry import ToolDef

logger = logging.getLogger("pincer.mcp.schema_tool")

_JSON_CONTAINER_TYPES = frozenset({"array", "object"})


def add_schema_tool(
    server: MCPServer,
    fn: Callable[..., Awaitable[str]],
    *,
    name: str,
    tool: ToolDef,
) -> bool:
    """Register *fn* on *server* as the MCP tool *name*, advertising ``tool.parameters``.

    The arguments of every call are checked against the schema before *fn* runs; a
    mismatch reaches the client as a tool error. Array and object arguments sent as
    JSON text are decoded first, as the SDK does for the parameters it derives itself.

    Args:
        server: The server to register on.
        fn: ``async def fn(**kwargs) -> str``; called with the client's arguments.
        name: The MCP tool name.
        tool: The registry tool whose description and JSON Schema are advertised.

    Returns:
        True if registered; False if *server* already has a tool called *name*
        (that tool is left as it is).

    Raises:
        jsonschema.SchemaError: ``tool.parameters`` is not a valid JSON Schema.
        mcp.server.mcpserver.exceptions.InvalidSignature: the schema carries an
            invalid ``x-mcp-header`` annotation.
    """
    from mcp.server.mcpserver.exceptions import InvalidSignature
    from mcp.shared.inbound import find_invalid_x_mcp_header

    schema = dict(tool.parameters)
    if (reason := find_invalid_x_mcp_header(schema)) is not None:
        raise InvalidSignature(f"Tool {name!r} has an invalid x-mcp-header annotation: {reason}")
    arg_model = _schema_args_model(name, schema)

    manager = _tool_manager(server)
    if manager.get_tool(name) is not None:
        logger.warning("MCP tool '%s' is already registered — keeping the first one", name)
        return False

    server.add_tool(fn, name=name, description=tool.description)
    registered = manager.get_tool(name)
    if registered is None:  # pragma: no cover — add_tool just registered it
        raise RuntimeError(f"MCP tool '{name}' was not registered")
    registered.parameters = schema
    registered.fn_metadata = registered.fn_metadata.model_copy(update={"arg_model": arg_model})
    return True


def _tool_manager(server: MCPServer) -> ToolManager:
    """The server's tool manager: the SDK offers no public way to set a tool's schema."""
    manager: ToolManager | None = getattr(server, "_tool_manager", None)
    if manager is None:
        raise RuntimeError("MCPServer has no _tool_manager: the MCP SDK changed, update add_schema_tool")
    return manager


def _schema_args_model(name: str, schema: dict[str, Any]) -> type[ArgModelBase]:
    """An argument model that checks against *schema* and passes every argument through."""
    from jsonschema.exceptions import best_match
    from jsonschema.validators import validator_for
    from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase
    from pydantic import ConfigDict, model_validator

    validator_cls = validator_for(schema)
    validator_cls.check_schema(schema)
    validator = validator_cls(schema)
    json_container_params = {
        param for param, spec in schema.get("properties", {}).items() if _takes_json_container(spec)
    }

    class SchemaArgs(ArgModelBase):
        model_config = ConfigDict(extra="allow", arbitrary_types_allowed=True)

        @model_validator(mode="before")
        @classmethod
        def _check_against_schema(cls, data: Any) -> Any:
            if not isinstance(data, dict):
                return data
            arguments = _decode_json_text(data, json_container_params)
            if (error := best_match(validator.iter_errors(arguments))) is not None:
                where = "/".join(str(part) for part in error.absolute_path) or "arguments"
                raise ValueError(f"{where}: {error.message}")
            return arguments

        def model_dump_one_level(self) -> dict[str, Any]:
            return dict(self.model_extra or {})

    SchemaArgs.__name__ = SchemaArgs.__qualname__ = f"{name}Arguments"
    return SchemaArgs


def _takes_json_container(spec: Any) -> bool:
    """Whether a property schema accepts an array or object but not a string."""
    if not isinstance(spec, dict):
        return False
    types = spec.get("type")
    declared = {types} if isinstance(types, str) else set(types or ())
    return bool(declared & _JSON_CONTAINER_TYPES) and "string" not in declared


def _decode_json_text(arguments: dict[str, Any], params: set[str]) -> dict[str, Any]:
    """Decode array/object arguments some clients send as JSON text; anything else is kept."""
    decoded = dict(arguments)
    for param in params & decoded.keys():
        value = decoded[param]
        if not isinstance(value, str):
            continue
        try:
            parsed = json.loads(value)
        except (ValueError, RecursionError):
            continue
        if isinstance(parsed, list | dict):
            decoded[param] = parsed
    return decoded
