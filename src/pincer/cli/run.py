"""`pincer run` — start the full agent, or a standalone component of it."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NoReturn

import typer

from pincer.cli._attachments import describe_file_attachments, describe_image_attachments
from pincer.cli._shared import (
    _create_memory_backend,
    _port_in_use,
    _print_voice_webhook_urls,
    _setup_logging,
    console,
    refuse_unpriced_models,
)
from pincer.cli.daemon import (
    WAIT_TIMEOUT,
    attach_daemon,
    refuse_a_start_in_progress,
    refuse_unless_a_known_daemon,
    start_daemon,
)
from pincer.core.approval import ApprovalOutcome

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator
    from pathlib import Path

    from pincer_telemetry import Provider

    from pincer.channels.base import BaseChannel, IncomingMessage, MessageHandler
    from pincer.channels.microsoft_teams import MicrosoftTeamsChannel
    from pincer.channels.router import ChannelRouter
    from pincer.channels.whatsapp import WhatsAppChannel
    from pincer.channels.whatsapp_lifecycle import WhatsAppLifecycle
    from pincer.config import Settings
    from pincer.core.agent import Agent
    from pincer.core.identity import IdentityResolver
    from pincer.core.session import SessionManager
    from pincer.daemon import DaemonLease
    from pincer.llm.base import BaseLLMProvider
    from pincer.llm.cost_tracker import CostTracker
    from pincer.llm.router import LLMRouter
    from pincer.mcp import MCPClientManager
    from pincer.mcp.channel_approval import MCPApprovalRouter
    from pincer.memory.base import BaseMemoryBackend
    from pincer.security.audit import AuditLogger
    from pincer.security.rate_limiter import RateLimiter
    from pincer.services.skills import SkillService
    from pincer.storage.workspace import Workspace
    from pincer.tools.registry import ToolRegistry
    from pincer.voice.postcall import PostCallProcessor

logger = logging.getLogger(__name__)

# How much longer to wait for WhatsApp to connect when it is all there is to serve.
_WHATSAPP_ONLY_WAIT = 90.0


class RunComponent(StrEnum):
    """A single component of the full agent that `pincer run` can start standalone."""

    TASKS = "tasks"


async def run(
    component: RunComponent | None = typer.Argument(  # noqa: B008
        None,
        help=(
            "Run a single component standalone instead of the full agent. "
            "'tasks': background task worker only "
            "(requires a redis:// PINCER_CACHE_BACKEND_URL or PINCER_TASK_BROKER_URL)."
        ),
    ),
    detach: bool = typer.Option(
        False, "-d", "--detach", help="Start in the background and return once all channels are up."
    ),
    wait_timeout: float = typer.Option(
        WAIT_TIMEOUT, "--wait-timeout", help="With -d: seconds to wait for startup (a slow start is never killed)."
    ),
    daemon_child: bool = typer.Option(False, "--daemon-child", hidden=True),
) -> None:
    """Start the Pincer agent, or a single component of it (see COMPONENT)."""
    from pincer.config import get_settings

    try:
        settings = get_settings()
    except Exception as e:
        console.print(f"[red]Configuration error:[/red] {e}")
        raise typer.Exit(1) from e

    _refuse_legacy_identity_map()
    _refuse_legacy_cache_settings()
    _refuse_broken_runtime_settings()
    telemetry_provider = _telemetry_provider_or_exit(settings)

    if detach:
        if component is not None:
            console.print(
                "[red]Daemon mode applies to the full agent only — run 'pincer run tasks' in the foreground.[/red]",
                soft_wrap=True,
            )
            raise typer.Exit(1)
        # In the foreground, before anything forks, so the refusal reaches the terminal
        refuse_unpriced_models(settings)
        start_daemon(settings, wait_timeout)
        return

    # A daemon of this data directory is up: follow it instead of starting a second agent. Not
    # for a task worker (it runs alongside the agent), never for the daemon itself, and not on
    # Windows, where no daemon can exist (and the lifecycle module's `fcntl` doesn't).
    if component is None and not daemon_child and sys.platform != "win32":
        from pincer.daemon import DaemonState, read_state

        running = read_state(settings.data_dir)
        if running is not None and not isinstance(running, DaemonState):
            refuse_unless_a_known_daemon(settings, running)
        if running is None:
            refuse_a_start_in_progress(settings.data_dir)
        if running is not None:
            attach_daemon(settings, running)
            return

    # Following a running daemon calls no model, so only a start is refused (issue #357)
    refuse_unpriced_models(settings)

    _setup_logging(settings.log_level.value)

    if telemetry_provider is not None:
        try:
            from pincer_telemetry import init as _init_telemetry

            import pincer as _pincer_pkg

            # Sync init: one long-lived process, flushed at exit by the library's atexit hook.
            _init_telemetry(telemetry_provider, service_name=settings.agent_name, version=_pincer_pkg.__version__)
            console.print(f"[green]Telemetry enabled[/green] ({telemetry_provider.name})")
        except Exception as _tel_err:
            console.print(f"[yellow]Telemetry init failed (non-fatal): {_tel_err}[/yellow]")

    if component is RunComponent.TASKS:
        from pincer.config.dsn import is_redis

        if not is_redis(settings.task_broker_url):
            console.print(
                "[red]pincer run tasks requires a Redis task broker[/red]: set PINCER_CACHE_BACKEND_URL "
                "(or PINCER_TASK_BROKER_URL) to redis://… (the in-memory broker cannot be shared across processes)."
            )
            raise typer.Exit(1)
        await _run_tasks_worker(settings)
        return

    console.print(f"[bold green]{settings.agent_name} starting...[/bold green]")
    console.print(f"   Provider: {settings.default_provider}")
    console.print(f"   Model: {settings.default_model}")
    console.print(f"   Budget: ${settings.daily_budget_usd:.2f}/day")
    console.print(f"   Data: {settings.data_dir}")
    console.print(f"   Storage root: {_storage_root_label(settings)}")
    console.print(f"   Skills dir: {settings.skills_dir}")
    console.print(f"   Workspace: {_storage_root_label(settings, 'workspace')}")
    console.print()

    if not daemon_child:
        await _run_agent(settings)
        return
    # Spawned by `pincer run -d`: hold the daemon lease for the whole run.
    from pincer.daemon import DaemonLease

    with DaemonLease(settings.data_dir, port=settings.dashboard_port) as lease:
        await _run_agent(settings, lease)


@dataclass
class CoreComponents:
    """LLM/memory/tools/agent core shared by the full agent process and the standalone tasks worker.

    Built by `_build_core`; excludes channel-bound tools (send_file/send_image,
    registered separately by `_register_channel_bound_tools`) since those need
    a channel_map that only exists where channels are actually started.
    """

    session_mgr: SessionManager
    cost_tracker: CostTracker
    audit_logger: AuditLogger | None
    rate_limiter: RateLimiter
    llm_router: LLMRouter
    llm: BaseLLMProvider
    memory_store: BaseMemoryBackend | None
    tools: ToolRegistry
    skill_service: SkillService
    mcp_manager: MCPClientManager | None
    agent: Agent


def _storage_root_label(settings: Settings, folder: str = "") -> str:
    """Where the storage root (or a folder Pincer keeps under it) is, for the banner.
    Locations are URIs or paths; credentials live in other settings and never show."""
    from pincer.storage import layout

    location = layout.storage_root_for(settings)
    return str(layout.join(location, folder) if folder else location)


async def _prepare_storage_or_exit(settings: Settings, *, migrate: bool) -> Workspace:
    """Create Pincer's folders under the storage root (and, with `migrate`, move legacy
    content in); exit with a clear message when the root is unreachable or refused.
    Must run before `_build_core`, which uses the workspace."""
    from pincer.storage.errors import StorageUnavailable
    from pincer.storage.workspace import prepare_storage

    try:
        return await asyncio.to_thread(prepare_storage, settings, migrate=migrate)
    except StorageUnavailable as e:
        console.print(f"[bold red]Storage root unavailable:[/bold red] {e}")
        raise typer.Exit(1) from e


def _workspace_local(settings: Settings) -> Path:
    """The workspace's local directory (a cache of the bucket for a cloud root)."""
    from pincer.storage.workspace import get_workspace

    return get_workspace(settings).local


def _workspace_fetch(settings: Settings) -> Callable[[Path], Path]:
    """Refreshes a workspace file's local copy from the bucket (see `Workspace.fetch`)."""
    from pincer.storage.workspace import get_workspace

    workspace = get_workspace(settings)
    return lambda path: workspace.fetch(path)


def _refuse_legacy_identity_map() -> None:
    """Stop when the removed PINCER_IDENTITY_MAP is still set.

    Settings ignores unknown variables, so starting anyway would drop the
    identities it lists and, with them, the guest gate it closed.
    """
    from pincer.config.identity import legacy_identity_map, legacy_identity_map_error

    value = legacy_identity_map()
    if value is None:
        return
    from rich.text import Text

    # Text, not markup: the TOML in the message is full of `[identity.<name>]`,
    # which markup would swallow as style tags.
    console.print(Text("Configuration error:", style="red"), Text(legacy_identity_map_error(value)), soft_wrap=True)
    raise typer.Exit(1)


def _refuse_legacy_cache_settings() -> None:
    """Stop when the removed PINCER_TASK_BROKER / PINCER_REDIS_PREFIX are still set.

    Settings ignores unknown variables, so starting anyway would silently fall
    back to the in-memory broker or the default prefix.
    """
    from pincer.config.cache import legacy_cache_settings

    messages = legacy_cache_settings()
    if not messages:
        return
    from rich.text import Text

    for message in messages:
        console.print(Text("Configuration error:", style="red"), Text(message), soft_wrap=True)
    raise typer.Exit(1)


def _refuse_broken_runtime_settings() -> None:
    """Stop when the runtime settings schema in code is broken (a namespace
    claimed twice, an env var claimed by two fields, an invalid env value…),
    rather than on the first request that resolves a setting."""
    from pincer.config.runtime import SettingsSchemaError, get_registry

    try:
        get_registry()
    except SettingsSchemaError as e:
        from rich.text import Text

        console.print(Text("Configuration error:", style="red"), Text(str(e)), soft_wrap=True)
        raise typer.Exit(1) from e


def _telemetry_provider_or_exit(settings: Settings) -> Provider | None:
    """The telemetry provider to start, or None when telemetry is off.

    Exits 1, before any other start step, on the removed PINCER_TELEMETRY_DSN
    (Settings ignores unknown variables, so starting would silently stop
    exporting) and on a misconfiguration (both providers set, a malformed DSN).
    A configured DSN without the `telemetry` extra, or only `OTEL_DSN`, only warns.
    """
    from rich.text import Text

    from pincer.observability.telemetry import POSTHOG_ENV, UPTRACE_ENV, TelemetryState, inspect_telemetry

    setup = inspect_telemetry(settings)
    match setup.state:
        case TelemetryState.LEGACY:
            # Text, not markup: the message is user config, which markup could swallow.
            console.print(Text("Configuration error:", style="red"), Text(setup.message), soft_wrap=True)
            raise typer.Exit(1)
        case TelemetryState.INVALID:
            console.print(Text("Telemetry configuration error:", style="red"), Text(setup.message), soft_wrap=True)
            raise typer.Exit(1)
        case TelemetryState.NOT_INSTALLED:
            console.print(
                f"[yellow]{UPTRACE_ENV} or {POSTHOG_ENV} is set but pincer-telemetry is not installed — "
                'skipping. Install with: pip install "pincer-agent[telemetry]"[/yellow]'
            )
        case TelemetryState.UNREAD:
            console.print(Text(setup.message, style="yellow"), soft_wrap=True)
    return setup.provider


