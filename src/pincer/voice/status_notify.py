"""
Live call status updates to the initiating user (Sprint 1, T1.5).

During an outbound call the user who asked for it gets short status messages
on their originating channel via the ChannelRouter:
    📞 Dialing…  ->  📞 Connected  ->  📞 Call ended — <outcome>

Hard cap: at most one message per stage, three stages per call — never spam.
The notifier callback is wired in cli.py (router.send_to_user); when no
notifier is set (tests, inbound-only deployments) everything is a no-op.

Issue #303: every final report goes through `finalize_report`, which also
writes it into the chat session that asked for the call (the session
reporter) and stores it on the call's `pincer_call_origins` row. That row is
written at dial time, so the routing survives a restart: `hydrate()` reloads
the calls still waiting for their report, and `reconcile()` finalizes the
ones that ended while the process was down.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

    from pincer.voice.engine import CallState

logger = logging.getLogger(__name__)

STAGE_DIALING = "dialing"
STAGE_CONNECTED = "connected"
STAGE_ENDED = "ended"

# Short outcome codes stored with the final report (`report_outcome`).
OUTCOME_COMPLETED = "completed"
OUTCOME_NO_ANSWER = "no-answer"
OUTCOME_BUSY = "busy"
OUTCOME_VOICEMAIL = "voicemail"
OUTCOME_FAILED = "failed"
OUTCOME_CANCELED = "canceled"
OUTCOME_INTERRUPTED = "interrupted"
# The failure codes (`FailureCode` values) that say why nobody was reached.
_NOT_CONNECTED_CODE_BY_FAILURE = {
    "busy": OUTCOME_BUSY,
    "no_answer": OUTCOME_NO_ANSWER,
    "voicemail": OUTCOME_VOICEMAIL,
    "canceled": OUTCOME_CANCELED,
}

# How long a call may ring before it is answered or given up: added to
# `voice_max_call_duration` for the window `hydrate()` reloads.
RINGING_ALLOWANCE_S = 600
# Bound on the whole startup reconcile, so a slow Twilio never holds it open.
RECONCILE_TIMEOUT_S = 60.0
# How long shutdown waits for session notes still being written.
DRAIN_TIMEOUT_S = 10.0
_MAX_TRACKED = 200

# How long a mid-call owner message waits for its chat session before the
# append goes on in the background (the call turn must not stall on a chat lock).
SESSION_APPEND_WAIT_S = 2.0

# append_to_session outcomes
APPEND_NONE = "none"  # nothing to link to: no owner, no chat session, no reporter
APPEND_DONE = "done"  # the note is in the chat session
APPEND_PENDING = "pending"  # still waiting for the chat's turn lock after the wait
APPEND_FAILED = "failed"  # the session write raised


@dataclass
class _OutboundCallInfo:
    user_id: str
    channel: str = ""
    purpose: str = ""
    target_number: str = ""
    language: str = ""
    target_name: str = ""
    instructions: str = ""
    pincer_user_id: str = ""
    # The chat session that asked for the call; "" for calls with no chat
    # (dashboard, scheduled, demo, canary), which skip the session report.
    session_key: str = ""
    # Issue #252: R/W tools the owner granted for this call (make_phone_call
    # allow_tools, validated against the tier table at dial time). In memory
    # only: a call that outlives a restart has lost its live state anyway.
    tool_grants: frozenset[str] = frozenset()
    # On an appointment redial, the SID of the first dial.
    first_call_sid: str = ""
    # What the final report ends with, and when the call is redialled (ISO, "" = it is not).
    report_note: str = ""
    redial_at: str = ""
    # Reloaded from its origin row after a restart: any live state it had is gone.
    restored: bool = False
    # When the call was placed (ISO).
    placed_at: str = ""
    notified_stages: set[str] = field(default_factory=set)


_notifier: Callable[[str, str, str], Awaitable[bool]] | None = None
_session_reporter: Callable[[str, str, str, str], Awaitable[None]] | None = None
_db_path: str = ""
_outbound_calls: dict[str, _OutboundCallInfo] = {}
# Issue #252: the owner make_phone_call recorded on the pre-registered state,
# for a call answered before it was tracked. Read ONLY by the owner-facing call
# tools (owner_info_for_call) — never by the stage notices or the final report,
# whose routing (and its origin row) is track_outbound_call's alone.
_provisional_owners: dict[str, _OutboundCallInfo] = {}
# Calls whose final report is being delivered: a second ending (the /status
# webhook racing the post-call pipeline) must not deliver it again meanwhile.
_finalizing: set[str] = set()
# Detached work (session notes, finalizations shielded from cancellation),
# held so it is not garbage-collected mid-run and so shutdown can wait for it.
_background: set[asyncio.Task[Any]] = set()


def set_status_notifier(notifier: Callable[[str, str, str], Awaitable[bool]] | None) -> None:
    """Install the delivery callback: async (user_id, channel, text) -> bool."""
    global _notifier  # noqa: PLW0603
    _notifier = notifier


def set_session_reporter(reporter: Callable[[str, str, str, str], Awaitable[None]] | None) -> None:
    """Install the chat-session callback: async (pincer_user_id, channel,
    session_key, text) -> None. It adds the final report to the session the
    call was asked for in, so the agent knows how the call went."""
    global _session_reporter  # noqa: PLW0603
    _session_reporter = reporter


def set_report_store(db_path: str | Path | None) -> None:
    """The database the call origins and reports are kept in ("" = memory only)."""
    global _db_path  # noqa: PLW0603
    _db_path = str(db_path or "")


def register_outbound_call(
    call_sid: str,
    user_id: str,
    channel: str = "",
    purpose: str = "",
    target_number: str = "",
    language: str = "",
    target_name: str = "",
    instructions: str = "",
    pincer_user_id: str = "",
    session_key: str = "",
    tool_grants: frozenset[str] | set[str] | list[str] | tuple[str, ...] = (),
    first_call_sid: str = "",
) -> None:
    """Track an outbound call so status updates can reach its initiating user
    (name and instructions ride along into the call prompt). In memory only;
    `track_outbound_call` also persists it."""
    if not call_sid or not user_id:
        return
    _outbound_calls[call_sid] = _OutboundCallInfo(
        user_id=user_id,
        channel=channel,
        purpose=purpose,
        target_number=target_number,
        language=language,
        target_name=target_name,
        instructions=instructions,
        pincer_user_id=pincer_user_id,
        session_key=session_key,
        tool_grants=frozenset(tool_grants or ()),
        first_call_sid=first_call_sid,
        placed_at=datetime.now(UTC).isoformat(),
    )
    while len(_outbound_calls) > _MAX_TRACKED:
        _outbound_calls.pop(next(iter(_outbound_calls)), None)


def _origin_values(call_sid: str, info: _OutboundCallInfo, created_at: str) -> dict[str, Any]:
    """The routing part of a call's origin row."""
    return {
        "call_sid": call_sid,
        "user_id": info.user_id,
        "pincer_user_id": info.pincer_user_id,
        "channel": info.channel,
        "session_key": info.session_key,
        "language": info.language,
        "target_number": info.target_number,
        "target_name": info.target_name,
        "purpose": info.purpose,
        "instructions": info.instructions,
        "first_call_sid": info.first_call_sid,
        "created_at": created_at,
    }


