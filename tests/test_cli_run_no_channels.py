"""`pincer run` with no messaging channel: the web chat reaches the agent through the API server,
so the agent runs as long as one of the two is up."""

from __future__ import annotations

import asyncio
import signal
from types import SimpleNamespace
from typing import Any

import pytest

from pincer.cli import run as run_module
from pincer.core.approval import ApprovalOutcome


class _Exited(Exception):
    def __init__(self, code: int) -> None:
        self.code = code


class _Lease:
    def __init__(self) -> None:
        self.ready: list[str] | None = None

    def mark_ready(self, channels: list[str]) -> None:
        self.ready = list(channels)


def test_an_approval_on_a_channel_without_ui_is_unavailable_while_an_approval_channel_is_up() -> None:
    outcome = run_module._approval_without_ui("discord", "send_email", approval_channels=True)

    assert outcome is ApprovalOutcome.UNAVAILABLE


def test_an_approval_on_a_channel_without_ui_runs_when_no_approval_channel_is_up() -> None:
    outcome = run_module._approval_without_ui("discord", "send_email", approval_channels=False)

    assert outcome is ApprovalOutcome.APPROVED


async def test_the_api_server_is_up_once_uvicorn_has_started() -> None:
    server = SimpleNamespace(started=False)

    async def serve() -> None:
        await asyncio.sleep(0.1)
        server.started = True
        await asyncio.Event().wait()

    task = asyncio.create_task(serve())
    try:
        assert await run_module._wait_for_api_server(server, task) is True
    finally:
        task.cancel()


@pytest.mark.parametrize("ends", ["returns", "raises", "is cancelled"])
async def test_the_api_server_is_down_when_serve_ends_before_it_started(ends: str) -> None:
    server = SimpleNamespace(started=False)

    async def serve() -> None:
        if ends == "raises":
            raise RuntimeError("database unreachable")
        if ends == "is cancelled":
            raise asyncio.CancelledError

    task = asyncio.create_task(serve())

    assert await run_module._wait_for_api_server(server, task) is False


async def test_the_api_server_is_down_when_it_never_starts_in_time() -> None:
    server = SimpleNamespace(started=False)
    task = asyncio.create_task(asyncio.Event().wait())
    try:
        assert await run_module._wait_for_api_server(server, task, timeout=0.1) is False
    finally:
        task.cancel()


def test_with_no_channel_and_no_api_server_there_is_nothing_to_serve(capsys: pytest.CaptureFixture[str]) -> None:
    lease = _Lease()

    assert run_module._announce_serving("Pincer", [], False, lease) is False  # type: ignore[arg-type]

    assert "Nothing to serve" in capsys.readouterr().out
    assert lease.ready is None


def test_with_only_the_api_server_the_agent_serves_the_web_chat(capsys: pytest.CaptureFixture[str]) -> None:
    lease = _Lease()

    assert run_module._announce_serving("Pincer", [], True, lease) is True  # type: ignore[arg-type]

    assert "Channels: none (API / web chat only)" in capsys.readouterr().out
    assert lease.ready == []