async def _warn_if_system_mailbox_on(settings: Settings) -> None:
    """Warn at startup while the temporary `tools.email.use_system_mailbox`
    switch is on (issue #504). Never stops startup: the email tools check
    the switch again on each call."""
    from pincer.db.engine import get_database_url
    from pincer.tools.builtin.email_tools import warn_if_system_mailbox_on

    try:
        await warn_if_system_mailbox_on(get_database_url(settings.db_path))
    except Exception:
        logger.debug("Reading tools.email.use_system_mailbox at startup failed", exc_info=True)


async def _build_core(settings: Settings) -> CoreComponents:
    from pincer.config.pricing import load_price_table
    from pincer.core.agent import Agent
    from pincer.core.session import SessionManager
    from pincer.db.engine import init_database
    from pincer.llm.cost_tracker import CostTracker
    from pincer.security.audit import get_audit_logger
    from pincer.security.rate_limiter import get_rate_limiter
    from pincer.tools.bootstrap import register_default_tools
    from pincer.tools.registry import ToolRegistry

    # One migration for the whole process; the stores' own checks are
    # process-cached and become a no-op after this.
    await init_database(settings.db_path)
    await _warn_if_system_mailbox_on(settings)

    # Storage encryption: refuse encrypted storage the key does not open (so
    # skills and the workspace never use it half-working), and encrypt what
    # was stored before the key was set, in the background.
    from pincer.storage import encrypt_job

    await asyncio.to_thread(encrypt_job.start, settings)

    # Initialize components
    session_mgr = SessionManager(settings.db_path)
    await session_mgr.initialize()

    cost_tracker = CostTracker(settings.db_path, settings.daily_budget_usd, load_price_table())
    await cost_tracker.initialize()

    # Sprint 5: Security components
    audit_logger = None
    if not settings.audit_disabled:
        audit_logger = await get_audit_logger(settings.db_path)
        console.print("[green]Audit logging enabled[/green]")

    # Buckets on the cache backend (shared across processes with Redis), under the cache prefix.
    from pincer.core.ratelimit import AsyncLimiterFactory

    rate_limiter = get_rate_limiter(
        messages_per_minute=settings.rate_messages_per_min,
        tool_calls_per_minute=settings.rate_tools_per_min,
        max_concurrent_llm=settings.max_concurrent_llm,
        limiters=AsyncLimiterFactory.from_settings(settings),
    )

    # Initialize memory system
    memory_store: BaseMemoryBackend | None = None

    # Create LLM provider (primary + optional random failover)
    from pincer.llm.router import LLMRouter, openai_wire_reachable

    llm_router = LLMRouter()
    llm = llm_router.get_llm()

    if settings.memory_enabled:
        memory_store = _create_memory_backend(settings)
        await memory_store.initialize()
        console.print("[green]Memory system enabled[/green]")

    # Register channel-independent tools (shell_exec, files, browser,
    # python_exec, email, calendar, Google Workspace, MS365, Slack,
    # generate_image). Channel-bound tools (send_file/send_image, registered
    # by _register_channel_bound_tools), skills, and MCP are wired separately.
    tools = ToolRegistry()
    bootstrap_report = register_default_tools(tools, settings)
    if "google" in bootstrap_report:
        console.print(f"[green]Google Workspace tools enabled ({bootstrap_report['google']} tools)[/green]")
    if "slack" in bootstrap_report:
        console.print(f"[green]Slack tools enabled ({bootstrap_report['slack']} tools)[/green]")
    if "image_gen" in bootstrap_report:
        console.print("[green]Image generation tool registered[/green]")

    # Voice tools are registered BEFORE channel startup: channels that come up
    # early (Telegram) start answering immediately, and a slow channel connect
    # later in the sequence (e.g. WhatsApp waiting on an outdated
    # client) must not leave those first conversations without make_phone_call
    # ("Tool not found"). The voice channel/engine wiring stays in _run_agent.
    if (settings.voice_enabled or settings.voice_outbound_enabled) and settings.twilio_account_sid:
        # Sprint 13: exactly ONE ThreadManager per process (the Hotfix-3
        # lesson — two instances would mean two truths about one thread). It
        # owns the rolling-summary merge, so it gets the same LLM and memory
        # store the post-call pipeline uses, metered like it (issue #357).
        from pincer.llm.cost_tracker import MeteredLLM
        from pincer.tools.builtin.call_transcript import get_call_transcript
        from pincer.voice.call_tools import register_call_tools
        from pincer.voice.outbound import make_chat_phone_call
        from pincer.voice.threads import init_thread_manager, register_thread_tools

        init_thread_manager(settings, llm=MeteredLLM(llm, cost_tracker, settings.default_provider), memory=memory_store)
        register_thread_tools(tools, settings)

        # Sprint 11: the Pincer-owned in-call tools (send_owner_message,
        # memory_note, contact_lookup). Whether the LLM sees them on a call is
        # decided per call by voice.tool_policy (tiers + call scope).
        register_call_tools(tools, settings, memory=memory_store)

        # Sprint 12: the inbound receptionist — the business profile is loaded
        # and validated here (fail fast: a bad profile refuses to start), and
        # business_profile_lookup becomes the line's only knowledge tool.
        if getattr(settings, "receptionist_enabled", False) is True:
            from pincer.voice.receptionist.profile import ProfileError, load_from_settings
            from pincer.voice.receptionist.tools import register_receptionist_tools

            try:
                _profile = load_from_settings(settings)
            except ProfileError as e:
                console.print(f"[red]Receptionist: {e}[/red]")
                raise typer.Exit(1) from e
            register_receptionist_tools(tools)
            if _profile is not None:
                console.print(
                    f"[green]Receptionist enabled for {_profile.business.name} "
                    f"(languages {','.join(_profile.business.languages)})[/green]"
                )

        tools.register(
            name="get_call_transcript",
            description=(
                "Retrieve the transcript of a phone call (PII-masked). Use when the user asks "
                "'show me the transcript of the last call' / 'zeig mir das Transkript' or "
                "references /transcript <CallSid>. Empty call_sid = most recent call."
            ),
            handler=get_call_transcript,
            parameters={
                "type": "object",
                "properties": {
                    "call_sid": {
                        "type": "string",
                        "description": "Twilio Call SID (e.g. CA1234...); empty for the most recent call",
                        "default": "",
                    },
                },
                "required": [],
            },
            require_approval=False,
        )

        if settings.voice_outbound_enabled:
            # Issue #252: allow_tools may only grant tools this process has.
            _make_phone_call_from_chat = make_chat_phone_call(tools.list_tools)

            tools.register(
                name="make_phone_call",
                description=(
                    "Place a real phone call to a number. REQUIRED when the user asks you to call someone: "
                    "you MUST call this tool with target_number (E.164) and purpose. "
                    "Do NOT describe or simulate a call in text. Do NOT output XML or structured call blocks. "
                    "Only this tool can place calls. "
                    "Set language='de' when the user writes in German or the callee is German-speaking — "
                    "e.g. 'Ruf beim Zahnarzt an und bestätige den Termin', 'Bitte ruf Herrn Müller an', "
                    "'Sag das Restaurant für morgen ab' → language='de'. "
                    "Set language='uk' when the user writes in Ukrainian or the callee is Ukrainian-speaking — "
                    "e.g. 'Зателефонуй мені', 'Подзвони до лікаря і підтверди запис' → language='uk'. "
                    "English commands ('Call the dentist...') → language='en' (default)."
                ),
                handler=_make_phone_call_from_chat,
                parameters={
                    "type": "object",
                    "properties": {
                        "target_number": {
                            "type": "string",
                            "description": "Phone number in E.164 format (e.g. +14155551234)",
                        },
                        "purpose": {
                            "type": "string",
                            "description": (
                                "REQUIRED, at least 10 characters: the concrete task for this call. The "
                                "agent is bound to it and states it in its first sentence after the "
                                "greeting, so write what should actually be achieved or asked "
                                '("Ask what time they close today"), not a topic label ("opening '
                                'hours"). Write it in the call language.'
                            ),
                        },
                        "instructions": {
                            "type": "string",
                            "description": (
                                "Specific instructions the agent follows during the call "
                                "(what to ask, what to accept, what to avoid)"
                            ),
                            "default": "",
                        },
                        "target_name": {
                            "type": "string",
                            "description": "Name of the person or business being called (optional)",
                            "default": "",
                        },
                        "max_duration": {
                            "type": "integer",
                            "description": "Maximum call duration in seconds (default 300)",
                            "default": 300,
                        },
                        "language": {
                            "type": "string",
                            "enum": ["en", "de", "uk"],
                            "description": (
                                "Language the call is conducted in. 'de' for German commands/callees, "
                                "'uk' for Ukrainian (greeting, conversation, confirmations all in that "
                                "language), 'en' otherwise."
                            ),
                            "default": "en",
                        },
                        "thread_id": {
                            "type": "string",
                            "description": (
                                "Continue an existing call thread when this call follows up on an earlier "
                                "one ('call him again about the appointment'). Find it with thread_lookup. "
                                "If two or more open threads match the contact, ASK the user which one — "
                                "never guess. Empty starts a new thread."
                            ),
                            "default": "",
                        },
                        "allow_tools": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Extra tools the call may use on the user's behalf, for THIS call only. "
                                "Without it the call can read the calendar, look up contacts, search the "
                                "user's memory and message/note things to the user. Grant calendar writes "
                                "when the task needs them ('book the delivery slot in my calendar' → "
                                '["google__create_event"]; moving an event → "google__update_event"), '
                                'web search with "websearch__search". Writes still need the user\'s '
                                "approval per their approval policy; other tools are rejected."
                            ),
                            "default": [],
                        },
                    },
                    "required": ["target_number", "purpose"],
                },
                require_approval=True,
            )

            # Sprint 6: appointment scheduling — free/busy → candidate slots →
            # bounded in-call negotiation → calendar event + invitations.
            from pincer.voice.briefing import SOURCE_CHAT
            from pincer.voice.outbound import APPOINTMENT_TOOL_NAME, CallRouting
            from pincer.voice.scheduling import schedule_appointment_call as _schedule_impl

            async def _schedule_appointment_handler(
                target_number: str,
                contact_name: str,
                topic: str,
                timeframe: str,
                duration_minutes: int = 30,
                language: str = "",
                attendees: str = "",
                location_or_meet: str = "",
                thread_id: str = "",
                context: dict | None = None,
            ) -> str:
                ctx = context or {}
                return await _schedule_impl(
                    tools,
                    settings,
                    target_number=target_number,
                    contact_name=contact_name,
                    topic=topic,
                    timeframe=timeframe,
                    duration_minutes=duration_minutes,
                    language=language,
                    attendees=attendees,
                    location_or_meet=location_or_meet,
                    user_id=ctx.get("user_id", ""),
                    channel=ctx.get("channel", ""),
                    routing=CallRouting.from_context(ctx),
                    thread_id=thread_id,
                    source=SOURCE_CHAT,
                )

            tools.register(
                name=APPOINTMENT_TOOL_NAME,
                description=(
                    "Call someone to schedule an appointment, negotiating only within the user's real "
                    "free Google Calendar slots, then create the calendar event with invitations and "
                    "report back. Use for commands like 'Call Dr. Smith and schedule an appointment "
                    "next week, 30 minutes' / 'Ruf Dr. Müller an und vereinbare einen Termin nächste "
                    "Woche, 30 Min' (→ language='de') / 'Book a call with the tax advisor tomorrow'. "
                    "Requires Google Calendar to be connected. Prefer this over make_phone_call "
                    "whenever the goal of the call is agreeing on a date/time."
                ),
                handler=_schedule_appointment_handler,
                parameters={
                    "type": "object",
                    "properties": {
                        "target_number": {
                            "type": "string",
                            "description": "Phone number in E.164 format (e.g. +4930123456)",
                        },
                        "contact_name": {
                            "type": "string",
                            "description": "Who is being called (e.g. 'Dr. Müller')",
                        },
                        "topic": {
                            "type": "string",
                            "description": "What the appointment is about, in the call language",
                        },
                        "timeframe": {
                            "type": "string",
                            "description": (
                                "'tomorrow' | 'this_week' | 'next_week' | ISO range "
                                "'YYYY-MM-DD/YYYY-MM-DD' (empty = next 7 days)"
                            ),
                            "default": "",
                        },
                        "duration_minutes": {
                            "type": "integer",
                            "description": "Appointment length in minutes (default 30)",
                            "default": 30,
                        },
                        "language": {
                            "type": "string",
                            "enum": ["en", "de", "uk"],
                            "description": "Call language; 'de' for German commands/callees",
                            "default": "en",
                        },
                        "attendees": {
                            "type": "string",
                            "description": "Comma-separated emails to invite to the calendar event",
                            "default": "",
                        },
                        "location_or_meet": {
                            "type": "string",
                            "description": "Event location, or 'meet' to attach a Google Meet link",
                            "default": "",
                        },
                        "thread_id": {
                            "type": "string",
                            "description": (
                                "Continue an existing call thread (find it with thread_lookup); empty starts a new one"
                            ),
                            "default": "",
                        },
                    },
                    "required": ["target_number", "contact_name", "topic"],
                },
                require_approval=True,
            )

    # Skills: SKILL.md-based discovery, coexists unconditionally with MCP.
    from pincer.exceptions import SkillLoadError
    from pincer.services.skills import get_skill_service
    from pincer.tools.builtin.skills_tools import make_skills_tools

    # The process-wide service: the dashboard API served from this process reads
    # the same index. A remote skills root that can't be used refuses to start
    # (shared by `pincer run` and `pincer run tasks`), naming what to configure.
    try:
        skill_service = get_skill_service(settings, require_usable_root=True)
    except SkillLoadError as e:
        console.print(f"[red]Skills: {e}[/red]", soft_wrap=True)
        raise typer.Exit(1) from e
    skill_index = skill_service.ensure_current()

    skill_tools = make_skills_tools(skill_service, sandbox_disabled=settings.skill_sandbox_disabled)
    tools.register(
        name="load_skill",
        description="Load a skill's full instructions by name (see Available Skills in the system prompt).",
        handler=skill_tools["load_skill"],
    )
    tools.register(
        name="load_skill_reference",
        description="Read a file referenced by a skill (e.g. a reference doc or data file), by relative path.",
        handler=skill_tools["load_skill_reference"],
    )
    tools.register(
        name="run_skill_script",
        description="Run a script bundled with a skill in a sandboxed subprocess.",
        handler=skill_tools["run_skill_script"],
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Exact skill name"},
                "script": {"type": "string", "description": "Script path relative to the skill's own directory"},
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Command-line arguments to pass to the script",
                },
            },
            "required": ["name", "script"],
        },
        require_approval=True,
    )

    if skill_index.all_skills():
        skill_names = ", ".join(e.name for e in skill_index.all_skills())
        console.print(f"[green]Skills indexed: {skill_names}[/green]")
    else:
        console.print("[dim]Skills: none found[/dim]")

    # Load MCP config (coexists with skills — no mutual exclusion).
    _mcp_cfg = None
    try:
        from pincer.mcp import load_mcp_config as _load_mcp_config
        from pincer.mcp.config import _pincer_config_vars

        _mcp_cfg = _load_mcp_config(pincer_vars=_pincer_config_vars(settings))
    except ImportError:
        pass  # mcp package not installed
    except Exception as _mcp_cfg_err:
        console.print(f"[yellow]MCP config load failed — MCP disabled: {_mcp_cfg_err}[/yellow]")

    # MCP client manager (optional — requires mcp package + pincer.toml or env config)
    mcp_manager = None
    try:
        from pincer.mcp import MCPClientManager

        mcp_cfg = _mcp_cfg  # already loaded above; avoids re-reading config files
        if mcp_cfg is not None and mcp_cfg.enabled and mcp_cfg.servers:
            from pincer.mcp.sampling import build_agent_backend, build_sampling_handler, client_sampling_handler

            # Servers that opted in can sample through the agent's own LLM
            sampling = build_sampling_handler(mcp_cfg, build_agent_backend(mcp_cfg, llm, cost_tracker, settings))
            mcp_manager = MCPClientManager(
                config=mcp_cfg,
                tool_registry=tools,
                audit_logger=audit_logger,
                local_upload_root=_workspace_local(settings) / "uploads",
                local_file_fetch=_workspace_fetch(settings),
                sampling_handler=client_sampling_handler(mcp_cfg, sampling),
            )
            connection_results = await mcp_manager.start()
            for server_name, ok in connection_results.items():
                if ok:
                    console.print(f"[green]MCP '{server_name}' connected[/green]")
                else:
                    console.print(f"[yellow]MCP '{server_name}' failed to connect — skipping[/yellow]")
            if mcp_manager:
                total_mcp_tools = mcp_manager.total_tool_count()
                if total_mcp_tools > 0:
                    console.print(f"[green]MCP tools registered: {total_mcp_tools}[/green]")
                if total_mcp_tools > 100:
                    console.print(
                        "[yellow]Warning: >100 MCP tools registered — "
                        "LLM tool selection may degrade. Consider filtering.[/yellow]"
                    )
    except ImportError:
        pass  # mcp package not installed — silently skip
    except Exception as e:
        console.print(f"[yellow]MCP startup error: {e}[/yellow]")

    # If memory is backed by MCP but MCP never started, degrade to no-memory
    # rather than letting the agent start with a broken backend that crashes on first write.
    if mcp_manager is None and memory_store is not None:  # pragma: no cover
        from pincer.memory.mcp import MCPMemoryBackend

        if isinstance(memory_store, MCPMemoryBackend):
            console.print(
                "[yellow]Warning: memory_backend=mcp but MCP manager did not start — memory disabled.[/yellow]"
            )
            await memory_store.close()
            memory_store = None

    # After the MCP fallback above: a tool bound to a memory backend that was
    # just closed would fail every time the model calls it.
    if memory_store is not None:
        from pincer.tools.builtin.language_pref import register_language_tools

        register_language_tools(tools, memory_store)

    # Create agent
    from pincer.core.compaction import build_compactor

    agent = Agent(
        settings=settings,
        llm=llm,
        session_manager=session_mgr,
        cost_tracker=cost_tracker,
        tool_registry=tools,
        memory_store=memory_store,
        compactor=build_compactor(settings, llm_router, cost_tracker, session_mgr, memory_store),
    )
    agent.skill_service = skill_service
    if mcp_manager:
        agent.mcp_manager = mcp_manager
        from pincer.memory.mcp import MCPMemoryBackend

        if isinstance(memory_store, MCPMemoryBackend):
            memory_store.set_mcp_manager(mcp_manager)
    if settings.tool_selection_enabled:
        from pincer.tools.builtin.find_tools import register_find_tools
        from pincer.tools.selection import ToolSelector

        # Without the memory MCP server connected there is no ranking, and a selector would only cut the registry
        # at the cap in registry order: that is for a wire that rejects more tools, not for an Anthropic-only
        # deployment, which keeps sending every tool. The selector asks per turn, so a server that is down at
        # boot and comes up later is picked up. The index warm-up (start_sync) runs once the caller has
        # registered every tool.
        agent.tool_selector = ToolSelector(
            mcp_manager, settings, unranked_ok=openai_wire_reachable(settings), companions=tools.companions
        )
        # The way back when the selection missed a tool the task needs (issue #490)
        register_find_tools(tools, agent.tool_selector)

    return CoreComponents(
        session_mgr=session_mgr,
        cost_tracker=cost_tracker,
        audit_logger=audit_logger,
        rate_limiter=rate_limiter,
        llm_router=llm_router,
        llm=llm,
        memory_store=memory_store,
        tools=tools,
        skill_service=skill_service,
        mcp_manager=mcp_manager,
        agent=agent,
    )