async def track_outbound_call(call_sid: str, user_id: str, **fields: Any) -> None:
    """`register_outbound_call`, then write the call's origin row.

    The in-memory record stays the read path; the row is what a restart
    rebuilds it from. Best effort: a database error is logged and the call
    goes on with in-memory tracking only.
    """
    register_outbound_call(call_sid, user_id, **fields)
    info = _outbound_calls.get(call_sid)
    service = await _store()
    if info is None or service is None:
        return
    try:
        await service.save_call_origin(_origin_values(call_sid, info, info.placed_at))
    except Exception:
        logger.warning("Call origin not saved [%s] — its report will not survive a restart", call_sid, exc_info=True)


def get_call_user(call_sid: str) -> str:
    info = _outbound_calls.get(call_sid)
    return info.user_id if info else ""


def get_call_language(call_sid: str) -> str:
    """Language of a tracked outbound call ('' if unknown)."""
    info = _outbound_calls.get(call_sid)
    return info.language if info else ""


def set_provisional_owner(
    call_sid: str,
    user_id: str,
    *,
    channel: str = "",
    pincer_user_id: str = "",
    session_key: str = "",
    target_number: str = "",
    target_name: str = "",
    tool_grants: frozenset[str] | set[str] = frozenset(),
) -> None:
    """Remember the pre-dial owner of a call that is not tracked yet (#252).

    Tracking, once it lands, always wins (owner_info_for_call reads it first)."""
    if not call_sid or not user_id:
        return
    _provisional_owners[call_sid] = _OutboundCallInfo(
        user_id=user_id,
        channel=channel,
        pincer_user_id=pincer_user_id,
        session_key=session_key,
        target_number=target_number,
        target_name=target_name,
        tool_grants=frozenset(tool_grants),
    )
    while len(_provisional_owners) > _MAX_TRACKED:
        _provisional_owners.pop(next(iter(_provisional_owners)), None)


