"""`pincer.config.runtime`: get, explain, update and schema against SQLite.

The namespaces here are test-only and reach the registry through
`override_registry`; `NAMESPACES` itself is covered by
`test_runtime_settings_registry.py`.
"""

from __future__ import annotations

import base64
import json
import os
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
    explain,
    get,
    get_entry,
    missing,
    schema,
    update,
)
from pincer.config.runtime._registry import override_registry
from pincer.db.session import session_scope
from pincer.models.audit import AuditLog
from pincer.models.settings import RuntimeSetting
from pincer.services.identity import IdentityService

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


class Demo(RuntimeSettings, namespace="tools.demo", scopes={APP, USER}):
    """A demo namespace."""

    host: Annotated[str, AppOnly] = ""
    port: Annotated[int, AppOnly] = Field(default=993, ge=1, le=65535)
    greeting: str = "hello"
    nickname: Annotated[str, UserOnly] = ""
    token: SecretStr = SecretStr("")
    folders: list[str] = Field(default_factory=lambda: ["INBOX"])
    accounts: Annotated[dict[str, Account], Collection(ids={"primary", "work"}, max_entries=1, default="primary")] = {}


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


async def _rows(url: str) -> list[RuntimeSetting]:
    async with session_scope(url) as session:
        return list((await session.exec(select(RuntimeSetting))).scalars())  # type: ignore[call-overload]


async def _audits(url: str) -> list[AuditLog]:
    async with session_scope(url) as session:
        query = select(AuditLog).where(col(AuditLog.action) == "config_change")
        return list((await session.exec(query)).scalars())  # type: ignore[call-overload]


# ── resolution ───────────────────────────────────────────────────────


async def test_defaults_and_env(url: str) -> None:
    demo = await get(Demo, url=url)
    assert demo.host == ""
    assert demo.greeting == "hi from env"
    assert demo.folders == ["INBOX"]
    assert demo.accounts == {}
    sources = await explain(Demo, url=url)
    assert sources["host"] == {"value": "", "source": "default"}
    assert sources["greeting"] == {"value": "hi from env", "source": "env"}


async def test_user_row_beats_app_row_beats_env(url: str) -> None:
    await update(Demo, APP, {"greeting": "app"}, url=url)
    assert (await get(Demo, "alice", url=url)).greeting == "app"
    await update(Demo, USER, {"greeting": "alice's"}, user="alice", url=url)
    assert (await get(Demo, "alice", url=url)).greeting == "alice's"
    assert (await get(Demo, "bob", url=url)).greeting == "app"
    assert (await get(Demo, url=url)).greeting == "app"
    assert (await explain(Demo, "alice", url=url))["greeting"]["source"] == "user"
    assert (await explain(Demo, "bob", url=url))["greeting"]["source"] == "app"


async def test_an_unknown_user_gets_app_values(url: str) -> None:
    await update(Demo, APP, {"greeting": "app"}, url=url)
    assert (await get(Demo, "telegram:123", url=url)).greeting == "app"


async def test_null_resets_a_field(url: str) -> None:
    await update(Demo, USER, {"greeting": "mine"}, user="alice", url=url)
    assert await update(Demo, USER, {"greeting": None}, user="alice", url=url) == ["greeting"]
    assert (await get(Demo, "alice", url=url)).greeting == "hi from env"
    assert await _rows(url) == []


async def test_unchanged_values_are_not_rewritten(url: str) -> None:
    assert await update(Demo, APP, {"host": "mail.example.com"}, url=url) == ["host"]
    assert await update(Demo, APP, {"host": "mail.example.com", "port": 143}, url=url) == ["port"]
    assert await update(Demo, APP, {"greeting": None}, url=url) == []


# ── scopes and validation ────────────────────────────────────────────


async def test_scope_checks(url: str) -> None:
    with pytest.raises(SettingsError) as app_only:
        await update(Demo, USER, {"host": "x"}, user="alice", url=url)
    assert "host" in app_only.value.errors
    with pytest.raises(SettingsError) as user_only:
        await update(Demo, APP, {"nickname": "x"}, url=url)
    assert "nickname" in user_only.value.errors
    with pytest.raises(SettingsError):
        await update(Demo, APP, {"accounts.primary.username": "x"}, url=url)


