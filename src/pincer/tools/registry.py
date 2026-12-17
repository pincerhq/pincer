"""
Tool registry: register, discover, and execute tools.

Tools are async Python functions decorated with metadata.
The registry generates JSON schemas for the LLM and dispatches calls.
"""

from __future__ import annotations

import functools
import inspect
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, get_args, get_type_hints

from pincer.exceptions import ToolNotFoundError
from pincer.tools.approval import ApprovalPolicy

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Sequence

    from pincer.config.runtime import RuntimeEntry

logger = logging.getLogger(__name__)

type EntryFallback[E: RuntimeEntry] = Callable[[str | None], Awaitable[E | None]]
"""What `ToolRegistry.set_entry_fallback` takes: the identity in, a complete entry or None out."""

MAX_RESULT_CHARS = 8000
"""Longest tool result handed to the LLM; longer ones are cut by `cap_output`."""


def _is_settings_model(hint: Any) -> bool:
    from pincer.config.runtime import RuntimeEntry

    return isinstance(hint, type) and issubclass(hint, RuntimeEntry)


def _settings_parameters(fn: Callable[..., Any]) -> dict[str, type[RuntimeEntry]]:
    from pincer.config.runtime import SettingsSchemaError

    try:
        hints = get_type_hints(fn)
    except (NameError, TypeError) as e:
        # An annotation that does not resolve at runtime (a TYPE_CHECKING-only
        # import): such a handler takes no settings model, which must resolve.
        logger.debug("Tool handler %r: type hints do not resolve (%s); no settings injected", fn, e)
        return {}
    found: dict[str, type[RuntimeEntry]] = {}
    for name, hint in hints.items():
        if name == "return":
            continue
        if _is_settings_model(hint):
            found[name] = hint
        elif any(_is_settings_model(arg) for arg in get_args(hint)):
            # `Entry | None` would be neither injected nor hidden: the model
            # would see a string parameter and the handler get that string.
            raise SettingsSchemaError(
                f"{getattr(fn, '__qualname__', fn)}: parameter '{name}' is typed {hint}; "
                "a settings parameter is the model alone (it is always injected)"
            )
    return found


_cached_settings_parameters = functools.cache(_settings_parameters)


def settings_parameters(fn: Callable[..., Any]) -> dict[str, type[RuntimeEntry]]:
    """The handler's parameters typed as a runtime settings model (a
    `RuntimeSettings` namespace or a collection's `RuntimeEntry`): the registry
    injects them, so they are not in the tool's schema. Cached per handler."""
    try:
        return _cached_settings_parameters(fn)
    except TypeError:  # an unhashable callable
        return _settings_parameters(fn)


def _check_settings_parameters(tool: str, handler: Callable[..., Any]) -> None:
    wanted = settings_parameters(handler)
    if not wanted:
        return
    from pincer.config.runtime import RuntimeSettings, SettingsSchemaError, UnknownNamespaceError
    from pincer.config.runtime.resolve import collection_for, namespace_spec

    for param_name, model in wanted.items():
        try:
            if issubclass(model, RuntimeSettings):
                namespace_spec(model)
            else:
                collection_for(model)
        except UnknownNamespaceError as e:
            raise SettingsSchemaError(f"tool {tool}: parameter '{param_name}': {e}") from e


def cap_output(text: str) -> str:
    """``text``, cut to fit `MAX_RESULT_CHARS` with a marker saying so when it is longer."""
    if len(text) > MAX_RESULT_CHARS:
        return text[: MAX_RESULT_CHARS - 100] + "\n...[truncated, output too long]"
    return text


# Python type -> JSON Schema type
_TYPE_MAP: dict[type, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}


@dataclass
class ToolDef:
    """Definition of a registered tool."""

    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema
    handler: Callable[..., Awaitable[str]]
    require_approval: bool = False
    """Declared intent: this tool changes something. See `tools.approval`."""
    file_path_params: tuple[str, ...] = ()
    """Parameters holding local file paths the tool will read and send (e.g. email ``attachments``).

    Approval prompts show them resolved, with sizes, ahead of the other arguments.
    """