def owner_info_for_call(call_sid: str) -> _OutboundCallInfo | None:
    """The owner routing the in-call tools use: the tracking, else the
    provisional pre-dial owner of a call answered before it was tracked."""
    return _outbound_calls.get(call_sid) or _provisional_owners.get(call_sid)


def owner_id_for_call(call_sid: str) -> str:
    """The Pincer identity of the user who placed a call ("" if none).

    The key the owner's chat recall searches memory under. Only a real
    identity counts: a call with none (or a shared synthetic initiator such
    as the website demo, the dashboard or the canary) has no owner memory, so
    nothing keyed by it is readable on another call of the same surface."""
    from pincer.voice.tool_policy import is_owner_identity

    info = owner_info_for_call(call_sid)
    if info is None or not is_owner_identity(info.pincer_user_id):
        return ""
    return info.pincer_user_id


def get_call_info(call_sid: str) -> _OutboundCallInfo | None:
    return _outbound_calls.get(call_sid)


def clear_call(call_sid: str) -> None:
    """Stop tracking a call (after its final message has been delivered)."""
    _outbound_calls.pop(call_sid, None)
    _provisional_owners.pop(call_sid, None)


async def send_user_message(user_id: str, channel: str, text: str) -> bool:
    """Deliver a one-off message through the installed notifier, outside the
    per-call stage tracking (used by the appointment retry policy, whose
    updates span several call SIDs)."""
    if _notifier is None or not user_id:
        return False
    try:
        return await _notifier(user_id, channel, text)
    except Exception:
        logger.exception("Direct user notify failed [%s]", user_id)
        return False


async def notify_stage(call_sid: str, stage: str, text: str) -> bool:
    """Send one status message for a stage; repeat calls for a stage are dropped."""
    info = _outbound_calls.get(call_sid)
    if not info or _notifier is None:
        return False
    if stage in info.notified_stages:
        return False
    info.notified_stages.add(stage)
    try:
        return await _notifier(info.user_id, info.channel, text)
    except Exception:
        logger.exception("Status notify failed [%s, %s]", call_sid, stage)
        return False


async def notify_dialing(call_sid: str) -> bool:
    info = _outbound_calls.get(call_sid)
    detail = f" {info.target_number}" if info and info.target_number else ""
    return await notify_stage(call_sid, STAGE_DIALING, f"📞 Dialing{detail}…")


async def notify_connected(call_sid: str) -> bool:
    return await notify_stage(call_sid, STAGE_CONNECTED, "📞 Connected")


async def notify_ended(
    call_sid: str,
    outcome: str = "",
    *,
    outcome_code: str = "",
    failure_code: str = "",
    ended_at: datetime | None = None,
    state: CallState | None = None,
) -> bool:
    """Final status of a call that gets no post-call report — always sent
    exactly once, including on failure paths.

    Its call row is written if it has none: from `state`, or from
    `failure_code` and `ended_at` when the call has no state.
    """
    text = f"📞 Call ended — {outcome}" if outcome else "📞 Call ended — preparing summary"
    return await _finalize_without_pipeline(
        call_sid, text, outcome_code, failure_code=failure_code, ended_at=ended_at, state=state
    )


def _not_connected_code(provider_status: str, failure_code: str) -> str:
    """Why nobody was reached, when Twilio's status or the failure code says ("" otherwise)."""
    if provider_status in (OUTCOME_BUSY, OUTCOME_NO_ANSWER, OUTCOME_FAILED, OUTCOME_CANCELED):
        return provider_status
    return _NOT_CONNECTED_CODE_BY_FAILURE.get(failure_code, "")


