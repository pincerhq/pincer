"""A mailbox per identity (issue #501): the email tools use only the calling
identity's `primary` account in `tools.email`, the server fields inherit the
admin's values, and the instance's own sender (`system.mail`) is for Pincer's
transactional mail only."""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pincer.config import get_settings_relaxed
from pincer.config.runtime import APP, USER, SettingsError
from pincer.config.runtime import registry as runtime_registry
from pincer.services.identity import IdentityService
from pincer.services.mail import SystemMailSettings
from pincer.services.settings import SettingsService
from pincer.tools.builtin.email_tools import EmailAccount, EmailSettings
from pincer.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

KEY = base64.urlsafe_b64encode(os.urandom(32)).decode()
_OLD_ENV = (
    "PINCER_EMAIL_IMAP_HOST",
    "PINCER_EMAIL_IMAP_PORT",
    "PINCER_EMAIL_SMTP_HOST",
    "PINCER_EMAIL_SMTP_PORT",
    "PINCER_EMAIL_USERNAME",
    "PINCER_EMAIL_PASSWORD",
    "PINCER_EMAIL_FROM",
)


def _mail_env_names() -> set[str]:
    """Every env var the registry reads for `tools.email` and `system.mail`:
    the canonical `PINCER_TOOLS__EMAIL__*` / `PINCER_SYSTEM__MAIL__*` names and
    the old `PINCER_EMAIL_*` aliases."""
    registry = runtime_registry.get_registry()
    specs = [*registry.by_key.values(), *registry.by_pattern.values()]
    return {name for s in specs if s.key.startswith(("tools.email.", "system.mail.")) for name in s.env_names}


@pytest.fixture
def env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rebuild_runtime_registry: Callable[[], None]
) -> Iterator[pytest.MonkeyPatch]:
    """No mail env of the developer's. Set some with `env.setenv`, then call
    `rebuild()`: the registry reads the env once, when it is built."""
    monkeypatch.chdir(tmp_path)  # no .env of the developer's
    monkeypatch.setenv("PINCER_SETTINGS_ENCRYPTION_KEY", KEY)
    for var in _mail_env_names():
        monkeypatch.delenv(var, raising=False)
    get_settings_relaxed.cache_clear()
    rebuild_runtime_registry()
    yield monkeypatch
    get_settings_relaxed.cache_clear()


@pytest.fixture
def rebuild(rebuild_runtime_registry: Callable[[], None]) -> Callable[[], None]:
    return rebuild_runtime_registry