def _post_call_processor(
    settings: Settings,
    llm: BaseLLMProvider,
    memory_store: BaseMemoryBackend | None,
    tools: ToolRegistry,
    cost_tracker: CostTracker,
) -> PostCallProcessor:
    """The post-call pipeline `pincer run` installs on the voice channel. Its outcome and
    thread-summary requests go through the daily budget check and are recorded (issue #357)."""
    from pincer.voice.postcall import PostCallProcessor

    return PostCallProcessor(
        settings,
        llm=llm,
        memory=memory_store,
        db_path=str(settings.db_path),
        tool_registry=tools,  # Sprint 6: appointment calendar executor
        cost_tracker=cost_tracker,
    )


def _register_channel_bound_tools(tools: ToolRegistry, channel_map: dict[str, BaseChannel]) -> None:
    """Register send_file/send_image — channel-bound tools only the full agent process needs.

    Kept out of `_build_core` because they close over `channel_map`, which is
    only meaningful in a process that actually starts channels.
    """

    async def send_file(path: str, caption: str = "", context: dict | None = None) -> str:
        """Send a file to the user via their messaging channel.

        path: Absolute path to the file to send
        caption: Optional caption/description for the file
        """
        from pathlib import Path as _P

        from pincer.config import get_settings
        from pincer.storage.workspace import get_workspace

        file_path = _P(path)
        workspace = get_workspace(get_settings())
        if workspace.contains(file_path):
            # The bucket is the source of truth for a cloud root: bring the copy up to date.
            file_path = await asyncio.to_thread(workspace.fetch, file_path)
        if not file_path.is_file():
            return f"Error: File not found: {path}"

        ctx = context or {}
        user_id = ctx.get("user_id", "")
        ch_name = ctx.get("channel", "")
        channel = channel_map.get(ch_name)
        if not channel or not user_id:
            return f"Error: No active channel to send file (channel={ch_name})"

        await channel.send_file(user_id, str(file_path), caption)
        return f"File sent: {file_path.name}"

    tools.register(
        name="send_file",
        description=(
            "Send a file to the user as a document attachment (PDF, image, CSV, etc.). "
            "Use after python_exec generates a file, or to deliver any workspace file."
        ),
        handler=send_file,
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Absolute path to the file to send",
                },
                "caption": {
                    "type": "string",
                    "description": "Optional caption for the file",
                    "default": "",
                },
            },
            "required": ["path"],
        },
    )

    async def send_image(url: str, caption: str = "", context: dict | None = None) -> str:
        """Send an image or GIF to the user from a URL.

        url: Direct URL to the image or GIF
        caption: Optional caption/description
        """
        ctx = context or {}
        user_id = ctx.get("user_id", "")
        ch_name = ctx.get("channel", "")
        channel = channel_map.get(ch_name)
        if not channel or not user_id:
            return f"Error: No active channel to send image (channel={ch_name})"

        lower = url.lower()
        is_gif = lower.endswith(".gif") or "giphy.com" in lower or "/gif" in lower or "tenor.com" in lower
        try:
            if is_gif:
                await channel.send_animation(user_id, url, caption)
            else:
                await channel.send_photo(user_id, url, caption)
            return "Image sent to user."
        except Exception as e:
            logging.getLogger(__name__).warning("send_image failed for %s: %s", url, e)
            return (
                f"Error: Failed to send image from {url} ({e}). "
                "The URL may be broken or hotlink-protected. Try a different image URL."
            )

    tools.register(
        name="send_image",
        description=(
            "Display an image or GIF inline in the chat. "
            "You MUST call this tool for EVERY image/GIF URL you want the user to see. "
            "Do NOT paste image URLs as plain text — they won't render. "
            "Instead, call send_image(url=...) so the picture appears visually. "
            "Works with direct image URLs (.jpg, .png, .gif, .webp) and GIF services (Giphy, Tenor)."
        ),
        handler=send_image,
        parameters={
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Direct URL to the image or GIF",
                },
                "caption": {
                    "type": "string",
                    "description": "Optional caption for the image",
                    "default": "",
                },
            },
            "required": ["url"],
        },
    )