def outcome_code_for(provider_status: str = "", failure_code: str = "") -> str:
    """The short `report_outcome` code for a call that reached nobody, from
    Twilio's status when it has one, else from the failure code."""
    code = _not_connected_code(provider_status, failure_code)
    if code:
        return code
    return OUTCOME_COMPLETED if failure_code in ("", "none") else OUTCOME_FAILED


def final_outcome_code(completed: bool, end_code: str = "", provider_status: str = "") -> str:
    """The `report_outcome` code of a call that had state, the same whichever
    path reports it (the post-call pipeline or a fallback): the reason nobody
    was reached when Twilio's status or the end code names one, else whether
    the call completed."""
    code = _not_connected_code(provider_status, end_code)
    if code:
        return code
    return OUTCOME_COMPLETED if completed else OUTCOME_FAILED


async def set_redial_at(call_sid: str, redial_at: datetime) -> None:
    """Store when a call is dialled again, whatever becomes of its report: the
    report may still be coming, be on its way, or be out already.

    Args:
        call_sid: The call nobody answered.
        redial_at: When the next attempt is due.
    """
    value = redial_at.astimezone(UTC).isoformat()
    info = await ensure_tracked(call_sid)
    if info is not None:
        info.redial_at = value  # for an origin row that is only written with the report
    service = await _store()
    if service is None:
        return
    try:
        await service.set_redial_at(call_sid, value)
    except Exception:
        logger.warning("Redial time not stored [%s]", call_sid, exc_info=True)


def expected_redial_at(redial_at: str | None, max_call_duration_s: int) -> str | None:
    """A stored `redial_at` while its report can still come, else None.

    Pending redials live in memory, so a restart drops them and nothing clears
    the stored time. Once the attempt would have rung and talked its longest,
    no report is coming any more.
    """
    due = _utc(redial_at)
    if due is None or datetime.now(UTC) > due + _longest_call(max_call_duration_s):
        return None
    return redial_at


def _longest_call(max_call_duration_s: int) -> timedelta:
    """From the dial to the end of the longest call, ringing included."""
    return timedelta(seconds=max_call_duration_s + RINGING_ALLOWANCE_S)


async def add_report_note(call_sid: str, text: str) -> bool:
    """End the call's coming final report with a note, so it reaches everyone the report does.

    Args:
        call_sid: The call whose report is still to come.
        text: The note.

    Returns:
        False when no report is coming (the call is not tracked, or its report is
        already on its way): the caller then sends the text itself.
    """
    info = await ensure_tracked(call_sid)
    if info is None or call_sid in _finalizing or STAGE_ENDED in info.notified_stages:
        return False
    info.report_note = f"{info.report_note}\n{text}" if info.report_note else text
    return True


async def finalize_report(call_sid: str, text: str, outcome: str = "") -> bool:
    """Deliver a call's final report, once, everywhere it belongs.

    1. Stores it on the call's origin row. A row that already holds a report
       (a duplicate after a restart) stops here: nothing is sent twice.
    2. Pushes it to the initiating user's channel (the ENDED stage).
    3. Adds it to the chat session that asked for the call, when known.

    Returns whether the channel push was delivered. The call is no longer
    tracked afterwards.
    """
    if call_sid in _finalizing:
        return False
    _finalizing.add(call_sid)
    try:
        info = _outbound_calls.get(call_sid) or await _load_info(call_sid)
        if info is None or STAGE_ENDED in info.notified_stages:
            return False
        if info.report_note:
            text = f"{text}\n{info.report_note}"
        if not await _claim_report(call_sid, info, outcome, text):
            logger.info("Report for %s was already delivered — not sending it again", call_sid)
            return False
        delivered = await notify_stage(call_sid, STAGE_ENDED, text)
        if info.session_key and _session_reporter is not None:
            # Detached: the note waits for the chat's turn lock, and that turn
            # may stay open for minutes (an approval prompt). The callers here
            # hang up voicemail and answer Twilio webhooks; they must not wait.
            _spawn(_report_to_session(call_sid, info, text), name=f"call-report-note-{call_sid}")
        return delivered
    finally:
        _outbound_calls.pop(call_sid, None)
        _provisional_owners.pop(call_sid, None)
        _finalizing.discard(call_sid)


