"""The settings of the email tools: each identity's own mailbox.

Schema only: this module imports nothing from the tools or their IMAP and
SMTP libraries (see docs/core-components/settings.md, "Package layout").
"""

from __future__ import annotations

from typing import Annotated

from pydantic import AliasChoices, Field, SecretStr

from pincer.config.runtime import APP, USER, Collection, RuntimeEntry, RuntimeSettings

#: The fields an account needs, after the server fields fall back to the
#: namespace's, before the tools can use it.
ACCOUNT_FIELDS = ("imap_host", "smtp_host", "username", "password")


class EmailAccount(RuntimeEntry, scopes={USER}):
    """One identity's mailbox. The server fields fall back to the namespace's
    (the company mail server an admin sets); the credentials never do."""

    imap_host: str = Field(default="", description="IMAP server host (default: the server an admin set)")
    imap_port: int = Field(default=993, ge=1, le=65535, description="IMAP server port (implicit TLS)")
    imap_allow_insecure: bool = Field(
        default=False,
        title="Allow insecure connection (IMAP)",
        description=(
            "Not recommended. When the secure IMAP connection fails, connect without checking the "
            "certificate, or unencrypted: others on the network could read the password and mail "
            "(default: the value an admin set)"
        ),
    )
    smtp_host: str = Field(default="", description="SMTP server host (default: the server an admin set)")
    smtp_port: int = Field(default=587, ge=1, le=65535, description="SMTP port (587=STARTTLS, 465=TLS)")
    smtp_allow_insecure: bool = Field(
        default=False,
        title="Allow insecure connection (SMTP)",
        description=(
            "Not recommended. When the secure SMTP connection fails, connect without checking the "
            "certificate, or unencrypted: others on the network could read the password and mail "
            "(default: the value an admin set)"
        ),
    )
    username: str = Field(default="", description="Mailbox username")
    password: SecretStr = Field(default=SecretStr(""), description="Mailbox password or app password")
    from_addr: str = Field(default="", description="Sender address (default: the username)")

    def missing(self) -> list[str]:
        return self.unset(*ACCOUNT_FIELDS)


class EmailSettings(RuntimeSettings, namespace="tools.email", scopes={APP}):
    """The company mail server, set once by an admin and inherited by every
    account, and the accounts themselves (one per identity for now)."""

    imap_host: str = Field(
        default="",
        validation_alias=AliasChoices("imap_host", "PINCER_EMAIL_IMAP_HOST"),
        description="IMAP server host every account uses unless it sets its own",
    )
    imap_port: int = Field(
        default=993,
        ge=1,
        le=65535,
        validation_alias=AliasChoices("imap_port", "PINCER_EMAIL_IMAP_PORT"),
        description="IMAP server port every account uses unless it sets its own",
    )
    imap_allow_insecure: bool = Field(
        default=False,
        title="Allow insecure connection (IMAP)",
        description=(
            "Not recommended. When the secure IMAP connection fails, connect without checking the "
            "certificate, or unencrypted: others on the network could read the password and mail. "
            "Every account uses this unless it sets its own"
        ),
    )
    smtp_host: str = Field(default="", description="SMTP server host every account uses unless it sets its own")
    smtp_port: int = Field(
        default=587, ge=1, le=65535, description="SMTP port every account uses unless it sets its own"
    )
    smtp_allow_insecure: bool = Field(
        default=False,
        title="Allow insecure connection (SMTP)",
        description=(
            "Not recommended. When the secure SMTP connection fails, connect without checking the "
            "certificate, or unencrypted: others on the network could read the password and mail. "
            "Every account uses this unless it sets its own"
        ),
    )
    # Temporary (issue #504): an identity whose own account is incomplete uses
    # the system mailbox (`pincer.tools.builtin.email_tools.tools.system_account`).
    # Described here, not in the docstring: that is the namespace's description
    # in the user schema, and identities never see this app-only switch.
    use_system_mailbox: bool = Field(
        default=False,
        description=(
            "Temporary, for the migration to a mailbox per identity: an identity without a complete "
            "mailbox of its own uses the system mailbox (system.mail, with this namespace's IMAP server)"
        ),
    )
    accounts: Annotated[dict[str, EmailAccount], Collection(ids={"primary"}, max_entries=1)] = Field(
        default_factory=dict, description="The identity's mailboxes; one, `primary`, for now"
    )
