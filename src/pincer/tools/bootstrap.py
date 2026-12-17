"""Shared tool-registration helper.

Builds a ToolRegistry containing all *channel-independent* tools the agent
can use: file IO, Python/shell exec, browser, email, and the full Google
Workspace (the only calendar toolset) / Microsoft 365 / Slack integrations when
configured.

Used by both `cli._run_agent` (for terminal/messaging-channel agents) and
`api._deps.build_agent_from_settings` (for the web chat agent) so the two
surfaces expose the same tool suite.

Channel-specific tools (`send_file`, `send_image`), Skills, and the MCP
client manager are NOT registered here — they need state owned by the
caller and stay in `cli._run_agent`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from pincer.core.log_once import LogOnce
from pincer.integrations.google.auth import GoogleScopeError

if TYPE_CHECKING:
    from pincer.config import Settings
    from pincer.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

#: Logged when the Google integration is on but no token is found (a token without usable
#: scopes gets get_google_factory's own warning instead). Formatted with the directory looked in.
GOOGLE_SETUP_HINT = (
    "Google Workspace tools off (no calendar, Gmail or Drive): no Google token found in %s — "
    "run `pincer google setup` to connect"
)
#: The same with an OAuth client present: setup was started (or the token sits elsewhere), so WARNING.
GOOGLE_TOKEN_MISSING = (
    "Google Workspace tools off (no calendar, Gmail or Drive): OAuth client found (%s) but no token at %s — "
    "run `pincer google setup`, or set PINCER_GOOGLE_OAUTH_DIR to the directory holding the token"
)
# Once at INFO until the tools register: register_default_tools also runs on every GET /api/integrations.
_SETUP_HINT_LOG = LogOnce(logger, logging.INFO)
_TOKEN_MISSING_LOG = LogOnce(logger)
# A crashing Workspace registration (with its traceback): WARNING once, DEBUG until it registers again.
_REGISTRATION_FAILURE_LOG = LogOnce(logger)
# A token missing a required scope (GoogleScopeError), apart from the crash log: a crash must not
# demote the one message that says what to do.
_SCOPE_FAILURE_LOG = LogOnce(logger)


def register_default_tools(tools: ToolRegistry, settings: Settings) -> dict[str, int]:
    """Register the default tool suite in *tools*.

    Returns a small report dict so the caller can log what came on/off
    (e.g. ``{"google": 112, "slack": 71, "builtins": 12}``).
    """
    from pincer.tools.approval import ApprovalPolicy

    # One policy for every tool the agent can reach, whatever registers it.
    tools.set_approval_policy(ApprovalPolicy.from_settings(settings))

    report: dict[str, int] = {"builtins": 0}

    _register_builtins(tools, settings, report)
    _register_google_workspace(tools, report)
    _register_slack(tools, report)
    _register_image_gen(tools, settings, report)
    _register_schedule_tools(tools, settings, report)

    return report


def _register_builtins(tools: ToolRegistry, settings: Settings, report: dict[str, int]) -> None:
    from pincer.tools.builtin.files import file_list, file_read, file_write
    from pincer.tools.builtin.python_exec import python_exec

    if settings.shell_enabled:
        from pincer.tools.builtin.shell import shell_exec

        tools.register(
            name="shell_exec",
            description=(
                "Execute a shell command on the user's machine. Use for system tasks, "
                "running scripts, checking system info, git operations, etc. "
                "Always explain what the command does before running it."
            ),
            handler=shell_exec,
            parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The shell command to execute",
                    },
                    "workdir": {
                        "type": "string",
                        "description": "Working directory",
                        "default": "~",
                    },
                },
                "required": ["command"],
            },
            require_approval=settings.shell_require_approval,
        )
        report["builtins"] += 1

    tools.register(
        name="file_read",
        description="Read a file's content from the workspace.",
        handler=file_read,
    )
    tools.register(
        name="file_write",
        description="Write content to a file in the workspace.",
        handler=file_write,
    )
    tools.register(
        name="file_list",
        description="List files in a workspace directory.",
        handler=file_list,
    )
    report["builtins"] += 3

    try:
        from pincer.tools.builtin.browser import browse, screenshot

        tools.register(
            name="browse",
            description=(
                "Navigate to a URL and return the page's readable text content. "
                "Use for reading web pages, articles, documentation, etc."
            ),
            handler=browse,
            parameters={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "The full URL to navigate to",
                    },
                },
                "required": ["url"],
            },
        )
        tools.register(
            name="screenshot",
            description="Take a screenshot of a web page. Use when the user wants to see what a page looks like.",
            handler=screenshot,
            parameters={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "The full URL to screenshot",
                    },
                },
                "required": ["url"],
            },
        )
        report["builtins"] += 2
    except ImportError:
        logger.debug("Playwright not installed, browser tools disabled")

    tools.register(
        name="python_exec",
        description=(
            "Execute Python code in an isolated subprocess and return the output. "
            "Use for calculations, data analysis, generating charts, or running scripts. "
            "Common libraries available: pandas, numpy, matplotlib, fpdf2. "
            "Generated files are saved to the workspace's exec_output/ folder — "
            "use send_file to deliver them to the user."
        ),
        handler=python_exec,
        parameters={
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "The Python code to execute",
                },
                "timeout": {
                    "type": "integer",
                    "description": "Execution timeout in seconds (default 30, max 120)",
                    "default": 30,
                },
            },
            "required": ["code"],
        },
        require_approval=True,
    )
    report["builtins"] += 1

    # Always registered: each identity's own mailbox is injected per call,
    # and an identity without one gets "not configured".
    _register_email_tools(tools, report)


def _register_email_tools(tools: ToolRegistry, report: dict[str, int]) -> None:
    from pincer.tools.attachments import ATTACHMENTS_HINT, attachments_param
    from pincer.tools.builtin.email_tools import (
        EmailAccount,
        email_check,
        email_empty_folder,
        email_list_folders,
        email_mark,
        email_move,
        email_read,
        email_search,
        email_send,
        email_trash,
        system_account,
    )

    # Temporary (issue #504): an identity without a complete mailbox uses
    # the system mailbox while an admin has `tools.email.use_system_mailbox`
    # on. A call without an identity (an MCP export) still gets "not configured".
    tools.set_entry_fallback(EmailAccount, lambda user: system_account(pincer_user_id=user))

    tools.register(
        name="email_check",
        description=(
            "Check emails in a folder. By default shows unread (UNSEEN) emails. "
            "Set status='ALL' to list all emails regardless of read status — "
            "use this when checking Spam, Trash, or counting total emails in a folder. "
            "Returns UID, sender, subject, and date for each."
        ),
        handler=email_check,
        parameters={
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 10},
                "folder": {"type": "string", "default": "INBOX"},
                "status": {"type": "string", "default": "UNSEEN"},
            },
            "required": [],
        },
    )
    tools.register(
        name="email_send",
        description=(
            "Send an email. Requires recipient, subject, body. "
            "Use when the user asks to send, write, or compose an email." + ATTACHMENTS_HINT
        ),
        handler=email_send,
        parameters={
            "type": "object",
            "properties": {
                "to": {"type": "string"},
                "subject": {"type": "string"},
                "body": {"type": "string"},
                "cc": {"type": "string", "default": ""},
                "attachments": attachments_param(),
            },
            "required": ["to", "subject", "body"],
        },
        require_approval=True,
        file_path_params=("attachments",),
    )
    tools.register(
        name="email_search",
        description="Search emails by keyword, sender, or date range. Returns UIDs for each match.",
        handler=email_search,
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "sender": {"type": "string", "default": ""},
                "days_back": {"type": "integer", "default": 30},
                "limit": {"type": "integer", "default": 10},
                "folder": {"type": "string", "default": "INBOX"},
            },
            "required": ["query"],
        },
    )
    tools.register(
        name="email_read",
        description="Read the full content of an email by its UID.",
        handler=email_read,
        parameters={
            "type": "object",
            "properties": {
                "uid": {"type": "string"},
                "folder": {"type": "string", "default": "INBOX"},
                "max_chars": {"type": "integer", "default": 4000},
            },
            "required": ["uid"],
        },
    )
    tools.register(
        name="email_list_folders",
        description="List all available IMAP/email folders.",
        handler=email_list_folders,
        parameters={"type": "object", "properties": {}, "required": []},
    )
    tools.register(
        name="email_mark",
        description="Mark one or more emails as read, unread, flagged, or unflagged.",
        handler=email_mark,
        parameters={
            "type": "object",
            "properties": {
                "uids": {"type": "string"},
                "action": {
                    "type": "string",
                    "enum": ["read", "unread", "flag", "unflag"],
                },
                "folder": {"type": "string", "default": "INBOX"},
            },
            "required": ["uids", "action"],
        },
    )
    tools.register(
        name="email_move",
        description="Move one or more emails to a different folder.",
        handler=email_move,
        parameters={
            "type": "object",
            "properties": {
                "uids": {"type": "string"},
                "destination": {"type": "string"},
                "folder": {"type": "string", "default": "INBOX"},
            },
            "required": ["uids", "destination"],
        },
        require_approval=True,
    )
    tools.register(
        name="email_trash",
        description="Delete specific emails by moving them to Trash.",
        handler=email_trash,
        parameters={
            "type": "object",
            "properties": {
                "uids": {"type": "string"},
                "folder": {"type": "string", "default": "INBOX"},
            },
            "required": ["uids"],
        },
        require_approval=True,
    )
    tools.register(
        name="email_empty_folder",
        description="Delete all emails in a folder such as Spam or Trash.",
        handler=email_empty_folder,
        parameters={
            "type": "object",
            "properties": {"folder": {"type": "string"}},
            "required": ["folder"],
        },
        require_approval=True,
    )
    report["builtins"] += 9


def _clear_failure_logs() -> None:
    _REGISTRATION_FAILURE_LOG.clear()
    _SCOPE_FAILURE_LOG.clear()


def _register_google_workspace(tools: ToolRegistry, report: dict[str, int]) -> None:
    try:
        from pincer.integrations.google import get_google_factory, register_all_tools

        factory = get_google_factory()
        if factory is None:
            from pincer.config import get_settings_relaxed
            from pincer.integrations.google import token_source
            from pincer.integrations.google.config import load_config

            settings = get_settings_relaxed()
            if load_config().enabled and token_source.locate_token(settings) is None:
                _log_no_google_token(settings)
            _clear_failure_logs()  # the token state changed: the next failure deserves a WARNING
            return
        report["google"] = register_all_tools(tools, factory)
        _clear_failure_logs()
        # A token is there now: if it goes missing later in this process, say so at full level again.
        _SETUP_HINT_LOG.clear()
        _TOKEN_MISSING_LOG.clear()
    # A guard for an eager credentials check: today the scope check runs only in get_credentials(),
    # at tool-call time (GoogleServiceFactory.get), so nothing in this try raises GoogleScopeError.
    except GoogleScopeError as e:  # as repeating as any other failure, but needs no traceback
        _SCOPE_FAILURE_LOG.log("Google Workspace tools disabled: %s", e)
    except Exception as e:
        _REGISTRATION_FAILURE_LOG.log("Google Workspace tools not loaded: %s", e, exc_info=True)


def _log_no_google_token(settings: Settings) -> None:
    """Say why there are no Google tools, naming where the token was looked for.

    Only for a missing token file: a set ``PINCER_GOOGLE_TOKEN_JSON`` that is
    unusable gets its own warning from ``token_source.locate_token``.
    """
    from pincer.integrations.google import token_source

    if token_source.token_env_state(settings) == "ok":
        return
    oauth_dir = settings.google_oauth_dir()
    paths = ", ".join(str(p) for p in token_source.searched_paths(settings, oauth_dir))
    client = token_source.client_config(settings, oauth_dir)
    if client is not None:
        _TOKEN_MISSING_LOG.log(GOOGLE_TOKEN_MISSING, client.label, paths)
    else:
        _SETUP_HINT_LOG.log(GOOGLE_SETUP_HINT, oauth_dir)


def _register_slack(tools: ToolRegistry, report: dict[str, int]) -> None:
    try:
        from pincer.integrations.slack import get_slack_client
        from pincer.integrations.slack import register_all_tools as register_slack_tools

        client = get_slack_client()
        if client is None:
            return
        report["slack"] = register_slack_tools(tools, client)
    except RuntimeError as e:
        logger.warning("Slack tools disabled: %s", e)
    except Exception:
        logger.debug("Slack tools not loaded", exc_info=True)


def _register_image_gen(tools: ToolRegistry, settings: Settings, report: dict[str, int]) -> None:
    fal_key = settings.fal_key.get_secret_value()
    gemini_key = settings.gemini_api_key.get_secret_value()
    if not fal_key and not gemini_key:
        return
    try:
        from pincer.image.router import build_router_from_settings
        from pincer.tools.builtin.image_gen import make_generate_image_handler

        router = build_router_from_settings()
        tools.register(
            name="generate_image",
            description=(
                "Generate image(s) from a text prompt and send them directly to the user. "
                "Use for creating original images, illustrations, or artwork."
            ),
            handler=make_generate_image_handler(router),
            parameters={
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "caption": {"type": "string", "default": ""},
                    "aspect_ratio": {"type": "string", "default": "1:1"},
                    "num_images": {"type": "integer", "default": 1},
                },
                "required": ["prompt"],
            },
        )
        report["image_gen"] = 1
    except Exception:
        logger.debug("Image generation tool not loaded", exc_info=True)


def _register_schedule_tools(tools: ToolRegistry, settings: Settings, report: dict[str, int]) -> None:
    if not settings.schedule_tool_enabled:
        return

    from pincer.tools.builtin.schedule_tool import (
        make_schedule_create_handler,
        schedule_list,
        schedule_remove,
        schedule_toggle,
    )

    tools.register(
        name="schedule_create",
        description=(
            "Create a scheduled job that runs a prompt through the agent later and delivers the "
            "result to the user's channel. Pass EXACTLY ONE of cron_expr or run_in_minutes:\n"
            "- run_in_minutes: for a ONE-TIME request relative to now (e.g. 'in 10 minutes', "
            "'in an hour') — the exact future time is computed from the real clock, not guessed, "
            "so you never need to know or compute the current date/time yourself.\n"
            "- cron_expr: for a RECURRING request with a stated clock time (e.g. 'every day at "
            "8am', 'every Monday at 9') — a standard 5-field cron expression.\n"
            "Never invent a cron_expr to approximate 'soon' or 'in N minutes' — that produces "
            "wrong, often dangerously frequent schedules (e.g. '* * * * *' fires every minute "
            "forever). Use run_in_minutes for anything relative to 'now'.\n"
            "Timezone defaults to this app's configured timezone. If the user's timezone is "
            "genuinely ambiguous or important for a recurring job (e.g. crosses regions), ask "
            "them rather than guessing.\n"
            "The prompt runs later with NO conversation context or memory, so it must be fully "
            "self-contained — e.g. 'search the web for the latest news about X and summarize it', "
            "not 'the thing we discussed'."
        ),
        handler=make_schedule_create_handler(tools),
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Short unique name for this schedule (per-user)"},
                "prompt": {
                    "type": "string",
                    "description": (
                        "Fully self-contained instruction to run later — no conversation context or memory carries over"
                    ),
                },
                "cron_expr": {
                    "type": "string",
                    "description": (
                        "For RECURRING schedules only. Standard 5-field cron expression, "
                        "e.g. '0 8 * * *' for daily at 8am. Omit if using run_in_minutes."
                    ),
                },
                "run_in_minutes": {
                    "type": "integer",
                    "description": (
                        "For ONE-TIME schedules only. Minutes from now to run once, e.g. 10 for "
                        "'in 10 minutes'. Omit if using cron_expr."
                    ),
                },
                "tz": {
                    "type": "string",
                    "default": "",
                    "description": (
                        "IANA timezone name, e.g. 'Europe/Berlin'. Omit to use this app's "
                        "configured default timezone — ask the user if it matters and is unclear."
                    ),
                },
                "channel": {
                    "type": "string",
                    "default": "",
                    "description": "Delivery channel; defaults to the current conversation's channel",
                },
                "allowed_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional allow-list restricting which tools this schedule may use — "
                        "must match tool names as seen in this conversation (e.g. 'websearch__search'). "
                        "Omit to allow all available tools."
                    ),
                },
            },
            "required": ["name", "prompt"],
        },
        require_approval=True,
    )
    tools.register(
        name="schedule_list",
        description="List your recurring scheduled jobs.",
        handler=schedule_list,
        parameters={"type": "object", "properties": {}, "required": []},
    )
    tools.register(
        name="schedule_remove",
        description="Remove a recurring scheduled job by name.",
        handler=schedule_remove,
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "schedule_id": {
                    "type": "string",
                    "description": "Only needed if multiple schedules share the same name",
                },
            },
            "required": ["name"],
        },
        require_approval=True,
    )
    tools.register(
        name="schedule_toggle",
        description="Enable or disable a recurring scheduled job by name, without deleting it.",
        handler=schedule_toggle,
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "enabled": {"type": "boolean"},
                "schedule_id": {
                    "type": "string",
                    "description": "Only needed if multiple schedules share the same name",
                },
            },
            "required": ["name", "enabled"],
        },
        require_approval=True,
    )
    report["scheduling"] = 4
