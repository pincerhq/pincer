"""
MCP server configuration — loaded from pincer.toml, pincer.local.toml, and/or environment variables.

Priority (highest to lowest):
1. Environment variable overrides (PINCER_MCP_SERVER_N_*)
2. pincer.local.toml  (optional — overrides / extends pincer.toml)
3. pincer.toml
4. Built-in defaults

pincer.local.toml supports all sections that pincer.toml supports.
[[mcp.servers]] entries are merged by the 'name' field — a local entry with the
same name as a base entry is merged into it field by field (override wins per
key, unspecified fields are inherited from the base entry); new names are
appended.
Add pincer.local.toml to .gitignore to keep machine-local overrides out of VCS.

Environment variable format for a single server:
    PINCER_MCP_ENABLED=true
    PINCER_MCP_SERVER_1_NAME=github
    PINCER_MCP_SERVER_1_TRANSPORT=stdio
    PINCER_MCP_SERVER_1_COMMAND=npx
    PINCER_MCP_SERVER_1_ARGS=-y,@modelcontextprotocol/server-github
    PINCER_MCP_SERVER_1_ENV_GITHUB_TOKEN=ghp_xxxxx
    PINCER_MCP_SERVER_1_APPROVAL=*
    PINCER_MCP_SERVER_1_TIMEOUT=30
    PINCER_MCP_SERVER_1_STARTUP_TIMEOUT=30
    PINCER_MCP_SERVER_1_SANDBOX=true
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args, get_origin

from pincer.config.toml_loader import read_toml_raw as _read_toml_raw
from pincer.utils.csv_list import split_csv

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pincer.config.main import Settings
    from pincer.mcp.auth.models import AuthServerConfig

logger = logging.getLogger(__name__)

# Mirrors Settings.model_config["env_file"] in pincer/config/main.py: ".env" takes
# priority over "../.env" (monorepo layout — commands run from a subdirectory
# still find the repo-root .env as a fallback).
_DOTENV_CANDIDATES = (".env", "../.env")
# How the MCP env switches read a value (case-insensitive); anything else is neither
_ENV_TRUE = ("true", "1", "yes")
_ENV_FALSE = ("false", "0", "no")
# The env switches that decide whether Pincer samples, besides the PINCER_MCP_SERVER_<n>_* servers
_SAMPLING_SWITCHES = ("PINCER_MCP_ENABLED", "PINCER_MCP_SERVER_EXPORT_ENABLED")
# What Anthropic samples with when [mcp.server.sampling] names no model
DEFAULT_SAMPLING_MODEL = "claude-sonnet-5-5"
# The tools exposed to MCP clients when ``expose_tools`` is not set: conservative, read-only plus
# skills. Calendar is today's events only (owner ruling, #297): full list/search is opt-in.
DEFAULT_EXPOSE_TOOLS = (
    "email_check",
    "calendar_today",
    "memory_search",
    "load_skill",
    "load_skill_reference",
)
# The keys [mcp.server.auth] accepts and their TOML types. host/port/path come from [mcp.server].
_AUTH_KEY_TYPES: dict[str, Any] = {
    "enabled": bool,
    "localhost_bypass": bool,
    "token_lifetime": int,
    "refresh_token_lifetime": int,
    "dcr_enabled": bool,
    "dcr_max_clients": int,
    "default_scopes": str,
    "max_scopes": str,
    "static_clients": list[dict[str, Any]],
}
# The keys a [[mcp.server.auth.static_clients]] entry accepts (client_id is required).
_STATIC_CLIENT_KEY_TYPES: dict[str, Any] = {
    "client_id": str,
    "client_name": str,
    "redirect_uris": list[str],
    "grant_types": list[str],
    "token_endpoint_auth_method": str,
    "client_secret": str,
    "auto_consent": bool,
}


#: Prefix every exported Pincer tool carries for MCP clients.
MCP_TOOL_PREFIX = "pincer_"


def mcp_tool_name(tool_name: str) -> str:
    """The name MCP clients see for the Pincer tool *tool_name*: prefixed with ``pincer_``, once."""
    return tool_name if tool_name.startswith(MCP_TOOL_PREFIX) else f"{MCP_TOOL_PREFIX}{tool_name}"


def missing_export_log_level(tool_name: str) -> int:
    """How loudly to report an ``expose_tools`` entry missing from the registry: a default the
    install simply lacks (no Google, no email) is DEBUG; a tool someone opted into is a WARNING."""
    return logging.DEBUG if tool_name in DEFAULT_EXPOSE_TOOLS else logging.WARNING


def _load_dotenv_into_environ() -> None:
    """Load .env into the real process environment (os.environ), not just pydantic-settings.

    MCP servers are external processes with their own env vars (e.g. an MCP
    server's client id/secret) that Pincer core has no business knowing by
    name — pincer.toml's ``${VAR}`` interpolation resolves those straight
    against os.environ (see `_interpolate_env`). That fallback is a no-op
    unless .env actually lands in os.environ, since pydantic-settings' own
    dotenv parsing only populates its own declared Settings fields.
    """
    from dotenv import load_dotenv

    for candidate in _DOTENV_CANDIDATES:
        path = Path(candidate)
        if path.is_file():
            load_dotenv(path, override=False)


class MCPTransport(StrEnum):
    STDIO = "stdio"
    STREAMABLE_HTTP = "streamable-http"


@dataclass(frozen=True)
class MCPServerConfig:
    """Configuration for a single MCP server connection."""

    name: str
    transport: MCPTransport
    enabled: bool = True

    # stdio transport
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)

    # streamable-http transport
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    # Security & behavior
    sandbox: bool = True
    sandbox_memory_mb: int = 0  # 0 = no RLIMIT_AS; set explicitly only for known-safe binaries
    approval_required: list[str] = field(default_factory=lambda: ["*"])
    timeout: int = 30
    startup_timeout: int = 30
    max_retries: int = 2
    # Answer this server's sampling requests (with [mcp.server.sampling] enabled). Off by default:
    # a server that samples picks the prompts and spends Pincer's LLM key and budget
    sampling: bool = False

    # OAuth 2.1 client-side settings (for HTTP servers that require auth)
    oauth_enabled: bool = False
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None

    def __post_init__(self) -> None:
        if self.transport == MCPTransport.STDIO and not self.command:
            raise ValueError(f"MCP server '{self.name}': stdio transport requires 'command'")
        if self.transport == MCPTransport.STREAMABLE_HTTP and not self.url:
            raise ValueError(f"MCP server '{self.name}': streamable-http transport requires 'url'")
        if not re.match(r"^[a-zA-Z0-9_]+$", self.name):
            raise ValueError(f"MCP server name must be alphanumeric/underscore: '{self.name}'")
        # Only a real boolean: a quoted "false" or "no" is a non-empty string, which would open the switch
        if not isinstance(self.sampling, bool):
            raise ValueError(
                f"MCP server '{self.name}': sampling must be true or false (unquoted), got {self.sampling!r}"
            )

    @property
    def can_sample(self) -> bool:
        """Whether this server gets its sampling requests answered, once sampling is enabled."""
        return self.enabled and self.sampling


@dataclass(frozen=True)
class MCPApprovalPolicyConfig:
    """Approval policy for standalone MCP server mode (no messaging channels)."""

    read: str = "approve"  # auto-approve read-only tools
    write: str = "deny"  # auto-deny write tools
    destructive: str = "deny"  # auto-deny destructive tools
    unknown: str = "deny"  # auto-deny unknown risk tools
    default: str = "deny"  # default for any unlisted risk level

    def as_dict(self) -> dict[str, str]:
        return {
            "read": self.read,
            "write": self.write,
            "destructive": self.destructive,
            "unknown": self.unknown,
            "default": self.default,
        }


@dataclass(frozen=True)
class MCPSamplingConfig:
    """Sampling configuration — allows MCP server to handle LLM inference requests."""

    enabled: bool = False
    model: str = ""  # "" when none is set: whoever samples picks its default
    budget_per_day: float = 5.00
    max_tokens: int = 1024


def _toml_type_name(expected: Any) -> str:
    """``str``, ``list[str]``, ``list[dict]``: the TOML-facing name of a type in a key-type map."""
    origin = get_origin(expected)
    if origin is list:
        return f"list[{_toml_type_name(get_args(expected)[0])}]"
    return str((origin or expected).__name__)


def _is_toml_type(value: object, expected: Any) -> bool:
    """isinstance() for a TOML value; ``list[X]`` also checks the items, and a bool is not an int."""
    origin = get_origin(expected)
    if origin is list:
        (item_type,) = get_args(expected)
        return isinstance(value, list) and all(_is_toml_type(item, item_type) for item in value)
    return isinstance(value, origin or expected) and not (expected is int and isinstance(value, bool))


def _checked_table(where: str, raw: object, key_types: Mapping[str, Any]) -> dict[str, Any]:
    """*raw* as a table, after checking it has only *key_types*' keys, each of its type, ints positive."""
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be a table, got {type(raw).__name__}")
    unknown = sorted(set(raw) - set(key_types))
    if unknown:
        raise ValueError(f"{where} unknown key(s): {', '.join(unknown)}")
    for key, value in raw.items():
        expected = key_types[key]
        if not _is_toml_type(value, expected):
            raise ValueError(f"{where} {key} must be {_toml_type_name(expected)}, got {type(value).__name__}")
        if expected is int and value <= 0:
            raise ValueError(f"{where} {key} must be positive, got {value}")
    return raw


@dataclass(frozen=True)
class MCPServerExportConfig:
    """Config for Pincer's outbound MCP server (exposes Pincer tools to MCP clients)."""

    enabled: bool = False  # Disabled by default — must explicitly opt in
    host: str = "127.0.0.1"  # Localhost-only unless explicitly changed
    port: int = 18800
    path: str = "/mcp"
    # Which Pincer tools to expose (conservative default: read-only + ask_user)
    expose_tools: list[str] = field(default_factory=lambda: list(DEFAULT_EXPOSE_TOOLS))
    # Approval policy for standalone mode
    approval_policy: MCPApprovalPolicyConfig = field(default_factory=MCPApprovalPolicyConfig)
    # Sampling configuration
    sampling: MCPSamplingConfig = field(default_factory=MCPSamplingConfig)
    # Webhook URL for webhook approval mode
    webhook_url: str | None = None
    # [mcp.server.auth] exactly as written in pincer.toml, or an AuthServerConfig; read it via
    # checked_auth(). None means no OAuth. Kept raw so a bad value stops only the MCP server.
    auth: object = None
    # `approver` exactly as written in pincer.toml; read it via checked_approver().
    # Kept raw so a bad value stops only the MCP server, not the [mcp] section.
    approver: object = None

    def checked_approver(self) -> str | None:
        """The pincer_user_id asked to approve gated tools an MCP client calls.

        None (unset or ``""``) means the last known identity to write on
        Telegram, WhatsApp or Teams. Surrounding spaces are dropped. Raises
        ValueError for a non-string or a value that is only spaces: this
        setting restricts who may approve, so a bad value must not fall back
        to the open default.
        """
        raw = self.approver
        if raw is None or raw == "":
            return None
        if not isinstance(raw, str):
            raise ValueError(f"[mcp.server] approver must be a pincer_user_id string, got {type(raw).__name__}")
        if not raw.strip():
            raise ValueError('[mcp.server] approver is blank; set a pincer_user_id or remove the key (or use "")')
        return raw.strip()

    def checked_auth(self) -> AuthServerConfig | None:
        """The OAuth 2.1 settings from ``[mcp.server.auth]``, or None when the table is absent.

        Raises:
            ValueError: an unknown key or a value of the wrong type, in the table or in a
                ``static_clients`` entry; a non-positive lifetime or client limit; a static
                client without a ``client_id``, with a grant type or token endpoint auth method
                the server doesn't support, or with ``client_secret_post`` but no secret. This
                setting protects the server, so a typo must stop it at start rather than leave it
                open or fail on a client's request.
        """
        from pincer.mcp.auth.models import TOKEN_ENDPOINT_AUTH_METHODS, AuthServerConfig, GrantType

        raw = self.auth
        if raw is None or isinstance(raw, AuthServerConfig):
            return raw
        table = _checked_table("[mcp.server.auth]", raw, _AUTH_KEY_TYPES)
        for i, client in enumerate(table.get("static_clients", [])):
            where = f"[mcp.server.auth] static_clients[{i}]"
            _checked_table(where, client, _STATIC_CLIENT_KEY_TYPES)
            if "client_id" not in client:
                raise ValueError(f"{where} needs a client_id")
            bad_grants = sorted(set(client.get("grant_types", [])) - {g.value for g in GrantType})
            if bad_grants:
                raise ValueError(f"{where} grant_types not supported: {', '.join(bad_grants)}")
            method = client.get("token_endpoint_auth_method", "none")
            if method not in TOKEN_ENDPOINT_AUTH_METHODS:
                raise ValueError(
                    f"{where} token_endpoint_auth_method must be one of {', '.join(TOKEN_ENDPOINT_AUTH_METHODS)}, "
                    f"got {method!r}"
                )
            if method == "client_secret_post" and "client_secret" not in client:
                raise ValueError(f"{where} token_endpoint_auth_method = 'client_secret_post' needs a client_secret")
        return AuthServerConfig(**table)


@dataclass(frozen=True)
class MCPConfig:
    """Top-level MCP configuration."""

    enabled: bool = True
    max_servers: int = 10
    tool_prefix: bool = True
    servers: list[MCPServerConfig] = field(default_factory=list)
    server: MCPServerExportConfig = field(default_factory=MCPServerExportConfig)

    def __post_init__(self) -> None:
        enabled_servers = [s for s in self.servers if s.enabled]
        if len(enabled_servers) > self.max_servers:
            raise ValueError(f"Too many enabled MCP servers ({len(enabled_servers)} > {self.max_servers})")
        names = [s.name for s in self.servers]
        if len(names) != len(set(names)):
            raise ValueError("Duplicate MCP server names detected")


def _pincer_config_vars(settings: Settings) -> dict[str, str]:
    """Build an explicit PINCER_* → value mapping from a Settings instance."""
    from pydantic import SecretStr

    from pincer.config.tools import ToolSettings

    def _str(v: object) -> str:
        if isinstance(v, SecretStr):
            return v.get_secret_value()
        return str(v)

    result: dict[str, str] = {
        "PINCER_DATA_DIR": _str(settings.data_dir),
        "PINCER_LOG_LEVEL": _str(settings.log_level),
        "PINCER_TIMEZONE": _str(settings.timezone),
    }
    for field_name in ToolSettings.model_fields:
        if field_name.startswith("shell_"):
            result[f"PINCER_{field_name.upper()}"] = _str(getattr(settings, field_name))
    # No PINCER_EMAIL_*: those set the instance's own sender (`system.mail`),
    # which nothing but Pincer's transactional mail may use.

    from pincer.config.mcp import MCPSettings

    for field_name in MCPSettings.model_fields:
        result[f"PINCER_{field_name.upper()}"] = _str(getattr(settings, field_name))

    return result


def _system_mail_env_names() -> frozenset[str]:
    """Every env var name of the instance's own sender, `system.mail`
    (`PINCER_SYSTEM__MAIL__*` and the old `PINCER_EMAIL_SMTP_*`,
    `_USERNAME`, `_PASSWORD`, `_FROM`), upper-cased."""
    from pincer.config.runtime import get_registry

    registry = get_registry()
    return frozenset(
        name.upper()
        for spec in registry.by_key.values()
        if spec.key.startswith("system.mail.")
        for name in spec.env_names
    )


def _refused(var: str) -> bool:
    """A reference to the system mailbox: only Pincer's own mail may use it,
    so an MCP server never gets it, whatever name its config gives it."""
    upper = var.upper()
    return upper.startswith("PINCER_SYSTEM__MAIL__") or upper in _system_mail_env_names()


def _interpolate_env(value: str, extra: dict[str, str] | None = None) -> str:
    """Resolve ${VAR} and ${VAR:-$FALLBACK} references.

    Lookup order when extra is provided: extra (Pincer config) → os.environ → "".
    When extra is None (legacy callers): unresolved placeholders pass through unchanged.
    A reference to the system mailbox (`system.mail`'s env vars) counts as
    unset, as a plain reference or as a fallback, and never passes through.
    """

    def _replace(m: re.Match[str]) -> str:
        var, fallback_var = m.group(1), m.group(2)
        names = [var] if fallback_var is None else [var, fallback_var]
        refused = [name for name in names if _refused(name)]
        for name in refused:
            logger.warning("MCP config: ${%s} is the system mailbox's and is not handed to MCP servers", name)
        for name in names:
            if name in refused:
                continue
            if extra is not None and name in extra:
                return extra[name]
            if name in os.environ:
                return os.environ[name]
        return m.group(0) if extra is None and not refused else ""

    return re.sub(r"\$\{([^}:]+)(?::-\$([^}]+))?\}", _replace, value)


def _interpolate_dict(d: dict[str, str], extra: dict[str, str] | None = None) -> dict[str, str]:
    return {k: _interpolate_env(v, extra) for k, v in d.items()}


def _interpolate_list(values: list[str], extra: dict[str, str] | None = None) -> list[str]:
    return [_interpolate_env(v, extra) for v in values]


def _parse_server_from_toml(raw: dict[str, Any], pincer_vars: dict[str, str] | None = None) -> MCPServerConfig:
    """Parse a single [[mcp.servers]] TOML entry."""
    transport = MCPTransport(raw.get("transport", "stdio"))
    env = _interpolate_dict(raw.get("env", {}), pincer_vars)
    headers = _interpolate_dict(raw.get("headers", {}), pincer_vars)
    approval = raw.get("approval_required", ["*"])
    if isinstance(approval, str):
        approval = [approval]

    return MCPServerConfig(
        name=raw["name"],
        transport=transport,
        enabled=raw.get("enabled", True),
        command=raw.get("command"),
        args=_interpolate_list(raw.get("args", []), pincer_vars),
        env=env,
        url=raw.get("url"),
        headers=headers,
        sandbox=raw.get("sandbox", True),
        sandbox_memory_mb=int(raw.get("sandbox_memory_mb", 0)),
        approval_required=approval,
        timeout=int(raw.get("timeout", 30)),
        startup_timeout=int(raw.get("startup_timeout", 30)),
        max_retries=int(raw.get("max_retries", 2)),
        sampling=raw.get("sampling", False),
    )


_STDIO_ONLY_KEYS = {"command", "args", "env"}
_STREAMABLE_HTTP_ONLY_KEYS = {"url", "headers"}


def _merge_mcp_raw(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Merge two raw [mcp] section dicts. override wins for all scalar/mapping keys.

    [[mcp.servers]] entries are merged by 'name': an override entry with the same
    name as a base entry is merged into it field by field (override wins per key,
    unspecified fields are inherited from the base entry); new names are appended
    in order. [mcp.server] sub-table fields are merged the same way. If an override
    entry switches 'transport', the previous transport's exclusive fields (e.g.
    stdio's 'command'/'args'/'env' vs streamable-http's 'url'/'headers') are dropped
    from the base entry instead of being inherited.
    """
    merged: dict[str, Any] = dict(base)
    for key, val in override.items():
        if key == "servers":
            by_name: dict[str, Any] = {s["name"]: s for s in base.get("servers", [])}
            for srv in val:
                name = srv["name"]
                if name in by_name:
                    base_srv = by_name[name]
                    if "transport" in srv and srv["transport"] != base_srv.get("transport"):
                        drop = _STREAMABLE_HTTP_ONLY_KEYS if srv["transport"] == "stdio" else _STDIO_ONLY_KEYS
                        base_srv = {k: v for k, v in base_srv.items() if k not in drop}
                    by_name[name] = {**base_srv, **srv}
                else:
                    by_name[name] = srv
            merged["servers"] = list(by_name.values())
        elif key == "server" and isinstance(val, dict):
            merged["server"] = {**base.get("server", {}), **val}
        else:
            merged[key] = val
    return merged


def _parse_sampling(samp_raw: dict[str, Any]) -> MCPSamplingConfig:
    """Parse a raw [mcp.server.sampling] table."""
    return MCPSamplingConfig(
        enabled=samp_raw.get("enabled", False),
        model=samp_raw.get("model", ""),
        budget_per_day=float(samp_raw.get("budget_per_day", 5.00)),
        max_tokens=int(samp_raw.get("max_tokens", 1024)),
    )


def _env_disables_mcp(env: Mapping[str, str] | None = None) -> bool:
    """`PINCER_MCP_ENABLED` set to false in `env` (default os.environ): MCP is off whatever the
    toml says. Any other value leaves the toml switch in charge (it never turns on MCP the toml
    turns off)."""
    env = os.environ if env is None else env
    return env.get("PINCER_MCP_ENABLED", "").lower() in _ENV_FALSE


def _export_enabled(toml_enabled: bool, env: Mapping[str, str] | None = None) -> bool:
    """Whether the standalone MCP server is on: `PINCER_MCP_SERVER_EXPORT_ENABLED` when set in
    `env` (default os.environ), else the toml's `[mcp.server] enabled`."""
    value = (os.environ if env is None else env).get("PINCER_MCP_SERVER_EXPORT_ENABLED", "").lower()
    return value in _ENV_TRUE if value else toml_enabled


def _sampling_env() -> tuple[dict[str, str], list[MCPServerConfig]]:
    """The sampling env switches and the env-defined servers, as `load_mcp_config` sees them once it
    has loaded .env.

    Runs the runtime's own loader, so `PYTHON_DOTENV_DISABLED`, `${VAR}` interpolation and the
    order of the candidate files behave exactly as there, then takes back what it added: it
    never overrides a variable already set, so removing the new keys restores os.environ.
    """
    before = set(os.environ)
    try:
        _load_dotenv_into_environ()
        return {key: os.environ[key] for key in _SAMPLING_SWITCHES if key in os.environ}, _load_env_servers()
    finally:
        for key in set(os.environ) - before:
            del os.environ[key]


def _mcp_section(toml_path: Path) -> dict[str, Any]:
    """The `[mcp]` table of one toml file; {} when the file or the section is absent or empty."""
    section = (_read_toml_raw(toml_path) or {}).get("mcp") or {}
    if not isinstance(section, dict):
        raise ValueError(f"{toml_path.name}: [mcp] must be a table")
    return section


def _mcp_sections(base_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """The `[mcp]` sections of pincer.toml and pincer.local.toml in `base_dir`. Raises what
    reading them raises: OSError, or ValueError for invalid TOML or an `[mcp]` that is not a table."""
    return _mcp_section(base_dir / "pincer.toml"), _mcp_section(base_dir / "pincer.local.toml")


def _merge_sections(base: dict[str, Any], local: dict[str, Any]) -> dict[str, Any]:
    """pincer.toml's `[mcp]` section with pincer.local.toml's merged on top."""
    return _merge_mcp_raw(base, local) if local else base


def _sections_mergeable(base: dict[str, Any], local: dict[str, Any]) -> bool:
    """Everything `_merge_mcp_raw` touches has the shape it needs: every `[[mcp.servers]]` entry
    is a table with a string name, and a local `[mcp.server]` table merges onto a table."""
    for section in (base, local):
        servers = section.get("servers", [])
        if not isinstance(servers, list):
            return False
        if not all(isinstance(s, dict) and isinstance(s.get("name"), str) for s in servers):
            return False
    return not (isinstance(local.get("server"), dict) and not isinstance(base.get("server", {}), dict))


@dataclass(frozen=True)
class SamplingUse:
    """Who samples, by the MCP config, and with which model."""

    model: str  # as configured; "" when none is set
    standalone: bool  # `pincer mcp serve` samples
    agent: bool  # `pincer run` samples


def _merge_env_servers(toml: list[MCPServerConfig], env: list[MCPServerConfig]) -> list[MCPServerConfig]:
    """The toml servers with the env ones added; an env server replaces the toml one of its name."""
    return list(({s.name: s for s in toml} | {s.name: s for s in env}).values())


def sampling_use(config_dir: Path | None = None) -> SamplingUse | None:
    """Who would sample, and with which model, per pincer.toml with pincer.local.toml merged on
    top (as `load_mcp_config` merges them) and the MCP env variables.

    Both need MCP on (`[mcp] enabled`, default on, and `PINCER_MCP_ENABLED` not false) and
    `[mcp.server.sampling] enabled` (default off). `pincer mcp serve` also needs the server on
    (`PINCER_MCP_SERVER_EXPORT_ENABLED` when set, else `[mcp.server] enabled`, default off; it
    exits without it). `pincer run` needs an enabled server that sets `sampling`. Precedence and
    truthiness are the runtime's. The env is read from os.environ, then from .env as
    `load_mcp_config` would load it, without copying .env into os.environ.

    For the startup price check: a config it can't read, parse or make sense of is logged and
    gives None (the MCP config's own load refuses it), so the check never crashes over it.

    Args:
        config_dir: Where the toml files are (default: cwd).

    Returns:
        Who samples; None when nobody does.
    """
    base_dir = config_dir or Path.cwd()
    try:
        base, local = _mcp_sections(base_dir)
    except (OSError, ValueError) as e:  # ValueError: tomllib.TOMLDecodeError, or [mcp] not a table
        _log_no_sampling_model(base_dir, e)
        return None
    if not _sections_mergeable(base, local):
        _log_no_sampling_model(base_dir, "an [[mcp.servers]] entry or [mcp.server] can't be merged")
        return None
    mcp_raw = _merge_sections(base, local)
    server = mcp_raw.get("server", {})
    samp_raw = server.get("sampling", {}) if isinstance(server, dict) else None
    if not isinstance(samp_raw, dict):
        _log_no_sampling_model(base_dir, "[mcp.server] or [mcp.server.sampling] is not a table")
        return None
    try:
        sampling = _parse_sampling(samp_raw)
    except (ValueError, TypeError, OverflowError) as e:  # float()/int() of budget_per_day, max_tokens
        _log_no_sampling_model(base_dir, e)
        return None
    if not isinstance(sampling.model, str):
        _log_no_sampling_model(base_dir, "[mcp.server.sampling] model is not a string")
        return None
    switches, env_servers = _sampling_env()
    if _env_disables_mcp(switches) or not mcp_raw.get("enabled", True):
        return None
    if not sampling.enabled:
        return None
    try:
        servers = [_parse_server_from_toml(s) for s in mcp_raw.get("servers", [])]
    # AttributeError: env or headers not a table; OverflowError: int() of an infinite number
    except (ValueError, TypeError, AttributeError, OverflowError) as e:
        _log_no_sampling_model(base_dir, e)
        return None
    use = SamplingUse(
        sampling.model,
        standalone=bool(_export_enabled(server.get("enabled", False), switches)),
        agent=any(s.can_sample for s in _merge_env_servers(servers, env_servers)),
    )
    return use if use.standalone or use.agent else None


def _log_no_sampling_model(base_dir: Path, why: object) -> None:
    logger.warning("MCP config in %s can't be read (%s); the price check skips the MCP sampling model", base_dir, why)


def _parse_mcp_config(mcp_raw: dict[str, Any], pincer_vars: dict[str, str] | None = None) -> MCPConfig:
    """Parse a raw [mcp] section dict into an MCPConfig."""
    servers = [_parse_server_from_toml(s, pincer_vars) for s in mcp_raw.get("servers", [])]
    srv_raw = mcp_raw.get("server", {})
    # Parse approval_policy sub-table
    ap_raw = srv_raw.get("approval_policy", {})
    approval_policy = MCPApprovalPolicyConfig(
        read=ap_raw.get("read", "approve"),
        write=ap_raw.get("write", "deny"),
        destructive=ap_raw.get("destructive", "deny"),
        unknown=ap_raw.get("unknown", "deny"),
        default=ap_raw.get("default", "deny"),
    )
    sampling = _parse_sampling(srv_raw.get("sampling", {}))
    srv_export = MCPServerExportConfig(
        enabled=srv_raw.get("enabled", False),
        host=srv_raw.get("host", "127.0.0.1"),
        port=int(srv_raw.get("port", 18800)),
        path=srv_raw.get("path", "/mcp"),
        expose_tools=srv_raw.get("expose_tools", list(DEFAULT_EXPOSE_TOOLS)),
        approval_policy=approval_policy,
        sampling=sampling,
        webhook_url=srv_raw.get("webhook_url"),
        auth=srv_raw.get("auth"),
        approver=srv_raw.get("approver"),
    )
    return MCPConfig(
        enabled=mcp_raw.get("enabled", True),
        max_servers=int(mcp_raw.get("max_servers", 10)),
        tool_prefix=mcp_raw.get("tool_prefix", True),
        servers=servers,
        server=srv_export,
    )


def _load_env_servers(pincer_vars: dict[str, str] | None = None) -> list[MCPServerConfig]:
    """Build server configs from PINCER_MCP_SERVER_N_* env vars."""
    servers: list[MCPServerConfig] = []
    # Find all defined server indices: PINCER_MCP_SERVER_1_NAME, PINCER_MCP_SERVER_2_NAME, ...
    indices: set[str] = set()
    for key in os.environ:
        m = re.match(r"^PINCER_MCP_SERVER_(\d+)_NAME$", key, re.IGNORECASE)
        if m:
            indices.add(m.group(1))

    for idx in sorted(indices):
        prefix = f"PINCER_MCP_SERVER_{idx}_"
        name = os.environ.get(f"{prefix}NAME", "")
        if not name:
            continue
        transport_str = os.environ.get(f"{prefix}TRANSPORT", "stdio")
        try:
            transport = MCPTransport(transport_str)
        except ValueError:
            continue

        # Parse args: comma-separated
        args_str = os.environ.get(f"{prefix}ARGS", "")
        args = _interpolate_list(split_csv(args_str), pincer_vars)

        # Parse env: PINCER_MCP_SERVER_N_ENV_VARNAME=value
        env: dict[str, str] = {}
        env_prefix = f"{prefix}ENV_"
        for key, val in os.environ.items():
            if key.upper().startswith(env_prefix):
                env_key = key[len(env_prefix) :]
                env[env_key] = _interpolate_env(val, pincer_vars)

        # Approval patterns
        approval_str = os.environ.get(f"{prefix}APPROVAL", "*")
        approval = split_csv(approval_str)

        enabled_str = os.environ.get(f"{prefix}ENABLED", "true").lower()
        sandbox_str = os.environ.get(f"{prefix}SANDBOX", "true").lower()

        try:
            servers.append(
                MCPServerConfig(
                    name=name,
                    transport=transport,
                    enabled=enabled_str in _ENV_TRUE,
                    command=os.environ.get(f"{prefix}COMMAND"),
                    args=args,
                    env=env,
                    url=os.environ.get(f"{prefix}URL"),
                    headers={},
                    sandbox=sandbox_str in _ENV_TRUE,
                    sandbox_memory_mb=int(os.environ.get(f"{prefix}SANDBOX_MEMORY_MB", "0")),
                    approval_required=approval,
                    timeout=int(os.environ.get(f"{prefix}TIMEOUT", "30")),
                    startup_timeout=int(os.environ.get(f"{prefix}STARTUP_TIMEOUT", "30")),
                    max_retries=int(os.environ.get(f"{prefix}MAX_RETRIES", "2")),
                    sampling=os.environ.get(f"{prefix}SAMPLING", "false").lower() in _ENV_TRUE,
                )
            )
        except (ValueError, TypeError):
            continue

    return servers


def load_mcp_config(config_dir: Path | None = None, pincer_vars: dict[str, str] | None = None) -> MCPConfig:
    """
    Load MCP configuration from pincer.toml, pincer.local.toml, and environment variables.

    Merge order (highest priority last, so it wins):
      pincer.toml  →  pincer.local.toml  →  environment variables

    pincer.local.toml is optional. When present, its [mcp] section is merged on
    top of pincer.toml's [mcp] section before env vars are applied.
    [[mcp.servers]] entries are matched by 'name'; a local entry with the same
    name is merged into the base entry field by field, with unspecified fields
    inherited from the base entry.

    Pass pincer_vars (built from get_settings() via _pincer_config_vars) to resolve
    ${PINCER_*} placeholders in server env/args/headers from Pincer's own config.

    Call this at agent startup; invalid config raises ValueError immediately.
    """
    _load_dotenv_into_environ()
    base_dir = config_dir or Path.cwd()

    mcp_raw = _merge_sections(*_mcp_sections(base_dir))

    # Global MCP toggle
    if _env_disables_mcp():
        return MCPConfig(enabled=False)
    if mcp_raw and not mcp_raw.get("enabled", True):
        return MCPConfig(enabled=False)

    toml_cfg = _parse_mcp_config(mcp_raw, pincer_vars) if mcp_raw else None

    # Merge: TOML+local servers + env-defined servers
    toml_servers = toml_cfg.servers if toml_cfg else []
    env_servers = _load_env_servers(pincer_vars)

    merged_servers = _merge_env_servers(toml_servers, env_servers)

    max_servers = int(os.environ.get("PINCER_MCP_MAX_SERVERS", toml_cfg.max_servers if toml_cfg else 10))
    tool_prefix_env = os.environ.get("PINCER_MCP_TOOL_PREFIX", "")
    tool_prefix = (
        tool_prefix_env.lower() not in _ENV_FALSE if tool_prefix_env else (toml_cfg.tool_prefix if toml_cfg else True)
    )

    # MCP server export config (env overrides TOML)
    toml_srv = toml_cfg.server if toml_cfg else MCPServerExportConfig()
    srv_export = MCPServerExportConfig(
        enabled=_export_enabled(toml_srv.enabled),
        host=os.environ.get("PINCER_MCP_SERVER_EXPORT_HOST", toml_srv.host),
        port=int(os.environ.get("PINCER_MCP_SERVER_EXPORT_PORT", toml_srv.port)),
        path=os.environ.get("PINCER_MCP_SERVER_EXPORT_PATH", toml_srv.path),
        expose_tools=toml_srv.expose_tools,
        approval_policy=toml_srv.approval_policy,
        sampling=toml_srv.sampling,
        webhook_url=toml_srv.webhook_url,
        auth=toml_srv.auth,
        approver=toml_srv.approver,
    )

    return MCPConfig(
        enabled=True,
        max_servers=max_servers,
        tool_prefix=tool_prefix,
        servers=merged_servers,
        server=srv_export,
    )