def _spawn(coro: Coroutine[Any, Any, Any], *, name: str) -> asyncio.Task[Any]:
    task = asyncio.create_task(coro, name=name)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def _report_to_session(call_sid: str, info: _OutboundCallInfo, text: str) -> None:
    if _session_reporter is None:
        return
    target = info.target_name or info.target_number or call_sid
    note = f"📞 Call report ({target}):\n{text}"
    try:
        await _session_reporter(info.pincer_user_id or info.user_id, info.channel, info.session_key, note)
    except Exception:
        logger.exception("Call report not added to its chat session [%s]", call_sid)


async def append_to_session(call_sid: str, text: str, *, wait_s: float | None = None) -> str:
    """Add a mid-call note to the chat session that asked for the call (#252).

    Waits at most ``wait_s`` (the call turn is waiting on this); a note still
    queued behind the chat's turn lock then lands in the background, and the
    caller is told it is ``APPEND_PENDING`` — not that it landed.
    """
    info = owner_info_for_call(call_sid)
    if info is None or not info.session_key or _session_reporter is None:
        return APPEND_NONE
    reporter = _session_reporter
    # Session routing, like the final report (_report_to_session) — not a memory key.
    owner, channel, session_key = info.pincer_user_id or info.user_id, info.channel, info.session_key

    async def _append() -> str:
        try:
            await reporter(owner, channel, session_key, text)
        except Exception:
            logger.exception("Owner message not added to its chat session [%s]", call_sid)
            return APPEND_FAILED
        return APPEND_DONE

    task = _spawn(_append(), name=f"call-owner-note-{call_sid}")
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=SESSION_APPEND_WAIT_S if wait_s is None else wait_s)
    except TimeoutError:
        return APPEND_PENDING


async def drain(timeout: float = DRAIN_TIMEOUT_S) -> None:
    """Wait for detached session notes and finalizations (shutdown, tests)."""
    pending = set(_background)
    if not pending:
        return
    _, still_running = await asyncio.wait(pending, timeout=timeout)
    if still_running:
        logger.warning("%d call report task(s) still running at shutdown", len(still_running))


async def _store() -> Any:
    """The calls service on the report store, or None (none configured, or unusable)."""
    if not _db_path:
        return None
    try:
        from pincer.services.voice import CallsService

        return await CallsService.for_path(Path(_db_path))
    except Exception:
        logger.warning("Call report store unavailable", exc_info=True)
        return None


async def _claim_report(call_sid: str, info: _OutboundCallInfo, outcome: str, text: str) -> bool:
    """Write the report to the origin row; False only when the row already
    holds one. A missing row is written whole, and a database error lets the
    report go out anyway: losing it is worse than a rare duplicate."""
    service = await _store()
    if service is None:
        return True
    now = datetime.now(UTC).isoformat()
    try:
        if await service.complete_call_report(call_sid, outcome, text, now, info.redial_at or None):
            return True
        row = await service.get_call_origin(call_sid)
        if row is not None:
            if row.get("reported_at"):
                return False
            # The dial-time insert landed between the UPDATE and this read (a
            # call over before `make_phone_call` returned): claim it now.
            await service.complete_call_report(call_sid, outcome, text, now, info.redial_at or None)
            return True
        await service.save_call_origin(
            {
                **_origin_values(call_sid, info, now),
                "report_outcome": outcome,
                "report_text": text,
                "reported_at": now,
                "redial_at": info.redial_at or None,
            }
        )
    except Exception:
        logger.warning("Call report not stored [%s]", call_sid, exc_info=True)
    return True


def _info_from_row(row: dict[str, Any]) -> _OutboundCallInfo:
    return _OutboundCallInfo(
        user_id=str(row.get("user_id") or ""),
        channel=str(row.get("channel") or ""),
        purpose=str(row.get("purpose") or ""),
        target_number=str(row.get("target_number") or ""),
        language=str(row.get("language") or ""),
        target_name=str(row.get("target_name") or ""),
        instructions=str(row.get("instructions") or ""),
        pincer_user_id=str(row.get("pincer_user_id") or ""),
        session_key=str(row.get("session_key") or ""),
        first_call_sid=str(row.get("first_call_sid") or ""),
        restored=True,
        placed_at=str(row.get("created_at") or ""),
    )


async def _load_info(call_sid: str) -> _OutboundCallInfo | None:
    """The routing of an untracked call from its unreported origin row (one
    whose report is due before `hydrate()` got to it, or evicted from memory)."""
    service = await _store()
    if service is None or not call_sid:
        return None
    try:
        row = await service.get_call_origin(call_sid)
    except Exception:
        logger.debug("Call origin lookup failed [%s]", call_sid, exc_info=True)
        return None
    if row is None or row.get("reported_at") or not row.get("user_id"):
        return None
    info = _info_from_row(row)
    _outbound_calls.setdefault(call_sid, info)
    return _outbound_calls[call_sid]