class ToolRegistry:
    """Manages available tools for the agent."""

    def __init__(self, approval_policy: ApprovalPolicy | None = None) -> None:
        self._tools: dict[str, ToolDef] = {}
        self._approval_policy = approval_policy or ApprovalPolicy()
        self._companions: dict[str, tuple[str, ...]] = {}
        self._entry_fallbacks: dict[type[RuntimeEntry], EntryFallback[RuntimeEntry]] = {}

    @property
    def has_tools(self) -> bool:
        return len(self._tools) > 0

    def list_tools(self) -> list[str]:
        """Return names of all registered tools."""
        return list(self._tools.keys())

    def get(self, name: str) -> ToolDef | None:
        """The definition registered as *name*, or None."""
        return self._tools.get(name)

    def register(
        self,
        name: str,
        description: str,
        handler: Callable[..., Awaitable[str]],
        parameters: dict[str, Any] | None = None,
        require_approval: bool = False,
        file_path_params: tuple[str, ...] = (),
    ) -> None:
        """Register a tool. If parameters is None, auto-generates schema from type hints.

        A handler's settings parameters must be registered models (a namespace
        in `NAMESPACES`, or the entry model of one of its collections):
        `SettingsSchemaError` here, not on the first call."""
        _check_settings_parameters(name, handler)
        if parameters is None:
            parameters = self._schema_from_hints(handler)

        self._tools[name] = ToolDef(
            name=name,
            description=description,
            parameters=parameters,
            handler=handler,
            require_approval=require_approval,
            file_path_params=file_path_params,
        )
        logger.info("Registered tool: %s", name)

    def set_entry_fallback[E: RuntimeEntry](self, model: type[E], fallback: EntryFallback[E]) -> None:
        """Have *fallback* supply *model* when the calling identity's own entry
        is incomplete: it gets the identity (None without one) and returns a
        complete *model*, or None to answer "not configured" as without it.
        Asked on each call, so it may read settings that change at runtime."""
        self._entry_fallbacks[model] = fallback  # type: ignore[assignment]  # keyed by its model

    def add_companions(self, tools: Iterable[str], companions: Sequence[str]) -> None:
        """Say that each of *tools* is used together with *companions*: a turn whose tool selection
        (`tools.selection`) picks one of them gets the companions too, e.g. a Docs tool brings the tools that
        find and read a document. A tool given companions again gets the union."""
        for name in tools:
            self._companions[name] = tuple(dict.fromkeys([*self._companions.get(name, ()), *companions]))

    def companions(self) -> dict[str, tuple[str, ...]]:
        """Each tool's companions (see `add_companions`), unfiltered: a caller keeps the registered ones."""
        return dict(self._companions)

    def deregister(self, name: str) -> None:
        """Remove a tool from the registry by name. No-op if not found."""
        self._tools.pop(name, None)
        logger.info("Deregistered tool: %s", name)

    def get_schemas(self) -> list[dict[str, Any]]:
        """Get all tool schemas in Anthropic tool format."""
        schemas: list[dict[str, Any]] = []
        for tool in self._tools.values():
            schemas.append(
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.parameters,
                }
            )
        return schemas

    def requires_approval(self, name: str, arguments: dict[str, Any] | None = None) -> bool:
        """Whether a tool needs user approval, after applying the approval policy.

        The declared flag on `ToolDef` says "this tool writes"; the policy
        decides whether that write is critical enough to interrupt the user.
        ``arguments``, when given, are the call's: one setting a consent flag
        (``allow_overlap``) is gated even for a non-critical tool.
        """
        tool = self._tools.get(name)
        if tool is None:
            return False
        return self._approval_policy.requires_approval(name, declared=tool.require_approval, arguments=arguments)

    async def approval_display_args(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Arguments as an approval prompt should show them. The tool still runs with *arguments*.

        For a tool registered with ``file_path_params``, those paths are shown
        resolved, with sizes, first. Other tools' arguments are returned as is.
        The single display hook for the agent loop and the MCP exporter.
        """
        tool = self._tools.get(name)
        if tool is None or not tool.file_path_params:
            return arguments
        from pincer.tools.attachments import approval_display_args

        return await approval_display_args(arguments, tool.file_path_params)

    def declares_approval(self, name: str) -> bool:
        """The tool's registration-time flag, before policy. For audit/introspection."""
        tool = self._tools.get(name)
        return tool.require_approval if tool else False

    @property
    def approval_policy(self) -> ApprovalPolicy:
        return self._approval_policy

    def set_approval_policy(self, policy: ApprovalPolicy) -> None:
        """Swap the policy on an existing registry (wiring order convenience)."""
        self._approval_policy = policy

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> str:
        """Execute a tool by name with given arguments."""
        if name not in self._tools:
            raise ToolNotFoundError(f"Tool '{name}' not found. Available: {list(self._tools.keys())}")

        tool = self._tools[name]

        # Inject 'context' if the handler accepts it — into a copy: the caller's dict is
        # often the LLM's tool_call.arguments, which is persisted and re-sent.
        sig = inspect.signature(tool.handler)
        if "context" in sig.parameters:
            arguments = {**arguments, "context": context or {}}

        # A parameter typed as a runtime settings model gets that model,
        # resolved for the calling identity; incomplete settings answer
        # "not configured" without calling the handler.
        if wanted := settings_parameters(tool.handler):
            from pincer.config.runtime import RuntimeSettings
            from pincer.services.settings import SettingsService

            settings = SettingsService()
            user = (context or {}).get("pincer_user_id")
            injected: dict[str, Any] = {}
            for param_name, model in wanted.items():
                value: RuntimeEntry
                if issubclass(model, RuntimeSettings):
                    value, needed = await settings.resolve(model, user)
                else:
                    value = await settings.get_entry(model, user)
                    needed = value.missing()
                    fallback = self._entry_fallbacks.get(model) if needed else None
                    if fallback and (substitute := await fallback(user)) is not None:
                        value, needed = substitute, []
                if needed:
                    return f"{name} is not configured: missing {', '.join(needed)}. Add them in Settings."
                injected[param_name] = value
            arguments = {**arguments, **injected}

        return cap_output(await tool.handler(**arguments))

    def _schema_from_hints(self, fn: Callable[..., Any]) -> dict[str, Any]:
        """Auto-generate JSON Schema from function type hints."""
        hints = get_type_hints(fn)
        sig = inspect.signature(fn)
        injected = settings_parameters(fn)
        properties: dict[str, Any] = {}
        required: list[str] = []

        for param_name, param in sig.parameters.items():
            if param_name in ("self", "cls", "context") or param_name in injected:
                continue
            if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue  # *args / **kwargs name no argument the caller could send
            param_type = hints.get(param_name, str)
            json_type = _TYPE_MAP.get(param_type, "string")
            properties[param_name] = {"type": json_type}

            # Extract description from docstring (simple)
            if fn.__doc__:
                for line in fn.__doc__.splitlines():
                    stripped = line.strip()
                    if stripped.lower().startswith(f"{param_name}:"):
                        desc = stripped.split(":", 1)[-1].strip()
                        properties[param_name]["description"] = desc
                    elif stripped.lower().startswith(f"{param_name} —"):
                        desc = stripped.split("—", 1)[-1].strip()
                        properties[param_name]["description"] = desc

            if param.default is inspect.Parameter.empty:
                required.append(param_name)

        schema: dict[str, Any] = {
            "type": "object",
            "properties": properties,
        }
        if required:
            schema["required"] = required
        return schema