@pytest.fixture
async def db(migrated_db: str, env: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """alice and bob, on the real registry (`NAMESPACES`), with the tools'
    default database pointed here."""
    from pincer.db import engine

    env.setattr(engine, "default_database_url", lambda: migrated_db)
    identities = IdentityService(migrated_db)
    for name in ("alice", "bob"):
        await identities.create_profile(name)
    yield migrated_db


def _path_of(url: str) -> Path:
    """The file of a `sqlite+aiosqlite:///…` URL."""
    return Path(url.split("///", 1)[1])


def _account(**fields: str) -> dict[str, str]:
    return {f"accounts.primary.{name}": value for name, value in fields.items()}


async def _company_server(url: str) -> None:
    await SettingsService(url).update(
        EmailSettings, APP, {"imap_host": "imap.company.com", "smtp_host": "smtp.company.com", "smtp_port": 465}
    )


def _tools() -> ToolRegistry:
    """The real email tools, registered the way bootstrap does."""
    from pincer.tools.bootstrap import _register_email_tools

    tools = ToolRegistry()
    _register_email_tools(tools, {"builtins": 0})
    return tools


@pytest.fixture
def imap_logins() -> Iterator[list[EmailAccount]]:
    """The IMAP login replaced by one that records which account it got."""
    logins: list[EmailAccount] = []

    async def fake_client(account: EmailAccount) -> Any:
        logins.append(account)
        client = MagicMock()
        client.select = AsyncMock(return_value=("OK", [b"1"]))
        client.uid_search = AsyncMock(return_value=("OK", [b""]))
        client.logout = AsyncMock()
        return client

    with patch("pincer.tools.builtin.email_tools.tools._get_imap_client", fake_client):
        yield logins


# ── the schema ───────────────────────────────────────────────────────


def test_the_namespaces_are_registered() -> None:
    assert EmailSettings in runtime_registry.NAMESPACES
    assert SystemMailSettings in runtime_registry.NAMESPACES


def test_an_account_needs_both_servers_and_the_credentials() -> None:
    assert EmailAccount().missing() == ["imap_host", "smtp_host", "username", "password"]
    complete = EmailAccount(imap_host="i", smtp_host="s", username="u", password="p")  # type: ignore[arg-type]
    assert complete.missing() == []


def test_the_credentials_have_no_env_var() -> None:
    registry = runtime_registry.get_registry()
    for name in ("username", "password", "from_addr", "imap_host", "smtp_host"):
        assert registry.by_pattern[f"tools.email.accounts.*.{name}"].env_names == ()


# ── a mailbox per identity ───────────────────────────────────────────


async def test_each_identity_gets_its_own_account_with_the_company_server(
    db: str, imap_logins: list[EmailAccount]
) -> None:
    service = SettingsService(db)
    await _company_server(db)
    await service.update(EmailSettings, USER, _account(username="alice@company.com", password="a-pw"), user="alice")
    await service.update(
        EmailSettings,
        USER,
        _account(username="bob@home.org", password="b-pw", imap_host="imap.home.org"),
        user="bob",
    )
    tools = _tools()

    for user in ("alice", "bob"):
        result = await tools.execute("email_check", {}, context={"pincer_user_id": user})
        assert result == "No unread emails in INBOX."

    alice, bob = imap_logins
    assert (alice.username, alice.password.get_secret_value()) == ("alice@company.com", "a-pw")
    assert (alice.imap_host, alice.smtp_host, alice.smtp_port) == ("imap.company.com", "smtp.company.com", 465)
    assert (bob.username, bob.password.get_secret_value()) == ("bob@home.org", "b-pw")
    assert (bob.imap_host, bob.smtp_host) == ("imap.home.org", "smtp.company.com")


async def test_an_identity_without_a_mailbox_sees_the_tools_and_gets_not_configured(
    db: str, imap_logins: list[EmailAccount]
) -> None:
    await _company_server(db)
    await SettingsService(db).update(
        EmailSettings, USER, _account(username="alice@company.com", password="a-pw"), user="alice"
    )
    tools = _tools()

    assert {"email_check", "email_send", "email_search"} <= set(tools.list_tools())
    result = await tools.execute("email_check", {}, context={"pincer_user_id": "bob"})
    assert result == "email_check is not configured: missing username, password. Add them in Settings."
    # No identity at all (an MCP export): the credentials are user-only, so none.
    assert "missing username, password" in await tools.execute(
        "email_send", {"to": "x@y.z", "subject": "s", "body": "b"}
    )
    assert imap_logins == []


async def test_the_system_mailbox_is_never_an_identitys(
    env: pytest.MonkeyPatch, rebuild: Callable[[], None], db: str, imap_logins: list[EmailAccount]
) -> None:
    env.setenv("PINCER_EMAIL_SMTP_HOST", "smtp.pincer.internal")
    env.setenv("PINCER_EMAIL_USERNAME", "pincer@company.com")
    env.setenv("PINCER_EMAIL_PASSWORD", "system-pw")
    rebuild()
    await SettingsService(db).update(SystemMailSettings, APP, {"from_addr": "Pincer <pincer@company.com>"})

    result = await _tools().execute("email_check", {}, context={"pincer_user_id": "alice"})
    account = await SettingsService(db).get_entry(EmailAccount, "alice")
    system = await SettingsService(db).get(SystemMailSettings)

    assert result == (
        "email_check is not configured: missing imap_host, smtp_host, username, password. Add them in Settings."
    )
    assert (account.smtp_host, account.username, account.password.get_secret_value()) == ("", "", "")
    assert (system.username, system.password.get_secret_value()) == ("pincer@company.com", "system-pw")
    assert imap_logins == []


async def test_system_mail_is_not_readable_by_an_identity(db: str) -> None:
    from pincer.config.runtime import schema

    assert "system" not in schema(USER).get("properties", {})
    with pytest.raises(SettingsError):
        await SettingsService(db).update(SystemMailSettings, USER, {"username": "me"}, user="alice")


async def test_credentials_are_never_set_at_the_app_level(db: str) -> None:
    with pytest.raises(SettingsError):
        await SettingsService(db).update(EmailSettings, APP, _account(username="everyone@company.com"))


# ── env vars ─────────────────────────────────────────────────────────


async def test_the_old_imap_env_vars_set_the_server_default(
    env: pytest.MonkeyPatch, rebuild: Callable[[], None], db: str
) -> None:
    env.setenv("PINCER_EMAIL_IMAP_HOST", "imap.from-env.com")
    env.setenv("PINCER_EMAIL_IMAP_PORT", "1993")
    env.setenv("PINCER_EMAIL_USERNAME", "pincer@company.com")
    rebuild()

    account = await SettingsService(db).get_entry(EmailAccount, "alice")
    assert (account.imap_host, account.imap_port) == ("imap.from-env.com", 1993)
    assert account.username == ""  # PINCER_EMAIL_USERNAME is the system mailbox's


def test_the_old_env_names_are_not_refused_at_startup(env: pytest.MonkeyPatch, rebuild: Callable[[], None]) -> None:
    from pincer.cli.run import _refuse_broken_runtime_settings, _refuse_legacy_cache_settings

    for var in _OLD_ENV:
        env.setenv(var, "smtp.example.com" if "PORT" not in var else "587")
    rebuild()
    # Neither raises typer.Exit: no clash with a level-1 field, and the old
    # names are not "no longer read".
    _refuse_broken_runtime_settings()
    _refuse_legacy_cache_settings()


# ── the shim ─────────────────────────────────────────────────────────


def test_the_old_module_reexports_the_tools() -> None:
    from pincer.tools.builtin import email_tool, email_tools

    for name in email_tool.__all__:
        assert getattr(email_tool, name) is getattr(email_tools, name)
    assert {"email_check", "email_send", "EmailAccount"} <= set(email_tool.__all__)


# ── callers without a chat ───────────────────────────────────────────


async def test_account_for_is_the_owners_complete_mailbox(db: str) -> None:
    from pincer.tools.builtin.email_tools import account_for

    await _company_server(db)
    await SettingsService(db).update(
        EmailSettings, USER, _account(username="alice@company.com", password="a-pw"), user="alice"
    )

    alice = await account_for("alice", db)
    assert alice is not None
    assert (alice.username, alice.imap_host) == ("alice@company.com", "imap.company.com")
    assert await account_for("bob", db) is None  # no credentials
    assert await account_for("nobody", db) is None  # no profile


async def test_the_briefing_reads_the_owners_mailbox(db: str, imap_logins: list[EmailAccount]) -> None:
    from pincer.scheduler.proactive import ProactiveAgent

    await _company_server(db)
    await SettingsService(db).update(
        EmailSettings, USER, _account(username="alice@company.com", password="a-pw"), user="alice"
    )
    agent = ProactiveAgent(db_path=_path_of(db))

    assert await agent._email("alice") == "Email\nNo unread emails in INBOX.\n"
    assert [login.username for login in imap_logins] == ["alice@company.com"]
    assert await agent._email("bob") == ""  # no mailbox: the section is left out
    assert len(imap_logins) == 1


async def test_ops_alert_email_goes_through_system_mail(
    env: pytest.MonkeyPatch, rebuild: Callable[[], None], db: str
) -> None:
    from pincer.observability import alerts

    env.setenv("PINCER_EMAIL_SMTP_HOST", "smtp.pincer.internal")
    env.setenv("PINCER_EMAIL_USERNAME", "pincer@company.com")
    env.setenv("PINCER_EMAIL_PASSWORD", "system-pw")
    rebuild()
    settings = MagicMock(ops_user_id="", default_user_id="", ops_channel="", ops_alert_email="ops@company.com")

    with patch("aiosmtplib.send", new_callable=AsyncMock) as send:
        await alerts._send(settings, "*Disk full*\nmore", "critical")  # type: ignore[arg-type]

    assert send.call_args.kwargs["hostname"] == "smtp.pincer.internal"
    assert send.call_args.kwargs["username"] == "pincer@company.com"
    assert send.call_args.args[0]["To"] == "ops@company.com"


async def test_ops_alert_email_uses_the_env_when_the_database_is_down(
    env: pytest.MonkeyPatch, rebuild: Callable[[], None], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from pincer.db import engine
    from pincer.observability import alerts

    env.setenv("PINCER_EMAIL_SMTP_HOST", "smtp.pincer.internal")
    env.setenv("PINCER_EMAIL_USERNAME", "pincer@company.com")
    env.setenv("PINCER_EMAIL_PASSWORD", "system-pw")
    rebuild()
    # A database that cannot be opened: its directory does not exist.
    env.setattr(engine, "default_database_url", lambda: f"sqlite+aiosqlite:///{tmp_path}/missing/pincer.db")
    settings = MagicMock(ops_user_id="", default_user_id="", ops_channel="", ops_alert_email="ops@company.com")

    with patch("aiosmtplib.send", new_callable=AsyncMock) as send:
        await alerts._send(settings, "*Database down*", "critical")  # type: ignore[arg-type]

    assert send.call_args.kwargs["hostname"] == "smtp.pincer.internal"
    assert "using the env values only" in caplog.text


async def test_no_ops_alert_email_without_system_mail(db: str, caplog: pytest.LogCaptureFixture) -> None:
    from pincer.observability import alerts

    settings = MagicMock(ops_user_id="", default_user_id="", ops_channel="", ops_alert_email="ops@company.com")
    with patch("aiosmtplib.send", new_callable=AsyncMock) as send:
        await alerts._send(settings, "*Disk full*", "critical")  # type: ignore[arg-type]

    send.assert_not_awaited()
    assert "system mail is not configured" in caplog.text
    assert "OPS ALERT UNDELIVERED" in caplog.text


# ── the temporary system-mailbox fallback (issue #504) ──────────────


def _system_mailbox_env(env: pytest.MonkeyPatch, rebuild: Callable[[], None]) -> None:
    """The pre-#501 shared mailbox: `PINCER_EMAIL_*`."""
    env.setenv("PINCER_EMAIL_IMAP_HOST", "imap.pincer.internal")
    env.setenv("PINCER_EMAIL_SMTP_HOST", "smtp.pincer.internal")
    env.setenv("PINCER_EMAIL_USERNAME", "pincer@company.com")
    env.setenv("PINCER_EMAIL_PASSWORD", "system-pw")
    rebuild()


async def _set_use_system_mailbox(url: str, on: bool) -> None:
    await SettingsService(url).update(EmailSettings, APP, {"use_system_mailbox": on})


@pytest.fixture(autouse=True)
def fresh_system_mailbox_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """The switch's warning is logged once per process: give each test a fresh process's state."""
    from pincer.core.log_once import LogOncePerKey
    from pincer.tools.builtin.email_tools import tools

    monkeypatch.setattr(tools, "_SYSTEM_MAILBOX_ON_LOG", LogOncePerKey(tools.logger))


def test_the_switch_is_off_by_default_and_has_an_env_var() -> None:
    assert EmailSettings().use_system_mailbox is False
    spec = runtime_registry.get_registry().by_key["tools.email.use_system_mailbox"]
    assert spec.env_names == ("PINCER_TOOLS__EMAIL__USE_SYSTEM_MAILBOX",)


async def test_an_identity_cannot_turn_the_switch_on(db: str) -> None:
    with pytest.raises(SettingsError):
        await SettingsService(db).update(EmailSettings, USER, {"use_system_mailbox": True}, user="alice")


async def test_the_switch_from_the_env(env: pytest.MonkeyPatch, rebuild: Callable[[], None], db: str) -> None:
    from pincer.tools.builtin.email_tools import system_account

    _system_mailbox_env(env, rebuild)
    assert await system_account(pincer_user_id="alice", url=db) is None
    env.setenv("PINCER_TOOLS__EMAIL__USE_SYSTEM_MAILBOX", "true")
    rebuild()
    account = await system_account(pincer_user_id="alice", url=db)
    assert account is not None
    assert (account.imap_host, account.smtp_host, account.username) == (
        "imap.pincer.internal",
        "smtp.pincer.internal",
        "pincer@company.com",
    )


async def test_system_account_is_none_while_the_system_mailbox_is_incomplete(db: str) -> None:
    from pincer.tools.builtin.email_tools import system_account

    await _set_use_system_mailbox(db, True)
    assert await system_account(pincer_user_id="alice", url=db) is None


async def test_with_the_switch_on_an_identity_without_a_mailbox_uses_the_system_one(
    env: pytest.MonkeyPatch,
    rebuild: Callable[[], None],
    db: str,
    imap_logins: list[EmailAccount],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _system_mailbox_env(env, rebuild)
    await _company_server(db)  # alice's own account is complete with it
    await SettingsService(db).update(
        EmailSettings, USER, _account(username="alice@company.com", password="a-pw"), user="alice"
    )
    tools = _tools()

    # Off: #501's behaviour, naming bob's own missing fields.
    not_configured = "email_check is not configured: missing username, password. Add them in Settings."
    assert await tools.execute("email_check", {}, context={"pincer_user_id": "bob"}) == not_configured
    assert imap_logins == []

    # On, without a restart: bob gets the system mailbox, alice keeps her own.
    await _set_use_system_mailbox(db, True)
    for user in ("alice", "bob"):
        result = await tools.execute("email_check", {}, context={"pincer_user_id": user})
        assert result == "No unread emails in INBOX."
    alice, bob = imap_logins
    assert alice.username == "alice@company.com"
    assert (bob.imap_host, bob.smtp_host, bob.username, bob.password.get_secret_value()) == (
        "imap.company.com",  # the app's IMAP server
        "smtp.pincer.internal",  # system.mail's SMTP
        "pincer@company.com",
        "system-pw",
    )
    assert "use_system_mailbox is on" in caplog.text

    # Off again.
    await _set_use_system_mailbox(db, False)
    assert await tools.execute("email_check", {}, context={"pincer_user_id": "bob"}) == not_configured
    assert len(imap_logins) == 2


async def test_a_partial_own_mailbox_is_replaced_whole(
    env: pytest.MonkeyPatch, rebuild: Callable[[], None], db: str
) -> None:
    from pincer.tools.builtin.email_tools import account_for

    _system_mailbox_env(env, rebuild)
    await _set_use_system_mailbox(db, True)
    await SettingsService(db).update(EmailSettings, USER, _account(username="bob@home.org"), user="bob")

    bob = await account_for("bob", db)
    assert bob is not None
    assert (bob.username, bob.password.get_secret_value()) == ("pincer@company.com", "system-pw")


async def test_the_briefing_uses_the_system_mailbox_with_the_switch_on(
    env: pytest.MonkeyPatch, rebuild: Callable[[], None], db: str, imap_logins: list[EmailAccount]
) -> None:
    from pincer.scheduler.proactive import ProactiveAgent

    _system_mailbox_env(env, rebuild)
    agent = ProactiveAgent(db_path=_path_of(db))
    assert await agent._email("bob") == ""

    await _set_use_system_mailbox(db, True)
    assert await agent._email("bob") == "Email\nNo unread emails in INBOX.\n"
    assert [login.username for login in imap_logins] == ["pincer@company.com"]


async def test_a_call_without_an_identity_never_gets_the_system_mailbox(
    env: pytest.MonkeyPatch, rebuild: Callable[[], None], db: str, imap_logins: list[EmailAccount]
) -> None:
    from pincer.tools.builtin.email_tools import system_account

    _system_mailbox_env(env, rebuild)
    await _set_use_system_mailbox(db, True)

    result = await _tools().execute("email_check", {})  # an MCP export: no pincer_user_id
    assert result == "email_check is not configured: missing smtp_host, username, password. Add them in Settings."
    assert await system_account(pincer_user_id=None, url=db) is None
    assert imap_logins == []


async def test_the_user_view_does_not_offer_the_switch(db: str) -> None:
    from pincer.config.runtime import schema

    await _set_use_system_mailbox(db, True)
    view = await SettingsService(db).view(EmailSettings, user="alice")
    assert "use_system_mailbox" not in view["values"]
    email_schema = schema(USER)["properties"]["tools"]["properties"]["email"]
    assert "use_system_mailbox" not in email_schema.get("properties", {})
    assert "use_system_mailbox" not in email_schema.get("description", "")


async def test_the_email_trigger_uses_the_system_mailbox_with_the_switch_on(
    env: pytest.MonkeyPatch, rebuild: Callable[[], None], db: str, imap_logins: list[EmailAccount]
) -> None:
    from pincer.scheduler.triggers import EventTriggerManager

    _system_mailbox_env(env, rebuild)
    manager = EventTriggerManager(db_path=_path_of(db), router=AsyncMock())
    await manager.ensure_table()
    owner = MagicMock(default_user_id="bob")

    with patch("pincer.scheduler.triggers.get_settings", return_value=owner):
        await manager._check_new_emails()
        assert imap_logins == []  # off: bob has no mailbox, nothing is checked

        await _set_use_system_mailbox(db, True)
        await manager._check_new_emails()

    assert [login.username for login in imap_logins] == ["pincer@company.com"]
    assert manager._seen_mailbox == ("bob", "imap.pincer.internal", 993, "pincer@company.com")


async def test_pincer_run_warns_at_startup_while_the_switch_is_on(db: str, caplog: pytest.LogCaptureFixture) -> None:
    from pincer.cli.run import _warn_if_system_mailbox_on

    settings = MagicMock(db_path=_path_of(db))
    await _warn_if_system_mailbox_on(settings)
    assert "use_system_mailbox is on" not in caplog.text

    await _set_use_system_mailbox(db, True)
    await _warn_if_system_mailbox_on(settings)
    assert "use_system_mailbox is on" in caplog.text


@pytest.mark.parametrize("caller", ["slack:U999", "carol"])
async def test_a_guest_or_a_deactivated_identity_never_gets_the_system_mailbox(
    env: pytest.MonkeyPatch, rebuild: Callable[[], None], db: str, imap_logins: list[EmailAccount], caller: str
) -> None:
    """A guest under the identity roster gate reaches the tools as a
    channel-scoped stand-in id with no profile; a deactivated identity
    keeps its profile but is not active."""
    from pincer.tools.builtin.email_tools import account_for

    _system_mailbox_env(env, rebuild)
    await _set_use_system_mailbox(db, True)
    identities = IdentityService(db)
    await identities.create_profile("carol")
    await identities.set_active("carol", False)

    result = await _tools().execute("email_check", {}, context={"pincer_user_id": caller})
    assert result.startswith("email_check is not configured: missing")
    assert await account_for(caller, db) is None
    assert imap_logins == []


async def test_turning_the_switch_on_again_warns_again_without_a_call_in_between(
    env: pytest.MonkeyPatch, rebuild: Callable[[], None], db: str, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from pincer.tools.builtin.email_tools import account_for

    _system_mailbox_env(env, rebuild)

    def warnings() -> int:
        return sum(
            1 for r in caplog.records if r.levelno == logging.WARNING and "use_system_mailbox is on" in r.getMessage()
        )

    await _set_use_system_mailbox(db, True)
    assert await account_for("bob", db) is not None
    assert await account_for("bob", db) is not None
    assert warnings() == 1  # once while it stays on

    # Off and on again with no email call in between.
    await _set_use_system_mailbox(db, False)
    await _set_use_system_mailbox(db, True)
    assert await account_for("bob", db) is not None
    assert warnings() == 2


# ── "Allow insecure connection" (issue #516) ─────────────────────────


async def test_allow_insecure_is_off_and_a_user_can_override_the_admin_both_ways(db: str) -> None:
    service = SettingsService(db)

    async def of(user: str) -> tuple[bool, bool]:
        account = await service.get_entry(EmailAccount, user)
        return account.imap_allow_insecure, account.smtp_allow_insecure

    assert await of("alice") == (False, False)
    assert SystemMailSettings().smtp_allow_insecure is False

    await service.update(EmailSettings, APP, {"imap_allow_insecure": True})
    assert await of("alice") == (True, False)
    await service.update(
        EmailSettings,
        USER,
        {"accounts.primary.imap_allow_insecure": False, "accounts.primary.smtp_allow_insecure": True},
        user="alice",
    )
    assert await of("alice") == (False, True)
    assert await of("bob") == (True, False)


async def test_the_system_mailbox_keeps_its_own_allow_insecure(
    env: pytest.MonkeyPatch, rebuild: Callable[[], None], db: str
) -> None:
    from pincer.tools.builtin.email_tools import system_account

    env.setenv("PINCER_TOOLS__EMAIL__SMTP_ALLOW_INSECURE", "true")  # the company server's, not the system mailbox's
    _system_mailbox_env(env, rebuild)
    await _set_use_system_mailbox(db, True)
    account = await system_account(pincer_user_id="alice", url=db)
    assert account is not None
    assert (account.imap_allow_insecure, account.smtp_allow_insecure) == (False, False)

    await SettingsService(db).update(EmailSettings, APP, {"imap_allow_insecure": True})
    await SettingsService(db).update(SystemMailSettings, APP, {"smtp_allow_insecure": True})
    account = await system_account(pincer_user_id="alice", url=db)
    assert account is not None
    assert (account.imap_allow_insecure, account.smtp_allow_insecure) == (True, True)
