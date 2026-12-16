from __future__ import annotations

import base64
import binascii

from pydantic import BaseModel, Field, SecretStr, field_validator


class APISettings(BaseModel):
    # ── Dashboard ─────────────────────────────────────────
    dashboard_host: str = Field(default="127.0.0.1", description="API server bind host")
    dashboard_port: int = Field(default=8080, ge=1, le=65535, description="API server port")
    dashboard_url: str = Field(default="", description="Dashboard CORS origin URL")
    dashboard_dist: str = Field(default="", description="Dashboard dist path override (Docker)")
    web_chat_url: str = Field(default="", description="Web chat CORS origin URL")
    cors_extra_origins: str = Field(
        default="",
        description="Comma-separated additional CORS origins (production: real hostnames only)",
    )

    # ── Webhooks ──────────────────────────────────────────
    webhook_port: int = Field(default=8765, description="Webhook listener port")
    webhook_secret: SecretStr = Field(default=SecretStr(""), description="Webhook HMAC secret")

    # ── Telemetry ─────────────────────────────────────────
    # One provider at most; `pincer.observability.telemetry` validates the pair.
    telemetry_uptrace_dsn: SecretStr | None = Field(
        default=None,
        description="Uptrace DSN, https://<token>@api.uptrace.dev?grpc=4317 (unset = no Uptrace export)",
    )
    telemetry_posthog_dsn: SecretStr | None = Field(
        default=None,
        description="PostHog DSN, https://<phc_api_key>@us.i.posthog.com or eu.i.posthog.com "
        "(unset = no PostHog export)",
    )

    # ── Security ──────────────────────────────────────────
    audit_disabled: bool = Field(default=False, description="Disable audit logging")
    rate_messages_per_min: int = Field(default=30, ge=1, description="Per-user message rate limit")
    rate_tools_per_min: int = Field(default=20, ge=1, description="Per-user tool call rate limit")
    max_concurrent_llm: int = Field(default=5, ge=1, description="Max concurrent LLM requests")
    # HTTP API request limits (`pincer.api.rate_limits`), stored in PINCER_CACHE_BACKEND_URL.
    rate_api_disabled: bool = Field(default=False, description="Disable HTTP API rate limiting")
    rate_api_ip_per_min: int = Field(
        default=3000,
        ge=1,
        description="Per-IP ceiling on all API requests, checked before auth. A flood backstop, not a "
        "per-user quota: keep it well above what every user behind one shared (NAT) IP sends together",
    )
    rate_api_user_per_min: int = Field(
        default=300, ge=1, description="Per-user limit on authenticated API requests, checked after auth"
    )
    rate_api_anon_per_min: int = Field(
        default=120,
        ge=1,
        description="Per-IP limit on API requests without an identity (public paths such as login), checked after auth",
    )
    debug: bool = Field(default=False, description="Enable debug mode")
    environment: str = Field(
        default="development",
        description="Deployment environment: development | staging | production. "
        "'production' drops the localhost CORS origins and hardens auth (Sprint 8, T8.2).",
    )
    auth_disabled: bool = Field(
        default=False,
        description="Serve /api/* without authentication. Local development and tests only: "
        "`pincer doctor` reports it CRITICAL in production.",
    )
    jwt_secret: SecretStr = Field(
        default=SecretStr(""),
        description="HS256 secret for dashboard session tokens (min 32 chars). "
        "Empty = a secret generated once into <data_dir>/jwt_secret.",
    )
    settings_encryption_key: SecretStr = Field(
        default=SecretStr(""),
        description="Key that encrypts the secret runtime settings stored in pincer_settings: "
        "32 random bytes, urlsafe base64 ("
        "`python -c 'import os,base64;print(base64.urlsafe_b64encode(os.urandom(32)).decode())'`). "
        "Empty = secret settings cannot be saved.",
    )
    jwt_access_ttl_seconds: int = Field(default=1800, ge=60, description="Access token lifetime")
    jwt_refresh_ttl_seconds: int = Field(default=604800, ge=300, description="Refresh token lifetime")
    auth_max_failures: int = Field(
        default=10,
        ge=1,
        description="Failed API auth attempts from one IP before it is locked out (T8.2 brute-force guard)",
    )
    auth_lockout_seconds: int = Field(
        default=300,
        ge=1,
        description="Base lockout window after auth_max_failures; doubles on each further failure (max 1h)",
    )
    tool_approval: str = Field(
        default="auto",
        description="Tool approval mode: auto | manual | allowlist",
    )
    skill_sandbox_disabled: bool = Field(default=False, description="Disable skill sandbox")

    @field_validator("jwt_secret")
    @classmethod
    def _jwt_secret_is_long_enough(cls, value: SecretStr) -> SecretStr:
        # Refused at startup rather than on the first request that needs it.
        secret = value.get_secret_value()
        if secret and len(secret) < 32:
            raise ValueError("PINCER_JWT_SECRET must be at least 32 characters")
        return value

    @field_validator("settings_encryption_key")
    @classmethod
    def _settings_key_is_32_bytes(cls, value: SecretStr) -> SecretStr:
        # Refused at startup rather than when the first secret setting is saved.
        key = value.get_secret_value()
        if not key:
            return value
        try:
            raw = base64.urlsafe_b64decode(key.encode())
        except (ValueError, binascii.Error) as e:
            raise ValueError("PINCER_SETTINGS_ENCRYPTION_KEY must be urlsafe base64") from e
        if len(raw) != 32:
            raise ValueError("PINCER_SETTINGS_ENCRYPTION_KEY must decode to 32 bytes")
        return value