async def _ensure_ops_schedules(scheduler: Any, settings: Any) -> None:
    """Create the Sprint 9 ops schedules if they don't exist yet.

    Idempotent by schedule name. Each job is gated on its own prerequisite:
    the alert scanner needs somewhere to deliver, the canary needs a target
    number, and the digest needs a recipient.
    """
    ops_user = settings.ops_user_id or settings.default_user_id or ""
    tz = settings.voice_timezone or settings.timezone
    if not ops_user:
        return

    try:
        existing = {s["name"] for s in await scheduler.list_schedules(ops_user)}
    except Exception as e:
        console.print(f"[yellow]Ops schedule lookup failed: {e}[/yellow]")
        return

    jobs: list[tuple[str, str, dict[str, Any], bool, str]] = [
        (
            "ops_alert_scan",
            f"*/{max(1, int(settings.ops_alert_scan_interval_min))} * * * *",
            {"type": "ops_alert_scan"},
            bool(settings.ops_alerts_enabled),
            f"Ops alert scan every {settings.ops_alert_scan_interval_min}min",
        ),
        (
            "voice_canary",
            settings.voice_canary_cron,
            {"type": "voice_canary"},
            bool(settings.voice_canary_enabled and settings.voice_canary_number),
            f"Voice canary scheduled ({settings.voice_canary_cron})",
        ),
        (
            "voice_weekly_digest",
            settings.ops_digest_cron,
            {"type": "voice_weekly_digest"},
            bool(settings.ops_alerts_enabled),
            f"Weekly failure digest scheduled ({settings.ops_digest_cron})",
        ),
    ]

    for name, cron_expr, action, enabled, message in jobs:
        if not enabled or name in existing:
            continue
        try:
            await scheduler.add(
                name=name,
                cron_expr=cron_expr,
                action=action,
                pincer_user_id=ops_user,
                tz=tz,
                channel=settings.ops_channel or "telegram",
            )
            console.print(f"[green]{message}[/green]")
        except Exception as e:
            console.print(f"[yellow]Could not schedule {name}: {e}[/yellow]")


def _cancel_on_first_sigterm() -> None:
    """Route SIGTERM into the calling task's graceful path, the way Ctrl+C goes: cancel it, once.

    Only the first SIGTERM cancels; one sent again during the shutdown (a repeated `pincer stop`,
    an impatient supervisor) is ignored, as the `finally` ignores a second Ctrl+C. Cancelling
    again would abort the shutdown midway, before the channels drain their calls. `--force` is
    the way to cut it short.
    """
    import signal as _signal

    task = asyncio.current_task()

    def _on_sigterm() -> None:
        if task and not task.done() and not task.cancelling():
            task.cancel()

    with contextlib.suppress(NotImplementedError, RuntimeError):  # Windows / nested loops
        asyncio.get_running_loop().add_signal_handler(_signal.SIGTERM, _on_sigterm)


def _embedded_api_server(config: Any) -> Any:
    """A uvicorn server for the dashboard API that leaves SIGTERM and SIGINT to the agent.

    A stock `uvicorn.Server` installs its own handlers while it serves and re-raises whatever
    it caught when it exits — early in the agent's shutdown, where a second SIGTERM would cancel
    the shutdown itself. The agent cancels the server through `should_exit` instead.
    """
    import uvicorn

    class _Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self) -> Iterator[None]:
            yield

    return _Server(config)


async def _run_agent(settings: Settings, lease: DaemonLease | None = None) -> None:
    # Single-instance guard: a second `pincer run` used to keep running with
    # the API port taken — Telegram polling then fights between instances
    # (TelegramConflictError) and Twilio webhooks land on the other process
    # (calls with no audio and no transcript). Fail loudly instead. Lives here
    # (not in _build_core) because `pincer run tasks` workers legitimately run
    # alongside the main process without binding the dashboard port.
    if _port_in_use(settings.dashboard_host, settings.dashboard_port):
        console.print(
            f"[bold red]Port {settings.dashboard_host}:{settings.dashboard_port} is already in use — "
            "another Pincer instance appears to be running.[/bold red]\n"
            "[yellow]Stop a background one with `pincer stop`, a foreground one with Ctrl+C in its terminal, "
            "or set PINCER_DASHBOARD_PORT if something else owns the port.[/yellow]"
        )
        raise typer.Exit(1)

    # T7.2: `docker stop` / a deploy sends SIGTERM. Without a handler Python
    # dies mid-call (no spoken ending, no report). Route it into the same
    # graceful path as Ctrl+C: cancel the main task -> shutdown -> channel.stop()
    # drains active calls with a spoken ending. Installed before startup, so a stop
    # while channels are still connecting shuts down whatever has started.
    _cancel_on_first_sigterm()
    shutdown = _Shutdown()
    try:
        serving = await _start_agent(settings, lease, shutdown)
    except (KeyboardInterrupt, asyncio.CancelledError):
        console.print("\n[yellow]Shutting down...[/yellow]")
        await _shut_down_agent(shutdown, lease)
    if not serving:
        await _shut_down_agent(shutdown, lease, nothing_to_serve=True)
    try:
        while True:
            await asyncio.sleep(1)
    except (KeyboardInterrupt, asyncio.CancelledError):
        console.print("\n[yellow]Shutting down...[/yellow]")
    finally:
        await _shut_down_agent(shutdown, lease)


class _Shutdown:
    """The agent's stop actions, registered as each part comes up and run in reverse.

    Shutdown so stops exactly what started, last started first. Each action runs even when an
    earlier one failed; a failure is logged with the action's name and kept in `failed`.
    """

    def __init__(self) -> None:
        self._stack = contextlib.AsyncExitStack()
        self.failed: list[str] = []

    def on_stop(self, name: str, action: Callable[[], Awaitable[object]]) -> None:
        self._stack.push_async_callback(self.run_step, name, action)

    async def run_step(self, name: str, action: Callable[[], Awaitable[object]]) -> None:
        try:
            await action()
        except Exception:
            logger.exception("Shutdown step failed: %s", name)
            self.failed.append(name)

    async def run(self) -> None:
        await self._stack.aclose()


def _stop_core_on_shutdown(shutdown: _Shutdown, core: CoreComponents) -> None:
    """Register what `_build_core` started, plus the process-wide pieces, to stop last of all.

    Registered before anything else, so it all runs after the channels have drained their calls:
    the MCP clients (tools a draining call may still use), the browser, telephony telemetry (to
    flush the calls just ended), the stores, and the database engines everything shares.
    """
    from pincer.db.engine import dispose_engines

    shutdown.on_stop("database engines", dispose_engines)
    if core.audit_logger:
        shutdown.on_stop("audit log", core.audit_logger.shutdown)
    if core.memory_store:
        shutdown.on_stop("memory store", core.memory_store.close)
    shutdown.on_stop("cost tracker", core.cost_tracker.close)
    shutdown.on_stop("sessions", core.session_mgr.close)
    shutdown.on_stop("LLM client", core.llm.close)

    async def shut_down_telephony_telemetry() -> None:
        # Imported here, so any import failure but a missing voice extra is the step's to report.
        try:
            from pincer.voice.telemetry import runtime as telephony_telemetry
        except ImportError:  # the voice extra isn't installed: nothing was started
            return
        await telephony_telemetry.shutdown()

    shutdown.on_stop("telephony telemetry", shut_down_telephony_telemetry)

    async def close_browser_if_installed() -> None:
        try:
            from pincer.tools.builtin import browser
        except ImportError:
            return
        await browser.close_browser()

    shutdown.on_stop("browser", close_browser_if_installed)
    if core.mcp_manager:
        shutdown.on_stop("MCP clients", core.mcp_manager.stop)
    # Registered last, so it runs first of these: a summary still running is cancelled before
    # the LLM client and the sessions it would use close, and leaves its session as it was.
    shutdown.on_stop("history compactions", core.agent.cancel_compactions)


def _reserve_stop(shutdown: _Shutdown, name: str) -> Callable[[Callable[[], Awaitable[object]]], None]:
    """Register now, at this place in the order, the stop of something that starts later; returns
    how to arm it once it has started. Unarmed, it does nothing."""
    armed: list[Callable[[], Awaitable[object]]] = []

    async def stop() -> None:
        for action in armed:
            await action()

    shutdown.on_stop(name, stop)
    return armed.append


def _stop_channels_on_shutdown(shutdown: _Shutdown, router: Any) -> None:
    """Register stopping every channel the router holds by then, each its own step: the channels
    drain their calls (a spoken ending, a report)."""

    async def stop_channels() -> None:
        # A copy: a phone unlinking WhatsApp meanwhile takes it out of the router.
        for channel in list(router.channels.values()):
            await shutdown.run_step(f"channel {channel.name}", channel.stop)

    shutdown.on_stop("channels", stop_channels)


