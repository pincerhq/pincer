"""`pincer.config.runtime`: get, explain, update and schema against SQLite.

The namespaces here are test-only and reach the registry through
`override_registry`; `NAMESPACES` itself is covered by
`test_runtime_settings_registry.py`.
"""

from __future__ import annotations

import base64
import json
import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated

import pytest
from pydantic import Field, SecretStr
from sqlalchemy import select
from sqlmodel import col

from pincer.config import get_settings_relaxed
from pincer.config.runtime import (
    APP,
    USER,
    AppOnly,
    Collection,
    RuntimeEntry,
    RuntimeSettings,
    SettingsError,
    UnknownNamespaceError,
    UserOnly,
    schema,
)
from pincer.config.runtime.registry import override_registry
from pincer.db.session import session_scope
from pincer.models.audit import AuditLog
from pincer.models.settings import RuntimeSetting
from pincer.repositories.settings import RuntimeSettingRepository
from pincer.services.identity import IdentityService
from pincer.services.settings import SettingsService

if TYPE_CHECKING:
    from collections.abc import Iterator


class Account(RuntimeEntry, scopes={USER}):
    host: str = ""
    port: int = Field(default=993, ge=1, le=65535)
    username: str = ""
    password: SecretStr = SecretStr("")

    def missing(self) -> list[str]:
        return [name for name in ("host", "username") if not getattr(self, name)] + (
            [] if self.password.get_secret_value() else ["password"]
        )


class Shared(RuntimeEntry, scopes={APP, USER}):
    label: str = ""


class Demo(RuntimeSettings, namespace="tools.demo", scopes={APP, USER}):
    """A demo namespace."""

    host: Annotated[str, AppOnly] = ""
    port: Annotated[int, AppOnly] = Field(default=993, ge=1, le=65535)
    greeting: str = "hello"
    nickname: Annotated[str, UserOnly] = ""
    token: SecretStr = SecretStr("")
    folders: list[str] = Field(default_factory=lambda: ["INBOX"])
    accounts: Annotated[dict[str, Account], Collection(ids={"primary", "work"}, max_entries=1, default="primary")] = {}
    shared: Annotated[dict[str, Shared], Collection(ids={"a", "b"}, max_entries=1, default="a")] = {}


class Other(RuntimeSettings, namespace="tools.other", scopes={APP}):
    value: str = ""


KEY = base64.urlsafe_b64encode(os.urandom(32)).decode()


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PINCER_SETTINGS_ENCRYPTION_KEY", KEY)
    monkeypatch.setenv("PINCER_TOOLS__DEMO__GREETING", "hi from env")
    get_settings_relaxed.cache_clear()
    with override_registry([Demo]):
        yield
    get_settings_relaxed.cache_clear()


@pytest.fixture
async def url(migrated_db: str, registry: None) -> str:
    identities = IdentityService(migrated_db)
    for name in ("alice", "bob"):
        await identities.create_profile(name)
    return migrated_db


async def _missing(url: str, model: type[RuntimeSettings], user: str | None = None) -> list[str]:
    return (await SettingsService(url).resolve(model, user))[1]


async def _rows(url: str) -> list[RuntimeSetting]:
    async with session_scope(url) as session:
        return list((await session.exec(select(RuntimeSetting))).scalars())  # type: ignore[call-overload]


async def _audits(url: str) -> list[AuditLog]:
    async with session_scope(url) as session:
        query = select(AuditLog).where(col(AuditLog.action) == "config_change")
        return list((await session.exec(query)).scalars())  # type: ignore[call-overload]


# ── resolution ───────────────────────────────────────────────────────


async def test_defaults_and_env(url: str) -> None:
    demo = await SettingsService(url).get(Demo)
    assert demo.host == ""
    assert demo.greeting == "hi from env"
    assert demo.folders == ["INBOX"]
    assert demo.accounts == {}
    sources = await SettingsService(url).explain(Demo)
    assert sources["host"] == {"value": "", "source": "default"}
    assert sources["greeting"] == {"value": "hi from env", "source": "env"}


