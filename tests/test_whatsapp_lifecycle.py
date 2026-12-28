"""When WhatsApp comes up and goes down in a running agent (`WhatsAppLifecycle`), with the real
channel and router and a stand-in for neonize's client."""

from __future__ import annotations

import asyncio
import logging
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr

from pincer.channels import whatsapp, whatsapp_lifecycle
from pincer.channels.base import ChannelType
from pincer.channels.router import ChannelRouter
from pincer.channels.whatsapp import PairingCode
from pincer.channels.whatsapp_lifecycle import LinkState, WhatsAppLifecycle, WhatsAppUnavailableError
from pincer.config.identity import IdentityTomlEntry
from pincer.core.identity import IdentityResolver

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

PHONE, LID = "4915100000001", "207855026221128"


class FakeClient:
    """neonize's client: `connect` starts a call that runs until `stop`."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.event = MagicMock(list_func={})
        self.stopped = asyncio.Event()

    async def connect(self) -> asyncio.Task[Any]:
        return asyncio.create_task(self.stopped.wait())

    async def stop(self) -> None:
        self.stopped.set()

    async def get_me(self) -> Any:
        me = MagicMock()
        me.JID.User = PHONE
        me.HasField.return_value = False
        return me

    async def get_lid_from_pn(self, _jid: Any) -> Any:
        return SimpleNamespace(User=LID)


class Agent:
    """The parts `_start_agent` puts together, and what the phone does."""

    def __init__(self, tmp_path: Path) -> None:
        settings = MagicMock(data_dir=tmp_path, whatsapp_session_db=SecretStr(""), whatsapp_jid="")
        self.clients: list[FakeClient] = []
        self.linked: bool | None = False
        self.channel = whatsapp.WhatsAppChannel(settings)
        self.channel.is_paired = self._is_paired  # type: ignore[method-assign]
        entry = IdentityTomlEntry(pincer_user_id="alice", channels=[("whatsapp", PHONE)])
        self.identity = IdentityResolver(tmp_path / "pincer.db", {"alice": entry})
        self.router = ChannelRouter(self.identity)
        self.channel_map: dict[str, Any] = {}
        self.changes: list[list[str]] = []
        self.lifecycle = WhatsAppLifecycle(
            self.channel,
            self.router,
            self.channel_map,
            AsyncMock(),
            on_change=lambda: self.changes.append([c.name for c in self.router.channels.values()]),
        )

    async def _is_paired(self) -> bool | None:
        return self.linked

    def new_client(self, **kwargs: Any) -> FakeClient:
        self.clients.append(FakeClient(**kwargs))
        return self.clients[-1]

    async def show_qr(self, payload: bytes = b"code") -> None:
        await until(lambda: self.channel._client is not None)
        await self.channel._on_qr(self.clients[-1], payload)  # type: ignore[arg-type]

    async def scan(self) -> None:
        self.linked = True
        await self.channel._on_pair_status(self.clients[-1], MagicMock(Error=""))  # type: ignore[arg-type]

    async def connect(self) -> None:
        await self.channel._on_connected(self.clients[-1], MagicMock())  # type: ignore[arg-type]

    async def session_end(self) -> None:
        await until(lambda: not self.lifecycle._session.running)  # type: ignore[union-attr]

    @property
    def up(self) -> bool:
        return ChannelType.WHATSAPP in self.router.channels and "whatsapp" in self.channel_map


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.fixture
async def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Agent]:
    # The module the class came from: other test files re-import `pincer.channels.whatsapp`.
    module_globals = whatsapp.WhatsAppChannel.open.__globals__
    agent = Agent(tmp_path)
    monkeypatch.setitem(module_globals, "NewAClient", agent.new_client)
    monkeypatch.setitem(module_globals, "neonize_log", MagicMock())
    monkeypatch.setitem(module_globals, "_neonize_events", None)
    monkeypatch.setitem(module_globals, "Jid2String", lambda _jid: f"{PHONE}@s.whatsapp.net")
    monkeypatch.setitem(module_globals, "_UNLINK_TIMEOUT", 0.05)
    monkeypatch.setattr(whatsapp_lifecycle, "_POLL_INTERVAL", 0.005)
    monkeypatch.setattr(whatsapp_lifecycle, "_LINKED_ELSEWHERE_GRACE", 0.05)
    for error in ("WhatsAppTimeoutError", "WhatsAppNotAuthorizedError"):
        monkeypatch.setattr(whatsapp_lifecycle, error, module_globals[error])
    # Imported when an id is resolved; other test files leave a stub of `neonize.utils` without it.
    monkeypatch.setitem(sys.modules, "neonize.utils.jid", SimpleNamespace(build_jid=MagicMock()))
    await agent.identity.ensure_table()
    yield agent
    await agent.lifecycle.close()
    if agent.channel._client is not None:
        await agent.channel.reset()


async def test_without_a_linked_account_the_start_only_warns(agent: Agent, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        assert await agent.lifecycle.start() is False

    assert agent.clients == []
    assert not agent.up
    assert "not authorized" in caplog.text
    assert "pincer whatsapp setup" in caplog.text


async def test_a_linked_account_is_up_after_the_start(agent: Agent) -> None:
    agent.linked = True
    start = asyncio.create_task(agent.lifecycle.start())
    await until(lambda: agent.channel._client is not None)
    await agent.connect()

    assert await start is True
    assert agent.up
    assert await agent.lifecycle.authorization() is LinkState.CONNECTED


async def test_with_an_unreadable_store_a_qr_code_means_not_authorized(agent: Agent) -> None:
    agent.linked = None
    start = asyncio.create_task(agent.lifecycle.start())
    await agent.show_qr()

    assert await start is False
    assert agent.clients[0].stopped.is_set()


async def test_a_linked_account_that_connects_late_comes_up_then(agent: Agent, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(whatsapp_lifecycle, "CONNECT_TIMEOUT", 0.01)
    agent.linked = True
    assert await agent.lifecycle.start() is False
    assert await agent.lifecycle.authorization() is LinkState.CONNECTING

    await agent.connect()
    await until(lambda: agent.up)
    assert len(agent.clients) == 1


async def test_a_failed_login_does_not_stop_the_start(agent: Agent, caplog: pytest.LogCaptureFixture) -> None:
    agent.linked = True
    start = asyncio.create_task(agent.lifecycle.start())
    await until(lambda: agent.channel._client is not None)
    await agent.channel._on_client_outdated(agent.clients[0], MagicMock())  # type: ignore[arg-type]

    assert await start is False
    assert "client_outdated" in caplog.text
    assert not agent.up


async def test_a_scan_brings_the_channel_up_and_resolves_the_identities(agent: Agent) -> None:
    await agent.lifecycle.start()
    await agent.router.rebuild_identity_map()  # as at startup, with WhatsApp offline
    assert await agent.identity.find(ChannelType.WHATSAPP, LID) is None

    first, second = (asyncio.create_task(agent.lifecycle.authorization()) for _ in range(2))
    await agent.show_qr(b"one")
    codes = await first, await second
    assert [c.payload for c in codes if isinstance(c, PairingCode)] == [b"one", b"one"]
    assert len(agent.clients) == 1  # one pairing for both

    await agent.show_qr(b"two")
    code = await agent.lifecycle.authorization()
    assert isinstance(code, PairingCode) and code.payload == b"two"

    await agent.scan()
    assert await agent.lifecycle.authorization() is LinkState.CONNECTING  # the login may still fail
    await agent.connect()
    await until(lambda: agent.up)
    async with asyncio.timeout(5):
        while await agent.identity.find(ChannelType.WHATSAPP, LID) != "alice":
            await asyncio.sleep(0.005)

    await agent.connect()  # whatsmeow reports every reconnect
    await asyncio.sleep(0.02)
    assert agent.changes == [["whatsapp"]]


async def test_an_abandoned_pairing_ends_and_the_next_request_starts_another(
    agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_globals = whatsapp.WhatsAppChannel.open.__globals__
    monkeypatch.setitem(module_globals, "_QR_FIRST_WAIT", 0.3)  # when the pairing is first looked at again
    monkeypatch.setitem(module_globals, "_QR_NEXT_GRACE", -60.0)
    request = asyncio.create_task(agent.lifecycle.authorization())
    await agent.show_qr(b"old")
    assert isinstance(await request, PairingCode)
    await agent.session_end()
    assert agent.clients[0].stopped.is_set()

    monkeypatch.setitem(module_globals, "_QR_FIRST_WAIT", 30.0)
    monkeypatch.setitem(module_globals, "_QR_NEXT_GRACE", 5.0)
    request = asyncio.create_task(agent.lifecycle.authorization())
    await agent.show_qr(b"new")
    code = await request
    assert isinstance(code, PairingCode) and code.payload == b"new"
    assert len(agent.clients) == 2


async def test_a_rejected_pairing_is_reported_once(agent: Agent) -> None:
    request = asyncio.create_task(agent.lifecycle.authorization())
    await until(lambda: agent.channel._client is not None)
    await agent.channel._on_client_outdated(agent.clients[0], MagicMock())  # type: ignore[arg-type]
    with pytest.raises(WhatsAppUnavailableError, match="client_outdated"):
        await request

    request = asyncio.create_task(agent.lifecycle.authorization())
    await until(lambda: len(agent.clients) == 2)
    await agent.show_qr()
    assert isinstance(await request, PairingCode)


async def test_no_code_in_time_is_unavailable(agent: Agent, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(whatsapp_lifecycle, "CODE_TIMEOUT", 0.02)
    with pytest.raises(WhatsAppUnavailableError, match="no QR code"):
        await agent.lifecycle.authorization()


async def test_an_account_linked_by_the_cli_is_connected_on_the_next_request(agent: Agent) -> None:
    await agent.lifecycle.start()
    agent.linked = True

    assert await agent.lifecycle.authorization() is LinkState.CONNECTING
    await until(lambda: agent.channel._client is not None)
    await agent.connect()
    await until(lambda: agent.up)


async def test_unlinking_takes_the_channel_offline_and_offers_a_new_code(agent: Agent) -> None:
    agent.linked = True
    start = asyncio.create_task(agent.lifecycle.start())
    await until(lambda: agent.channel._client is not None)
    await agent.connect()
    await start

    agent.linked = False
    await agent.channel._on_logged_out(agent.clients[0], MagicMock())  # type: ignore[arg-type]

    assert not agent.up
    assert agent.changes == [["whatsapp"], []]
    assert agent.clients[0].stopped.is_set()
    request = asyncio.create_task(agent.lifecycle.authorization())
    await agent.show_qr()
    assert isinstance(await request, PairingCode)


async def test_close_ends_a_pairing(agent: Agent) -> None:
    request = asyncio.create_task(agent.lifecycle.authorization())
    await agent.show_qr()
    await request

    await agent.lifecycle.close()

    assert agent.clients[0].stopped.is_set()


async def test_a_refused_login_of_a_linked_account_is_reported(agent: Agent) -> None:
    agent.linked = True
    for attempt in (1, 2):
        assert await agent.lifecycle.authorization() is LinkState.CONNECTING
        assert len(agent.clients) == attempt
        await agent.channel._on_client_outdated(agent.clients[-1], MagicMock())  # type: ignore[arg-type]
        await agent.session_end()
        with pytest.raises(WhatsAppUnavailableError, match="client_outdated"):
            await agent.lifecycle.authorization()


async def test_an_old_failure_is_not_reported(agent: Agent, monkeypatch: pytest.MonkeyPatch) -> None:
    agent.lifecycle._failure = whatsapp_lifecycle._Failure("client_outdated", at=-1000.0)
    request = asyncio.create_task(agent.lifecycle.authorization())
    await agent.show_qr()
    assert isinstance(await request, PairingCode)


async def test_the_wrong_phone_is_reported_after_the_scan(agent: Agent) -> None:
    agent.channel._settings.whatsapp_jid = "492222222222"
    request = asyncio.create_task(agent.lifecycle.authorization())
    await agent.show_qr()
    await request
    await agent.scan()
    assert await agent.lifecycle.authorization() is LinkState.CONNECTING

    await agent.connect()
    await agent.session_end()
    with pytest.raises(WhatsAppUnavailableError, match="PINCER_WHATSAPP_JID"):
        await agent.lifecycle.authorization()
    assert not agent.up


async def test_an_account_unlinked_while_offline_goes_straight_to_a_new_code(agent: Agent) -> None:
    agent.linked = True
    assert await agent.lifecycle.authorization() is LinkState.CONNECTING
    agent.linked = False
    await agent.channel._on_logged_out(agent.clients[0], MagicMock())  # type: ignore[arg-type]
    await agent.session_end()

    request = asyncio.create_task(agent.lifecycle.authorization())
    await until(lambda: len(agent.clients) == 2)
    await agent.show_qr()
    assert isinstance(await request, PairingCode)


async def test_with_an_unreadable_store_a_late_qr_code_turns_the_connect_into_a_pairing(
    agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(whatsapp_lifecycle, "CONNECT_TIMEOUT", 0.01)
    agent.linked = None
    assert await agent.lifecycle.start() is False
    assert await agent.lifecycle.authorization() is LinkState.CONNECTING

    await agent.show_qr(b"late")
    await until(lambda: not agent.lifecycle._session.linked)  # type: ignore[union-attr]
    code = await agent.lifecycle.authorization()
    assert isinstance(code, PairingCode) and code.payload == b"late"


@pytest.mark.parametrize(
    ("event", "reason"),
    [
        ("_on_temporary_ban", "temp_banned"),
        ("_on_client_outdated", "client_outdated"),
        ("_on_stream_replaced", "stream_replaced"),
        ("_on_connect_failure", "connect_failure"),
    ],
)
async def test_a_refusal_while_connected_takes_the_channel_offline_and_is_reported(
    agent: Agent, event: str, reason: str
) -> None:
    agent.linked = True
    start = asyncio.create_task(agent.lifecycle.start())
    await until(lambda: agent.channel._client is not None)
    await agent.connect()
    assert await start is True

    await getattr(agent.channel, event)(agent.clients[0], MagicMock(Reason=1))

    assert not agent.up
    assert agent.changes == [["whatsapp"], []]
    assert agent.clients[0].stopped.is_set()
    with pytest.raises(WhatsAppUnavailableError, match=reason):
        await agent.lifecycle.authorization()

    # The next request tries again.
    assert await agent.lifecycle.authorization() is LinkState.CONNECTING
    await agent.connect()
    await until(lambda: agent.up)


async def test_a_late_failure_of_the_old_client_does_not_touch_the_next_one(agent: Agent) -> None:
    agent.linked = True
    start = asyncio.create_task(agent.lifecycle.start())
    await until(lambda: agent.channel._client is not None)
    await agent.connect()
    await start

    await agent.lifecycle._login_failed()  # waited for the lock until a new client was up

    assert agent.up


async def test_every_request_waiting_for_a_pairing_gets_its_failure(agent: Agent) -> None:
    requests = [asyncio.create_task(agent.lifecycle.authorization()) for _ in range(3)]
    await until(lambda: agent.channel._client is not None)
    await asyncio.sleep(0.02)  # all of them wait for this client
    await agent.channel._on_client_outdated(agent.clients[0], MagicMock())  # type: ignore[arg-type]

    results = await asyncio.gather(*requests, return_exceptions=True)
    assert [type(r) for r in results] == [WhatsAppUnavailableError] * 3
    assert len({str(r) for r in results}) == 1
    assert len(agent.clients) == 1

    # They have reported it: whoever asks next gets a new attempt.
    request = asyncio.create_task(agent.lifecycle.authorization())
    await until(lambda: len(agent.clients) == 2)
    await agent.show_qr()
    assert isinstance(await request, PairingCode)


async def test_an_account_linked_by_the_cli_ends_a_running_pairing(agent: Agent) -> None:
    request = asyncio.create_task(agent.lifecycle.authorization())
    await agent.show_qr()
    assert isinstance(await request, PairingCode)

    agent.linked = True
    assert await agent.lifecycle.authorization() is LinkState.CONNECTING
    assert agent.clients[0].stopped.is_set()
    assert len(agent.clients) == 2
    await agent.connect()
    await until(lambda: agent.up)


async def test_a_scan_that_is_stored_before_it_is_reported_keeps_the_pairing(agent: Agent) -> None:
    request = asyncio.create_task(agent.lifecycle.authorization())
    await agent.show_qr()
    await request

    agent.linked = True  # whatsmeow saves the account first
    request = asyncio.create_task(agent.lifecycle.authorization())
    await asyncio.sleep(0.01)
    await agent.scan()

    assert await request is LinkState.CONNECTING
    assert len(agent.clients) == 1
    assert not agent.clients[0].stopped.is_set()