async def ensure_tracked(call_sid: str) -> _OutboundCallInfo | None:
    """The call's routing, from memory or else its unreported origin row."""
    return _outbound_calls.get(call_sid) or await _load_info(call_sid)


async def hydrate(max_call_duration_s: int) -> list[str]:
    """Reload the calls still waiting for their final report after a restart.

    Only calls placed within `max_call_duration_s` plus the ringing allowance:
    anything older has ended, and its report is lost with the process that
    had its state (see `reconcile`). Returns the SIDs reloaded.
    """
    service = await _store()
    if service is None:
        return []
    cutoff = datetime.now(UTC) - _longest_call(max_call_duration_s)
    try:
        rows = await service.list_unreported_since(cutoff.isoformat())
    except Exception:
        logger.warning("Call origins not reloaded — reports of calls placed before the restart are lost", exc_info=True)
        return []
    loaded: list[str] = []
    for row in rows:
        call_sid = str(row.get("call_sid") or "")
        if not call_sid or not row.get("user_id") or call_sid in _outbound_calls:
            continue
        _outbound_calls[call_sid] = _info_from_row(row)
        loaded.append(call_sid)
    if loaded:
        logger.info("Reloaded %d outbound call(s) awaiting their report", len(loaded))
    return loaded


def interrupted_report(call_sid: str) -> str:
    """The report of a call that was live when the process restarted."""
    from pincer.voice.prompts import get_prompt

    info = _outbound_calls.get(call_sid)
    language = info.language if info else ""
    target = (info.target_name or info.target_number) if info else ""
    return str(get_prompt("CALL_INTERRUPTED_REPORT", language)).format(target=target or "unknown")


async def _finalize_without_pipeline(
    call_sid: str,
    text: str,
    outcome_code: str,
    *,
    failure_code: str = "",
    ended_at: datetime | None = None,
    state: CallState | None = None,
) -> bool:
    """Deliver the final report of a call the post-call pipeline did not report.

    The pipeline writes a call's row and links the report to its thread.
    Without it both happen here, or the thread would show the call as purged,
    with no status (issue #438). No row, no link.
    """
    info = await ensure_tracked(call_sid)
    if (
        info is not None
        and (state is not None or failure_code)
        and await _ensure_row(call_sid, info, failure_code, ended_at, state)
    ):
        text = await _link_to_thread(call_sid, text, info.language)
    return await finalize_report(call_sid, text, outcome_code)


def _ended_state(call_sid: str, info: _OutboundCallInfo, failure_code: str, ended_at: datetime | None) -> CallState:
    """The state of a call that has none here, as far as its origin tells:
    what `history_row` needs. An unknown end is the start, as in
    `CallRepository.close_open`: no duration rather than the downtime's."""
    from pincer.voice.engine import CallDirection, CallState

    ended = _utc(ended_at)
    placed_at = _utc(info.placed_at) or ended or datetime.now(UTC)
    return CallState(
        call_sid=call_sid,
        direction=CallDirection.OUTBOUND,
        caller_number=info.target_number,  # as the engine registers an outbound call
        target_number=info.target_number,
        language=info.language,
        engine_type="",
        pincer_user_id=info.pincer_user_id,
        started_at=placed_at,
        # Twilio's clock counts whole seconds: never before the start.
        ended_at=max(placed_at, ended or placed_at),
        metadata={"failure_code": failure_code},
    )


def _utc(moment: datetime | str | None) -> datetime | None:
    """A stored or reported time in UTC; None when there is none, or it is unreadable."""
    if not moment:
        return None
    try:
        parsed = datetime.fromisoformat(moment) if isinstance(moment, str) else moment
        return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    except (AttributeError, TypeError, ValueError):
        logger.warning("Unreadable call time %r", moment)
        return None