async def _start_agent(settings: Settings, lease: DaemonLease | None, shutdown: _Shutdown) -> bool:
    """Bring the agent up, registering each part's stop with `shutdown` as soon as it is up; False
    if there is nothing to serve (no messaging channel and no API server). With no channel the agent
    still runs: the web chat and dashboard reach it through the API server."""
    # Pincer's folders under the storage root, and the one-time move of legacy
    # content, come before anything that reads skills or saves files.
    workspace = await _prepare_storage_or_exit(settings, migrate=True)
    core = await _build_core(settings)
    _stop_core_on_shutdown(shutdown, core)
    if settings.skills_index_watch_interval_seconds > 0:
        # Applies `pincer skills rebuild` (or any other process's index change) in the
        # background, so agent turns and skill tools never wait on a rescan.
        from pincer.services.skills import SkillIndexWatcher

        skill_watcher = SkillIndexWatcher(core.skill_service, interval=settings.skills_index_watch_interval_seconds)
        await skill_watcher.start()
        shutdown.on_stop("skill index watcher", skill_watcher.stop)
    session_mgr, cost_tracker, audit_logger, rate_limiter = (
        core.session_mgr,
        core.cost_tracker,
        core.audit_logger,
        core.rate_limiter,
    )
    llm, memory_store = core.llm, core.memory_store
    tools, mcp_manager, agent = core.tools, core.mcp_manager, core.agent

    # send_file / send_image are channel-bound — they need the channel_map
    # populated by channel startup below, so they stay in cli.py rather than
    # in pincer.tools.bootstrap.
    # TODO: channel_map should replaced by router.channels in future but keep stay as is due send_file resolve
    channel_map: dict[str, BaseChannel] = {}
    _register_channel_bound_tools(tools, channel_map)
    if agent.tool_selector is not None:
        agent.tool_selector.start_sync(tools.get_schemas())

    # Message handler bridge
    async def on_message(incoming: IncomingMessage) -> str:
        from pincer.exceptions import RateLimitExceeded
        from pincer.security.audit import AuditAction, AuditEntry

        canonical_id = incoming.pincer_user_id or incoming.user_id

        # Special commands
        if incoming.text == "/clear":
            async with session_mgr.turn(canonical_id, incoming.channel):
                session = await session_mgr.get_or_create(canonical_id, incoming.channel)
                await session_mgr.clear(session)
            return "Conversation cleared."

        if incoming.text == "/cost":
            summary = await cost_tracker.get_summary()
            today = await cost_tracker.get_today_spend()
            return (
                f"*Cost Summary*\n\n"
                f"Today: ${today:.4f}\n"
                f"Total: ${summary.total_usd:.4f}\n"
                f"Calls: {summary.total_calls}\n"
                f"Tokens: {summary.total_input_tokens:,} in / "
                f"{summary.total_output_tokens:,} out\n"
                f"Budget: ${settings.daily_budget_usd:.2f}/day"
            )

        # Sprint 5: Rate limit check
        try:
            await rate_limiter.check_message(canonical_id)
        except RateLimitExceeded as e:
            if audit_logger:
                await audit_logger.log(
                    AuditEntry(
                        user_id=canonical_id,
                        action=AuditAction.RATE_LIMIT_HIT,
                        channel=incoming.channel,
                        input_summary=e.message,
                    )
                )
            return e.message

        # Sprint 5: Audit incoming message
        if audit_logger:
            await audit_logger.log(
                AuditEntry(
                    user_id=canonical_id,
                    action=AuditAction.MESSAGE_RECEIVED,
                    channel=incoming.channel,
                    input_summary=(incoming.text or "")[:500],
                )
            )

        # Handle voice notes via Whisper transcription
        text = incoming.text
        if incoming.has_voice and incoming.voice_data:
            from pincer.tools.builtin.transcribe import transcribe_voice

            openai_key = settings.openai_api_key.get_secret_value()
            text = await transcribe_voice(
                audio_data=incoming.voice_data,
                mime_type=incoming.voice_mime or "audio/ogg",
                api_key=openai_key,
            )
            if not text or text.startswith("["):
                return text or "[Could not transcribe voice note]"

        # Handle file attachments — decode text files, save all to the workspace's uploads/
        if incoming.has_files:
            file_context = "\n\n".join(await asyncio.to_thread(describe_file_attachments, workspace, incoming.files))
            text = f"{file_context}\n\n{text}" if text else file_context

        # Handle image attachments — save them so an OCR-capable tool can be given
        # a concrete file_path (images arrive without a filename; one is generated).
        if incoming.images:
            image_context = "\n\n".join(await asyncio.to_thread(describe_image_attachments, workspace, incoming.images))
            text = f"{image_context}\n\n{text}" if text else image_context

        # The raw ID already on this message is the channel-native ID for
        # whoever we're replying to right now — guaranteed correct, and more
        # reliable than the DB-linked ID below for accounts whose channel
        # identifier can rotate (e.g. WhatsApp LID) or was never fully
        # linked. Same reasoning _raw_id() uses ("most recently seen raw
        # sender") to route approval prompts back to the right JID.
        ch_user_id: str | None = incoming.user_id or None

        if ch_user_id is None:
            # Fallback for the rare case a channel ever constructs an
            # IncomingMessage without a user_id: look up the stable
            # (configured) channel ID so memories still get tagged with both
            # user:{canonical_id} and user:{channel}:{id}.
            try:
                all_ch = await identity.get_all_channels(canonical_id)
                ch_user_id = all_ch.get(incoming.channel_type)
            except Exception:
                pass

            # Recover channel_user_id from a channel-scoped fallback canonical_id
            # (e.g. "teams:{aad_id}" when the guest gate is on and the user is
            # not a known identity — no identity_channels row exists for them).
            if ch_user_id is None:
                prefix = f"{incoming.channel_type.value}:"
                if canonical_id.startswith(prefix):
                    ch_user_id = canonical_id[len(prefix) :]

        response = await agent.handle_message(
            user_id=canonical_id,
            channel=incoming.session_id or incoming.channel,
            channel_name=incoming.channel,
            text=text,
            images=incoming.images if incoming.images else None,
            channel_user_id=ch_user_id,
            extra_system=incoming.extra_system,
            session_key=incoming.session_key,
        )

        # Voice responses are SPOKEN — a cost suffix would be read aloud as
        # "dollar zero point zero zero…" on every turn. Text channels keep it.
        if incoming.channel_type == ChannelType.VOICE:
            return response.text
        cost_str = f"\n\n`${response.cost_usd:.4f}`" if response.cost_usd > 0 else ""
        return response.text + cost_str

    # Sprint 3: Identity resolver
    from pincer.channels.middleware import IdentityMiddleware, build_pipeline
    from pincer.config.identity import load_identity_map
    from pincer.core.identity import IdentityResolver

    identity_entries = load_identity_map(None, settings.identity_management)
    identity = IdentityResolver(settings.db_path, identity_entries, settings.identity_management)
    await identity.ensure_table()
    if (
        getattr(settings, "voice_enabled", False)
        and not any(entry.phones for entry in identity_entries.values())
        and not await identity.store.confirmed_phone_owners()
    ):
        # #299: without a confirmed phone every call party is a guest, and a
        # guest gets no calendar writes on a generic call by default. Phones
        # come from the TOML (seeded later this start) or `pincer identity set`.
        logger.warning(
            "Voice is enabled but no identity has a confirmed phone: everyone on a call is a guest, so the "
            "agent cannot create calendar events on a generic call. Add your number as `phones` to your "
            "[identity.<key>] in pincer.toml or with `pincer identity set <name> --add-phone`, or allow "
            "guests via PINCER_VOICE_GUESTS_TOOLS_ALLOWED."
        )
    # Lets the per-turn clock in the system prompt read in each user's own
    # timezone instead of the deployment-wide one (see core/clock.py).
    agent.identity_resolver = identity

    _identity_pipeline = build_pipeline(IdentityMiddleware(identity))

    # Pending ask_user futures per user_id — populated by channels that route
    # ask_user responses back through on_message (WhatsApp).  Telegram uses
    # inline buttons so it owns its own pending state.
    _pending_ask: dict[str, asyncio.Future[str]] = {}

    # Maps "{canonical_id}:{channel}" → raw channel user_id seen in the most
    # recent inbound message.  Used by _raw_id so approval/input prompts are
    # sent back to the exact JID (e.g. LID) the user is currently messaging
    # from, rather than the first-linked ID stored in the DB.
    _active_sender: dict[str, str] = {}

    # Approval prompts for tools an MCP client calls go to the chat where a
    # known user last wrote. `_channel_approval` is set further down (by
    # `_wire_channel_callbacks`); the lambda looks it up only when an MCP client asks.
    from pincer.mcp.channel_approval import MCPApprovalRouter

    _channel_approval: Callable[..., Awaitable[ApprovalOutcome]]
    mcp_approvals = MCPApprovalRouter(
        ask=lambda *args, **kwargs: _channel_approval(*args, **kwargs),
        is_known=identity.is_active,
    )

    _orig_on_message_fn = on_message

    async def on_message(incoming: IncomingMessage) -> str:  # type: ignore[no-redef]
        raw_user_id = incoming.user_id  # preserve before pipeline rewrites it
        incoming = await _identity_pipeline(incoming)
        canonical_id = incoming.pincer_user_id or incoming.user_id
        _active_sender[f"{canonical_id}:{incoming.channel}"] = raw_user_id
        await mcp_approvals.note_message(canonical_id, incoming.channel)
        fut = _pending_ask.get(canonical_id)
        if fut and not fut.done():
            fut.set_result(incoming.text)
            return ""
        return await _orig_on_message_fn(incoming)

    # Init channels router for proactive delivery
    from pincer.channels.router import ChannelRouter

    router = ChannelRouter(identity)
    # The MCP server starts later, but must stop after the channels have drained their calls (a
    # draining call may use the tools it exposes): reserve its place before theirs.
    arm_mcp_server_stop = _reserve_stop(shutdown, "MCP server")
    _stop_channels_on_shutdown(shutdown, router)

    # Start channels
    from pincer.channels.base import ChannelType

    announced = False

    def _channels_changed() -> None:
        """Keep `pincer status` right when a channel comes up or goes down after the start."""
        if announced and lease is not None:
            lease.mark_ready([ch.name for ch in router.channels.values()])

    tg = None
    wa = None
    whatsapp: WhatsAppLifecycle | None = None
    ms: MicrosoftTeamsChannel | None = None
    if settings.telegram_bot_token.get_secret_value():
        from pincer.channels.telegram import TelegramChannel

        tg = TelegramChannel(settings, identity=identity)
        tg.set_stream_agent(agent)
        await tg.start(on_message)
        channel_map[tg.name] = tg
        console.print("[green]Telegram connected (streaming enabled)[/green]")
    if tg:
        router.register(ChannelType.TELEGRAM, tg)

    if settings.whatsapp_enabled:
        # `wa` is set whether or not an account is linked: approvals on
        # channels without their own UI stay refused while it is not.
        wa, whatsapp = await _start_whatsapp(
            settings, identity, router, channel_map, on_message, shutdown, _channels_changed
        )

    # Wire approval + ask_user callbacks across all interactive channels.

    async def _raw_id(canonical_id: str, ch_name: str) -> str:
        """Resolve a canonical pincer_user_id back to the raw channel user ID.

        Priority:
        1. Exact channel-scoped fallback form ("{channel}:{raw_id}").
        2. Most recently seen raw sender for this user/channel (_active_sender).
           This ensures approval/input prompts go back to the exact JID
           (LID or phone) the user is currently messaging from.
        3. First linked channel ID in the identity DB (fallback for proactive).
        """
        prefix = f"{ch_name}:"
        if canonical_id.startswith(prefix):
            return canonical_id[len(prefix) :]
        # Prefer the raw sender from the most recent inbound message so that
        # LID-based WhatsApp accounts route approvals back to the correct JID.
        active = _active_sender.get(f"{canonical_id}:{ch_name}")
        if active:
            return active
        try:
            from pincer.channels.base import ChannelType as _CT

            all_ch = await identity.get_all_channels(canonical_id)
            raw = all_ch.get(_CT(ch_name))
            if raw:
                return raw
        except Exception:
            logger.debug("Failed to resolve raw id for %s/%s", ch_name, canonical_id)
        return canonical_id

    async def _channel_ask_user(user_id: str, channel: str, question: str) -> str:
        if channel == "whatsapp" and wa is not None:
            raw_id = await _raw_id(user_id, "whatsapp")
            return await wa.request_input(
                raw_id,
                f"🔌 *MCP Client* asks:\n\n{question}\n\n_Reply with your answer:_",
            )
        if channel == "telegram" and tg is not None:
            raw_id = await _raw_id(user_id, "telegram")
            fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()
            _pending_ask[user_id] = fut  # keyed on canonical so on_message lookup works
            try:
                await tg.send(
                    raw_id,
                    f"🔌 **MCP Client** asks:\n\n{question}\n\n_Reply with your answer:_",
                )
                return await asyncio.wait_for(fut, timeout=120)
            except TimeoutError:
                return "[No response from user — timed out after 120s]"
            finally:
                _pending_ask.pop(user_id, None)
        if channel == "teams" and ms is not None:
            raw_id = await _raw_id(user_id, "teams")
            return await ms.request_input(
                raw_id,
                f"🔌 **MCP Client** asks:\n\n{question}\n\n_Reply with your answer:_",
            )
        return "[No supported channel for ask_user]"

    async def _channel_tool_event(
        phase: str,
        tool_name: str,
        arguments: dict,
        user_id: str,
        channel: str,
    ) -> None:
        if channel == "whatsapp" and wa is not None and settings.whatsapp_show_progress:
            try:
                raw_id = await _raw_id(user_id, "whatsapp")
                await wa.notify_tool_event(phase, tool_name, arguments, raw_id)
            except Exception:
                logger.debug("WA tool_event notify failed", exc_info=True)

    _channel_approval, channel_approvals = _wire_channel_callbacks(
        agent, tg=tg, wa=wa, ms=ms, raw_id=_raw_id, ask_user=_channel_ask_user, tool_event=_channel_tool_event
    )

    # Sprint 7: Voice channel (optional)
    # Start when either inbound (voice_enabled) or outbound (voice_outbound_enabled) is enabled
    vc = None
    if (settings.voice_enabled or settings.voice_outbound_enabled) and settings.twilio_account_sid:
        await _check_elevenlabs_voices(settings)
        try:
            from pincer.channels.phone_calls import VoiceChannel
            from pincer.llm.pricing_check import voice_turn_unusable
            from pincer.voice.engine import get_voice_engine

            # Dashboard-set runtime overrides (voice turn model) survive restarts
            from pincer.voice.runtime_config import apply_overrides
            from pincer.voice.twiml_server import init_voice_routes

            apply_overrides(settings, unusable_reason=lambda m: voice_turn_unusable(settings, m))

            # Telephony telemetry: start the bounded exporter before the first
            # call can arrive. Failing to start it must never stop voice from
            # coming up — the call matters more than the trace of it.
            from pincer.voice.telemetry import runtime as telephony_telemetry

            try:
                await telephony_telemetry.configure(settings)
            except Exception:
                logging.getLogger("pincer.voice").warning("Telephony telemetry failed to start", exc_info=True)

            voice_engine = get_voice_engine(settings)
            vc = VoiceChannel(settings)
            vc.set_engine(voice_engine)
            # Sprint 5: streaming turn pipeline (LLM tokens → sentence
            # boundaries → TTS while the model still writes). The blocking
            # on_message handler stays wired as the guard-regeneration path.
            vc.set_stream_agent(agent)
            vc.set_tool_registry(tools)  # Sprint 12: receptionist free/busy + booking writes
            await vc.start(on_message)
            channel_map[vc.name] = vc
            router.register(ChannelType.VOICE, vc)
            init_voice_routes(voice_engine, settings, memory=memory_store)
            if getattr(settings, "receptionist_enabled", False) is True:
                from pincer.voice.twiml_server import set_transfer_session_resolver

                set_transfer_session_resolver(vc.get_reception_session)

            # Sprint 9 (T9.1): both call gauges read live engine state.
            from pincer.observability.golden_signals import stuck_calls as _stuck_calls
            from pincer.observability.metrics import set_active_calls_provider, set_stuck_calls_provider

            set_active_calls_provider(lambda: len(voice_engine.get_active_calls()))
            set_stuck_calls_provider(lambda: int(_stuck_calls(settings, voice_engine.get_active_calls()).value or 0))

            # Sprint 1 (T1.5): live call status back to the initiating user's channel
            from pincer.voice.status_notify import set_status_notifier

            async def _voice_status_notifier(user_id: str, channel: str, text: str) -> bool:
                # Dashboard-initiated calls have no push channel — the web UI
                # observes live state and reports via /api/voice. Treat as
                # delivered instead of erroring through the router.
                if channel == "web" or user_id == "dashboard":
                    logging.getLogger("pincer.voice").debug("Dashboard call status (observed via API): %s", text[:120])
                    return True
                try:
                    channel_type = ChannelType(channel)
                except ValueError:
                    channel_type = None
                if channel_type is not None and await router.send(channel_type, user_id, text):
                    return True
                return await router.send_to_user(user_id, text)

            set_status_notifier(_voice_status_notifier)

            # Issue #303: a call's final report also lands in the chat session
            # that asked for it, and its routing is kept in the database so a
            # restart does not lose it.
            from pincer.voice import status_notify

            async def _voice_session_reporter(pincer_user_id: str, channel: str, session_key: str, text: str) -> None:
                await session_mgr.append_note(session_key, pincer_user_id, channel, text)

            status_notify.set_report_store(settings.db_path)
            status_notify.set_session_reporter(_voice_session_reporter)
            # Last started, first stopped: session notes still being written
            # land before the sessions are saved and closed.
            shutdown.on_stop("call report notes", status_notify.drain)
            # Reloaded before the webhooks serve, so a /status or relay setup
            # for a call placed before the restart finds its routing; the
            # Twilio round-trips of the reconcile run in the background.
            restored_calls = await status_notify.hydrate(int(settings.voice_max_call_duration))
            if restored_calls:
                reconcile_task = asyncio.create_task(
                    status_notify.reconcile(
                        restored_calls,
                        voice_engine.fetch_call_end,
                        lambda sid: voice_engine.get_call_state(sid) is not None,
                    ),
                    name="voice-call-reconcile",
                )

                async def _stop_reconcile() -> None:
                    reconcile_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await reconcile_task

                shutdown.on_stop("call report reconcile", _stop_reconcile)

            # Sprint 11 (`user` mode): the in-call approval card goes to the
            # initiating user's channel; Telegram renders buttons, the
            # dashboard polls /api/voice/approvals, other channels get a
            # text note (no answer path → the gate defers to a follow-up).
            from pincer.voice import approvals as voice_approvals

            async def _present_voice_approval(req: Any) -> bool:
                # Telegram card for telegram-initiated calls — and for inbound
                # (receptionist) calls whose owner id is a Telegram chat id.
                if tg is not None and (req.channel == "telegram" or (not req.channel and str(req.user_id).isdigit())):
                    return await tg.present_voice_approval(req)
                if req.channel == "web" or req.user_id == "dashboard":
                    return True  # answered via POST /api/voice/approvals/{id}
                note = f"📞 In-call approval needed ({req.tool_name}): {req.summary} — answer in the dashboard."
                with contextlib.suppress(Exception):
                    await router.send_to_user(req.user_id, note)
                return False

            async def _finalize_voice_approval(req: Any, final_state: str) -> None:
                if req.channel == "telegram" and tg is not None:
                    await tg.finalize_voice_approval(req, final_state)

            voice_approvals.set_presenter(_present_voice_approval)
            voice_approvals.set_finalizer(_finalize_voice_approval)

            # Sprint 3: post-call intelligence — structured report, memory
            # notes, and follow-up proposals after every call.
            # (make_phone_call / get_call_transcript are registered earlier,
            # before channel startup, so early-started channels have them.)
            vc.set_post_call_processor(_post_call_processor(settings, llm, memory_store, tools, cost_tracker))

            console.print(f"[green]Voice calling enabled ({settings.voice_engine})[/green]")
        except Exception as e:
            console.print(f"[yellow]Voice setup failed: {e}[/yellow]")
    else:
        if settings.voice_enabled or settings.voice_outbound_enabled:
            console.print("[yellow]Voice/outbound enabled but PINCER_TWILIO_ACCOUNT_SID not set[/yellow]")
    if settings.voice_outbound_enabled and not settings.voice_webhook_base_url:
        console.print(
            "[yellow]Outbound calling enabled but PINCER_VOICE_WEBHOOK_BASE_URL not set — "
            "calls will fail until configured.[/yellow]"
        )
    if settings.voice_enabled and not settings.voice_outbound_enabled:
        console.print(
            "[dim]Voice outbound disabled — set PINCER_VOICE_OUTBOUND_ENABLED=true for 'Call X' from text.[/dim]"
        )

    # Sprint 4: Discord channel (optional)
    dc = None
    if settings.discord_bot_token.get_secret_value():
        try:
            from pincer.channels.discord_channel import DiscordChannel

            dc = DiscordChannel(settings)
            dc.set_agent(agent)
            await dc.start(on_message)
            channel_map[dc.name] = dc
            router.register(ChannelType.DISCORD, dc)
            console.print("[green]Discord connected[/green]")
        except Exception as e:
            console.print(f"[yellow]Discord failed: {e}[/yellow]")
    else:
        console.print("[dim]Discord skipped (no PINCER_DISCORD_BOT_TOKEN)[/dim]")

    # Sprint 7.5: Signal channel (optional)
    sig = None
    if settings.signal_enabled:
        if settings.signal_phone_number:
            try:
                from pincer.channels.signal import SignalChannel

                sig = SignalChannel(settings, identity=identity)
                await sig.start(on_message)
                channel_map[sig.name] = sig
                router.register(ChannelType.SIGNAL, sig)
                console.print("[green]Signal connected[/green]")
            except Exception as e:
                console.print(f"[yellow]Signal failed: {e}[/yellow]")
        else:
            console.print("[yellow]Signal enabled but PINCER_SIGNAL_PHONE_NUMBER not set[/yellow]")

    # Slack channel (optional — requires PINCER_SLACK_BOT_TOKEN + PINCER_SLACK_APP_TOKEN)
    slk = None
    if settings.slack_bot_token.get_secret_value() and settings.slack_app_token.get_secret_value():
        try:
            from pincer.channels.slack import SlackChannel

            slk = SlackChannel(settings)
            await slk.start(on_message)
            if slk._app is not None:  # start() may bail silently if import fails
                channel_map[slk.name] = slk
                router.register(ChannelType.SLACK, slk)
                console.print("[green]Slack connected (Socket Mode)[/green]")
            else:
                console.print("[yellow]Slack failed to start (check logs)[/yellow]")
        except Exception as e:
            console.print(f"[yellow]Slack failed: {e}[/yellow]")
    else:
        console.print("[dim]Slack skipped (no PINCER_SLACK_BOT_TOKEN / PINCER_SLACK_APP_TOKEN)[/dim]")

    # Microsoft Teams channel (optional — requires PINCER_TEAMS_APP_ID + PINCER_TEAMS_APP_PASSWORD)
    if settings.teams_app_id and settings.teams_app_password.get_secret_value():
        try:
            from pincer.channels.microsoft_teams import MicrosoftTeamsChannel

            ms = MicrosoftTeamsChannel(settings)
            await ms.start(on_message)
            channel_map[ms.name] = ms
            router.register(ChannelType.TEAMS, ms)
            console.print("[green]Teams connected (mounted under /api/apps/teams)[/green]")
        except Exception as e:
            console.print(f"[yellow]Teams failed: {e}[/yellow]")
    else:
        console.print("[dim]Teams skipped (no PINCER_TEAMS_APP_ID / PINCER_TEAMS_APP_PASSWORD)[/dim]")

    if not router.channels:
        console.print("[yellow]No messaging channels configured — serving web chat / API only.[/yellow]")

    # normalize identity map in through router
    await router.rebuild_identity_map()

    # MCP servers may push notifications for work that outlives the tool call
    # that triggered it (e.g. ms365-mcp's delayed auth completion) — the
    # channel router doesn't exist yet when MCPClientManager is constructed
    # above, so this is wired up as late-binding here.
    if mcp_manager is not None:
        from pincer.mcp.notifications import create_auth_notification_handler

        mcp_manager.set_notification_handler(create_auth_notification_handler(router))

    # Sprint 3: Scheduler + Proactive Agent
    from pincer.scheduler import CronScheduler, EventTriggerManager, ProactiveAgent

    proactive = ProactiveAgent(settings.db_path, agent=agent)
    await proactive.ensure_table()
    shutdown.on_stop("proactive agent", proactive.close)

    scheduler = CronScheduler(settings.db_path)
    await scheduler.ensure_table()

    # #170: actors deliver results through a pub/sub bridge rather than
    # calling the router directly — the same DeliveryBackend/ResultEmitter
    # code path a standalone `pincer run tasks` worker uses, so this
    # in-process default and a split deployment behave identically.
    # See pincer.tasks.delivery. (The voice retention_purge action is handled
    # in pincer.tasks.actors alongside briefing/custom.)
    from pincer.tasks.delivery import ResultEmitter, ResultRelay, create_delivery_backend

    delivery_backend = create_delivery_backend(settings)
    deliverer = ResultEmitter(delivery_backend)

    if (settings.voice_enabled or settings.voice_outbound_enabled) and settings.voice_transcript_retention_days > 0:
        try:
            purge_tz = settings.voice_timezone or settings.timezone
            purge_user = settings.default_user_id or "system"
            existing = await scheduler.list_schedules(purge_user)
            if not any(s["name"] == "voice_retention_purge" for s in existing):
                await scheduler.add(
                    name="voice_retention_purge",
                    cron_expr="30 3 * * *",
                    action={"type": "retention_purge"},
                    pincer_user_id=purge_user,
                    tz=purge_tz,
                )
                console.print(
                    f"[green]Voice transcript retention purge scheduled daily "
                    f"(retention={settings.voice_transcript_retention_days}d, tz={purge_tz})[/green]"
                )
        except Exception as e:
            console.print(f"[yellow]Retention schedule error: {e}[/yellow]")

    # Sprint 13 §5: threads with no activity for PINCER_THREAD_AUTOCLOSE_DAYS
    # are closed automatically. Idempotent by name, like every schedule here.
    if (settings.voice_enabled or settings.voice_outbound_enabled) and settings.thread_autoclose_days > 0:
        try:
            thread_user = settings.default_user_id or "system"
            existing = await scheduler.list_schedules(thread_user)
            if not any(s["name"] == "voice_thread_autoclose" for s in existing):
                await scheduler.add(
                    name="voice_thread_autoclose",
                    cron_expr="45 3 * * *",
                    action={"type": "thread_autoclose"},
                    pincer_user_id=thread_user,
                    tz=settings.voice_timezone or settings.timezone,
                )
                console.print(
                    f"[green]Call-thread auto-close scheduled daily "
                    f"(after {settings.thread_autoclose_days}d of inactivity)[/green]"
                )
        except Exception as e:
            console.print(f"[yellow]Thread auto-close schedule error: {e}[/yellow]")

    # Sprint 9 (T9.2): the three scheduled observability jobs. Each is
    # idempotent by name, so a restart never duplicates a schedule, and each is
    # only created when its prerequisite is actually configured — an alert
    # scanner with nowhere to deliver is worse than no scanner.
    await _ensure_ops_schedules(scheduler, settings)

    # Sprint 3: Event triggers
    triggers = EventTriggerManager(settings.db_path, deliverer)
    await triggers.start()
    shutdown.on_stop("triggers", triggers.stop)

    # Sprint 6: Background task execution (repid) — actors run scheduled and
    # on-request work durably/retryably; the dispatcher below keeps the SQLite
    # cron poll loop, since repid has no native scheduler to replace it with.
    from pincer.tasks import ScheduleDispatcher, register_default_server
    from pincer.tasks import app as task_app
    from pincer.tasks.context import set_context

    set_context(deliverer, proactive, triggers)
    register_default_server()
    task_connection = task_app.servers.default.connection()
    await task_connection.__aenter__()
    shutdown.on_stop("task broker connection", lambda: task_connection.__aexit__(None, None, None))
    task_worker = asyncio.create_task(
        # register_signals=[] — repid defaults to installing its own SIGINT/SIGTERM
        # handlers via loop.add_signal_handler(), which replaces Python's default
        # signal handling process-wide and swallows the Ctrl+C / SIGTERM this
        # process's own shutdown sequence (below) depends on. cli.py already owns
        # signal handling end-to-end via task_worker.cancel() in the finally block.
        task_app.run_worker(graceful_shutdown_time=10.0, register_signals=[]),
        name="pincer-task-worker",
    )
    shutdown.on_stop("task worker", lambda: _cancel_task_worker(task_worker))
    dispatcher = ScheduleDispatcher(scheduler, task_app, interval=settings.task_poll_interval)
    await dispatcher.start()
    shutdown.on_stop("schedule dispatcher", dispatcher.stop)

    result_relay = ResultRelay(delivery_backend, router)
    await result_relay.start()
    shutdown.on_stop("result relay", result_relay.stop)

    from pincer.config.dsn import backend_name

    console.print(f"[green]Task worker started (broker={backend_name(settings.task_broker_url)})[/green]")

    # Auto-create default morning briefing if configured
    if settings.default_user_id and settings.briefing_time:
        try:
            hour, minute = settings.briefing_time.split(":")
            existing = await scheduler.list_schedules(settings.default_user_id)
            if not any(s["name"] == "morning_briefing" for s in existing):
                await scheduler.add(
                    name="morning_briefing",
                    cron_expr=f"{minute} {hour} * * *",
                    action={"type": "briefing"},
                    pincer_user_id=settings.default_user_id,
                    tz=settings.briefing_timezone,
                )
                console.print(
                    f"[green]Morning briefing scheduled at {settings.briefing_time} "
                    f"({settings.briefing_timezone})[/green]"
                )
        except Exception as e:
            console.print(f"[yellow]Briefing schedule error: {e}[/yellow]")

    # MCP server export (Sprint 4: expose Pincer tools to Claude Desktop / Cursor / etc.)
    await _start_mcp_server(settings, agent, tools, mcp_approvals, channel_approvals, arm_mcp_server_stop)

    announced = await _serve_api_and_announce(settings, agent, ms, router, shutdown, lease, whatsapp)
    return announced


