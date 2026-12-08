"""
MCPClientSession — manages a single MCP server connection.

Wraps the official mcp.ClientSession with:
- Transport setup (stdio / streamable-http)
- Session initialization and capability negotiation
- Tool discovery and caching
- Timeout enforcement per tool call
- Graceful shutdown and reconnection tracking
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any

import anyio

from pincer.mcp.config import MCPServerConfig, MCPTransport
from pincer.mcp.sandbox import MCPSandbox, sandbox_streams

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from mcp.client.session import SamplingFnT
    from mcp.types import LoggingMessageNotificationParams

logger = logging.getLogger("pincer.mcp")

# Read timeout for the streamable-HTTP transport (mcp SDK default for SSE streams).
_SSE_READ_TIMEOUT = 300.0

# How long a connected session gets to close cleanly before its owner task is cancelled.
_STOP_GRACE_SECONDS = 5.0


def _raised_from(exc: BaseException) -> BaseException | None:
    """The error `exc` was raised from, explicitly or while handling it.

    Deliberately ignores `raise ... from None`: httpcore hides the socket error
    that way, and that error is the one worth reading.
    """
    origin = exc.__cause__ or exc.__context__
    # A cancellation in the chain is plumbing (timeouts, task groups), not a cause.
    return origin if isinstance(origin, Exception) else None


def _leaf_causes(exc: BaseException, seen: frozenset[int] = frozenset()) -> list[str]:
    """Describe an exception by its leaf errors, one entry per distinct error.

    anyio task groups (used by the SDK transports) wrap failures in an exception
    group whose own message is just "unhandled errors in a TaskGroup".

    `seen` holds the ids of the exceptions already being described further up, so
    a chain that loops back on itself ends there. Ancestors only: two members of
    a group that share a cause both still show it.
    """
    seen = seen | {id(exc)}
    if isinstance(exc, BaseExceptionGroup):
        return list(dict.fromkeys(d for e in exc.exceptions if id(e) not in seen for d in _leaf_causes(e, seen)))
    text = str(exc)
    desc = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    # A wrapper such as "All connection attempts failed" says little on its own;
    # add what it was raised from, skipping layers that only repeat the same text.
    origin = _raised_from(exc)
    while origin is not None and id(origin) not in seen and str(origin) and str(origin) in text:
        seen = seen | {id(origin)}
        origin = _raised_from(origin)
    if origin is not None and id(origin) not in seen:
        desc = f"{desc} (caused by {'; '.join(_leaf_causes(origin, seen))})"
    return [desc]


def _root_causes(exc: BaseException) -> str:
    return "; ".join(_leaf_causes(exc))


class _SetupError(Exception):
    """Carries a failed connection attempt from the owner task to connect()."""


class MCPClientSession:
    """Manages a single MCP server connection with lifecycle control."""

    def __init__(self, config: MCPServerConfig, sampling_callback: SamplingFnT | None = None) -> None:
        self.config = config
        # Answers the server's sampling requests; None leaves the capability unadvertised
        self._sampling_callback = sampling_callback
        self._session: Any = None  # mcp.ClientSession
        # The task that entered the transport and session contexts. anyio requires
        # them to be exited by that same task, so it stays alive for the whole
        # connection and is the only one that ever closes them.
        self._owner: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._tools: list[Any] = []  # list[mcp.types.Tool]
        self._connected = False
        # Set once the handshake has succeeded and the owner is waiting on `stop`.
        # Unlike `_connected`, a failed health check does not clear it. From then on
        # disconnect asks the owner to stop and only cancels it after a grace period.
        self._handshake_done = False
        self._connect_attempts = 0
        self._tmpdir: str | None = None
        self._sandbox: MCPSandbox | None = None
        self._instructions: str | None = None
        # Set via set_notification_handler() — may be attached before or after
        # connect(), since the server-to-client push this feeds (e.g. ms365-mcp's
        # delayed auth-completion message) can arrive minutes after connection.
        self._notification_handler: Callable[[LoggingMessageNotificationParams], Awaitable[None]] | None = None

    def set_notification_handler(
        self, handler: Callable[[LoggingMessageNotificationParams], Awaitable[None]] | None
    ) -> None:
        """Register (or clear, with None) a callback for server-initiated logging notifications.

        Generic on purpose: this session has no notion of what a notification
        means — it just relays `mcp.types.LoggingMessageNotificationParams` to
        whoever registered interest. Filtering by `.logger` and acting on
        `.data` is the handler's job (see `pincer.mcp.notifications`).
        """
        self._notification_handler = handler

    async def _handle_notification(self, params: LoggingMessageNotificationParams) -> None:
        if self._notification_handler is None:
            return
        try:
            await self._notification_handler(params)
        except Exception:
            logger.exception("MCP '%s': notification handler raised", self.name)

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def connected(self) -> bool:
        return self._connected and self._session is not None

    @property
    def tools(self) -> list[Any]:
        return self._tools

    @property
    def instructions(self) -> str | None:
        """The server's self-reported usage instructions from the MCP handshake
        (`InitializeResult.instructions`), surfaced to the agent's system prompt
        alongside the server's tool list — see MCPClientManager.list_servers()."""
        return self._instructions

    async def connect(self) -> None:
        """Establish connection and initialize MCP session."""
        if self._connected:
            return

        try:
            import httpx2
            from mcp import ClientSession
            from mcp.client.stdio import StdioServerParameters, stdio_client
            from mcp.client.streamable_http import streamable_http_client
        except ImportError as e:
            raise RuntimeError("MCP package not installed. Run: uv pip install 'pincer-agent[mcp]'") from e

        await self._cleanup()  # a previous connection that died on its own
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        stop = asyncio.Event()
        self._stop_event = stop
        self._handshake_done = False
        self._owner = asyncio.create_task(
            self._run(ready, stop, ClientSession, StdioServerParameters, stdio_client, streamable_http_client, httpx2),
            name=f"mcp-session-{self.name}",
        )

        def _owner_done(owner: asyncio.Task[None]) -> None:
            # The owner resolves `ready` itself, except when it is cancelled before
            # its first step or fails while reporting; connect() must not hang then.
            exc = None if owner.cancelled() else owner.exception()
            if not ready.done():
                failure = _SetupError(repr(exc) if exc is not None else "connection attempt was cancelled")
                failure.__cause__ = exc
                ready.set_exception(failure)
            elif exc is not None:
                logger.debug("MCP '%s': owner task failed: %r", self.name, exc)

        self._owner.add_done_callback(_owner_done)
        try:
            await ready
        except Exception as e:
            if stop.is_set():
                # disconnect() ran during the handshake: deliberate, not a failed attempt.
                await self._cleanup()
                raise ConnectionError(f"MCP '{self.name}' connection attempt was cancelled by disconnect()") from None
            self._connect_attempts += 1
            await self._cleanup()
            raise ConnectionError(f"MCP '{self.name}' connection failed (attempt {self._connect_attempts}): {e}") from (
                e.__cause__ or e
            )
        except BaseException:
            # Cancelled from outside (shutdown): close the half-built connection first.
            await self._cleanup()
            raise

        self._connect_attempts = 0
        logger.info(
            "MCP '%s' connected — %d tools available",
            self.name,
            len(self._tools),
        )

    async def _run(
        self,
        ready: asyncio.Future[None],
        stop: asyncio.Event,
        client_session_cls: Any,
        stdio_params_cls: Any,
        stdio_client: Any,
        streamable_http_client: Any,
        httpx2: Any,
    ) -> None:
        """Owner task: open the connection, report the outcome, hold it until stopped.

        The SDK transports cancel their own task group when I/O fails. That
        cancellation lands on the task that entered them and is only resolved
        (and turned into the real error) by unwinding through their __aexit__ in
        that same task — which is why none of this runs in the caller's task.
        """
        setup_error: Exception | None = None
        error: BaseException | None = None
        try:
            async with AsyncExitStack() as stack:
                try:
                    if self.config.transport == MCPTransport.STDIO:
                        if self.config.sandbox:
                            # sandbox_streams and ClientSession create persistent task groups —
                            # enter them outside any fail_after scope to avoid cancel scope ordering errors.
                            read_stream, write_stream = await self._connect_stdio_sandboxed(stack)
                            # Readiness check is a pure coroutine (sleep + poll), safe to timeout.
                            with anyio.fail_after(self.config.startup_timeout):
                                await self._wait_for_sandbox_startup()
                        else:
                            read_stream, write_stream = await self._connect_stdio(stack, stdio_params_cls, stdio_client)
                    else:
                        read_stream, write_stream = await self._connect_http(stack, streamable_http_client, httpx2)

                    # Enter ClientSession outside fail_after — it spawns background tasks whose
                    # cancel scope must outlive our timeout scope.
                    session_kwargs: dict[str, Any] = {"logging_callback": self._handle_notification}
                    if self._sampling_callback is not None:
                        session_kwargs["sampling_callback"] = self._sampling_callback
                    self._session = await stack.enter_async_context(
                        client_session_cls(read_stream, write_stream, **session_kwargs)
                    )
                    # Bound the handshake by startup_timeout, not the per-tool-call timeout —
                    # servers that run one-time interactive auth (e.g. device code flow) on
                    # first launch need a much longer window here without slowing down every
                    # subsequent tool call.
                    with anyio.fail_after(self.config.startup_timeout):
                        init_result = await self._session.initialize()
                        self._instructions = init_result.instructions
                        await self._discover_tools()
                except Exception as e:
                    # Remembered so an error raised while closing can't replace it.
                    setup_error = e
                    raise

                if not ready.cancelled():
                    self._connected = True
                    self._handshake_done = True
                    ready.set_result(None)
                    await stop.wait()
        except BaseException as e:  # reported below; nobody awaits this task's result
            error = e

        if not ready.done():
            try:
                causes = _leaf_causes(setup_error) if setup_error is not None else []
                if isinstance(error, Exception):
                    causes += [c for c in _leaf_causes(error) if c not in causes]
                message = "; ".join(causes) or "connection attempt was cancelled by the transport"
            except Exception:
                # Describing the error must never leave connect() waiting on `ready`.
                message = repr(setup_error or error)
            failure = _SetupError(message)
            failure.__cause__ = setup_error or error
            ready.set_exception(failure)
        elif not stop.is_set() and not ready.cancelled():
            # Nobody asked for this: the transport gave up after a successful connect.
            logger.warning(
                "MCP '%s' connection lost: %s", self.name, _root_causes(error) if error else "closed by the transport"
            )
            if self._owner is asyncio.current_task():
                self._reset_state()
        elif isinstance(error, Exception):
            logger.debug("MCP '%s': error while closing: %s", self.name, _root_causes(error))

    async def disconnect(self) -> None:
        """Gracefully close the MCP session."""
        await self._cleanup()
        logger.info("MCP '%s' disconnected", self.name)

    async def call_tool(self, tool_name: str, arguments: dict[str, Any], identity: str | None = None) -> Any:
        """
        Execute a tool call with timeout enforcement.

        ``identity`` is forwarded as the protocol-level ``_meta.identity`` field
        (via the mcp SDK's ``meta`` kwarg) — an opaque, host-agnostic scoping key
        a server can use to keep per-caller state (e.g. ms365-mcp's per-user auth).
        It is not a Pincer-specific concept as far as the wire protocol is concerned;
        Pincer just happens to populate it with its own pincer_user_id.

        Returns mcp.types.CallToolResult.
        Raises ConnectionError if not connected, TimeoutError if timeout exceeded.
        """
        if not self.connected:
            raise ConnectionError(f"MCP '{self.name}' is not connected")

        meta = {"identity": identity} if identity else None

        try:
            with anyio.fail_after(self.config.timeout):
                result = await self._session.call_tool(tool_name, arguments, meta=meta)
            return result
        except TimeoutError:
            raise TimeoutError(f"MCP '{self.name}' tool '{tool_name}' timed out after {self.config.timeout}s") from None

    async def health_check(self) -> bool:
        """Verify the session is still alive via a ping."""
        if not self.connected:
            return False
        try:
            with anyio.fail_after(5.0):
                await self._session.send_ping()
            return True
        except Exception:
            self._connected = False
            return False

    async def refresh_tools(self) -> None:
        """Re-discover tools (called on tools/list_changed notification)."""
        if not self.connected:
            return
        old_count = len(self._tools)
        await self._discover_tools()
        logger.info(
            "MCP '%s' tools refreshed: %d → %d",
            self.name,
            old_count,
            len(self._tools),
        )

    # ── Private helpers ───────────────────────────────────

    async def _wait_for_sandbox_startup(self) -> None:
        """Confirm sandbox process is alive before attempting MCP connection.

        Returns as soon as the process is confirmed running — does not wait
        the full startup_timeout. Raises RuntimeError if the process exited.
        """
        if self._sandbox is None:
            return
        # Brief delay so the process has time to either crash or stabilise.
        await anyio.sleep(0.2)
        if not self._sandbox.alive:
            stderr = self._sandbox.get_stderr()
            raise RuntimeError(f"MCP '{self.name}' server exited on startup: {stderr or '(no output)'}")

    async def _connect_stdio(self, stack: AsyncExitStack, stdio_params_cls: Any, stdio_client: Any) -> tuple[Any, Any]:
        """Set up stdio transport.

        When sandbox=True: launches subprocess via MCPSandbox (resource limits,
        process-group kill) and bridges pipes to anyio message streams.
        When sandbox=False: uses the MCP SDK's stdio_client directly with the
        declared env vars merged on top of the current environment.
        """
        if self.config.sandbox:
            return await self._connect_stdio_sandboxed(stack)

        # Non-sandboxed: use stdio_client from MCP SDK with merged env.
        sanitized_env = self._build_sandbox_env()

        import tempfile as _tmpfile

        self._tmpdir = _tmpfile.mkdtemp(prefix=f"pincer_mcp_{self.name}_")

        server_params = stdio_params_cls(
            command=self.config.command,
            args=list(self.config.args),
            env=sanitized_env,
            cwd=self._tmpdir,
        )
        read_stream, write_stream = await stack.enter_async_context(stdio_client(server_params))
        return read_stream, write_stream

    async def _connect_stdio_sandboxed(self, stack: AsyncExitStack) -> tuple[Any, Any]:
        """Launch the subprocess inside an MCPSandbox and bridge its pipes."""
        sanitized_env = self._build_sandbox_env()
        sb = MCPSandbox(
            command=self.config.command,  # type: ignore[arg-type]
            args=list(self.config.args),
            env=sanitized_env,
            memory_limit_mb=self.config.sandbox_memory_mb,
            server_name=self.name,
        )
        sb.start()
        self._sandbox = sb

        # Register sandbox cleanup: stop the subprocess when the stack closes.
        async def _stop_sandbox() -> None:
            stderr_output = sb.get_stderr()
            if stderr_output:
                logger.debug("MCPSandbox '%s' stderr: %s", self.name, stderr_output[:500])
            sb.stop()
            self._sandbox = None

        stack.push_async_callback(_stop_sandbox)

        read_stream, write_stream = await stack.enter_async_context(sandbox_streams(sb))
        return read_stream, write_stream

    async def _connect_http(self, stack: AsyncExitStack, streamable_http_client: Any, httpx2: Any) -> tuple[Any, Any]:
        """Set up streamable-HTTP transport, with optional OAuth 2.1 auth.

        ``streamable_http_client`` and ``httpx2`` come from ``connect()``'s guarded SDK imports.
        """
        headers: dict[str, str] = dict(self.config.headers) if self.config.headers else {}

        if self.config.oauth_enabled:
            try:
                from pincer.mcp.auth.client_flow import MCPOAuthClient
                from pincer.mcp.auth.token_store import TokenStore

                client_config: dict[str, Any] = {}
                if self.config.oauth_client_id:
                    client_config["client_id"] = self.config.oauth_client_id
                if self.config.oauth_client_secret:
                    client_config["client_secret"] = self.config.oauth_client_secret

                oauth = MCPOAuthClient(
                    mcp_server_url=str(self.config.url),
                    token_store=TokenStore(),
                    client_config=client_config,
                )
                auth_headers = await oauth.get_headers()
                headers.update(auth_headers)
                logger.debug("MCP '%s': obtained OAuth headers", self.name)
            except Exception as e:
                logger.warning("MCP '%s': OAuth failed, connecting without auth: %s", self.name, e)

        # The configured timeout covers connect/write/pool; reads keep the SDK's 300s
        # default since the server may hold an SSE stream open. The SDK only closes an
        # http client it created itself, so this one goes on our stack (entered first,
        # closed after the transport).
        http_client = await stack.enter_async_context(
            httpx2.AsyncClient(
                headers=headers,
                timeout=httpx2.Timeout(float(self.config.timeout), read=_SSE_READ_TIMEOUT),
            )
        )
        read_stream, write_stream = await stack.enter_async_context(
            streamable_http_client(self.config.url, http_client=http_client)
        )
        return read_stream, write_stream

    async def _discover_tools(self) -> None:
        result = await self._session.list_tools()
        self._tools = result.tools

    def _build_sandbox_env(self) -> dict[str, str]:
        """Build the environment for stdio subprocesses.

        Non-sandbox: full inherited env overridden by declared vars.
        Sandbox: minimal safe base (venv-aware PATH, HOME, LANG …) plus
                 safe runtime passthroughs, then declared vars on top.
        Declared vars are already interpolated (${VAR} → value) at
        config-load time, so no extra resolution is needed here.
        """
        import os
        import sys

        if not self.config.sandbox:
            env = dict(os.environ)
            env.update(self.config.env)
            return env
        # ── Sandbox: build minimal, safe base ────────────────────────────
        python_bin_dir = os.path.dirname(sys.executable)
        in_venv = sys.prefix != sys.base_prefix
        venv = (
            os.environ.get("VIRTUAL_ENV") or os.environ.get("UV_PROJECT_ENVIRONMENT") or (sys.prefix if in_venv else "")
        )

        path_parts = [python_bin_dir]
        if venv and os.path.join(venv, "bin") != python_bin_dir:
            path_parts.append(os.path.join(venv, "bin"))
        path_parts += ["/usr/local/bin", "/usr/bin", "/bin"]
        seen: set[str] = set()
        unique_parts = [p for p in path_parts if p not in seen and not seen.add(p)]  # type: ignore[func-returns-value]

        base_env: dict[str, str] = {
            "PATH": ":".join(unique_parts),
            "HOME": "/tmp",  # nosec B108 — intentional sandbox restriction
            "LANG": "en_US.UTF-8",
            "TMPDIR": "/tmp",  # nosec B108 — intentional sandbox restriction
            "PYTHONUNBUFFERED": "1",
        }
        if venv:
            base_env["VIRTUAL_ENV"] = venv

        for passthrough in ("PYTHONPATH", "NODE_PATH", "npm_config_cache", "NVM_DIR", "UV_PROJECT_ENVIRONMENT"):
            val = os.environ.get(passthrough)
            if val:
                base_env[passthrough] = val

        # Declared vars always win — they are explicitly trusted by the user.
        base_env.update(self.config.env)

        return base_env

    def _reset_state(self) -> None:
        self._connected = False
        self._handshake_done = False
        self._session = None
        self._instructions = None
        # Clean up temp dir (non-sandbox path)
        if self._tmpdir:
            with contextlib.suppress(Exception):
                import shutil

                shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None
        # Ensure sandbox process is stopped if exit stack didn't handle it
        if self._sandbox is not None:
            with contextlib.suppress(Exception):
                self._sandbox.stop()
            self._sandbox = None

    async def _cleanup(self) -> None:
        """Have the owner task close the connection, wait until it has, then reset.

        A clean close gets `_STOP_GRACE_SECONDS`; after that, or as soon as the
        caller is cancelled, the owner is cancelled instead, and cancelled again
        every `_STOP_GRACE_SECONDS` for as long as it keeps running. Either way
        this only returns once the owner task is done.
        """
        owner = self._owner
        if owner is None:
            self._reset_state()
            return
        if self._stop_event is not None:
            self._stop_event.set()
        cancel_exc: asyncio.CancelledError | None = None
        if self._handshake_done:
            # Give the clean close a grace period. Not shielded: a cancelled caller
            # (native or anyio scope) ends it at once.
            try:
                await asyncio.wait({owner}, timeout=_STOP_GRACE_SECONDS)
            except asyncio.CancelledError as e:
                cancel_exc = e
            if not owner.done() and cancel_exc is None:
                logger.warning(
                    "MCP '%s' did not close within %ss — cancelling",
                    self.name,
                    _STOP_GRACE_SECONDS,
                )
        if not owner.done():
            # Still connecting, out of grace, or the caller gave up.
            owner.cancel()
        # Still wait for the owner to unwind; contexts must be exited by it. The anyio
        # shield stops scope cancellation being redelivered on every pass. One cancel
        # is not always enough: a transport can absorb it and go on closing slowly,
        # so it is sent again every grace period until the owner is done.
        with anyio.CancelScope(shield=True):
            while not owner.done():
                try:
                    _, pending = await asyncio.wait({owner}, timeout=_STOP_GRACE_SECONDS)
                except asyncio.CancelledError as e:
                    cancel_exc = cancel_exc or e
                    owner.cancel()
                    continue
                if pending:
                    logger.warning(
                        "MCP '%s' still closing %ss after being cancelled — cancelling again",
                        self.name,
                        _STOP_GRACE_SECONDS,
                    )
                    owner.cancel()
        # `_owner` is kept until here so overlapping callers wait for the same task.
        if self._owner is owner:
            self._owner = None
            self._stop_event = None
        if self._owner is None:
            # Otherwise a newer connection already owns this state.
            self._reset_state()
        if cancel_exc is not None:
            # The caught exception, not a fresh one: anyio matches it to its scope.
            raise cancel_exc
