"""`pincer identity` — create identities and give them credentials (issue #228)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from argon2 import PasswordHasher
from rich.console import Console
from typer.testing import CliRunner

from pincer.cli import _credential_delivery as delivery
from pincer.cli import identity as identity_cli
from pincer.cli._credential_delivery import UNDELIVERED_EXIT
from pincer.cli.main import app
from pincer.config import get_settings_relaxed
from pincer.db.engine import dispose_engines, get_database_url
from pincer.security import credentials
from pincer.services import mail
from pincer.services.auth import build_auth_service
from pincer.services.identity import IdentityService

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

runner = CliRunner()

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def _scratch_install(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rebuild_runtime_registry: Callable[[], None]):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PINCER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PINCER_JWT_SECRET", "j" * 48)
    monkeypatch.setattr(credentials, "_hasher", PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))
    # A fixed size, so rich neither wraps messages nor truncates table cells, whatever the worker's terminal state.
    # Both dimensions are needed: with only a width, rich still falls back to 80 columns on a dumb terminal.
    console = Console(width=200, height=50)
    monkeypatch.setattr(identity_cli, "console", console)
    monkeypatch.setattr(delivery, "console", console)
    # No mail unless a test asks for the mailbox: whatever the developer's env configures is never used.
    for var in map(mail.smtp_env, mail.SMTP_FIELDS):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(mail, "outgoing_mail", lambda settings: None)
    # `system.mail` reads its env vars when the registry is built: rebuild it
    # without the developer's.
    rebuild_runtime_registry()
    get_settings_relaxed.cache_clear()
    yield
    get_settings_relaxed.cache_clear()


class Mailbox(list[tuple[str, str, str]]):
    """The (to, subject, body) of every email the CLI sent."""

    def secret(self, label: str) -> str:
        """The `<label>: <secret>` line of the last email."""
        return _shown(self[-1][2], label)


@pytest.fixture
def mailbox(monkeypatch: pytest.MonkeyPatch) -> Mailbox:
    sent = Mailbox()

    async def send(to: str, subject: str, body: str) -> None:
        sent.append((to, subject, body))

    monkeypatch.setattr(mail, "outgoing_mail", lambda settings: mail.MailTransport("SMTP", send))
    return sent


def _run(*args: str, input: str | None = "n\n"):
    """Run `pincer identity ...`; by default it answers no when asked to show a secret in the console."""
    return runner.invoke(app, ["identity", *args], input=input)


def _shown(output: str, label: str) -> str:
    """The secret printed as `<label>: <secret>`."""
    return next(line.split(": ", 1)[1] for line in output.splitlines() if line.startswith(f"{label}: "))


async def _login(name: str, password: str):
    try:
        return await build_auth_service().login(name, password)
    finally:
        await dispose_engines()


def test_create_with_a_password_then_sign_in(tmp_path: Path, mailbox: Mailbox) -> None:
    created = _run("create", "tamias", PASSWORD, "--email", "tamias@example.com", "--display-name", "Tamias")
    assert created.exit_code == 0, created.output
    assert "Created identity 'tamias'" in created.output
    assert "emailed to tamias@example.com via SMTP" in created.output
    assert PASSWORD not in created.output
    assert "set-password" not in created.output  # nothing left to do
    to, _subject, body = mailbox[0]
    assert to == "tamias@example.com"
    assert "Username: tamias" in body
    assert mailbox.secret("Password") == PASSWORD

    import asyncio

    assert asyncio.run(_login("tamias", PASSWORD)).pincer_user_id == "tamias"
    assert asyncio.run(_login("tamias@example.com", PASSWORD)).pincer_user_id == "tamias"


def test_create_generates_a_password_when_it_is_omitted(mailbox: Mailbox) -> None:
    import asyncio

    result = _run("create", "tamias", "--email", "tamias@example.com")
    assert result.exit_code == 0, result.output
    password = mailbox.secret("Password")
    assert len(password) >= credentials.MIN_PASSWORD_LENGTH
    assert password not in result.output
    assert asyncio.run(_login("tamias", password)).pincer_user_id == "tamias"

    assert _run("create", "other", "--email", "other@example.com").exit_code == 0
    assert mailbox.secret("Password") != password


def test_without_an_email_the_secret_is_shown_only_when_asked() -> None:
    import asyncio

    declined = _run("create", "tamias")
    assert declined.exit_code == UNDELIVERED_EXIT, declined.output
    assert "has no email" in declined.output
    assert "Password: " not in declined.output
    assert "neither emailed nor shown" in declined.stderr
    assert "pincer identity set-password tamias" in declined.stderr
    assert "tamias" in _run("list").output  # declining keeps the identity

    shown = _run("create", "other", input="y\n")
    assert shown.exit_code == 0, shown.output
    assert "Username: other" in shown.output
    assert "not shown again" in shown.output
    assert asyncio.run(_login("other", _shown(shown.output, "Password"))).pincer_user_id == "other"


def test_enter_alone_does_not_show_the_secret() -> None:
    result = _run("create", "widget", "--api-key", input="\n")
    assert result.exit_code == UNDELIVERED_EXIT, result.output
    assert "Show the username and API key in the console? [y/N]" in result.output
    assert "pnc_" not in result.stdout
    assert "pincer identity api-key widget --force" in result.stderr


def test_without_a_terminal_nothing_is_shown_and_the_exit_code_says_so() -> None:
    """A script has nobody to answer the prompt: the identity is made, nothing is shown, and the exit code tells."""
    created = _run("create", "widget", "--api-key", input=None)
    assert created.exit_code == UNDELIVERED_EXIT, created.output
    assert "No answer, so nothing is shown" in created.output
    assert "pnc_" not in created.stdout
    assert "To issue another, run: pincer identity api-key widget --force" in created.stderr
    assert "widget" in _run("list").output

    reset = _run("set-password", "widget", input=None)
    assert reset.exit_code == UNDELIVERED_EXIT, reset.output
    assert "Password: " not in reset.stdout


def test_a_password_the_admin_typed_is_not_offered_back() -> None:
    """The admin knows it: no prompt, no "not shown", and the command succeeds."""
    created = _run("create", "tamias", PASSWORD, input=None)
    assert created.exit_code == 0, created.output
    assert "Show the username" not in created.output
    assert "Pass the password you set on to 'tamias' yourself" in created.output
    assert PASSWORD not in created.output

    reset = _run("set-password", "tamias", PASSWORD, input=None)
    assert reset.exit_code == 0, reset.output
    assert "Show the username" not in reset.output


def test_without_mail_configured_the_secret_is_offered_in_the_console() -> None:
    result = _run("create", "tamias", "--email", "tamias@example.com", input="y\n")
    assert result.exit_code == 0, result.output
    assert "No mail is configured" in result.output
    assert _shown(result.output, "Username") == "tamias"


def test_a_failed_send_falls_back_to_the_console(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(to: str, subject: str, body: str) -> None:
        raise ConnectionError("(550, 'bad [smtp.example.com]')")

    monkeypatch.setattr(mail, "outgoing_mail", lambda settings: mail.MailTransport("SMTP", broken))
    result = _run("create", "tamias", "--email", "tamias@example.com", input="y\n")
    assert result.exit_code == 0, result.output
    assert (
        "Could not email the credentials to tamias@example.com via SMTP: (550, 'bad [smtp.example.com]')"
        in result.output
    )
    assert len(_shown(result.output, "Password")) >= credentials.MIN_PASSWORD_LENGTH

    declined = _run("set-password", "tamias")
    assert declined.exit_code == UNDELIVERED_EXIT, declined.output
    assert "Password: " not in declined.stdout
    assert "To issue another, run: pincer identity set-password tamias" in declined.stderr


@pytest.mark.parametrize("bad", ["a@x.com,evil@y.com", "Alice <a@x.com>", "a@x.com evil@y.com", "not-an-email"])
def test_an_email_must_be_one_bare_address(bad: str) -> None:
    """Credentials go to it: a list would send a new password to several people."""
    created = _run("create", "carol", PASSWORD, "--email", bad)
    assert created.exit_code == 1
    assert "is not a single email address" in created.output
    assert "carol" not in _run("list").output

    _run("create", "dave", PASSWORD)
    updated = _run("set", "dave", "--email", bad)
    assert updated.exit_code == 1
    assert "is not a single email address" in updated.output


def test_create_with_an_api_key_prints_a_key_that_works() -> None:
    import asyncio

    created = _run("create", "widget", "--api-key", input="y\n")
    assert created.exit_code == 0, created.output
    key = _shown(created.output, "API key")
    assert key.startswith("pnc_")
    assert "not shown again" in created.output

    async def who() -> tuple[str, str]:
        try:
            identity = await build_auth_service().authenticate_bearer(key)
            return identity.pincer_user_id, identity.method
        finally:
            await dispose_engines()

    assert asyncio.run(who()) == ("widget", "api_key")
    listed = _run("list").output
    assert key not in listed
    assert key[-4:] in listed


def test_create_makes_nothing_when_the_credential_is_refused() -> None:
    """Profile and credential are one step: a profile left behind without
    one would be an identity that exists until the next restart."""
    weak = _run("create", "tamias", "short")
    assert weak.exit_code == 1
    assert "at least 8 characters" in weak.output

    both = _run("create", "tamias", PASSWORD, "--api-key")
    assert both.exit_code == 1
    assert "Give one of a password, --api-key or --no-password" in both.output

    assert "No identities" in _run("list").output


def test_a_broken_settings_schema_stops_before_any_credential_changes(
    monkeypatch: pytest.MonkeyPatch, rebuild_runtime_registry: Callable[[], None]
) -> None:
    """Mailing a new credential reads `system.mail`: with a schema that cannot
    be built, the command stops before saving one it could not deliver."""
    monkeypatch.setenv("PINCER_EMAIL_IMAP_PORT", "not-a-port")
    rebuild_runtime_registry()

    result = _run("create", "tamias", PASSWORD, "--email", "tamias@example.com")
    assert result.exit_code == 1
    assert "Configuration error" in result.output
    assert "PINCER_EMAIL_IMAP_PORT" in result.output

    monkeypatch.delenv("PINCER_EMAIL_IMAP_PORT")
    rebuild_runtime_registry()
    assert "No identities" in _run("list").output


def test_a_created_identity_survives_the_startup_pruning(tmp_path: Path) -> None:
    """`create` makes a CLI identity, which no sync of the TOML prunes."""
    import asyncio

    assert _run("create", "tamias", PASSWORD).exit_code == 0
    assert _run("create", "widget", "--api-key", input="y\n").exit_code == 0

    async def restart() -> list[str]:
        try:
            identities = IdentityService(get_database_url(tmp_path / "pincer.db"))
            await identities.prune(set())
            return sorted(row["pincer_user_id"] for row in await identities.list_profiles())
        finally:
            await dispose_engines()

    assert asyncio.run(restart()) == ["tamias", "widget"]
    assert asyncio.run(_login("tamias", PASSWORD)).pincer_user_id == "tamias"


def test_a_config_identity_that_can_sign_in_survives_the_startup_pruning(tmp_path: Path) -> None:
    """Config identities without a channel are swept at every sync start —
    except the ones that hold a password or an API key."""
    import asyncio

    async def restart() -> list[str]:
        try:
            identities = IdentityService(get_database_url(tmp_path / "pincer.db"))
            auth = build_auth_service()
            for name in ("with_password", "with_key", "bare"):
                await identities.create_profile(name, source="config")
            await auth.set_password("with_password", PASSWORD)
            await auth.generate_api_key("with_key")
            await identities.create_identity("mapped", channel="telegram", channel_user_id="1")
            await identities.prune({("telegram", "1")})
            return sorted(row["pincer_user_id"] for row in await identities.list_profiles())
        finally:
            await dispose_engines()

    _run("list")  # brings the database to head
    assert asyncio.run(restart()) == ["mapped", "with_key", "with_password"]
    assert asyncio.run(_login("with_password", PASSWORD)).pincer_user_id == "with_password"


def test_set_password_generates_one_when_omitted_and_emails_it(mailbox: Mailbox) -> None:
    _run("create", "tamias", PASSWORD, "--email", "tamias@example.com")

    result = _run("set-password", "tamias")
    assert result.exit_code == 0, result.output
    new_password = mailbox.secret("Password")
    assert new_password != PASSWORD
    assert new_password not in result.output
    assert mailbox[-1][0] == "tamias@example.com"

    import asyncio

    from pincer.services.auth import InvalidCredentialsError

    assert asyncio.run(_login("tamias", new_password)).pincer_user_id == "tamias"
    with pytest.raises(InvalidCredentialsError):
        asyncio.run(_login("tamias", PASSWORD))


def test_set_password_refuses_an_unknown_identity_and_a_weak_password() -> None:
    unknown = _run("set-password", "ghost", PASSWORD)
    assert unknown.exit_code == 1
    assert "No identity named 'ghost'" in unknown.output

    _run("create", "tamias", PASSWORD)
    weak = _run("set-password", "tamias", "short")
    assert weak.exit_code == 1
    assert "at least 8 characters" in weak.output


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("me", "reserved"),
        ("ME", "reserved"),
        ("usr_abc", "reserved for auto-generated"),
        ("john-doe", "letters, digits and underscores"),
        ("john@example.com", "letters, digits and underscores"),
    ],
)
def test_create_refuses_names_that_cannot_be_identities(name: str, message: str) -> None:
    result = _run("create", name)
    assert result.exit_code == 1
    assert message in result.output


def test_create_refuses_a_duplicate_and_a_bad_email() -> None:
    assert _run("create", "tamias", PASSWORD).exit_code == 0
    duplicate = _run("create", "tamias", PASSWORD)
    assert duplicate.exit_code == 1
    assert "already exists" in duplicate.output

    bad_email = _run("create", "other", PASSWORD, "--email", "not-an-email")
    assert bad_email.exit_code == 1


def test_api_key_is_printed_once_and_replaced_only_with_force() -> None:
    _run("create", "widget", PASSWORD)

    first = _run("api-key", "widget", input="y\n")
    assert first.exit_code == 0, first.output
    key = _shown(first.output, "API key")
    assert "not shown again" in first.output

    again = _run("api-key", "widget")
    assert again.exit_code == 1
    assert "--force" in again.output
    assert key not in again.output
    assert key[-4:] in again.output  # the masked form says which key is meant

    forced = _run("api-key", "widget", "--force", input="y\n")
    assert forced.exit_code == 0
    replacement = _shown(forced.output, "API key")
    assert replacement != key

    unknown = _run("api-key", "ghost")
    assert unknown.exit_code == 1
    assert "pincer identity create ghost --api-key" in unknown.output


def test_api_key_is_emailed_to_the_identity(mailbox: Mailbox) -> None:
    _run("create", "widget", PASSWORD, "--email", "widget@example.com")

    result = _run("api-key", "widget")
    assert result.exit_code == 0, result.output
    key = mailbox.secret("API key")
    assert key.startswith("pnc_")
    assert key not in result.output
    assert mailbox[-1][0] == "widget@example.com"
    assert "Username and API key emailed to widget@example.com via SMTP" in result.output


def test_list_shows_who_can_sign_in_without_showing_secrets(tmp_path: Path) -> None:
    empty = _run("list")
    assert empty.exit_code == 0
    assert "No identities" in empty.output

    _run("create", "tamias", PASSWORD, "--email", "tamias@example.com")
    key = _shown(_run("create", "widget", "--api-key", input="y\n").output, "API key")

    listed = _run("list")
    assert listed.exit_code == 0
    assert "tamias" in listed.output
    assert "tamias@example.com" in listed.output
    assert "widget" in listed.output
    assert "set" in listed.output
    assert key not in listed.output
    assert "argon2" not in listed.output


def test_an_identity_made_by_hand_has_no_channel(tmp_path: Path) -> None:
    import asyncio

    _run("create", "tamias", PASSWORD)

    async def channels():
        try:
            return await IdentityService(get_database_url(tmp_path / "pincer.db")).channels_for("tamias")
        finally:
            await dispose_engines()

    assert asyncio.run(channels()) == []


def test_create_refuses_an_email_that_already_signs_someone_in() -> None:
    """Two identities sharing an email could neither of them sign in with it."""
    assert _run("create", "tamias", PASSWORD, "--email", "Tamias@Example.com").exit_code == 0
    clash = _run("create", "other", PASSWORD, "--email", "tamias@example.com")
    assert clash.exit_code == 1
    assert "already belongs to 'tamias'" in clash.output
    assert "other" not in _run("list").output


def test_set_password_warns_when_the_email_cannot_sign_in(tmp_path: Path) -> None:
    import asyncio

    _run("create", "tamias", PASSWORD, "--email", "shared@example.com")

    async def add_duplicate() -> None:
        try:
            # e.g. seeded from the identity map, which the CLI check never sees
            await IdentityService(get_database_url(tmp_path / "pincer.db")).create_profile(
                "other", email="SHARED@example.com"
            )
        finally:
            await dispose_engines()

    asyncio.run(add_duplicate())

    result = _run("set-password", "tamias", PASSWORD)
    assert result.exit_code == 0
    assert "cannot be used to sign in" in result.output
    assert "Sign in as 'tamias'" in result.output


def test_revoke_removes_password_key_and_sessions() -> None:
    import asyncio

    from pincer.services.auth import InvalidCredentialsError

    _run("create", "tamias", PASSWORD)
    _run("api-key", "tamias")

    revoked = _run("revoke", "tamias")
    assert revoked.exit_code == 0, revoked.output
    assert "Revoked API access for 'tamias'" in revoked.output

    with pytest.raises(InvalidCredentialsError):
        asyncio.run(_login("tamias", PASSWORD))
    listed = _run("list").output
    assert "tamias" in listed  # the identity itself stays
    assert "pnc_" not in listed

    again = _run("revoke", "tamias")
    assert again.exit_code == 1
    assert "no password or API key" in again.output


# ── roster management (#348) ─────────────────────────────────────────


def _service(tmp_path: Path) -> IdentityService:
    return IdentityService(get_database_url(tmp_path / "pincer.db"))


def _query(tmp_path: Path, call):
    import asyncio

    async def run():
        try:
            return await call(_service(tmp_path))
        finally:
            await dispose_engines()

    return asyncio.run(run())


def test_create_with_a_channel_and_no_password(tmp_path: Path) -> None:
    created = _run(
        "create",
        "alice",
        "--no-password",
        "--channel",
        "telegram:123",
        "--channel",
        "whatsapp:+4915100000001",
        "--timezone",
        "Europe/Berlin",
    )
    assert created.exit_code == 0, created.output
    assert _query(tmp_path, lambda s: s.channels_for("alice")) == [
        ("telegram", "123"),
        ("whatsapp", "4915100000001"),  # stored the way a message names it
    ]
    profile = _query(tmp_path, lambda s: s.profile("alice"))
    assert (profile["source"], profile["active"], profile["timezone"]) == ("cli", True, "Europe/Berlin")
    assert profile["preferred_channel"] == "telegram"

    listed = _run("list").output
    assert "active" in listed
    assert "cli" in listed


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--no-password"], "needs a --channel"),
        (["--no-password", "--channel", "fax:1"], "Unknown channel 'fax'"),
        (["--no-password", "--channel", "telegram"], "is not CHANNEL:ID"),
        (["--no-password", "--channel", "telegram:@alice"], "numeric user id"),
        (["--no-password", "--channel", "telegram:1", "--timezone", "Mars/Base"], "not an IANA timezone"),
        (["--api-key", "--no-password"], "Give one of"),
    ],
)
def test_create_refuses_bad_channels_and_options(args: list[str], message: str) -> None:
    result = _run("create", "alice", *args)
    assert result.exit_code == 1
    assert message in result.output
    assert "alice" not in _run("list").output


def test_create_refuses_a_channel_someone_else_has() -> None:
    assert _run("create", "alice", "--no-password", "--channel", "telegram:1").exit_code == 0
    clash = _run("create", "bob", "--no-password", "--channel", "telegram:1")
    assert clash.exit_code == 1
    assert "already belongs to 'alice'" in clash.output
    assert "bob" not in _run("list").output


def test_add_and_remove_channel(tmp_path: Path) -> None:
    _run("create", "alice", "--no-password", "--channel", "telegram:1")
    _run("create", "bob", "--no-password", "--channel", "telegram:2")

    added = _run("add-channel", "alice", "signal", "+4915100000001")
    assert added.exit_code == 0, added.output
    assert "Linked signal:4915100000001 to 'alice'" in added.output
    assert "already linked" in _run("add-channel", "alice", "signal", "4915100000001").output

    taken = _run("add-channel", "alice", "telegram", "2")
    assert taken.exit_code == 1
    assert "already belongs to 'bob'" in taken.output
    assert _run("add-channel", "alice", "telegram", "@bob").exit_code == 1
    assert _run("add-channel", "ghost", "telegram", "9").exit_code == 1

    removed = _run("remove-channel", "alice", "signal", "4915100000001")
    assert removed.exit_code == 0, removed.output
    not_linked = _run("remove-channel", "alice", "telegram", "2")
    assert not_linked.exit_code == 1
    assert "is not linked to 'alice'" in not_linked.output
    assert _query(tmp_path, lambda s: s.channels_for("alice")) == [("telegram", "1")]


def test_set_profile_fields_and_phones(tmp_path: Path) -> None:
    _run("create", "alice", "--no-password", "--channel", "telegram:1")
    _run("create", "bob", "--no-password", "--channel", "telegram:2", "--email", "bob@example.com")

    result = _run(
        "set",
        "alice",
        "--display-name",
        "Alice A.",
        "--email",
        "alice@example.com",
        "--timezone",
        "Europe/Kyiv",
        "--preferred-channel",
        "telegram",
        "--add-phone",
        "+49 151 00000001",
    )
    assert result.exit_code == 0, result.output
    profile = _query(tmp_path, lambda s: s.profile_with_channels("alice"))
    assert (profile["display_name"], profile["email"], profile["timezone"]) == (
        "Alice A.",
        "alice@example.com",
        "Europe/Kyiv",
    )
    assert profile["phones"] == [{"phone": "+4915100000001", "confirmed": True}]
    assert _query(tmp_path, lambda s: s.user_for_confirmed_phone("+4915100000001")) == "alice"

    assert "already belongs to 'bob'" in _run("set", "alice", "--email", "BOB@example.com").output
    assert "already belongs to 'alice'" in _run("set", "bob", "--add-phone", "+4915100000001").output
    assert _run("set", "alice", "--add-phone", "12").exit_code == 1
    assert "Nothing to set" in _run("set", "alice").output
    assert _run("set", "alice", "--email", "alice@example.com").exit_code == 0  # its own email

    assert _run("set", "alice", "--remove-phone", "+4915100000001").exit_code == 0
    assert _query(tmp_path, lambda s: s.user_for_confirmed_phone("+4915100000001")) is None


def test_set_and_unset_admin(tmp_path: Path) -> None:
    _run("create", "alice", "--no-password", "--channel", "telegram:1")
    assert _query(tmp_path, lambda s: s.profile("alice"))["is_admin"] is False

    assert _run("set", "alice", "--admin").exit_code == 0
    assert _query(tmp_path, lambda s: s.profile("alice"))["is_admin"] is True
    assert "active, admin" in _run("list").output

    assert _run("set", "alice", "--no-admin").exit_code == 0
    assert _query(tmp_path, lambda s: s.profile("alice"))["is_admin"] is False


def test_deactivate_blocks_sign_in_and_activate_restores_it(tmp_path: Path) -> None:
    import asyncio

    from pincer.services.auth import InvalidCredentialsError

    _run("create", "tamias", PASSWORD, "--channel", "telegram:1")
    assert asyncio.run(_login("tamias", PASSWORD)).pincer_user_id == "tamias"

    off = _run("deactivate", "tamias")
    assert off.exit_code == 0, off.output
    assert "Deactivated 'tamias'" in off.output
    assert "already inactive" in _run("deactivate", "tamias").output
    assert "inactive" in _run("list").output
    with pytest.raises(InvalidCredentialsError):
        asyncio.run(_login("tamias", PASSWORD))
    assert _query(tmp_path, lambda s: s.user_for_channel("telegram", "1")) is None

    on = _run("activate", "tamias")
    assert on.exit_code == 0, on.output
    assert "already active" in _run("activate", "tamias").output
    assert asyncio.run(_login("tamias", PASSWORD)).pincer_user_id == "tamias"
    assert _run("deactivate", "ghost").exit_code == 1


_ALICE_TOML = '[identity.alice]\n\n[[identity.alice.channels]]\nchannel = "telegram"\nchannel_user_id = "1"\n'


def _mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setenv("PINCER_IDENTITY_MANAGEMENT", mode)
    get_settings_relaxed.cache_clear()


@pytest.mark.parametrize("mode", ["sync", "update"])
def test_a_change_to_a_toml_listed_identity_is_warned_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    (tmp_path / "pincer.toml").write_text(_ALICE_TOML)
    _mode(monkeypatch, mode)
    created = _run("create", "alice", "--no-password", "--channel", "telegram:1")
    assert created.exit_code == 0, created.output
    assert "the next start resets what the TOML states" in created.output


def test_sync_warns_about_a_config_identity_the_toml_no_longer_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _query(tmp_path, lambda s: s.for_path(tmp_path / "pincer.db"))  # schema at head
    _query(tmp_path, lambda s: s.create_identity("gone", channel="telegram", channel_user_id="9"))
    (tmp_path / "pincer.toml").write_text(_ALICE_TOML)  # lists alice only

    _mode(monkeypatch, "sync")
    result = _run("set", "gone", "--display-name", "Gone")
    assert result.exit_code == 0, result.output
    assert "the next start removes it" in result.output

    _mode(monkeypatch, "update")  # update removes nobody
    assert "next start" not in _run("set", "gone", "--display-name", "Gone").output


def test_sync_does_not_warn_about_a_cli_identity_the_toml_does_not_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pincer.toml").write_text(_ALICE_TOML)
    _mode(monkeypatch, "sync")
    created = _run("create", "carol", "--no-password", "--channel", "telegram:3")
    assert created.exit_code == 0, created.output
    result = _run("set", "carol", "--display-name", "Carol")
    assert result.exit_code == 0, result.output
    assert "next start" not in created.output + result.output


def test_remove_channel_refuses_a_channel_the_toml_lists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The next message from it would link it again: the TOML is where it goes."""
    (tmp_path / "pincer.toml").write_text(
        '[identity.alice]\n\n[[identity.alice.channels]]\nchannel = "telegram"\nchannel_user_id = "1"\n'
    )
    _run("create", "alice", "--no-password", "--channel", "telegram:1", "--channel", "slack:U1")

    refused = _run("remove-channel", "alice", "telegram", "1")
    assert refused.exit_code == 1
    assert "is listed for 'alice'" in refused.output
    assert _run("remove-channel", "alice", "slack", "U1").exit_code == 0

    monkeypatch.setenv("PINCER_IDENTITY_MANAGEMENT", "clionly")  # the TOML is ignored: removal is final
    get_settings_relaxed.cache_clear()
    assert _run("remove-channel", "alice", "telegram", "1").exit_code == 0


def test_set_changes_nothing_when_a_phone_is_refused(tmp_path: Path) -> None:
    _run("create", "alice", "--no-password", "--channel", "telegram:1")
    _run("create", "bob", "--no-password", "--channel", "telegram:2", "--email", "bob@example.com")
    _run("set", "alice", "--add-phone", "+4915100000001")

    result = _run("set", "bob", "--email", "new@example.com", "--add-phone", "+4915100000001")

    assert result.exit_code == 1
    assert "Nothing was changed" in result.output
    assert _query(tmp_path, lambda s: s.profile("bob"))["email"] == "bob@example.com"