async def _check_elevenlabs_voices(settings: Settings) -> None:
    """Sprint 4 (T4.4): validate the ElevenLabs voices once at startup — a bad ID
    must show here, never mid-call.

    Network trouble only warns. A definitively unusable configured ID is fatal on
    media_streams and falls back to Twilio's default voice on ConversationRelay.
    An unusable built-in default only warns: nobody configured it, so it must not
    keep the other channels down.
    """
    if not settings.elevenlabs_api_key.get_secret_value():
        return
    from pincer.voice.language import is_media_streams
    from pincer.voice.voices import (
        FIX_VOICE_ID_HINT,
        SET_VOICE_ID_HINT,
        SUBSTITUTE_VOICE_HINT,
        substitute_voice_warning,
        uses_default_voice,
        validate_voices_in_use,
        voice_language_mismatches,
    )

    # Sync httpx under the hood — off the event loop, so the already-
    # running channels (Telegram polling, webhooks) keep serving.
    bad_voices = await asyncio.to_thread(validate_voices_in_use, settings)
    for vid, problem in bad_voices.items():
        console.print(f"[bold red]ElevenLabs voice {vid}: {problem}[/bold red]")
    if bad_voices and uses_default_voice(settings):
        console.print(
            "[bold red]That is the default voice, and no other is configured: calls will fail. "
            f"{SET_VOICE_ID_HINT}.[/bold red]"
        )
    elif bad_voices and is_media_streams(settings):
        console.print(f"[bold red]{FIX_VOICE_ID_HINT}.[/bold red]")
        raise typer.Exit(1)
    elif bad_voices:
        console.print("[yellow]ConversationRelay will use Twilio's default voice for affected calls.[/yellow]")

    substituted = substitute_voice_warning(settings)
    if substituted:
        console.print(f"[yellow]{substituted}. {SUBSTITUTE_VOICE_HINT}.[/yellow]")

    # A voice can be perfectly valid on our account and still never be
    # heard: ConversationRelay picks its voice by the CALL language and
    # Twilio silently swaps in its own default when the pairing is
    # wrong. No Twilio alert, no error in our logs — the only symptom
    # is a stranger's voice on the phone. Say so at startup.
    if settings.voice_engine.lower().strip() == "conversation_relay":
        mismatched = await asyncio.to_thread(voice_language_mismatches, settings)
        for problem in mismatched.values():
            console.print(f"[yellow]Voice/language mismatch: {problem}[/yellow]")
        if mismatched:
            console.print(
                "[yellow]Set PINCER_ELEVENLABS_VOICE_ID_EN / _DE / _UK to a voice "
                "in each language (`pincer voice list`).[/yellow]"
            )


