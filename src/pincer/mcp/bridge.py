"""
MCPToolBridge — converts MCP tools into Pincer ToolRegistry entries.

For each tool discovered on an MCP server, creates an async callable that:
1. Checks approval requirements (config patterns vs. MCP annotations)
2. Calls the MCP server via MCPClientSession
3. Logs the call to the audit log
4. Returns formatted text output
"""

from __future__ import annotations

import asyncio
import base64
import fnmatch
import logging
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pincer.exceptions import ToolReportedError
from pincer.mcp.config import MCPTransport
from pincer.mcp.security import redact_sensitive
from pincer.tools.registry import cap_output

if TYPE_CHECKING:
    from collections.abc import Callable

    from pincer.mcp.audit import MCPAuditLogger
    from pincer.mcp.client import MCPClientSession
    from pincer.mcp.security import MCPSecurityGate
    from pincer.tools.registry import ToolRegistry

logger = logging.getLogger("pincer.mcp")

# Longest tool-reported error text written to the application log (as in the MCP audit log).
_LOG_ERROR_CHARS = 200


def _requires_approval(tool: Any, approval_patterns: list[str]) -> bool:
    """
    Determine if an MCP tool requires user approval before execution.

    Priority:
    1. Glob patterns matched against tool name (allowlist mode):
       - ["*"]              → all tools require approval
       - ["create_*"]       → only matching tools require approval; others run freely
       - ["!*"]             → negative glob matches every tool → nothing requires approval
       - ["!read_*"]        → all tools except read_* require approval
       - positive match → require; negative "!pattern" match → auto-approve
    2. Patterns provided but no match → auto-approve (tool not in the allowlist)
    3. MCP tool annotations (destructive_hint → require, read_only_hint → don't)
    4. Default: require approval (fail-safe — no patterns configured at all)
    """
    tool_name: str = tool.name

    # Check positive patterns (require approval) and negative (exclude from approval)
    for pattern in approval_patterns:
        if pattern.startswith("!"):
            if fnmatch.fnmatch(tool_name, pattern[1:]):
                return False
        elif fnmatch.fnmatch(tool_name, pattern):
            return True

    # Patterns were specified but none matched → tool is not in the allowlist → auto-approve
    if approval_patterns:
        return False

    # Fall back to MCP annotations if available
    annotations = getattr(tool, "annotations", None)
    if annotations:
        if getattr(annotations, "destructive_hint", False):
            return True
        if getattr(annotations, "read_only_hint", False):
            return False

    return True  # Fail-safe: no patterns configured at all


def is_internal_tool(tool: Any) -> bool:
    """Whether a server marks this tool as host plumbing (``meta={"pincer_internal": true}``).

    Pincer calls such tools itself through the session (e.g. the tool index
    on the memory server) and never offers them to the LLM.
    """
    meta = getattr(tool, "meta", None) or getattr(tool, "_meta", None)
    return isinstance(meta, dict) and bool(meta.get("pincer_internal"))


def llm_tools(tools: list[Any]) -> list[Any]:
    """The tools of a session that are offered to the LLM (internal ones skipped)."""
    return [t for t in tools if not is_internal_tool(t)]


def _format_result(result: Any) -> str:
    """Extract human-readable text from MCP CallToolResult."""
    content = getattr(result, "content", [])
    if not content:
        return "(empty response)"

    parts: list[str] = []
    for item in content:
        item_type = getattr(item, "type", "")
        if item_type == "text":
            parts.append(item.text)
        elif item_type == "image":
            mime = getattr(item, "mime_type", "image")
            parts.append(f"[Image: {mime}]")
        elif item_type == "resource":
            resource = getattr(item, "resource", None)
            uri = getattr(resource, "uri", "?") if resource else "?"
            parts.append(f"[Resource: {uri}]")
        else:
            parts.append(f"[{item_type}]")

    return "\n".join(parts) if parts else "(empty response)"