async def test_unknown_fields_and_bad_values_write_nothing(url: str) -> None:
    with pytest.raises(SettingsError) as refused:
        await update(Demo, APP, {"host": "ok", "nope": 1, "port": 70000}, url=url)
    assert set(refused.value.errors) == {"nope", "port"}
    assert await _rows(url) == []


async def test_a_user_scope_needs_a_known_user(url: str) -> None:
    with pytest.raises(SettingsError):
        await update(Demo, USER, {"greeting": "x"}, url=url)
    with pytest.raises(SettingsError):
        await update(Demo, USER, {"greeting": "x"}, user="nobody", url=url)
    with pytest.raises(SettingsError):
        await update(Demo, APP, {"greeting": "x"}, user="alice", url=url)


async def test_an_unregistered_namespace_is_refused(url: str) -> None:
    with pytest.raises(UnknownNamespaceError):
        await get(Other, url=url)


# ── collections ──────────────────────────────────────────────────────


async def test_entry_fields_fall_back_to_the_namespace(url: str) -> None:
    await update(Demo, APP, {"host": "mail.example.com", "port": 143}, url=url)
    await update(Demo, USER, {"accounts.primary.username": "alice"}, user="alice", url=url)

    demo = await get(Demo, "alice", url=url)
    assert set(demo.accounts) == {"primary"}
    account = demo.accounts["primary"]
    assert (account.host, account.port, account.username) == ("mail.example.com", 143, "alice")

    sources = (await explain(Demo, "alice", url=url))["accounts"]["primary"]
    assert sources["host"]["source"] == "app"
    assert sources["username"]["source"] == "user"

    await update(Demo, USER, {"accounts.primary.port": 2993}, user="alice", url=url)
    assert (await get(Demo, "alice", url=url)).accounts["primary"].port == 2993


async def test_entry_ids_and_limits(url: str) -> None:
    with pytest.raises(SettingsError) as unknown_id:
        await update(Demo, USER, {"accounts.home.username": "a"}, user="alice", url=url)
    assert "not allowed" in unknown_id.value.errors["accounts.home.username"]
    with pytest.raises(SettingsError):
        await update(Demo, USER, {"accounts": {"primary": {}}}, user="alice", url=url)

    await update(Demo, USER, {"accounts.primary.username": "a"}, user="alice", url=url)
    with pytest.raises(SettingsError):  # max_entries=1
        await update(Demo, USER, {"accounts.work.username": "a"}, user="alice", url=url)
    # Replacing the one entry in a single change is allowed.
    await update(Demo, USER, {"accounts.primary.username": None, "accounts.work.username": "a"}, user="alice", url=url)
    assert set((await get(Demo, "alice", url=url)).accounts) == {"work"}


async def test_get_entry_and_missing(url: str) -> None:
    account = await get_entry(Account, "alice", url=url)
    assert account.missing() == ["host", "username", "password"]
    assert await missing(Demo, "alice", url=url) == [
        "accounts.primary.host",
        "accounts.primary.username",
        "accounts.primary.password",
    ]

    # Partial saves always succeed; completeness is a separate question.
    await update(Demo, USER, {"accounts.primary.username": "alice"}, user="alice", url=url)
    await update(Demo, APP, {"host": "mail.example.com"}, url=url)
    assert (await get_entry(Account, "alice", url=url)).missing() == ["password"]
    await update(Demo, USER, {"accounts.primary.password": "s3cret"}, user="alice", url=url)
    account = await get_entry(Account, "alice", url=url)
    assert account.missing() == []
    assert account.password.get_secret_value() == "s3cret"
    assert await missing(Demo, "alice", url=url) == []
    assert (await get_entry(Account, "bob", url=url)).missing() == ["username", "password"]


# ── secrets and audit ────────────────────────────────────────────────