async def _start_whatsapp(
    settings: Settings,
    identity: IdentityResolver,
    router: ChannelRouter,
    channel_map: dict[str, BaseChannel],
    on_message: MessageHandler,
    shutdown: _Shutdown,
    on_change: Callable[[], None],
) -> tuple[WhatsAppChannel | None, WhatsAppLifecycle | None]:
    """The WhatsApp channel and what brings it up, now or once an account is linked; (None, None)
    when it cannot run here (neonize is missing). Never raises, and never waits for a QR scan."""
    try:
        from pincer.channels.whatsapp import WhatsAppChannel
        from pincer.channels.whatsapp_lifecycle import WhatsAppLifecycle

        channel = WhatsAppChannel(settings, identity=identity)
        lifecycle = WhatsAppLifecycle(channel, router, channel_map, on_message, on_change=on_change)
    except Exception as e:
        console.print(f"[yellow]WhatsApp failed: {e}[/yellow]")
        return None, None
    shutdown.on_stop("WhatsApp pairing", lifecycle.close)
    try:
        up = await lifecycle.start()
    except Exception as e:
        console.print(f"[yellow]WhatsApp failed: {e}[/yellow]")
        return channel, lifecycle
    if up:
        console.print("[green]WhatsApp connected[/green]")
    else:
        console.print("[yellow]WhatsApp not connected (see the log); continuing without it[/yellow]")
    return channel, lifecycle


async def _start_mcp_server(
    settings: Settings,
    agent: Agent,
    tools: ToolRegistry,
    mcp_approvals: MCPApprovalRouter,
    channel_approvals: bool,
    arm_stop: Callable[[Callable[[], Awaitable[object]]], None],
) -> None:
    """Start the MCP server when ``[mcp.server]`` is enabled. Never raises: a failure is
    printed and stops only the MCP server, and the agent is given the server only once it serves."""
    try:
        from pincer.mcp import PincerMCPServer
        from pincer.mcp import load_mcp_config as _load_mcp_cfg
        from pincer.mcp.config import _pincer_config_vars

        _mcp_full_cfg = _load_mcp_cfg(pincer_vars=_pincer_config_vars(settings))
        if _mcp_full_cfg.server.enabled:
            # A bad value raises here and stops only the MCP server (handled below).
            mcp_approvals.approver = _mcp_full_cfg.server.checked_approver()
            await mcp_approvals.check_approver()
            mcp_server = PincerMCPServer(
                config=_mcp_full_cfg.server,
                tool_registry=tools,
                approval_callback=(mcp_approvals if channel_approvals else None),
                ask_user_callback=(
                    (lambda q: agent._ask_user_on_active_channel(q)) if agent._ask_user_callback else None
                ),
            )
            await mcp_server.start()
            agent.mcp_server = mcp_server
            arm_stop(mcp_server.stop)
            console.print(
                f"[green]MCP server started at {mcp_server.endpoint} ({mcp_server.exposed_tool_count} tool(s))[/green]"
            )
    except Exception as e:
        console.print(f"[red]MCP server not started: {e}[/red]")


