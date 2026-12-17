"""The instance's own sender: `system.mail`.

Pincer's transactional mail (identity credentials, ops alert emails) goes
out through this mailbox. It is app scope only: no identity can read or
select it, and the email tools never use it, not even as a fallback.

Schema only (see docs/core-components/settings.md, "Package layout").
"""

from __future__ import annotations

from pydantic import AliasChoices, Field, SecretStr

from pincer.config.runtime import APP, RuntimeSettings

#: The fields SMTP sending needs.
SMTP_FIELDS = ("smtp_host", "username", "password")


class SystemMailSettings(RuntimeSettings, namespace="system.mail", scopes={APP}):
    """The SMTP account Pincer sends its own mail from. Every field allows
    the app scope only, so each has an env var; the old `PINCER_EMAIL_*`
    names are its aliases."""

    smtp_host: str = Field(
        default="",
        validation_alias=AliasChoices("smtp_host", "PINCER_EMAIL_SMTP_HOST"),
        description="SMTP server host",
    )
    smtp_port: int = Field(
        default=587,
        ge=1,
        le=65535,
        validation_alias=AliasChoices("smtp_port", "PINCER_EMAIL_SMTP_PORT"),
        description="SMTP port (587=STARTTLS, 465=TLS)",
    )
    username: str = Field(
        default="",
        validation_alias=AliasChoices("username", "PINCER_EMAIL_USERNAME"),
        description="SMTP username",
    )
    password: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("password", "PINCER_EMAIL_PASSWORD"),
        description="SMTP password",
    )
    from_addr: str = Field(
        default="",
        validation_alias=AliasChoices("from_addr", "PINCER_EMAIL_FROM"),
        description="Sender address (default: the username)",
    )

    def missing(self) -> list[str]:
        return self.unset(*SMTP_FIELDS)