def _refresh_local_file_paths(value: Any, upload_root: Path, fetch: Callable[[Path], Path]) -> None:
    """Bring every ``file_path`` argument under ``upload_root`` up to date with the
    workspace bucket (``fetch``, see ``Workspace.fetch``) before the tool reads it.

    The upload root is the local cache of the workspace's uploads/ folder for a
    cloud storage root; this makes a file a user uploaded or replaced in
    Documents visible to the server, and drops one deleted there. Blocking.
    """
    if isinstance(value, dict):
        if isinstance(value.get("file_path"), str):
            candidate = Path(value["file_path"])
            try:
                if candidate.resolve().is_relative_to(upload_root.resolve()):
                    fetch(candidate)
            except Exception:
                logger.warning("Could not refresh %s from the workspace", candidate, exc_info=True)
        for v in value.values():
            _refresh_local_file_paths(v, upload_root, fetch)
    elif isinstance(value, list):
        for v in value:
            _refresh_local_file_paths(v, upload_root, fetch)


def _inline_local_file_paths(value: Any, upload_root: Path) -> Any:
    """Recursively replace ``file_path`` arguments pointing inside our own
    local upload cache with inline ``image_b64`` content.

    Needed only for HTTP-transport MCP servers: they run in a separate,
    isolated container/process with no shared filesystem, so a ``file_path``
    the model copied from an attachment hint (see cli.py's image/PDF
    attachment handling) would point at a path that doesn't exist on the
    server's side. This is the local-disk fallback for when no shared
    object-storage bridge (e.g. S3/MinIO) is configured — a stdio server
    never needs this since it already shares Pincer's filesystem directly.

    Scoped strictly to paths under ``upload_root`` (never arbitrary
    filesystem paths) so a compromised or hallucinating tool call can't be
    used to read and exfiltrate unrelated local files through this
    "helpful" substitution.
    """
    if isinstance(value, dict):
        if isinstance(value.get("file_path"), str) and "image_b64" not in value:
            candidate = Path(value["file_path"])
            try:
                resolved = candidate.resolve()
                in_upload_root = resolved.is_relative_to(upload_root.resolve())
            except (OSError, ValueError):
                in_upload_root = False
            if in_upload_root and resolved.is_file():
                inlined = {k: v for k, v in value.items() if k != "file_path"}
                inlined["image_b64"] = base64.b64encode(resolved.read_bytes()).decode()
                return inlined
        return {k: _inline_local_file_paths(v, upload_root) for k, v in value.items()}
    if isinstance(value, list):
        return [_inline_local_file_paths(v, upload_root) for v in value]
    return value