async def test_secrets_are_encrypted_and_never_shown(url: str) -> None:
    await update(Demo, USER, {"token": "t0ken", "accounts.primary.password": "pw"}, user="alice", url=url)
    for row in await _rows(url):
        assert row.value is None
        assert row.secret and "t0ken" not in row.secret and "pw" not in row.secret
        assert row.key_version == 1
    assert (await get(Demo, "alice", url=url)).token.get_secret_value() == "t0ken"

    shown = await explain(Demo, "alice", url=url)
    assert shown["token"] == {"value": {"set": True}, "source": "user"}
    assert shown["accounts"]["primary"]["password"]["value"] == {"set": True}
    assert (await explain(Demo, "bob", url=url))["token"]["value"] == {"set": False}
    assert "t0ken" not in json.dumps(shown)


async def test_a_secret_does_not_open_in_another_row(url: str) -> None:
    await update(Demo, USER, {"token": "alice's"}, user="alice", url=url)
    await update(Demo, USER, {"token": "bob's"}, user="bob", url=url)
    async with session_scope(url) as session:
        rows = {r.profile_id: r for r in (await session.exec(select(RuntimeSetting))).scalars()}  # type: ignore[call-overload]
        a, b = rows.values()
        a.secret, b.secret = b.secret, a.secret
        session.add_all([a, b])
    assert (await get(Demo, "alice", url=url)).token.get_secret_value() == ""


async def test_a_secret_needs_the_encryption_key(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PINCER_SETTINGS_ENCRYPTION_KEY")
    get_settings_relaxed.cache_clear()
    with pytest.raises(SettingsError, match="ENCRYPTION_KEY"):
        await update(Demo, USER, {"token": "x"}, user="alice", url=url)
    assert await _rows(url) == []


async def test_updates_are_audited_with_secrets_redacted(url: str) -> None:
    await update(Demo, USER, {"greeting": "yo", "token": "t0ken"}, user="alice", actor="alice", url=url)
    (audit,) = await _audits(url)
    assert audit.user_id == "alice"
    assert audit.tool == "settings"
    metadata = json.loads(audit.metadata_json or "{}")
    assert metadata["scope"] == "user"
    assert metadata["namespace"] == "tools.demo"
    assert metadata["changes"] == {"greeting": "yo", "token": "<redacted>"}
    assert "t0ken" not in (audit.metadata_json or "") + (audit.input_summary or "")


async def test_a_no_op_update_is_not_audited(url: str) -> None:
    await update(Demo, APP, {"greeting": None}, url=url)
    assert await _audits(url) == []


# ── schema ───────────────────────────────────────────────────────────


def test_schema_per_scope(registry: None) -> None:
    app = schema(APP)["properties"]["tools"]["properties"]["demo"]
    assert app["x-pincer-namespace"] == "tools.demo"
    assert set(app["properties"]) == {"host", "port", "greeting", "token", "folders"}
    assert app["properties"]["greeting"]["x-pincer-env"] == ["PINCER_TOOLS__DEMO__GREETING"]
    assert app["properties"]["token"]["writeOnly"] is True
    assert "default" not in app["properties"]["token"]

    user = schema(USER)["properties"]["tools"]["properties"]["demo"]
    assert set(user["properties"]) == {"greeting", "nickname", "token", "folders", "accounts"}
    accounts = user["properties"]["accounts"]
    assert accounts["propertyNames"] == {"enum": ["primary", "work"]}
    assert accounts["maxProperties"] == 1
    entry = accounts["additionalProperties"]["properties"]
    assert entry["host"]["x-pincer-fallback"] == "tools.demo.host"
    assert "x-pincer-env" not in user["properties"]["greeting"]


# ── identity merge and rename ────────────────────────────────────────


async def test_a_merge_moves_settings_per_namespace_and_entry(url: str) -> None:
    await update(
        Demo,
        USER,
        {
            "greeting": "alice's",
            "token": "alice-token",
            "accounts.primary.username": "alice",
            "accounts.primary.password": "pw",
        },
        user="alice",
        url=url,
    )
    await update(Demo, USER, {"accounts.primary.username": "bob"}, user="bob", url=url)

    await IdentityService(url).rename_identity("alice", "bob")

    bob = await get(Demo, "bob", url=url)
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
    await update(Demo, USER, {"greeting": "mine", "token": "t"}, user="alice", url=url)
    await IdentityService(url).rename_identity("alice", "alicia")
    alicia = await get(Demo, "alicia", url=url)
    assert (alicia.greeting, alicia.token.get_secret_value()) == ("mine", "t")