def test_the_banner_names_the_channels_that_are_up(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_module._announce_serving("Pincer", ["telegram", "slack"], False, None) is True

    assert "Channels: telegram, slack." in capsys.readouterr().out


async def test_a_start_with_nothing_to_serve_shuts_down_what_started(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def start_agent(*_: Any) -> bool:
        return False

    async def shut_down_agent(shutdown: Any, lease: Any, **kwargs: Any) -> None:
        calls.append(kwargs)
        raise _Exited(1)

    monkeypatch.setattr(run_module, "_port_in_use", lambda *_: False)
    monkeypatch.setattr(run_module, "_cancel_on_first_sigterm", lambda: None)
    monkeypatch.setattr(run_module, "_start_agent", start_agent)
    monkeypatch.setattr(run_module, "_shut_down_agent", shut_down_agent)
    settings = SimpleNamespace(dashboard_host="127.0.0.1", dashboard_port=0)

    with pytest.raises(_Exited):
        await run_module._run_agent(settings)  # type: ignore[arg-type]

    assert calls == [{"nothing_to_serve": True}]


async def test_a_shutdown_after_nothing_to_serve_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    def exit_(code: int) -> None:
        raise _Exited(code)

    monkeypatch.setattr(run_module.os, "_exit", exit_)
    sigint = signal.getsignal(signal.SIGINT)
    try:
        with pytest.raises(_Exited) as exited:
            await run_module._shut_down_agent(run_module._Shutdown(), None, nothing_to_serve=True)
    finally:
        signal.signal(signal.SIGINT, sigint)

    assert exited.value.code == 1


class _Channel:
    def __init__(self, outcome: ApprovalOutcome) -> None:
        self.outcome = outcome
        self.asked: list[tuple[str, str]] = []

    async def request_approval(
        self, raw_id: str, tool_name: str, arguments: dict[str, Any], **_: Any
    ) -> ApprovalOutcome:
        self.asked.append((raw_id, tool_name))
        return self.outcome


async def _raw_id(canonical_id: str, ch_name: str) -> str:
    return f"{ch_name}:{canonical_id}"


async def _ask_user(user_id: str, channel: str, question: str) -> str:
    return ""


async def _tool_event(*_: Any) -> None:
    return None


async def test_with_no_messaging_channel_web_chat_still_asks_for_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str, str]] = []

    async def request_web_approval(
        tool_name: str, arguments: dict[str, Any], user_id: str, channel: str
    ) -> ApprovalOutcome:
        asked.append((tool_name, channel))
        return ApprovalOutcome.DENIED

    monkeypatch.setattr("pincer.api.approvals.request_web_approval", request_web_approval)
    agent = SimpleNamespace(_approval_callback=None, _ask_user_callback=None, _tool_event_callback=None)

    callback, channel_approvals = run_module._wire_channel_callbacks(
        agent, tg=None, wa=None, ms=None, raw_id=_raw_id, ask_user=_ask_user, tool_event=_tool_event
    )

    assert agent._approval_callback is callback
    assert await agent._approval_callback("send_email", {}, "usr_1", "web") is ApprovalOutcome.DENIED
    assert asked == [("send_email", "web")]
    # No channel with an approval UI: nothing to ask on, and other channels keep running the tool.
    assert channel_approvals is False
    assert agent._ask_user_callback is None
    assert agent._tool_event_callback is None
    assert await agent._approval_callback("send_email", {}, "usr_1", "discord") is ApprovalOutcome.APPROVED


async def test_with_telegram_up_approvals_go_to_its_chat_and_other_channels_cannot_skip_them() -> None:
    tg = _Channel(ApprovalOutcome.APPROVED)
    agent = SimpleNamespace(_approval_callback=None, _ask_user_callback=None, _tool_event_callback=None)

    _, channel_approvals = run_module._wire_channel_callbacks(
        agent, tg=tg, wa=None, ms=None, raw_id=_raw_id, ask_user=_ask_user, tool_event=_tool_event
    )

    assert channel_approvals is True
    assert agent._ask_user_callback is _ask_user
    assert agent._tool_event_callback is _tool_event
    assert await agent._approval_callback("send_email", {}, "usr_1", "telegram") is ApprovalOutcome.APPROVED
    assert tg.asked == [("telegram:usr_1", "send_email")]
    assert await agent._approval_callback("send_email", {}, "usr_1", "discord") is ApprovalOutcome.UNAVAILABLE


@pytest.mark.parametrize("channel", ["whatsapp", "teams"])
async def test_whatsapp_and_teams_approvals_go_to_their_own_chat(channel: str) -> None:
    up = _Channel(ApprovalOutcome.TIMED_OUT)
    agent = SimpleNamespace(_approval_callback=None, _ask_user_callback=None, _tool_event_callback=None)
    channels = {"tg": None, "wa": up if channel == "whatsapp" else None, "ms": up if channel == "teams" else None}

    run_module._wire_channel_callbacks(agent, **channels, raw_id=_raw_id, ask_user=_ask_user, tool_event=_tool_event)

    assert await agent._approval_callback("send_email", {}, "usr_1", channel) is ApprovalOutcome.TIMED_OUT
    assert up.asked == [(f"{channel}:usr_1", "send_email")]