async def test_user_row_beats_app_row_beats_env(url: str) -> None:
    await SettingsService(url).update(Demo, APP, {"greeting": "app"})
    assert (await SettingsService(url).get(Demo, "alice")).greeting == "app"
    await SettingsService(url).update(Demo, USER, {"greeting": "alice's"}, user="alice")
    assert (await SettingsService(url).get(Demo, "alice")).greeting == "alice's"
    assert (await SettingsService(url).get(Demo, "bob")).greeting == "app"
    assert (await SettingsService(url).get(Demo)).greeting == "app"
    assert (await SettingsService(url).explain(Demo, "alice"))["greeting"]["source"] == "user"
    assert (await SettingsService(url).explain(Demo, "bob"))["greeting"]["source"] == "app"


async def test_write_stamp_changes_with_each_write(url: str) -> None:
    service = SettingsService(url)
    assert await service.write_stamp(Demo, "greeting") is None  # the env value: no row

    await service.update(Demo, APP, {"greeting": "app"})
    first = await service.write_stamp(Demo, "greeting")
    assert first is not None
    assert await service.write_stamp(Demo, "greeting") == first  # a read changes nothing
    assert await service.write_stamp(Demo, "greeting", "bob") == first  # bob inherits the app row

    await service.update(Demo, APP, {"greeting": "again"})
    second = await service.write_stamp(Demo, "greeting")
    assert second not in (None, first)

    await service.update(Demo, USER, {"greeting": "alice's"}, user="alice")
    assert await service.write_stamp(Demo, "greeting", "alice") not in (None, second)  # her own row wins

    await service.update(Demo, APP, {"greeting": None})
    assert await service.write_stamp(Demo, "greeting") is None
    with pytest.raises(SettingsError, match="not a field"):
        await service.write_stamp(Demo, "accounts")


async def test_an_unknown_user_gets_app_values(url: str) -> None:
    await SettingsService(url).update(Demo, APP, {"greeting": "app"})
    assert (await SettingsService(url).get(Demo, "telegram:123")).greeting == "app"


async def test_null_resets_a_field(url: str) -> None:
    await SettingsService(url).update(Demo, USER, {"greeting": "mine"}, user="alice")
    assert await SettingsService(url).update(Demo, USER, {"greeting": None}, user="alice") == ["greeting"]
    assert (await SettingsService(url).get(Demo, "alice")).greeting == "hi from env"
    assert await _rows(url) == []


async def test_unchanged_values_are_not_rewritten(url: str) -> None:
    assert await SettingsService(url).update(Demo, APP, {"host": "mail.example.com"}) == ["host"]
    assert await SettingsService(url).update(Demo, APP, {"host": "mail.example.com", "port": 143}) == ["port"]
    assert await SettingsService(url).update(Demo, APP, {"greeting": None}) == []


# ── scopes and validation ────────────────────────────────────────────


async def test_scope_checks(url: str) -> None:
    with pytest.raises(SettingsError) as app_only:
        await SettingsService(url).update(Demo, USER, {"host": "x"}, user="alice")
    assert "host" in app_only.value.errors
    with pytest.raises(SettingsError) as user_only:
        await SettingsService(url).update(Demo, APP, {"nickname": "x"})
    assert "nickname" in user_only.value.errors
    with pytest.raises(SettingsError):
        await SettingsService(url).update(Demo, APP, {"accounts.primary.username": "x"})


async def test_unknown_fields_and_bad_values_write_nothing(url: str) -> None:
    with pytest.raises(SettingsError) as refused:
        await SettingsService(url).update(Demo, APP, {"host": "ok", "nope": 1, "port": 70000})
    assert set(refused.value.errors) == {"nope", "port"}
    assert await _rows(url) == []