class MCPToolBridge:
    """
    Bridges MCP tools into Pincer's tool registry.

    Tracks all registered tool names so they can be deregistered cleanly
    on server disconnect or shutdown.
    """

    def __init__(
        self,
        session: MCPClientSession,
        tool_registry: ToolRegistry,
        audit_logger: MCPAuditLogger,
        prefix: bool = True,
        security_gate: MCPSecurityGate | None = None,
        local_upload_root: Path | None = None,
        local_file_fetch: Callable[[Path], Path] | None = None,
    ) -> None:
        self.session = session
        self.tool_registry = tool_registry
        self.audit_logger = audit_logger
        self.prefix = prefix
        self.security_gate = security_gate
        # The local side of the workspace's uploads/ folder, where chat attachments
        # are saved (a cache of the bucket for a cloud storage root).
        # Used to inline file_path arguments as base64 for HTTP-transport
        # servers — see _inline_local_file_paths.
        self.local_upload_root = local_upload_root
        # Refreshes a file under local_upload_root from the workspace bucket.
        self.local_file_fetch = local_file_fetch
        self._registered_names: list[str] = []

    def register_tools(self) -> int:
        """
        Register all MCP tools from this session into the tool registry.

        Returns number of tools registered. Skips tools with invalid schemas.
        """
        count = 0
        for tool in self.session.tools:
            if is_internal_tool(tool):
                continue
            pincer_name = self._make_name(tool.name)

            # Collision detection: refuse to shadow existing tools
            if pincer_name in self.tool_registry.list_tools():
                logger.error(
                    "MCP '%s' tool '%s' collides with existing tool '%s' — skipping",
                    self.session.name,
                    tool.name,
                    pincer_name,
                )
                continue

            approval = _requires_approval(tool, self.session.config.approval_required)

            try:
                schema = _convert_schema(getattr(tool, "input_schema", None))
            except Exception:
                logger.warning("MCP '%s' tool '%s': invalid schema, skipping", self.session.name, tool.name)
                continue

            handler = self._make_handler(tool.name, pincer_name)
            description = (getattr(tool, "description", None) or f"MCP tool: {tool.name}") or f"MCP tool: {tool.name}"

            self.tool_registry.register(
                name=pincer_name,
                description=description,
                parameters=schema,
                handler=handler,
                require_approval=approval,
            )
            self._registered_names.append(pincer_name)
            count += 1

        if count:
            logger.info("MCP '%s': registered %d tools", self.session.name, count)
        return count

    @property
    def registered_names(self) -> list[str]:
        """Registry names of the tools this bridge registered."""
        return list(self._registered_names)

    def deregister_tools(self) -> None:
        """Remove all tools from this session from the registry."""
        for name in self._registered_names:
            self.tool_registry.deregister(name)
        removed = len(self._registered_names)
        self._registered_names.clear()
        if removed:
            logger.info("MCP '%s': deregistered %d tools", self.session.name, removed)

    def update_tools(self) -> int:
        """Deregister old tools and register the current tool list. Returns new count."""
        self.deregister_tools()
        return self.register_tools()

    def _make_name(self, tool_name: str) -> str:
        if self.prefix:
            return f"{self.session.name}__{tool_name}"
        return tool_name

    def _make_handler(self, mcp_name: str, pincer_name: str) -> Any:
        """Create an async callable that wraps an MCP tool call."""
        session = self.session
        audit = self.audit_logger
        security = self.security_gate
        upload_root = self.local_upload_root
        fetch = self.local_file_fetch

        async def handler(context: dict[str, Any] | None = None, **kwargs: Any) -> str:
            identity = (context or {}).get("user_id")
            label = f"{session.name}::{mcp_name}"

            # Rate limiting
            if security and not security.check_rate_limit(session.name, mcp_name):
                return f"[RateLimited] Too many calls to {label} — slow down"

            if upload_root is not None and fetch is not None:
                await asyncio.to_thread(_refresh_local_file_paths, kwargs, upload_root, fetch)
            if upload_root is not None and session.config.transport == MCPTransport.STREAMABLE_HTTP:
                kwargs = _inline_local_file_paths(kwargs, upload_root)

            call_key = str(uuid.uuid4())
            audit.start_call(session.name, mcp_name, call_key)

            try:
                result = await session.call_tool(mcp_name, kwargs, identity=identity)
                output = _format_result(result)

                # Sanitize output for prompt injection
                if security:
                    output = security.sanitize_output(session.name, mcp_name, output)

                # A tool-reported failure (is_error) fails the call: the except below audits it
                # as unsuccessful, and the agent hands it to the LLM as an error result. Checked
                # here rather than with results.raise_on_error so the error text is the full,
                # sanitized output (raise_on_error keeps only the first item, unsanitized).
                # Capped like a normal result (the registry's cap never sees a raised error),
                # and redacted, shortened, for the agent's log line.
                if getattr(result, "is_error", False):
                    message = f"{label} failed: {cap_output(output)}"
                    raise ToolReportedError(message, log_message=redact_sensitive(message)[:_LOG_ERROR_CHARS])

                await audit.log_tool_call(
                    session.name,
                    mcp_name,
                    call_key,
                    kwargs,
                    success=True,
                    output_length=len(output),
                )
                return output
            except Exception as e:
                await audit.log_tool_call(
                    session.name,
                    mcp_name,
                    call_key,
                    kwargs,
                    success=False,
                    error=str(e),
                )
                raise

        handler.__name__ = pincer_name
        handler.__doc__ = f"MCP tool '{mcp_name}' from server '{session.name}'"
        return handler


def _convert_schema(input_schema: Any) -> dict[str, Any]:
    """
    Convert MCP tool input_schema to Pincer parameter format (JSON Schema passthrough).

    MCP uses standard JSON Schema for input_schema, which Pincer's registry
    accepts directly. Returns a minimal valid schema if none is provided.
    """
    if not input_schema:
        return {"type": "object", "properties": {}}

    # input_schema may be a dict or a pydantic model
    schema: dict[str, Any]
    if hasattr(input_schema, "model_dump"):
        schema = dict(input_schema.model_dump(exclude_none=True))
    elif isinstance(input_schema, dict):
        schema = dict(input_schema)
    else:
        return {"type": "object", "properties": {}}

    # Ensure it's a valid object schema
    if "type" not in schema:
        schema["type"] = "object"
    if "properties" not in schema:
        schema["properties"] = {}

    return schema