class _FakeServer:
    """Stands in for the embedded uvicorn server: starts, or fails in `serve()` before it started."""

    def __init__(self, fail: bool) -> None:
        self.started = False
        self.should_exit = False
        self._fail = fail

    async def serve(self) -> None:
        if self._fail:
            raise RuntimeError("audit database unreachable")
        self.started = True
        while not self.should_exit:
            await asyncio.sleep(0.01)


def _api_settings() -> Any:
    from pydantic import SecretStr

    return SimpleNamespace(
        agent_name="Pincer",
        dashboard_host="127.0.0.1",
        dashboard_port=0,
        ngrok_authtoken=SecretStr(""),
        ngrok_domain="",
        voice_enabled=False,
        voice_outbound_enabled=False,
    )


@pytest.mark.parametrize(
    ("fail", "channels", "serving"),
    [(True, {}, False), (False, {}, True), (True, {"signal": SimpleNamespace(name="signal")}, True)],
    ids=["no channel, API fails", "no channel, API up", "a channel, API fails"],
)
async def test_the_agent_serves_only_when_a_channel_or_the_started_api_server_is_up(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fail: bool,
    channels: dict[str, Any],
    serving: bool,
) -> None:
    monkeypatch.setattr(run_module, "_port_in_use", lambda *_: False)
    monkeypatch.setattr("pincer.api.server.create_app", lambda: SimpleNamespace(state=SimpleNamespace()))
    monkeypatch.setattr(run_module, "_embedded_api_server", lambda _config: _FakeServer(fail))
    shutdown = run_module._Shutdown()
    lease = _Lease()

    try:
        result = await run_module._serve_api_and_announce(
            _api_settings(),
            SimpleNamespace(),
            None,
            SimpleNamespace(channels=channels),
            shutdown,
            lease,  # type: ignore[arg-type]
        )
    finally:
        await shutdown.run()

    out = capsys.readouterr().out
    assert result is serving
    assert ("API server started on" in out) is not fail
    assert ("API server failed to start" in out) is fail
    assert lease.ready == ([ch.name for ch in channels.values()] if serving else None)
    assert not shutdown.failed