async def test_a_user_scope_needs_a_known_user(url: str) -> None:
    with pytest.raises(SettingsError):
        await SettingsService(url).update(Demo, USER, {"greeting": "x"})
    with pytest.raises(SettingsError):
        await SettingsService(url).update(Demo, USER, {"greeting": "x"}, user="nobody")
    with pytest.raises(SettingsError):
        await SettingsService(url).update(Demo, APP, {"greeting": "x"}, user="alice")


async def test_an_unregistered_namespace_is_refused(url: str) -> None:
    with pytest.raises(UnknownNamespaceError):
        await SettingsService(url).get(Other)


# ── collections ──────────────────────────────────────────────────────


async def test_entry_fields_fall_back_to_the_namespace(url: str) -> None:
    await SettingsService(url).update(Demo, APP, {"host": "mail.example.com", "port": 143})
    await SettingsService(url).update(Demo, USER, {"accounts.primary.username": "alice"}, user="alice")

    demo = await SettingsService(url).get(Demo, "alice")
    assert set(demo.accounts) == {"primary"}
    account = demo.accounts["primary"]
    assert (account.host, account.port, account.username) == ("mail.example.com", 143, "alice")

    sources = (await SettingsService(url).explain(Demo, "alice"))["accounts"]["primary"]
    assert sources["host"]["source"] == "app"
    assert sources["username"]["source"] == "user"

    await SettingsService(url).update(Demo, USER, {"accounts.primary.port": 2993}, user="alice")
    assert (await SettingsService(url).get(Demo, "alice")).accounts["primary"].port == 2993


async def test_entry_ids_and_limits(url: str) -> None:
    with pytest.raises(SettingsError) as unknown_id:
        await SettingsService(url).update(Demo, USER, {"accounts.home.username": "a"}, user="alice")
    assert "not allowed" in unknown_id.value.errors["accounts.home.username"]
    with pytest.raises(SettingsError):
        await SettingsService(url).update(Demo, USER, {"accounts": {"primary": {}}}, user="alice")

    await SettingsService(url).update(Demo, USER, {"accounts.primary.username": "a"}, user="alice")
    with pytest.raises(SettingsError):  # max_entries=1
        await SettingsService(url).update(Demo, USER, {"accounts.work.username": "a"}, user="alice")
    # Replacing the one entry in a single change is allowed.
    await SettingsService(url).update(
        Demo, USER, {"accounts.primary.username": None, "accounts.work.username": "a"}, user="alice"
    )
    assert set((await SettingsService(url).get(Demo, "alice")).accounts) == {"work"}


async def test_entry_limits_count_what_the_identity_sees(url: str) -> None:
    await SettingsService(url).update(Demo, APP, {"shared.a.label": "from the app"})
    with pytest.raises(SettingsError):  # the app's entry "a" plus a user entry "b" is two
        await SettingsService(url).update(Demo, USER, {"shared.b.label": "mine"}, user="alice")
    await SettingsService(url).update(Demo, USER, {"shared.a.label": "mine"}, user="alice")
    assert (await SettingsService(url).get(Demo, "alice")).shared["a"].label == "mine"
    assert (await SettingsService(url).get(Demo, "bob")).shared["a"].label == "from the app"


async def test_entry_limits_ignore_orphan_entry_ids(url: str) -> None:
    async with session_scope(url) as session:
        pid = await RuntimeSettingRepository(session).profile_id("alice")
        session.add(
            RuntimeSetting(
                profile_id=pid, key="tools.demo.accounts.home.username", value="old", updated_at=datetime.now(UTC)
            )
        )
    await SettingsService(url).update(Demo, USER, {"accounts.primary.username": "alice"}, user="alice")
    assert set((await SettingsService(url).get(Demo, "alice")).accounts) == {"primary"}