async def _ensure_row(
    call_sid: str, info: _OutboundCallInfo, failure_code: str, ended_at: datetime | None, state: CallState | None
) -> bool:
    """Write the ended call's row unless it has one; whether it has one now.
    Best effort throughout: the report matters more than the row."""
    service = await _store()
    if service is None:
        return False
    try:
        ended = state or _ended_state(call_sid, info, failure_code, ended_at)
        await service.add_ended_call(ended.history_row())
    except Exception:
        logger.warning("Call row not stored [%s]", call_sid, exc_info=True)
        return False
    return True


async def _link_to_thread(call_sid: str, text: str, language: str) -> str:
    """The report with its thread's header and link; unchanged when the call has no thread."""
    from pincer.voice.threads import get_thread_manager

    try:
        return await get_thread_manager().decorate_call_report(call_sid, text, language)
    except Exception:
        logger.warning("Thread of call %s not found for its report", call_sid, exc_info=True)
        return text


async def finalize_interrupted(call_sid: str, ended_at: datetime | None = None) -> bool:
    """Finalize a call whose live state was lost to a restart."""
    from pincer.observability.failure_codes import FailureCode

    return await _finalize_without_pipeline(
        call_sid,
        interrupted_report(call_sid),
        OUTCOME_INTERRUPTED,
        failure_code=str(FailureCode.SHUTDOWN),
        ended_at=ended_at,
    )


async def finalize_not_connected(call_sid: str, status: str, ended_at: datetime | None = None) -> bool:
    """Finalize a call Twilio reports as never connected (busy, no-answer, …)."""
    from pincer.observability.failure_codes import NOT_CONNECTED_STATUS
    from pincer.voice.outcome import render_not_connected_report

    info = _outbound_calls.get(call_sid)
    language = info.language if info else ""
    target = (info.target_name or info.target_number) if info else ""
    failure_code = str(NOT_CONNECTED_STATUS[status])
    report = render_not_connected_report(target or "unknown", call_sid, failure_code, language)
    return await _finalize_without_pipeline(
        call_sid, report, outcome_code_for(status), failure_code=failure_code, ended_at=ended_at
    )


async def reconcile(
    call_sids: list[str],
    fetch_end: Callable[[str], Awaitable[tuple[str, datetime | None]]],
    has_live_state: Callable[[str], bool],
    *,
    timeout: float = RECONCILE_TIMEOUT_S,
) -> None:
    """Finalize reloaded calls that ended while the process was down.

    - Over without connecting (busy, no-answer, failed, canceled): the usual
      not-connected report.
    - `completed` with no live state here: it was connected when the process
      died, and its transcript went with it — the interrupted report.
    - Still live (queued, ringing, in-progress) or unknown: left for the
      /status callback to finish.

    Bounded by `timeout` as a whole; meant to run as a background task, off
    the startup path. Calls not reached in time wait for their /status.
    """
    try:
        await asyncio.wait_for(_reconcile(call_sids, fetch_end, has_live_state), timeout)
    except TimeoutError:
        logger.warning("Reconciling reloaded calls timed out — the rest wait for their /status callback")
    except Exception:
        logger.exception("Reconciling reloaded calls failed")


async def _reconcile(
    call_sids: list[str],
    fetch_end: Callable[[str], Awaitable[tuple[str, datetime | None]]],
    has_live_state: Callable[[str], bool],
) -> None:
    from pincer.observability.failure_codes import NOT_CONNECTED_STATUS

    for call_sid in call_sids:
        if call_sid not in _outbound_calls or has_live_state(call_sid):
            continue
        try:
            status, ended_at = await fetch_end(call_sid)
        except Exception:
            logger.info("Status of reloaded call %s unknown — leaving it to /status", call_sid, exc_info=True)
            continue
        # Shielded: the overall timeout (or shutdown) must not cancel a
        # finalization after it claimed the report but before it sent it, or
        # the report would be marked delivered and never go out.
        if status in NOT_CONNECTED_STATUS:
            await asyncio.shield(
                _spawn(finalize_not_connected(call_sid, status, ended_at), name=f"reconcile-{call_sid}")
            )
        elif status == "completed":
            await asyncio.shield(_spawn(finalize_interrupted(call_sid, ended_at), name=f"reconcile-{call_sid}"))


def _reset_for_tests() -> None:
    global _notifier, _session_reporter, _db_path  # noqa: PLW0603
    _notifier = None
    _session_reporter = None
    _db_path = ""
    _outbound_calls.clear()
    _provisional_owners.clear()
    _finalizing.clear()
    for task in _background:
        task.cancel()
    _background.clear()