async def _serve_api_and_announce(
    settings: Settings,
    agent: Any,
    ms: Any,
    router: Any,
    shutdown: _Shutdown,
    lease: DaemonLease | None,
    whatsapp: WhatsAppLifecycle | None = None,
) -> bool:
    """Start the dashboard API (and its ngrok tunnel), then announce what the agent serves; False
    when neither a channel nor the API server is up."""
    api_up = False
    _api_will_run = not _port_in_use(settings.dashboard_host, settings.dashboard_port)
    if not _api_will_run:
        console.print(f"[yellow]Port {settings.dashboard_port} is already in use. API server skipped.[/yellow]")
        console.print(
            f"  Options: Set PINCER_DASHBOARD_PORT=8081 in .env, "
            f"or kill the process: lsof -i :{settings.dashboard_port}"
        )
    else:
        try:
            import uvicorn

            from pincer.api.server import create_app

            api_app = create_app()
            # Share the fully-built CLI agent (with MCP manager and memory
            # backend already wired) so the API server doesn't create a second
            # disconnected instance.
            api_app.state.agent = agent
            api_app.state.teams_channel = ms
            api_app.state.whatsapp = whatsapp
            api_config = uvicorn.Config(
                api_app,
                host=settings.dashboard_host,
                port=settings.dashboard_port,
                log_level="warning",
            )
            api_server = _embedded_api_server(api_config)
            api_task = asyncio.create_task(api_server.serve())
            shutdown.on_stop("API server", lambda: _stop_api_server(api_server, api_task))
            api_up = await _wait_for_api_server(api_server, api_task)
            if api_up:
                console.print(
                    f"[green]API server started on http://{settings.dashboard_host}:{settings.dashboard_port}[/green]"
                )
            else:
                console.print("[yellow]API server failed to start (check logs)[/yellow]")
            if api_up and settings.ngrok_authtoken.get_secret_value():
                from pincer.tunnel.ngrok import NgrokTunnel

                tunnel = NgrokTunnel(
                    authtoken=settings.ngrok_authtoken.get_secret_value(),
                    domain=settings.ngrok_domain,
                    target_port=settings.dashboard_port,
                )
                public_url = await tunnel.start()
                shutdown.on_stop("tunnel", tunnel.stop)
                if public_url:
                    console.print(f"[green]Ngrok tunnel: {public_url}[/green]")
        except Exception as e:
            console.print(f"[yellow]API server failed to start: {e}[/yellow]")

    if settings.voice_enabled or settings.voice_outbound_enabled:
        _print_voice_webhook_urls(settings, console)

    if not api_up and not router.channels and whatsapp is not None:
        # Nothing else to serve: give a linked WhatsApp account time to connect before giving up.
        await whatsapp.settle(_WHATSAPP_ONLY_WAIT)

    return _announce_serving(settings.agent_name, [ch.name for ch in router.channels.values()], api_up, lease)


def _wire_channel_callbacks(
    agent: Any,
    *,
    tg: Any,
    wa: Any,
    ms: Any,
    raw_id: Callable[[str, str], Awaitable[str]],
    ask_user: Callable[[str, str, str], Awaitable[str]],
    tool_event: Callable[..., Awaitable[None]],
) -> tuple[Callable[..., Awaitable[ApprovalOutcome]], bool]:
    """Set the agent's approval callback, and its ask-user and tool-event callbacks when a channel
    with that UI is up. Returns the approval callback, and whether Telegram, WhatsApp or Teams is up.

    The approval callback is always set: web chat asks through the API with or without a
    messaging channel.
    """
    channel_approvals = tg is not None or wa is not None or ms is not None

    async def channel_approval(
        tool_name: str,
        arguments: dict,
        user_id: str,
        channel: str,
        *,
        requested_by: str | None = None,
    ) -> ApprovalOutcome:
        if channel == "telegram" and tg is not None:
            return await tg.request_approval(
                await raw_id(user_id, "telegram"), tool_name, arguments, requested_by=requested_by
            )
        if channel == "whatsapp" and wa is not None:
            return await wa.request_approval(
                await raw_id(user_id, "whatsapp"), tool_name, arguments, requested_by=requested_by
            )
        if channel == "teams" and ms is not None:
            return await ms.request_approval(
                await raw_id(user_id, "teams"), tool_name, arguments, requested_by=requested_by
            )
        if channel == "web":
            from pincer.api.approvals import request_web_approval

            return await request_web_approval(tool_name, arguments, user_id, channel)
        return _approval_without_ui(channel, tool_name, approval_channels=channel_approvals)

    agent._approval_callback = channel_approval
    if channel_approvals:
        agent._ask_user_callback = ask_user
        agent._tool_event_callback = tool_event
    return channel_approval, channel_approvals


def _approval_without_ui(channel: str, tool_name: str, *, approval_channels: bool) -> ApprovalOutcome:
    """The outcome for an approval asked on a channel that has no approval UI.

    Unavailable while Telegram, WhatsApp or Teams is up (they ask; others don't get to skip).
    With none of them up the tool runs, as it did before the approval callback was always set
    for web chat.
    """
    if approval_channels:
        logger.warning("No approval UI for channel %s; approval unavailable for %s", channel, tool_name)
        return ApprovalOutcome.UNAVAILABLE
    logger.warning("Tool '%s' requires approval but channel %s has no approval UI; auto-approving.", tool_name, channel)
    return ApprovalOutcome.APPROVED


async def _wait_for_api_server(api_server: Any, api_task: asyncio.Task[Any], timeout: float = 60.0) -> bool:
    """True once uvicorn has run the app's startup and bound its socket; False if `serve()` ended
    first (a failed startup) or `timeout` passed."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not api_server.started:
        if api_task.done():
            if not api_task.cancelled() and api_task.exception() is not None:
                logger.error("API server failed to start", exc_info=api_task.exception())
            return False
        if asyncio.get_running_loop().time() >= deadline:
            logger.error("API server did not start within %.0fs", timeout)
            return False
        await asyncio.sleep(0.05)
    return True


def _announce_serving(agent_name: str, active: list[str], api_up: bool, lease: DaemonLease | None) -> bool:
    """Print the running banner and mark the lease ready; False, with the reason, when neither a
    channel nor the API server is up."""
    if not active and not api_up:
        console.print("[red]Nothing to serve: no channels configured and the API server did not start.[/red]")
        return False
    console.print(
        f"\n[bold green]{agent_name} is running![/bold green] "
        f"Channels: {', '.join(active) or 'none (API / web chat only)'}. Press Ctrl+C to stop.\n"
    )
    if lease is not None:
        lease.mark_ready(active)
    return True


async def _cancel_task_worker(task_worker: asyncio.Task[Any]) -> None:
    # repid's own worker logs CRITICAL + a full traceback on CancelledError
    # (by design — see repid/_worker.py, it re-raises after logging). That's
    # expected noise here since this cancel() is our own intentional shutdown,
    # not an unexpected failure — silence it for this one call.
    logging.getLogger("repid").setLevel(logging.CRITICAL + 1)
    task_worker.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task_worker


async def _stop_api_server(api_server: Any, api_task: asyncio.Task[Any]) -> None:
    if api_task.done():
        return  # it never started (logged then by `_wait_for_api_server`), or has already stopped
    api_server.should_exit = True
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(api_task, timeout=3.0)


async def _shut_down_agent(
    shutdown: _Shutdown, lease: DaemonLease | None, *, nothing_to_serve: bool = False
) -> NoReturn:
    """Run every registered stop action (last started first), then end the process.

    The process exits 1 if any action failed or startup found nothing to serve, 0 otherwise.
    (`pincer stop` doesn't read the code; it waits for the lease. The code is for whoever ran the
    process: a supervisor, a shell.)
    """
    import signal as _signal

    _signal.signal(_signal.SIGINT, _signal.SIG_IGN)
    await shutdown.run()
    if shutdown.failed:
        console.print(f"[yellow]Shutdown complete, with errors in: {', '.join(shutdown.failed)}[/yellow]")
    else:
        console.print("[green]Shutdown complete[/green]")
    # Cancel any lingering asyncio tasks (e.g. in-flight LLM calls from
    # channel update handlers) before exiting so the process doesn't hang.
    _pending = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}
    for _t in _pending:
        _t.cancel()
    # os._exit never leaves the daemon child's `with DaemonLease`; its lock goes with the process.
    if lease is not None:
        lease.remove_record()
    os._exit(1 if shutdown.failed or nothing_to_serve else 0)


async def _run_tasks_worker(settings: Settings) -> None:
    """Standalone background-task worker: consumes the repid queue, no channels/API/MCP export.

    Requires a redis:// `task_broker_url` (checked by the caller) since the in-memory
    broker can't be shared with whatever process is enqueuing work. Actors
    deliver results through the same `ResultEmitter`/`DeliveryBackend` path
    `_run_agent` uses — see `pincer.tasks.delivery` — so a `ResultRelay` in
    the main `pincer run` process picks them up and delivers via its own,
    already-started channels.
    """
    from pincer.config.dsn import redact_url
    from pincer.core.cache.keys import KeySpace
    from pincer.scheduler import EventTriggerManager, ProactiveAgent
    from pincer.tasks import TASK_CHANNEL, register_default_server
    from pincer.tasks import app as task_app
    from pincer.tasks.context import set_context
    from pincer.tasks.delivery import TASK_RESULTS_CHANNEL, ResultEmitter, create_delivery_backend

    # The folders, not the legacy migration: that belongs to the main process, so
    # two processes never copy the same folders at once.
    await _prepare_storage_or_exit(settings, migrate=False)
    core = await _build_core(settings)
    if core.agent.tool_selector is not None:
        core.agent.tool_selector.start_sync(core.tools.get_schemas())

    proactive = ProactiveAgent(settings.db_path, agent=core.agent)
    await proactive.ensure_table()

    delivery_backend = create_delivery_backend(settings)
    deliverer = ResultEmitter(delivery_backend)

    # ensure_table() only, never .start() — EventTriggerManager's email/calendar
    # polling loops are intentionally NOT part of the repid migration: they
    # remain single-process asyncio.create_task loops by design (see
    # EventTriggerManager.start()) and must run in exactly one process (the
    # main `pincer run` process). This worker only needs ensure_table() for the
    # process_webhook actor's handle_webhook() call — that actor isn't wired to
    # a production trigger yet (nothing enqueues it outside of tests).
    triggers = EventTriggerManager(settings.db_path, deliverer)
    await triggers.ensure_table()

    set_context(deliverer, proactive, triggers)
    register_default_server()
    task_connection = task_app.servers.default.connection()
    await task_connection.__aenter__()
    task_worker = asyncio.create_task(
        task_app.run_worker(graceful_shutdown_time=10.0, register_signals=[]),
        name="pincer-tasks-worker",
    )

    console.print(f"[bold green]{settings.agent_name} tasks worker starting...[/bold green]")
    task_keys = KeySpace.for_tasks(settings)
    console.print(f"   Broker: redis ({redact_url(settings.task_broker_url)})")
    console.print(f"   Task prefix: {task_keys.prefix}")
    console.print(
        f"[green]Task worker running (stream={task_keys.stream(TASK_CHANNEL)}, "
        f"results relayed via {task_keys.pubsub(TASK_RESULTS_CHANNEL)})[/green]"
    )
    console.print("\n[bold green]Tasks worker is running![/bold green] Press Ctrl+C to stop.\n")

    # `docker stop` on the pincer-tasks container sends SIGTERM; without this the
    # worker dies on the spot, skipping the finally below.
    _cancel_on_first_sigterm()

    try:
        while True:
            await asyncio.sleep(1)
    except (KeyboardInterrupt, asyncio.CancelledError):
        console.print("\n[yellow]Shutting down...[/yellow]")
    finally:
        import signal as _signal

        _signal.signal(_signal.SIGINT, _signal.SIG_IGN)
        logging.getLogger("repid").setLevel(logging.CRITICAL + 1)
        task_worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task_worker
        await task_connection.__aexit__(None, None, None)
        await delivery_backend.aclose()
        await proactive.close()
        if core.mcp_manager:
            await core.mcp_manager.stop()
        try:
            from pincer.tools.builtin.browser import close_browser

            await close_browser()
        except ImportError:
            pass
        await core.llm.close()
        await core.session_mgr.close()
        await core.cost_tracker.close()
        if core.memory_store:
            await core.memory_store.close()
        if core.audit_logger:
            await core.audit_logger.shutdown()
        # Last: every store above has finished with the shared engines.
        from pincer.db.engine import dispose_engines

        await dispose_engines()
        console.print("[green]Tasks worker shutdown complete[/green]")
        _pending = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}
        for _t in _pending:
            _t.cancel()
        os._exit(0)