async def test_one_row_per_key_and_owner(url: str) -> None:
    from sqlalchemy.exc import IntegrityError

    now = datetime.now(UTC)
    async with session_scope(url) as session:
        pid = await RuntimeSettingRepository(session).profile_id("alice")
        # The same key once app-wide and once for an identity is fine.
        session.add_all(
            [
                RuntimeSetting(key="tools.demo.greeting", value="app", updated_at=now),
                RuntimeSetting(profile_id=pid, key="tools.demo.greeting", value="mine", updated_at=now),
            ]
        )
    for profile_id in (None, pid):
        with pytest.raises(IntegrityError):
            async with session_scope(url) as session:
                session.add(RuntimeSetting(profile_id=profile_id, key="tools.demo.greeting", value="x", updated_at=now))


async def test_get_entry_and_missing(url: str) -> None:
    account = await SettingsService(url).get_entry(Account, "alice")
    assert account.missing() == ["host", "username", "password"]
    # An entry that does not exist yet is the entry's concern, not the namespace's.
    assert await _missing(url, Demo, "alice") == []

    # Partial saves always succeed; completeness is a separate question.
    await SettingsService(url).update(Demo, USER, {"accounts.primary.username": "alice"}, user="alice")
    assert await _missing(url, Demo, "alice") == ["accounts.primary.host", "accounts.primary.password"]
    await SettingsService(url).update(Demo, APP, {"host": "mail.example.com"})
    assert (await SettingsService(url).get_entry(Account, "alice")).missing() == ["password"]
    assert await _missing(url, Demo, "alice") == ["accounts.primary.password"]
    await SettingsService(url).update(Demo, USER, {"accounts.primary.password": "s3cret"}, user="alice")
    account = await SettingsService(url).get_entry(Account, "alice")
    assert account.missing() == []
    assert account.password.get_secret_value() == "s3cret"
    assert await _missing(url, Demo, "alice") == []
    assert (await SettingsService(url).get_entry(Account, "bob")).missing() == ["username", "password"]


# ── secrets and audit ────────────────────────────────────────────────


async def test_secrets_are_encrypted_and_never_shown(url: str) -> None:
    await SettingsService(url).update(Demo, USER, {"token": "t0ken", "accounts.primary.password": "pw"}, user="alice")
    for row in await _rows(url):
        assert row.value is None
        assert row.secret and "t0ken" not in row.secret and "pw" not in row.secret
        assert row.key_version == 1
    assert (await SettingsService(url).get(Demo, "alice")).token.get_secret_value() == "t0ken"

    shown = await SettingsService(url).explain(Demo, "alice")
    assert shown["token"] == {"value": {"set": True}, "source": "user"}
    assert shown["accounts"]["primary"]["password"]["value"] == {"set": True}
    assert (await SettingsService(url).explain(Demo, "bob"))["token"]["value"] == {"set": False}
    assert "t0ken" not in json.dumps(shown)


async def test_a_secret_does_not_open_in_another_row(url: str) -> None:
    await SettingsService(url).update(Demo, USER, {"token": "alice's"}, user="alice")
    await SettingsService(url).update(Demo, USER, {"token": "bob's"}, user="bob")
    async with session_scope(url) as session:
        rows = {r.profile_id: r for r in (await session.exec(select(RuntimeSetting))).scalars()}  # type: ignore[call-overload]
        a, b = rows.values()
        a.secret, b.secret = b.secret, a.secret
        session.add_all([a, b])
    assert (await SettingsService(url).get(Demo, "alice")).token.get_secret_value() == ""


async def test_an_empty_secret_leaves_the_stored_one(url: str) -> None:
    """A form never gets the secret back, so it sends "" for an untouched
    password: that changes nothing. `None` resets it."""
    service = SettingsService(url)
    await service.update(Demo, USER, {"token": "t0ken", "accounts.primary.password": "pw"}, user="alice")
    changed = await service.update(
        Demo, USER, {"token": "", "accounts.primary.password": "", "greeting": "yo"}, user="alice"
    )
    assert changed == ["greeting"]
    settings = await service.get(Demo, "alice")
    assert settings.token.get_secret_value() == "t0ken"
    assert settings.accounts["primary"].password.get_secret_value() == "pw"

    await service.update(Demo, USER, {"token": None}, user="alice")
    assert (await service.get(Demo, "alice")).token.get_secret_value() == ""


