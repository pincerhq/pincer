"""The instance's own sender: `system.mail`.

Pincer's transactional mail (identity credentials, ops alert emails) goes
out through this mailbox. It is app scope only: no identity can read or
select it. The email tools use it only while an admin has the temporary
`tools.email.use_system_mailbox` switch on, for an identity without a
complete mailbox of its own (`pincer.tools.builtin.email_tools.system_account`).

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
    smtp_allow_insecure: bool = Field(
        default=False,
        title="Allow insecure connection (SMTP)",
        description=(
            "Not recommended. When the secure SMTP connection fails, connect without checking the "
            "certificate, or unencrypted: others on the network could read the password and mail"
        ),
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
