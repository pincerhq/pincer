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