async def test_a_secret_needs_the_encryption_key(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PINCER_SETTINGS_ENCRYPTION_KEY")
    get_settings_relaxed.cache_clear()
    with pytest.raises(SettingsError, match="ENCRYPTION_KEY"):
        await SettingsService(url).update(Demo, USER, {"token": "x"}, user="alice")
    assert await _rows(url) == []


async def test_updates_are_audited_with_secrets_redacted(url: str) -> None:
    await SettingsService(url).update(Demo, USER, {"greeting": "yo", "token": "t0ken"}, user="alice", actor="alice")
    (audit,) = await _audits(url)
    assert audit.user_id == "alice"
    assert audit.tool == "settings"
    metadata = json.loads(audit.metadata_json or "{}")
    assert metadata["scope"] == "user"
    assert metadata["namespace"] == "tools.demo"
    assert metadata["changes"] == {"greeting": "yo", "token": "<redacted>"}
    assert "t0ken" not in (audit.metadata_json or "") + (audit.input_summary or "")


async def test_a_no_op_update_is_not_audited(url: str) -> None:
    await SettingsService(url).update(Demo, APP, {"greeting": None})
    assert await _audits(url) == []


# ── schema ───────────────────────────────────────────────────────────


def test_schema_per_scope(registry: None) -> None:
    app = schema(APP)["properties"]["tools"]["properties"]["demo"]
    assert app["x-pincer-namespace"] == "tools.demo"
    assert set(app["properties"]) == {"host", "port", "greeting", "token", "folders", "shared"}
    assert app["properties"]["greeting"]["x-pincer-env"] == ["PINCER_TOOLS__DEMO__GREETING"]
    assert app["properties"]["token"]["writeOnly"] is True
    assert "default" not in app["properties"]["token"]

    user = schema(USER)["properties"]["tools"]["properties"]["demo"]
    assert set(user["properties"]) == {"greeting", "nickname", "token", "folders", "accounts", "shared"}
    accounts = user["properties"]["accounts"]
    assert accounts["propertyNames"] == {"enum": ["primary", "work"]}
    assert accounts["maxProperties"] == 1
    entry = accounts["additionalProperties"]["properties"]
    assert entry["host"]["x-pincer-fallback"] == "tools.demo.host"
    assert "x-pincer-env" not in user["properties"]["greeting"]


# ── identity merge and rename ────────────────────────────────────────


async def test_a_merge_moves_settings_per_namespace_and_entry(url: str) -> None:
    await SettingsService(url).update(
        Demo,
        USER,
        {
            "greeting": "alice's",
            "token": "alice-token",
            "accounts.primary.username": "alice",
            "accounts.primary.password": "pw",
        },
        user="alice",
    )
    await SettingsService(url).update(Demo, USER, {"accounts.primary.username": "bob"}, user="bob")

    await IdentityService(url).rename_identity("alice", "bob")

    bob = await SettingsService(url).get(Demo, "bob")
    # bob had no namespace-level rows: alice's move, secrets sealed again for bob.
    assert bob.greeting == "alice's"
    assert bob.token.get_secret_value() == "alice-token"
    # bob had his own primary account: he keeps it whole, alice's is dropped.
    assert bob.accounts["primary"].username == "bob"
    assert bob.accounts["primary"].password.get_secret_value() == ""
    remaining = await _rows(url)
    assert len({row.profile_id for row in remaining}) == 1
    assert len(remaining) == 3


async def test_a_rename_keeps_settings(url: str) -> None:
    await SettingsService(url).update(Demo, USER, {"greeting": "mine", "token": "t"}, user="alice")
    await IdentityService(url).rename_identity("alice", "alicia")
    alicia = await SettingsService(url).get(Demo, "alicia")
    assert (alicia.greeting, alicia.token.get_secret_value()) == ("mine", "t")


# ── RENAMED ──────────────────────────────────────────────────────────


class DemoV2(RuntimeSettings, namespace="tools.demo", scopes={APP, USER}):
    """`Demo` after a release renamed `token` to `api_token`."""

    greeting: str = "hello"
    api_token: SecretStr = SecretStr("")


async def test_a_renamed_key_keeps_its_values_and_secrets(url: str) -> None:
    import sqlalchemy as sa

    from pincer.db.migration_helpers import rename_settings

    await SettingsService(url).update(Demo, USER, {"token": "alice-token"}, user="alice")
    await SettingsService(url).update(Demo, USER, {"token": "stale", "greeting": "hi"}, user="bob")
    renamed = {"tools.demo.token": "tools.demo.api_token"}
    with override_registry([DemoV2], renamed):
        # bob saved the new key after the rename shipped: his newer value wins.
        await SettingsService(url).update(DemoV2, USER, {"api_token": "bob-token"}, user="bob")
        engine = sa.create_engine(url.replace("sqlite+aiosqlite", "sqlite"))
        with engine.begin() as conn:
            rename_settings(conn, renamed)
        engine.dispose()

        assert (await SettingsService(url).get(DemoV2, "alice")).api_token.get_secret_value() == "alice-token"
        bob = await SettingsService(url).get(DemoV2, "bob")
        assert (bob.api_token.get_secret_value(), bob.greeting) == ("bob-token", "hi")
    assert "tools.demo.token" not in {row.key for row in await _rows(url)}


# ── review follow-ups (PR #502) ──────────────────────────────────────


async def test_concurrent_first_saves_both_land(url: str) -> None:
    import asyncio

    service = SettingsService(url)
    await asyncio.gather(
        service.update(Demo, USER, {"greeting": "one"}, user="alice"),
        service.update(Demo, USER, {"greeting": "two"}, user="alice"),
        service.update(Demo, APP, {"greeting": "app"}),
        service.update(Demo, APP, {"greeting": "app 2"}),
    )
    assert (await service.get(Demo, "alice")).greeting in {"one", "two"}
    assert len(await _rows(url)) == 2


async def test_concurrent_entry_adds_respect_the_limit(url: str) -> None:
    import asyncio

    service = SettingsService(url)
    results = await asyncio.gather(
        service.update(Demo, USER, {"accounts.primary.username": "a"}, user="alice"),
        service.update(Demo, USER, {"accounts.work.username": "a"}, user="alice"),
        return_exceptions=True,
    )
    assert sum(isinstance(result, SettingsError) for result in results) == 1
    assert len((await service.get(Demo, "alice")).accounts) == 1


async def test_an_app_entry_is_refused_when_a_user_would_see_too_many(url: str) -> None:
    service = SettingsService(url)
    await service.update(Demo, USER, {"shared.b.label": "mine"}, user="alice")
    with pytest.raises(SettingsError):
        await service.update(Demo, APP, {"shared.a.label": "from the app"})
    # bob has no entry of his own, but alice would see two: still refused.
    assert (await service.get(Demo, "bob")).shared == {}


async def test_a_view_over_the_limit_can_still_be_edited(url: str) -> None:
    service = SettingsService(url)
    await service.update(Demo, USER, {"shared.b.label": "mine"}, user="alice")
    async with session_scope(url) as session:  # an app entry that predates the check
        session.add(RuntimeSetting(key="tools.demo.shared.a.label", value="app", updated_at=datetime.now(UTC)))
    await service.update(Demo, USER, {"greeting": "still saves", "shared.b.label": "renamed"}, user="alice")
    alice = await service.get(Demo, "alice")
    assert (alice.greeting, alice.shared["b"].label) == ("still saves", "renamed")


def test_schema_uses_field_names_and_inlines_nested_definitions(monkeypatch: pytest.MonkeyPatch) -> None:
    from enum import StrEnum

    from pydantic import AliasChoices

    class Colour(StrEnum):
        RED = "red"
        BLUE = "blue"

    class Styled(RuntimeSettings, namespace="tools.styled", scopes={APP}):
        host: str = Field(default="", validation_alias=AliasChoices("host", "PINCER_OLD_STYLED_HOST"))
        palette: list[Colour] = Field(default_factory=list)
        accent: Colour | None = None

    with override_registry([Styled]):
        styled = schema(APP)["properties"]["tools"]["properties"]["styled"]["properties"]
    assert set(styled) == {"host", "palette", "accent"}
    assert styled["host"]["x-pincer-env"] == ["PINCER_TOOLS__STYLED__HOST", "PINCER_OLD_STYLED_HOST"]
    assert "$ref" not in json.dumps(styled)
    assert styled["palette"]["items"]["enum"] == ["red", "blue"]


async def test_an_entry_reset_leaves_fields_outside_the_scope(url: str) -> None:
    from pincer.config.runtime import flatten

    class Mailbox(RuntimeEntry, scopes={USER}):
        server: Annotated[str, AppOnly] = ""
        username: str = ""

    class Flat(RuntimeSettings, namespace="tools.flat", scopes={APP}):
        accounts: Annotated[dict[str, Mailbox], Collection(ids={"primary"}, max_entries=1)] = {}

    with override_registry([Flat]):
        assert flatten(Flat, {"accounts": {"primary": None}}, USER) == {"accounts.primary.username": None}
        assert flatten(Flat, {"accounts": {"primary": None}}, APP) == {"accounts.primary.server": None}
        service = SettingsService(url)
        await service.update(Flat, APP, {"accounts.primary.server": "mail.example.com"})
        await service.update(Flat, USER, {"accounts.primary.username": "alice"}, user="alice")
        await service.update(Flat, USER, flatten(Flat, {"accounts": {"primary": None}}, USER), user="alice")
        assert (await service.get(Flat, "alice")).accounts["primary"].username == ""


async def test_a_merge_keeps_entries_within_the_limit(url: str) -> None:
    service = SettingsService(url)
    await service.update(Demo, USER, {"accounts.primary.username": "alice"}, user="alice")
    await service.update(Demo, USER, {"accounts.work.username": "bob"}, user="bob")

    await IdentityService(url).rename_identity("alice", "bob")

    bob = await service.get(Demo, "bob")
    assert set(bob.accounts) == {"work"}  # the target's own entry; alice's would make two
    assert len(await _rows(url)) == 1


async def test_pruned_identities_lose_their_settings(url: str) -> None:
    identities = IdentityService(url)
    await identities.create_identity("usr_gone", channel="telegram", channel_user_id="99")
    await SettingsService(url).update(Demo, USER, {"greeting": "bye"}, user="usr_gone")
    await SettingsService(url).update(Demo, USER, {"greeting": "stay"}, user="alice")

    await identities.prune(keep=())

    assert await identities.profile("usr_gone") is None
    assert [row.key for row in await _rows(url)] == ["tools.demo.greeting"]
    assert (await SettingsService(url).get(Demo, "alice")).greeting == "stay"


def test_unset_lists_the_empty_fields_in_order() -> None:
    class Box(RuntimeEntry, scopes={USER}):
        host: str = ""
        port: int | None = None
        password: SecretStr = SecretStr("")
        note: str = "  "

    assert Box().unset("password", "host", "port", "note") == ["password", "host", "port", "note"]
    full = Box(host="h", port=1, password=SecretStr("p"), note="n")
    assert full.unset("host", "port", "password", "note") == []