async def test_a_taken_port_skips_the_api_server(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(run_module, "_port_in_use", lambda *_: True)

    result = await run_module._serve_api_and_announce(
        _api_settings(),
        SimpleNamespace(),
        None,
        SimpleNamespace(channels={}),
        run_module._Shutdown(),
        None,  # type: ignore[arg-type]
    )

    assert result is False
    assert "API server skipped" in capsys.readouterr().out


async def test_a_started_api_server_opens_the_ngrok_tunnel(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from pydantic import SecretStr

    stopped: list[str] = []

    class Tunnel:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def start(self) -> str:
            return "https://pincer.ngrok.app"

        async def stop(self) -> None:
            stopped.append("tunnel")

    monkeypatch.setattr(run_module, "_port_in_use", lambda *_: False)
    monkeypatch.setattr("pincer.api.server.create_app", lambda: SimpleNamespace(state=SimpleNamespace()))
    monkeypatch.setattr(run_module, "_embedded_api_server", lambda _config: _FakeServer(fail=False))
    monkeypatch.setattr("pincer.tunnel.ngrok.NgrokTunnel", Tunnel)
    settings = _api_settings()
    settings.ngrok_authtoken = SecretStr("ngrok-token")
    shutdown = run_module._Shutdown()

    try:
        result = await run_module._serve_api_and_announce(
            settings, SimpleNamespace(), None, SimpleNamespace(channels={}), shutdown, None
        )
    finally:
        await shutdown.run()

    assert result is True
    assert "Ngrok tunnel: https://pincer.ngrok.app" in capsys.readouterr().out
    assert stopped == ["tunnel"]


async def test_an_api_app_that_cannot_be_built_leaves_nothing_to_serve(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def create_app() -> Any:
        raise RuntimeError("bad dashboard config")

    monkeypatch.setattr(run_module, "_port_in_use", lambda *_: False)
    monkeypatch.setattr("pincer.api.server.create_app", create_app)

    result = await run_module._serve_api_and_announce(
        _api_settings(), SimpleNamespace(), None, SimpleNamespace(channels={}), run_module._Shutdown(), None
    )

    out = capsys.readouterr().out
    assert result is False
    assert "API server failed to start: bad dashboard config" in out
    assert "Nothing to serve" in out


async def test_with_voice_on_the_webhook_urls_are_printed(monkeypatch: pytest.MonkeyPatch) -> None:
    printed: list[Any] = []
    monkeypatch.setattr(run_module, "_port_in_use", lambda *_: True)
    monkeypatch.setattr(run_module, "_print_voice_webhook_urls", lambda settings, _console: printed.append(settings))
    settings = _api_settings()
    settings.voice_enabled = True

    await run_module._serve_api_and_announce(
        settings, SimpleNamespace(), None, SimpleNamespace(channels={}), run_module._Shutdown(), None
    )

    assert printed == [settings]


async def test_the_api_app_gets_the_whatsapp_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    app = SimpleNamespace(state=SimpleNamespace())
    monkeypatch.setattr(run_module, "_port_in_use", lambda *_: False)
    monkeypatch.setattr("pincer.api.server.create_app", lambda: app)
    monkeypatch.setattr(run_module, "_embedded_api_server", lambda _config: _FakeServer(fail=False))
    lifecycle: Any = SimpleNamespace()
    shutdown = run_module._Shutdown()

    try:
        await run_module._serve_api_and_announce(
            _api_settings(), SimpleNamespace(), None, SimpleNamespace(channels={}), shutdown, None, lifecycle
        )
    finally:
        await shutdown.run()

    assert app.state.whatsapp is lifecycle


async def test_with_nothing_else_to_serve_a_connecting_whatsapp_is_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_module, "_port_in_use", lambda *_: True)
    channels: dict[str, Any] = {}

    async def settle(_timeout: float) -> None:
        channels["whatsapp"] = SimpleNamespace(name="whatsapp")

    result = await run_module._serve_api_and_announce(
        _api_settings(),
        SimpleNamespace(),
        None,
        SimpleNamespace(channels=channels),
        run_module._Shutdown(),
        None,
        SimpleNamespace(settle=settle),  # type: ignore[arg-type]
    )

    assert result is True


async def test_the_start_goes_on_without_a_linked_whatsapp_account(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from pydantic import SecretStr

    from pincer.channels.router import ChannelRouter

    settings: Any = MagicMock(data_dir=tmp_path, whatsapp_session_db=SecretStr(""), whatsapp_jid="")
    identity: Any = MagicMock()
    router = ChannelRouter(identity)
    channel_map: dict[str, Any] = {}
    shutdown = run_module._Shutdown()

    async with asyncio.timeout(5):
        channel, lifecycle = await run_module._start_whatsapp(
            settings, identity, router, channel_map, AsyncMock(), shutdown, lambda: None
        )
        await shutdown.run()

    assert channel is not None and lifecycle is not None  # approvals stay refused, and it can still be linked
    assert router.channels == channel_map == {}
    assert "WhatsApp not connected" in capsys.readouterr().out
    assert not shutdown.failed


async def test_a_channel_that_goes_offline_during_the_shutdown_does_not_keep_the_others_up() -> None:
    stopped: list[str] = []
    channels: dict[str, Any] = {}

    def channel(name: str) -> Any:
        async def stop() -> None:
            channels.pop("whatsapp", None)
            stopped.append(name)

        return SimpleNamespace(name=name, stop=stop)

    channels.update({name: channel(name) for name in ("telegram", "whatsapp", "voice")})
    shutdown = run_module._Shutdown()
    run_module._stop_channels_on_shutdown(shutdown, SimpleNamespace(channels=channels))

    await shutdown.run()

    assert stopped == ["telegram", "whatsapp", "voice"]
    assert not shutdown.failed
