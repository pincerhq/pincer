"""
Voice channel — phone calls as a first-class Pincer channel.

Implements BaseChannel for voice, mapping Twilio calls to the same
messaging abstraction used by Telegram, WhatsApp, and Discord.
Voice sessions share memory with text channels via cross-channel identity.

Sprint 1 hardening: every call gets a driven CallStateMachine with an enforced
timeout watchdog (a timeout is a spoken, polite exit — never silence), LLM
errors escalate to a graceful goodbye instead of looping, a TranscriptLogger
records both sides for the post-call truthfulness assertion, and call end
always leaves the machine in COMPLETED/FAILED and messages the initiating user.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pincer.channels.base import BaseChannel, ChannelType, IncomingMessage, MessageHandler
from pincer.db.session_keys import call_session_key
from pincer.exceptions import LLMOutputTruncatedError
from pincer.observability.failure_codes import FailureCode, classify_failure
from pincer.voice import call_end
from pincer.voice.engine import (
    END_CODE_KEY,
    ENDED_BY_DASHBOARD,
    ENDED_BY_KEY,
    PLAYOUT_VERDICTS_KEY,
    PROVIDER_STATUS_KEY,
    SPEECH_FAILURE_KEY,
    UTTERANCE_MARKERS,
    CallDirection,
    current_playout_id,
    set_end_cause,
)
from pincer.voice.metrics import VoiceMetricsRegistry
from pincer.voice.state_machine import CallPhase, CallStateMachine
from pincer.voice.transcript import (
    CALL_ENDED_REASON,
    CANCELLED,
    INTERRUPTED,
    NOT_PLAYED_STATES,
    UNDELIVERED,
    Speaker,
    TranscriptLogger,
)

if TYPE_CHECKING:
    from pincer.config import Settings
    from pincer.voice.engine import CallState, VoiceEngine
    from pincer.voice.in_call_tools import InCallToolGate
    from pincer.voice.receptionist.session import ReceptionSession

logger = logging.getLogger(__name__)

# Phases whose timeout still counts as a successful call outcome
_BENIGN_TIMEOUT_PHASES = {
    CallPhase.CONFIRM,
    CallPhase.ENDING,
    # Sprint 12: a receptionist caller going quiet is a polite, spoken exit
    CallPhase.RECEPTION_INTENT,
    CallPhase.FAQ_ANSWER,
    CallPhase.TAKE_MESSAGE,
    CallPhase.AFTER_HOURS,
}

# Phases where the caller simply hanging up is a NORMAL ending ("thanks, bye"
# + click happens in conversation phases all the time). A hangup only counts
# as failed when it interrupts an in-flight action or an error state.
_BENIGN_HANGUP_PHASES = _BENIGN_TIMEOUT_PHASES | {
    CallPhase.INTENT_CAPTURE,
    CallPhase.FREEFORM,
    CallPhase.TRANSFERRING,  # the call left us for <Dial> — that is the plan
}

# Consecutive agent-brain errors tolerated before ending the call gracefully
MAX_CONSECUTIVE_ERRORS = 2
# Turn-trace failure label for a turn cut off by max_tokens
_OUTPUT_TRUNCATED = "output_truncated"
# Consecutive turns cut off by max_tokens before ending the call (issue #345, Q8d).
# Counted apart from brain errors: neither counter moves the other.
MAX_CONSECUTIVE_TRUNCATIONS = 3

WATCHDOG_INTERVAL_S = 2.0

# T7.2: graceful shutdown — a deploy/SIGTERM drains active calls with a spoken
# ending (never dead air), bounded so shutdown can't hang on a broken call.
SHUTDOWN_DRAIN_TIMEOUT_S = 60.0
SHUTDOWN_SPEECH_TIMEOUT_S = 10.0
# Post-call reports run an LLM request; a hung provider must not block
# shutdown forever.
POSTCALL_DRAIN_TIMEOUT_S = 30.0
# History-row writes left at shutdown: local database writes, so short.
CALL_ROW_DRAIN_TIMEOUT_S = 10.0

# The engine's per-utterance STT stamps (UTTERANCE_MARKERS) are snapshotted
# when the utterance is handed off, because the engine clears them as soon as
# the hand-off returns — long before the turn's trace is opened.


def _log_truncated_turn(call_sid: str, error: LLMOutputTruncatedError) -> None:
    """One WARNING line, no traceback: a cut-off is a limit to tune, not a crash."""
    logger.warning(
        "Voice turn [%s] cut off at max_tokens: %d of %d output tokens",
        call_sid,
        error.output_tokens,
        error.max_tokens,
    )


class VoiceChannel(BaseChannel):
    """Phone call channel — bridges Twilio voice to the Pincer agent."""

    channel_type = ChannelType.VOICE

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._handler: MessageHandler | None = None
        self._engine: VoiceEngine | None = None
        self._stream_agent: Any = None  # Sprint 5: enables the streaming turn path
        self._state_machines: dict[str, CallStateMachine] = {}
        self._response_queues: dict[str, asyncio.Queue[str]] = {}
        self._transcripts: dict[str, TranscriptLogger] = {}
        self._error_counts: dict[str, int] = {}
        self._truncation_counts: dict[str, int] = {}
        self._active_turns: dict[str, asyncio.Task[None]] = {}
        # ConversationRelay barge-in: the turn it cancelled, and what Twilio
        # says the caller heard. A line that turn was still sending is logged
        # only as it unwinds — after mark_interrupted ran — and is judged here.
        self._interrupted_turns: dict[str, tuple[asyncio.Task[None], str]] = {}
        # Why the call's speech was last cancelled (`_cancel_active_turn`'s
        # reason): a line cut mid-send is logged with it as its delivery reason.
        self._cancel_causes: dict[str, str] = {}
        # Barge-in: caller utterances are handled off the transport's read loop
        # (see _on_caller_speech). The lock keeps one call's utterances in
        # arrival order; the tasks are held so call end can cancel them.
        self._utterance_tasks: dict[str, set[asyncio.Task[None]]] = {}
        self._speech_locks: dict[str, asyncio.Lock] = {}
        self._turn_counters: dict[str, int] = {}
        self._watchdog_task: asyncio.Task[None] | None = None
        self._post_call_processor: Any = None
        self._postcall_tasks: dict[str, asyncio.Task[Any]] = {}
        # Sprint 11: one in-call tool gate per live call (tiers, approval modes)
        self._tool_gates: dict[str, InCallToolGate] = {}
        # pending hangups (farewell → grace period → end_call) and the calls
        # whose current turn is a reply to the other party's goodbye
        self._hangup_tasks: dict[str, asyncio.Task[None]] = {}
        self._farewell_turns: set[str] = set()
        # Sprint 12: inbound receptionist controller per call
        self._reception_sessions: dict[str, ReceptionSession] = {}
        self._tools: Any = None  # ToolRegistry, for the receptionist's reads/writes
        # Telephony telemetry: the turn currently being traced per call. Kept
        # here (not on the task) so a barge-in can close the PREVIOUS turn's
        # trace as cancelled rather than leaving it open forever.
        self._turn_traces: dict[str, Any] = {}
        # The write of each call's history row in flight (start, then end; see
        # _record_call_start). The end write waits for the start write.
        self._call_row_tasks: dict[str, asyncio.Task[None]] = {}
        self.metrics = VoiceMetricsRegistry()

    def set_stream_agent(self, agent: Any) -> None:
        """Enable the Sprint 5 streaming pipeline: LLM tokens are cut at
        sentence boundaries and shipped to TTS while the model is still
        writing. Without it, turns fall back to the blocking handler path."""
        self._stream_agent = agent

    @property
    def name(self) -> str:
        return "voice"

    def set_engine(self, engine: VoiceEngine) -> None:
        self._engine = engine
        engine.set_on_speech(self._on_caller_speech)
        engine.set_on_barge_in(self._on_barge_in)
        engine.set_on_call_end(self._handle_call_end)
        if hasattr(engine, "set_on_call_start"):
            engine.set_on_call_start(self._handle_call_start)
        if hasattr(engine, "set_on_transfer_end"):
            engine.set_on_transfer_end(self._handle_transfer_end)
        if hasattr(engine, "set_on_transfer_settled"):
            engine.set_on_transfer_settled(self._handle_transfer_settled)
        engine.metrics_registry = self.metrics

    def set_tool_registry(self, tools: Any) -> None:
        """Sprint 12: the receptionist reads free/busy and writes bookings
        through the registry (via the Sprint 11 gate)."""
        self._tools = tools

    async def _handle_transfer_end(self, call_sid: str) -> None:
        """The <Dial> is over and the call is ours again. The receptionist
        session normally moved the phase already; without one (e.g. no session
        resolver) the call would stay in the untimed TRANSFERRING phase."""
        sm = self._state_machines.get(call_sid)
        if sm is not None and sm.phase == CallPhase.TRANSFERRING:
            sm.transition(CallPhase.TAKE_MESSAGE, "transfer_ended")

    async def _handle_transfer_settled(self, call_sid: str, outcome: str) -> None:
        """A timed-out transfer redirect was settled outside any turn (see
        VoiceEngine._settle_unconfirmed_redirect). ``not_applied``: the caller
        is still in the relay, waiting in silence, so the receptionist apologizes
        and takes a message; it speaks through its gate, which logs the line in
        the transcript like any other agent line. ``hung_up``: the caller left
        before any <Dial>; record that before the engine finalizes the call.
        ``applied_late``: a redirect given up as not applied went live after all."""
        if outcome == "applied_late":
            # The redirect went live after all: back to the untimed phase, or
            # the phase timeouts would hang up a bridged call. Forced: the
            # conversation may have moved on (CONFIRM, VERIFY, EXECUTE) to a
            # phase the transition table has no TRANSFERRING exit from.
            sm = self._state_machines.get(call_sid)
            if sm is not None and not sm.is_terminal and sm.phase != CallPhase.TRANSFERRING:
                sm.force_phase(CallPhase.TRANSFERRING, "transfer_applied_late")
            # Nothing may end or talk into the bridged call: a farewell hangup
            # already scheduled would hang up on the caller, and a turn still
            # in flight speaks into a closed relay and moves a phase it no
            # longer owns. Cancelled, not awaited: the engine holds the call's
            # lock while it reports this.
            self._cancel_hangup(call_sid)
            self._cancel_active_turn(call_sid, reason="transfer_applied_late")
            return
        session = self._reception_sessions.get(call_sid)
        if session is None:
            return
        if outcome == "not_applied":
            await session.speak(await session.on_transfer_failed())
        elif outcome == "hung_up":
            session.on_transfer_abandoned()

    async def _handle_call_start(self, call_sid: str, state: CallState) -> None:
        """Engine registered a call: start tracking now (silence rule, receptionist greeting)."""
        # Before the tool gate exists: who is on the line decides its scope.
        await self._resolve_caller(call_sid, state)
        try:
            self._ensure_call_tracking(call_sid, state)
        except Exception:
            logger.exception("Call-start tracking failed [%s]", call_sid)
        try:
            await self._prepare_thread_context(call_sid, state)
        except Exception:
            logger.exception("Thread context preparation failed [%s]", call_sid)
        # The briefing goes into the call's own transcript, so "what was the
        # agent told to do?" is answerable from the record the user can open,
        # not only from the logs of the process that placed the call.
        from pincer.voice.briefing import briefing_from_state, record_briefing

        record_briefing(self._transcripts.get(call_sid), briefing_from_state(state))
        self._record_call_start(state)

    # ── Call history row ──────────────────────────────────
    #
    # Written at call start (no `ended_at`) and closed at teardown, so the call
    # is in the history even when the post-call pipeline never runs; the
    # pipeline's own save, keyed on `call_sid` too, fills in the rest. Both
    # writes run off the call's path: a busy database must delay neither the
    # greeting nor the teardown (which the dashboard's hang-up waits on).

    async def _calls_service(self) -> Any | None:
        db_path = getattr(self._settings, "db_path", None)
        if not isinstance(db_path, (str, Path)) or not str(db_path):
            return None
        from pincer.services.voice.calls import CallsService

        return await CallsService.for_path(Path(str(db_path)))

    def _track_call_row(self, call_sid: str, coro: Any) -> None:
        task: asyncio.Task[None] = asyncio.create_task(coro, name=f"voice-call-row-{call_sid}")
        self._call_row_tasks[call_sid] = task

        def _forget(done: asyncio.Task[None]) -> None:
            if self._call_row_tasks.get(call_sid) is done:
                del self._call_row_tasks[call_sid]

        task.add_done_callback(_forget)

    def _record_call_start(self, state: CallState) -> None:
        async def _write() -> None:
            try:
                calls = await self._calls_service()
                if calls is not None:
                    await calls.record_call_start(state.history_row(ended=False))
            except Exception:
                logger.warning("Call row start not saved [%s]", state.call_sid, exc_info=True)

        self._track_call_row(state.call_sid, _write())

    def _record_call_end(self, state: CallState) -> None:
        started = self._call_row_tasks.get(state.call_sid)

        async def _write() -> None:
            if started is not None:
                await asyncio.wait({started})  # never raises; the start logs its own errors
            try:
                calls = await self._calls_service()
                if calls is not None:
                    await calls.record_call_end(state.history_row())
            except Exception:
                logger.warning("Call row end not saved [%s]", state.call_sid, exc_info=True)

        self._track_call_row(state.call_sid, _write())

    async def _close_orphaned_call_rows(self) -> None:
        """Rows a previous process opened and never closed (a crash, a kill
        mid-call). Nothing is live before this channel starts, so every open
        row is one: left alone, the history would show it active for good."""
        try:
            calls = await self._calls_service()
            if calls is None:
                return
            closed = await calls.close_open_calls(str(FailureCode.SHUTDOWN))
        except Exception:
            logger.warning("Closing orphaned call rows failed", exc_info=True)
            return
        if closed:
            logger.warning("Closed %d call row(s) left open by a previous run", closed)

    async def _resolve_caller(self, call_sid: str, state: CallState) -> None:
        """Mark the call as a registered user's or a guest's.

        The remote party — the caller on an inbound call, the callee on an
        outbound one — is a registered user when their number is a confirmed
        phone of an identity. Anything else, a failed lookup included, is a
        guest: the narrower scope is the safe default.

        Only an inbound call becomes the caller's own (`pincer_user_id`: its
        row, transcript, memory). An outbound call stays with the user who
        placed it; the callee's identity only widens the tool scope.
        """
        from pincer.voice.tool_policy import CALLER_GUEST, CALLER_USER, META_CALLER_CLASS, META_REMOTE_USER

        state.metadata[META_CALLER_CLASS] = CALLER_GUEST
        state.metadata[META_REMOTE_USER] = ""
        outbound = state.direction == CallDirection.OUTBOUND
        number = (state.target_number or state.caller_number) if outbound else state.caller_number
        if not number:
            return
        try:
            from pincer.db.engine import get_database_url
            from pincer.services.identity import IdentityService

            owner = await IdentityService(get_database_url(self._settings.db_path)).user_for_confirmed_phone(number)
        except Exception:
            logger.warning(
                "Caller identity lookup failed [%s] — treating the caller as a guest", call_sid, exc_info=True
            )
            return
        if owner:
            state.metadata[META_CALLER_CLASS] = CALLER_USER
            state.metadata[META_REMOTE_USER] = owner
            if not outbound:
                state.pincer_user_id = owner
        logger.info("Call party [%s]: %s", call_sid, f"registered user {owner}" if owner else "guest")

    def _resolve_principal(self, call_sid: str, state: CallState, kind: str) -> str:
        """Issue #252: on whose authority the agent acts on this call.

        The one place it is decided, from the call kind `_create_tool_gate`
        just resolved: ``owner`` only for an outbound ``generic`` call with a
        known initiating user — make_phone_call's tracking, or the owner it
        recorded on the pre-registered state for a call answered before the
        tracking landed (that owner is then handed to the call tools as the
        call's provisional owner) — and only when that user is a real Pincer
        identity (`is_owner_identity`). Everything else is ``remote``. Always
        overwritten here, so no earlier value of the keys survives.
        """
        from pincer.voice import status_notify
        from pincer.voice.tool_policy import (
            CALL_KIND_GENERIC,
            META_OWNER_CHANNEL,
            META_OWNER_GRANTS,
            META_OWNER_PINCER_ID,
            META_OWNER_SESSION,
            META_OWNER_USER,
            META_PRINCIPAL,
            META_REMOTE_IS_OWNER,
            META_REMOTE_USER,
            PRINCIPAL_OWNER,
            PRINCIPAL_REMOTE,
            is_owner_identity,
        )

        principal = PRINCIPAL_REMOTE
        grants: frozenset[str] = frozenset()
        owner_identity = ""
        if kind == CALL_KIND_GENERIC and state.direction == CallDirection.OUTBOUND:
            info = status_notify.get_call_info(call_sid)
            pending_owner = str(state.metadata.get(META_OWNER_USER) or "")
            # A real identity is required: a synthetic initiator (website
            # demo, dashboard, canary) is shared by every call it places, so
            # its calls stay `remote`. Once tracked, the tracking decides —
            # the pre-dial owner is only the fallback for an untracked call.
            if info is not None and info.user_id and is_owner_identity(info.pincer_user_id):
                principal = PRINCIPAL_OWNER
                grants = frozenset(info.tool_grants)
                owner_identity = info.pincer_user_id
            elif info is None and pending_owner and is_owner_identity(state.metadata.get(META_OWNER_PINCER_ID)):
                principal = PRINCIPAL_OWNER
                grants = frozenset(state.metadata.get(META_OWNER_GRANTS) or ())
                owner_identity = str(state.metadata.get(META_OWNER_PINCER_ID) or "")
                status_notify.set_provisional_owner(
                    call_sid,
                    pending_owner,
                    channel=str(state.metadata.get(META_OWNER_CHANNEL) or ""),
                    pincer_user_id=str(state.metadata.get(META_OWNER_PINCER_ID) or ""),
                    session_key=str(state.metadata.get(META_OWNER_SESSION) or ""),
                    target_number=state.target_number,
                    target_name=state.target_name,
                    tool_grants=grants,
                )
        state.metadata[META_PRINCIPAL] = principal
        state.metadata[META_OWNER_GRANTS] = grants
        # The owner answering their own phone: the callee's confirmed-phone
        # identity is the identity that placed the call. No identity on
        # either side never matches.
        remote = str(state.metadata.get(META_REMOTE_USER) or "")
        state.metadata[META_REMOTE_IS_OWNER] = bool(
            principal == PRINCIPAL_OWNER and owner_identity and remote == owner_identity
        )
        if principal == PRINCIPAL_OWNER:
            logger.info("Call principal [%s]: owner (grants: %s)", call_sid, sorted(grants) or "none")
        return principal

    @staticmethod
    def _session_key(state: CallState) -> str:
        """The call's own LLM session. Keyed by call, not by number: two calls
        with the same party (an inbound one while an outbound one is live)
        must never share or clear each other's history."""
        return call_session_key(state.call_sid)

    async def _prepare_thread_context(self, call_sid: str, state: CallState) -> None:
        """Sprint 13 §4.3/§7: resolve this call's thread and freeze its prompt
        block onto the call state.

        Computed ONCE, at call start, for two reasons: the per-turn system
        prompt is built synchronously, and a block that cannot change mid-call
        is a bounded prompt by construction.

        For inbound calls this also performs the caller-ID match — which
        affects grouping and reporting only. What the *conversation* may know
        is decided by ``build_context`` from PINCER_THREAD_INBOUND_CONTEXT,
        and in the default `off` mode that is nothing at all.
        """
        from pincer.voice.threads import KIND_INBOUND_MATCHED, ThreadError, get_thread_manager

        manager = get_thread_manager(self._settings)
        direction = "inbound" if state.direction == CallDirection.INBOUND else "outbound"
        thread_id = await manager.thread_for_call(call_sid)

        if not thread_id and direction == "inbound":
            window = int(getattr(self._settings, "thread_match_window_days", 7) or 0)
            match = await manager.find_open_by_number(state.caller_number, within_days=window)
            if match is not None:
                try:
                    await manager.attach(call_sid, match.thread_id, KIND_INBOUND_MATCHED)
                    thread_id = match.thread_id
                    logger.info("Inbound call %s matched thread %s", call_sid, thread_id)
                except ThreadError as e:
                    logger.info("Inbound thread match not attached [%s]: %s", call_sid, e)

        state.metadata["thread_id"] = thread_id
        state.metadata["thread_context"] = (
            await manager.build_context(thread_id, direction, self._settings) if thread_id else ""
        )

    def set_post_call_processor(self, processor: Any) -> None:
        """Install the Sprint 3 post-call pipeline (report/memory/follow-ups)."""
        self._post_call_processor = processor

    async def start(self, handler: MessageHandler) -> None:
        self._handler = handler
        await self._close_orphaned_call_rows()
        logger.info("Voice channel started")

    async def stop(self) -> None:
        if self._watchdog_task:
            self._watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watchdog_task
            self._watchdog_task = None
        for call_sid in list(self._hangup_tasks):
            self._cancel_hangup(call_sid)
        # A reply still being generated must not keep talking under the
        # shutdown goodbye below, nor outlive the channel.
        await self._cancel_all_turns()
        # T7.2: graceful drain — every active call hears the spoken
        # ERROR_RECOVERY ending (in its call language) before the hangup;
        # a deploy must never be dead air mid-conversation.
        if self._engine:
            try:
                async with asyncio.timeout(SHUTDOWN_DRAIN_TIMEOUT_S):
                    # Side by side, not one after another: each goodbye has to
                    # play out before its hangup, so a serial drain spent a
                    # goodbye's length per call and ran out of time at load.
                    calls = list(self._engine.get_active_calls())
                    results = await asyncio.gather(*(self._drain_call(sid) for sid in calls), return_exceptions=True)
                    for call_sid, result in zip(calls, results, strict=True):
                        if isinstance(result, Exception):
                            logger.error("Shutdown drain failed for %s", call_sid, exc_info=result)
            except TimeoutError:
                logger.error("Shutdown drain exceeded %.0fs — force-ending remaining calls", SHUTDOWN_DRAIN_TIMEOUT_S)
                for call_sid in list(self._engine.get_active_calls()):
                    # The deploy cut these too. A terminal state machine is the
                    # call whose goodbye finished before the deadline: it keeps
                    # the outcome `_speak_shutdown_ending` gave it.
                    sm = self._state_machines.get(call_sid)
                    state = self._engine.get_call_state(call_sid)
                    if state is not None and (sm is None or not sm.is_terminal):
                        set_end_cause(state, FailureCode.SHUTDOWN)
                    with contextlib.suppress(Exception):
                        await self._engine.end_call(call_sid)
            # every hangup above has gone out; the aiohttp session must not
            # outlive the loop
            with contextlib.suppress(Exception):
                await self._engine.aclose()
        # The drained calls' history rows, bounded like the reports below.
        if self._call_row_tasks:
            await asyncio.wait(set(self._call_row_tasks.values()), timeout=CALL_ROW_DRAIN_TIMEOUT_S)
        # The drained calls' failure reports are user-facing (the initiator
        # must learn the call was cut) — let them finish before exiting,
        # bounded so a hung LLM request can't block shutdown indefinitely.
        tasks = list(self._postcall_tasks.values())
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=POSTCALL_DRAIN_TIMEOUT_S)
            for task in pending:
                logger.warning("Post-call report did not finish before shutdown — cancelling: %s", task.get_name())
                task.cancel()
        logger.info("Voice channel stopped")

    async def _drain_call(self, call_sid: str) -> None:
        """Goodbye, then hangup, for one call of a shutdown drain."""
        assert self._engine is not None
        await self._speak_shutdown_ending(call_sid)
        try:
            await self._engine.end_call(call_sid)
        except Exception:
            logger.exception("Error ending call %s during shutdown", call_sid)

    async def _speak_shutdown_ending(self, call_sid: str) -> None:
        """Polite spoken exit for a call interrupted by shutdown (Sprint 1
        rules: a forced ending is a spoken ending, never silence)."""
        from pincer.voice.prompts import get_prompt

        language, formality = self._call_language(call_sid)
        messages = get_prompt("PHASE_TIMEOUT_MESSAGES", language, formality) or {}
        goodbye = messages.get("error_recovery") or str(get_prompt("DEFAULT_TIMEOUT_MESSAGE", language, formality))

        if self._engine:
            # Whatever the reply had queued must not play first: on Media
            # Streams seconds of it can sit in Twilio's buffer, and the goodbye
            # would wait behind them past the drain timeout.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    self._engine.interrupt_speech(call_sid, by_caller=False), timeout=SHUTDOWN_SPEECH_TIMEOUT_S
                )
            with contextlib.suppress(Exception):
                async with asyncio.timeout(SHUTDOWN_SPEECH_TIMEOUT_S):
                    await self._say(call_sid, goodbye, state="shutdown")
                    # On Media Streams the goodbye is at Twilio within
                    # milliseconds; hanging up now would cut it off.
                    await self._engine.wait_for_playout(call_sid)
        sm = self._state_machines.get(call_sid)
        if sm and not sm.is_terminal:
            # Same rule as a phase timeout: a call already wrapping up in a
            # benign phase heard a clean, complete goodbye, so the deploy that
            # cut it is not a failed call. Marking every drained call FAILED
            # skewed the failure-rate dashboards and alerts on every restart
            # that landed with active traffic.
            phase = sm.phase
            terminal = CallPhase.COMPLETED if phase in _BENIGN_TIMEOUT_PHASES else CallPhase.FAILED
            sm.force_terminal(terminal, reason=f"shutdown_{phase.value}")
        state = self._engine.get_call_state(call_sid) if self._engine else None
        if state is not None and (sm is None or state.metadata.get("answered_at") is None):
            # Still ringing (state machines are created at answer, but keyed on
            # `answered_at` so a call tracked early is covered too), or no state
            # machine to carry the reason: the deploy is recorded as the cause.

            set_end_cause(state, FailureCode.SHUTDOWN)

    async def send(self, user_id: str, text: str, **kwargs: Any) -> None:
        """Send a text response to the active voice call for this user.

        In voice mode, the engine converts the text to speech. Raises when
        there's no active call to speak into, instead of logging and
        swallowing — the live in-call reply path (`_handle_speech`) always
        has `call_sid` on hand and speaks via the engine directly, so it never
        goes through this method; only tool-invoked sends (send_file,
        send_image, generate_image) use the user_id lookup below, and those
        need to know delivery didn't happen rather than reporting false
        success back to the LLM (issue #162).
        """
        call_sid = kwargs.get("call_sid", "")
        if not call_sid:
            call_sid = self._find_active_call_for_user(user_id)

        if not call_sid or not self._engine:
            raise RuntimeError(f"No active call for user {user_id!r} to send speech")

        await self._say(call_sid, text, sm=self._state_machines.get(call_sid))

    # ── Call tracking ─────────────────────────────────────

    def _ensure_call_tracking(self, call_sid: str, state: CallState) -> CallStateMachine:
        """Lazily create the state machine, transcript, and metrics for a call."""
        sm = self._state_machines.get(call_sid)
        if sm is None:
            sm = CallStateMachine(call_sid, is_outbound=state.direction == CallDirection.OUTBOUND)
            sm.start_call()
            self._state_machines[call_sid] = sm
            # Sprint 9 (T9.1): one "started" datapoint per call, and the cost
            # accumulator that per-turn LLM spend is attributed into.
            from pincer.observability.call_costs import begin_call
            from pincer.observability.metrics import record_call_started

            begin_call(call_sid)
            record_call_started(
                direction=str(state.direction),
                engine=state.engine_type,
                language=str(state.language or ""),
            )
        if call_sid not in self._transcripts:
            self._transcripts[call_sid] = TranscriptLogger(call_sid)
        if call_sid not in self._tool_gates:
            self._tool_gates[call_sid] = self._create_tool_gate(call_sid, state, sm)
        if call_sid not in self._reception_sessions:
            session = self._create_reception_session(call_sid, state, sm)
            if session is not None:
                self._reception_sessions[call_sid] = session
        self.metrics.get_or_start(call_sid, engine=state.engine_type)
        self._start_watchdog()
        return sm

    def _receptionist_call(self, state: CallState) -> bool:
        from pincer.voice.receptionist.profile import receptionist_active

        return state.direction == CallDirection.INBOUND and receptionist_active(self._settings)

    def _create_reception_session(
        self, call_sid: str, state: CallState, sm: CallStateMachine
    ) -> ReceptionSession | None:
        """Sprint 12: inbound + receptionist enabled → the session owns the call."""
        if not self._receptionist_call(state):
            return None
        from pincer.voice.receptionist.profile import get_profile
        from pincer.voice.receptionist.session import ReceptionSession

        profile = get_profile()
        if profile is None:
            return None
        session = ReceptionSession(
            call_sid=call_sid,
            state=state,
            sm=sm,
            settings=self._settings,
            profile=profile,
            gate=self._tool_gates.get(call_sid),
            tools=self._tools,
            transcript=self._transcripts.get(call_sid),
            engine=self._engine,
        )
        session.start()
        logger.info("Receptionist session started [%s]: open=%s", call_sid, session.is_open)
        return session

    def get_reception_session(self, call_sid: str) -> ReceptionSession | None:
        return self._reception_sessions.get(call_sid)

    def _create_tool_gate(self, call_sid: str, state: CallState, sm: CallStateMachine) -> InCallToolGate:
        """Sprint 11: per-call tool scope (§5.3) + the gate that enforces it.

        Set once at call creation: appointment calls (Sprint 6) get the fixed
        scheduling set, the receptionist its own; a generic call's scope
        depends on whether the other party is a registered user (see
        `_resolve_caller`). The initiating user (never the callee) is the
        approval target for `user` mode.
        """
        from pincer.voice import scheduling, status_notify
        from pincer.voice.in_call_tools import InCallToolGate
        from pincer.voice.tool_policy import (
            CALL_KIND_APPOINTMENT,
            CALL_KIND_GENERIC,
            CALL_KIND_RECEPTIONIST,
            META_CALL_KIND,
            META_OWNER_CHANNEL,
            META_OWNER_USER,
            META_REMOTE_IS_OWNER,
            PRINCIPAL_OWNER,
            allowed_tools_for_call,
            caller_class_of,
            owner_grants_of,
        )

        if self._receptionist_call(state):
            kind = CALL_KIND_RECEPTIONIST  # Sprint 12 §9: the public line's exact, minimal tool set
        elif (
            scheduling.get_appointment(call_sid) is not None
            or state.metadata.get(META_CALL_KIND) == CALL_KIND_APPOINTMENT
        ):
            kind = CALL_KIND_APPOINTMENT
        else:
            kind = CALL_KIND_GENERIC
        caller = caller_class_of(state)
        principal = self._resolve_principal(call_sid, state, kind)
        allowed = allowed_tools_for_call(
            self._settings,
            kind=kind,
            direction=str(state.direction),
            caller_class=caller,
            principal=principal,
            owner_grants=owner_grants_of(state),
            remote_is_owner=state.metadata.get(META_REMOTE_IS_OWNER) is True,
        )
        info = status_notify.get_call_info(call_sid)
        if info is not None and info.user_id:
            target: tuple[str, str] = (info.user_id, info.channel)
        elif principal == PRINCIPAL_OWNER and state.metadata.get(META_OWNER_USER):
            # Answered before make_phone_call tracked it: the owner it recorded pre-dial.
            target = (str(state.metadata[META_OWNER_USER]), str(state.metadata.get(META_OWNER_CHANNEL) or ""))
        else:
            # Inbound: the OWNER (never the caller) approves `user`-mode writes —
            # not state.pincer_user_id, which is the caller's identity on a
            # call from a confirmed phone.
            target = (str(getattr(self._settings, "default_user_id", "") or ""), "")
        logger.info(
            "In-call tool scope [%s]: %s (%s, %s, principal=%s) -> %s",
            call_sid,
            kind,
            state.direction,
            caller,
            principal,
            sorted(allowed),
        )
        return InCallToolGate(
            call_sid=call_sid,
            state=state,
            sm=sm,
            settings=self._settings,
            transcript=self._transcripts.get(call_sid),
            engine=self._engine,
            approval_target=target,
            allowed_tools=allowed,
            requires_approval=self._call_requires_approval,
        )

    def _call_requires_approval(self, name: str, arguments: dict[str, Any] | None = None) -> bool:
        """The standard approval policy for a registered caller's write.

        Fail closed: a tool the registry does not know (or no registry at
        all) is confirmed out loud — `ToolRegistry.requires_approval` alone
        would answer False for it.
        """
        tools = self._tools
        if tools is None or name not in tools.list_tools():
            return True
        return bool(tools.requires_approval(name, arguments))

    def get_tool_gate(self, call_sid: str) -> InCallToolGate | None:
        return self._tool_gates.get(call_sid)

    def get_transcript(self, call_sid: str) -> TranscriptLogger | None:
        return self._transcripts.get(call_sid)

    def _start_watchdog(self) -> None:
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watchdog_loop(), name="voice-watchdog")

    async def _watchdog_loop(self) -> None:
        """Enforce PHASE_TIMEOUTS: a timed-out phase gets a spoken, polite exit
        and a graceful hangup — never silence, never a stuck state machine.

        Sprint 9 (T9.2) adds the stuck-call reaper: a call that outlives
        `voice_max_call_duration` + grace has escaped the phase timeouts
        entirely (that is what "stuck" means), so it is force-ended and paged.
        Every extra second costs telephony minutes and holds a line open.
        """
        try:
            while True:
                await asyncio.sleep(WATCHDOG_INTERVAL_S)
                # Sprint 12 §10.1: receptionist silence rule (re-prompt once, then hang up)
                for session in list(self._reception_sessions.values()):
                    with contextlib.suppress(Exception):
                        await session.check_silence()
                await self._enforce_phase_timeouts()
                try:
                    await self._reap_stuck_calls()
                except Exception:
                    logger.exception("Stuck-call reaper failed")
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Voice watchdog error")

    async def _enforce_phase_timeouts(self) -> None:
        """One watchdog pass over the phase timeouts. A call the engine marks
        transferring is bridged to a human (or may be: a late-applied redirect),
        whatever phase the session got to, so it is not ours to time: the same
        source of truth the stuck-call reaper uses."""
        # Per-call guard: one bad call must not stop timeout
        # enforcement for every other concurrently active call.
        for call_sid, sm in list(self._state_machines.items()):
            if sm.is_terminal or not sm.check_timeout():
                continue
            state = self._engine.get_call_state(call_sid) if self._engine else None
            if state is not None and state.metadata.get("transferring"):
                continue
            try:
                await self._handle_phase_timeout(call_sid, sm)
            except Exception:
                logger.exception("Phase timeout handling failed [%s]", call_sid)

    async def _reap_stuck_calls(self) -> None:
        """Force-end and page on calls past max_duration + grace (T9.2)."""
        if self._engine is None:
            return
        from pincer.observability.golden_signals import stuck_calls

        try:
            signal = stuck_calls(self._settings, self._engine.get_active_calls())
        except Exception:
            logger.debug("Stuck-call scan failed", exc_info=True)
            return
        if not signal.value:
            return

        for entry in signal.detail.get("stuck", []):
            call_sid = str(entry.get("call_sid", ""))
            logger.error(
                "Stuck call detected [%s]: %ss > %ss limit%s — force-ending",
                call_sid,
                entry.get("elapsed_seconds"),
                entry.get("limit_seconds"),
                " (transfer)" if entry.get("transferring") else "",
            )
            # Recorded on the call itself: a stuck call that was never answered
            # has no state machine whose reason would say so.
            state = self._engine.get_call_state(call_sid)
            if state is not None:
                set_end_cause(state, FailureCode.STUCK)
            sm = self._state_machines.get(call_sid)
            if sm is not None and not sm.is_terminal:
                sm.force_terminal(CallPhase.FAILED, reason="stuck_max_duration_exceeded")
            with contextlib.suppress(Exception):
                await self._engine.end_call(call_sid)

        await self._page_stuck_calls(signal)

    async def _page_stuck_calls(self, signal: Any) -> None:
        try:
            from pincer.observability.alerts import Alert, Severity, deliver

            await deliver(
                self._settings,
                [
                    Alert(
                        rule="stuck_calls",
                        severity=Severity.PAGE,
                        title=f"{int(signal.value)} stuck call(s) force-ended",
                        # per call: a transferred call has a different limit
                        detail=", ".join(
                            f"{c.get('call_sid')}: {c.get('elapsed_seconds')}s > {c.get('limit_seconds')}s limit"
                            + (" (transfer)" if c.get("transferring") else "")
                            for c in signal.detail.get("stuck", [])
                        ),
                        value=signal.value,
                        threshold=0.0,
                        runbook="docs/operations/runbook.md#stuck-call",
                        context=signal.detail,
                    )
                ],
            )
        except Exception:
            logger.exception("Stuck-call alert delivery failed")

    def _call_language(self, call_sid: str) -> tuple[str, str]:
        """(language, de_formality) for a call — for localized canned lines."""
        from pincer.voice.language import de_formality

        state = self._engine.get_call_state(call_sid) if self._engine else None
        language = str(getattr(state, "language", "") or "en") if state else "en"
        return language[:2], de_formality(self._settings)

    async def _handle_phase_timeout(self, call_sid: str, sm: CallStateMachine) -> None:
        phase = sm.phase
        language, formality = self._call_language(call_sid)
        message = sm.get_timeout_message(language, formality)
        logger.info("Phase timeout [%s]: %s — speaking exit and ending call", call_sid, phase)

        if self._engine:
            with contextlib.suppress(Exception):
                await self._say(call_sid, message, state=str(phase))

        terminal = CallPhase.COMPLETED if phase in _BENIGN_TIMEOUT_PHASES else CallPhase.FAILED
        sm.force_terminal(terminal, reason=f"timeout_{phase.value}")

        if self._engine:
            with contextlib.suppress(Exception):
                await self._engine.end_call(call_sid)

    # ── Live conversation ─────────────────────────────────

    def _build_voice_system(self, state: CallState, sm: CallStateMachine) -> str:
        """Per-turn system prompt. Delegates to the single assembly function so
        every surface that can start a call — chat tool, dashboard API,
        scheduler retry — produces the same prompt for the same call."""
        from pincer.voice.prompt_assembly import build_voice_system_prompt

        session = self._reception_sessions.get(state.call_sid)
        return build_voice_system_prompt(
            state,
            self._settings,
            sm,
            reception_block=session.system_block() if session is not None else "",
        )

    def _call_brief(self, state: CallState, language: str, formality: str) -> str:
        """The call's reason-and-goal block (kept as a method for callers that want just
        this part; the assembly itself lives in voice/prompt_assembly.py)."""
        from pincer.voice.prompt_assembly import build_call_briefing_block

        return build_call_briefing_block(state, self._settings, language, formality)

    # ── Ending the call ───────────────────────────────────

    def _hangup_pending(self, call_sid: str) -> bool:
        task = self._hangup_tasks.get(call_sid)
        return task is not None and not task.done()

    def _cancel_hangup(self, call_sid: str) -> None:
        task = self._hangup_tasks.pop(call_sid, None)
        if task is not None and not task.done():
            task.cancel()

    def _after_agent_turn(self, call_sid: str, sm: CallStateMachine, spoken_text: str, end_requested: bool) -> None:
        """Schedule the hangup if the reply carried [END_CALL] or answered a goodbye.

        Not when the goodbye failed to play: the call must not go silent on a
        farewell the caller never heard. The failed send logged its reason, and
        a Media Streams TTS failure has already taken its spoken-fallback exit.
        """
        answered_farewell = call_sid in self._farewell_turns
        self._farewell_turns.discard(call_sid)
        if (end_requested or answered_farewell) and self._farewell_undelivered(call_sid):
            logger.warning("Goodbye not delivered [%s] — hangup not scheduled", call_sid)
            return
        if end_requested:
            self._schedule_hangup(call_sid, sm, spoken_text, "agent_end_call")
        elif answered_farewell:
            self._schedule_hangup(call_sid, sm, spoken_text, "caller_farewell")

    def _farewell_undelivered(self, call_sid: str) -> bool:
        """Did the reply just spoken fail to deliver its goodbye?

        Judged on the reply's lines that say goodbye, or on all of them when
        none does ([END_CALL] after a plain closing line).
        """
        transcript = self._transcripts.get(call_sid)
        if transcript is None:
            return False
        reply = transcript.current_reply()
        state = self._engine.get_call_state(call_sid) if self._engine else None
        language = str(getattr(state, "language", "") or "en")[:2]
        goodbyes = [e for e in reply if call_end.contains_farewell(e.text, language)] or reply
        return bool(goodbyes) and all(e.state == UNDELIVERED for e in goodbyes)

    def _schedule_hangup(self, call_sid: str, sm: CallStateMachine, spoken_text: str, reason: str) -> None:
        """Hang up once the farewell has played plus the grace period.
        Idempotent; a real utterance during the wait cancels it."""
        if self._engine is None or sm.is_terminal or self._hangup_pending(call_sid):
            return
        try:
            grace = float(getattr(self._settings, "voice_hangup_grace_s", 2.0))
        except (TypeError, ValueError):
            grace = 2.0
        delay = call_end.estimate_speech_seconds(spoken_text) + max(0.0, grace)
        logger.info("Hangup scheduled [%s] in %.1fs (%s)", call_sid, delay, reason)
        self._hangup_tasks[call_sid] = asyncio.create_task(
            self._hangup_after(call_sid, sm, delay, reason), name=f"voice-hangup-{call_sid}"
        )

    async def _hangup_after(self, call_sid: str, sm: CallStateMachine, delay: float, reason: str) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        self._hangup_tasks.pop(call_sid, None)
        if self._engine is None:
            return
        state = self._engine.get_call_state(call_sid)
        if state is None:
            return  # already gone (other side hung up first)
        if state.metadata.get("transferring"):
            # The caller is in a <Dial> (a transfer that went live late): the
            # bridge, not the farewell, ends this call.
            logger.info("Hangup skipped [%s]: the call is being transferred", call_sid)
            return
        if not sm.is_terminal:
            sm.force_terminal(CallPhase.COMPLETED, reason=reason)
        with contextlib.suppress(Exception):
            await self._engine.end_call(call_sid)

    def _time_context(self, language: str, formality: str) -> str:
        from pincer.voice.prompt_assembly import build_time_context

        return build_time_context(self._settings, language, formality)

    # ── turn tracing (telephony telemetry) ───────────────────

    def _open_turn_trace(
        self, call_sid: str, state: CallState, arrival_ns: int | None, markers: dict[str, Any] | None = None
    ) -> Any:
        """Start the trace for this caller utterance and date its STT stages.

        The response clock starts at the caller's MEASURED speech end when the
        engine observed one (Media Streams, via Deepgram word times). On
        ConversationRelay there is no such observation — Twilio endpoints
        internally — so it starts when the transcript reached us, which is
        later than reality by the endpointing wait. The difference is recorded
        as `response_latency_source` rather than papered over.

        `markers` is the utterance's STT stamps as snapshotted at hand-off;
        without it they are read from the live call metadata.
        """
        from pincer.voice.telemetry import hooks as telemetry
        from pincer.voice.telemetry.schema import EventName

        if markers is None:
            markers = state.metadata
        speech_end_ns = markers.get("speech_end_ns")
        trace = telemetry.start_turn(call_sid, speech_end_ns=speech_end_ns)
        if trace is None:
            return None
        self._turn_traces[call_sid] = trace
        arrival = arrival_ns if arrival_ns is not None else telemetry.now_ns()
        speech_start_ns = markers.get("speech_start_ns")
        partial_ns = markers.get("first_partial_ns")
        if speech_start_ns:
            trace.stamp(EventName.STT_SPEECH_START, at_ns=int(speech_start_ns))
        if partial_ns:
            trace.stamp(EventName.STT_PARTIAL, at_ns=int(partial_ns))
        if speech_end_ns:
            trace.stamp(EventName.STT_SPEECH_END, at_ns=int(speech_end_ns))
            # The transcript arriving IS the endpointing decision on this
            # pipeline: Deepgram emits the final only once it has decided the
            # utterance ended.
            trace.stamp(
                EventName.ENDPOINT_DECISION,
                at_ns=arrival,
                configured_endpointing_ms=state.metadata.get("stt_endpointing_ms"),
                configured_utterance_end_ms=state.metadata.get("stt_utterance_end_ms"),
            )
        trace.stamp(EventName.STT_FINAL, at_ns=arrival, engine=state.engine_type)
        return trace

    def _close_turn_trace(self, call_sid: str, reason: str = "", *, own: Any = None) -> None:
        """Finish the open trace for this call, if any. Idempotent.

        `own` names the caller's own trace. Given one, the dict entry is only
        removed when it is still that trace — the identity check the streaming
        cleanup already makes — so a turn that has been superseded closes ITS
        OWN trace rather than its successor's. Without it the behaviour is
        unchanged: take whatever is open, which is what teardown wants.
        """
        trace = own
        if trace is None:
            trace = self._turn_traces.pop(call_sid, None)
        elif self._turn_traces.get(call_sid) is trace:
            self._turn_traces.pop(call_sid, None)
        if trace is None:
            return
        from pincer.voice.telemetry.schema import EventName

        with contextlib.suppress(Exception):
            if reason:
                # A turn the deterministic handlers answered never reaches the
                # LLM. Marked, so a turn with no llm span reads as "handled
                # locally" rather than as missing telemetry.
                trace.stamp(EventName.TURN_HANDLED_LOCALLY, handler=reason)
            trace.finish()

    async def _on_caller_speech(self, call_sid: str, text: str) -> asyncio.Task[None]:
        """Engine callback for a caller utterance. Returns at once.

        The engines call this from their transport read loop (the CR socket,
        the Media Streams transcript consumer). Awaiting the turn there meant
        nothing else was read while the agent spoke — Twilio's `interrupt`
        and the caller's next utterance sat unread until the old reply had
        finished, so barge-in could never happen. The utterance is handled in
        its own task instead; the task is returned for callers that want to
        wait for it (the test harness), and the transports ignore it.
        """
        from pincer.voice.telemetry import hooks as telemetry

        # Stamped before anything else runs: this is when the transcript reached
        # us, and on ConversationRelay it is the earliest point the response
        # clock can start from.
        arrival_ns = telemetry.now_ns()
        state = self._engine.get_call_state(call_sid) if self._engine else None
        markers = {k: state.metadata[k] for k in UTTERANCE_MARKERS if k in state.metadata} if state else {}
        task = asyncio.create_task(
            self._handle_speech(call_sid, text, arrival_ns=arrival_ns, markers=markers),
            name=f"voice-utterance-{call_sid}",
        )
        self._utterance_tasks.setdefault(call_sid, set()).add(task)
        task.add_done_callback(lambda t: self._utterance_done(call_sid, t))
        return task

    def _utterance_done(self, call_sid: str, task: asyncio.Task[None]) -> None:
        tasks = self._utterance_tasks.get(call_sid)
        if tasks is not None:
            tasks.discard(task)
            if not tasks:
                self._utterance_tasks.pop(call_sid, None)
        if not task.cancelled() and task.exception() is not None:
            logger.error("Voice utterance failed [%s]", call_sid, exc_info=task.exception())

    async def wait_for_turn(self, call_sid: str, timeout: float = 5.0) -> None:
        """Wait until every utterance handed off for this call has been handled.

        Test seam: production code must never await a turn — that is the bug
        this exists to prevent. Raises TimeoutError after `timeout` seconds.
        """
        async with asyncio.timeout(timeout):
            while tasks := set(self._utterance_tasks.get(call_sid, ())):
                await asyncio.wait(tasks)

    async def _handle_speech(
        self,
        call_sid: str,
        text: str,
        *,
        arrival_ns: int | None = None,
        markers: dict[str, Any] | None = None,
    ) -> None:
        """Handle one caller utterance through to the end of the agent's reply.

        Wraps the turn in the Sprint 9 cost context: every LLM call made while
        this turn runs — including the streaming sub-task, which inherits the
        context at creation — is billed to this call_sid. Outside a turn the
        binding is empty, which is what keeps a user's ordinary chat traffic
        out of the call's cost record.

        Everything up to the LLM turn runs under the call's speech lock, so the
        deterministic handlers see utterances one at a time and in order. The
        streamed turn is awaited AFTER the lock is released: the next
        utterance has to get in while it runs, because that is what cancels it.
        """
        from pincer.observability.call_costs import call_context
        from pincer.voice.telemetry import hooks as telemetry
        from pincer.voice.telemetry import runtime as telemetry_runtime
        from pincer.voice.telemetry.context import bind_call

        # A late utterance for an ended call (a Deepgram final or CR prompt just
        # after hangup) has nothing to do, and its lock would never be removed:
        # _handle_call_end has already popped this call's.
        if self._engine is None or self._engine.get_call_state(call_sid) is None:
            return
        if arrival_ns is None:
            arrival_ns = telemetry.now_ns()
        tracer = telemetry_runtime.tracer_for(call_sid)
        with call_context(call_sid), bind_call(tracer.ctx if tracer else None):
            async with self._speech_locks.setdefault(call_sid, asyncio.Lock()):
                turn = await self._handle_speech_turn(call_sid, text, arrival_ns=arrival_ns, markers=markers)
            if turn is not None:
                # `wait`, not `await`: the turn being cancelled is the expected
                # end of a barge-in, not an error of this utterance.
                await asyncio.wait([turn])

    def _cancel_active_turn(self, call_sid: str, reason: str = "barge_in") -> asyncio.Task[None] | None:
        """Cancel the in-flight streamed turn without waiting for it to unwind.

        Returns the cancelled task, or None when nothing was in flight.
        """
        prior_turn = self._active_turns.get(call_sid)
        if prior_turn is None or prior_turn.done() or prior_turn is asyncio.current_task():
            # Nothing cancellable, so the open trace is NOT ours to take. A
            # turn that never reached the LLM (a deterministic handler is
            # still running it) closes its own trace when it finishes, and
            # popping it here would either orphan it unpersisted or — once a
            # later turn had replaced the entry — hand us the successor's trace
            # to close early. Leave the dict alone and let the owner finish.
            return None
        self._active_turns.pop(call_sid, None)
        self._cancel_causes[call_sid] = reason
        prior_trace = self._turn_traces.pop(call_sid, None)
        if prior_trace is not None:
            # The interrupting utterance owns the call now; the old turn's trace
            # is closed as cancelled so it is never counted as a slow response.
            prior_trace.cancel(reason)
        prior_turn.cancel()
        return prior_turn

    async def _cancel_all_turns(self) -> None:
        tasks: list[asyncio.Task[None]] = []
        for call_sid in list(self._active_turns):
            turn = self._cancel_active_turn(call_sid, reason="shutdown")
            if turn is not None:
                tasks.append(turn)
        for call_sid in list(self._utterance_tasks):
            for task in self._utterance_tasks.pop(call_sid, set()):
                self._cancel_causes[call_sid] = "shutdown"
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.wait(tasks, timeout=SHUTDOWN_SPEECH_TIMEOUT_S)

    async def _cancel_prior_turn(self, call_sid: str) -> None:
        """Stop the previous turn and silence what it already queued.

        Cancelling the task alone is not enough: sentences it handed to the
        engine are still buffered at Twilio, so `interrupt_speech` has to drop
        them too or the caller hears the old turn playing under the new one.

        No-op when no turn is in flight, so it is safe to call unconditionally
        at the top of every caller utterance.
        """
        prior_turn = self._cancel_active_turn(call_sid)
        if prior_turn is None:
            return
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await prior_turn
        if self._engine:
            with contextlib.suppress(Exception):
                await self._engine.interrupt_speech(call_sid)
        self._apply_playout_verdicts(call_sid)
        logger.info("Turn cancelled by barge-in [%s]", call_sid)

    async def _on_barge_in(self, call_sid: str, heard: str | None = None) -> None:
        """Engine callback: the caller started talking over the agent.

        Fired by Twilio's `interrupt` on ConversationRelay and by our own
        detector on Media Streams, typically before the caller's utterance is
        final. The LLM turn is cancelled right here so it writes nothing
        more; its unwinding is not awaited, because this runs on the transport
        read loop. `interrupt_speech` runs exactly once per barge-in — it is
        what silences queued audio, and what the interruption count reads.

        `heard` is ConversationRelay's `utteranceUntilInterrupt`: the agent
        lines the caller never heard are re-marked in the transcript.
        """
        cancelled = self._cancel_active_turn(call_sid)
        if heard is not None:
            if cancelled is not None:
                self._interrupted_turns[call_sid] = (cancelled, heard)
            transcript = self._transcripts.get(call_sid)
            if transcript is not None:
                transcript.mark_interrupted(heard)
        if self._engine:
            with contextlib.suppress(Exception):
                await self._engine.interrupt_speech(call_sid)
        # Media Streams: the clear judged which queued lines never played. The
        # cancelled turn may unwind before or after this; `_say` applies the
        # same verdicts as it does, so either order ends the same.
        self._apply_playout_verdicts(call_sid)
        logger.info("Barge-in [%s]%s", call_sid, " — turn cancelled" if cancelled else "")

    def _turn_done(self, call_sid: str, trace: Any, turn: asyncio.Task[None]) -> None:
        if self._active_turns.get(call_sid) is turn:
            self._active_turns.pop(call_sid, None)
        if self._interrupted_turns.get(call_sid, (None, ""))[0] is turn:
            self._interrupted_turns.pop(call_sid, None)
        if self._turn_traces.get(call_sid) is trace:
            self._turn_traces.pop(call_sid, None)
        if not turn.cancelled() and turn.exception() is not None:
            logger.error("Streamed turn failed [%s]", call_sid, exc_info=turn.exception())

    async def _handle_speech_turn(
        self,
        call_sid: str,
        text: str,
        *,
        arrival_ns: int | None = None,
        markers: dict[str, Any] | None = None,
    ) -> asyncio.Task[None] | None:
        """Everything a caller utterance triggers up to the agent's reply.

        Returns the streamed LLM turn when one was started (the caller awaits
        it outside the speech lock), else None.
        """
        if not self._handler:
            return None

        state = self._engine.get_call_state(call_sid) if self._engine else None
        if not state:
            return None

        sm = self._ensure_call_tracking(call_sid, state)
        if sm.is_terminal:
            return None

        metrics = self.metrics.get_or_start(call_sid, engine=state.engine_type)
        metrics.mark_caller_utterance()
        # The caller spoke — reset the phase-inactivity clock so the watchdog
        # only ends calls that actually went silent, never active ones.
        sm.touch()

        transcript = self._transcripts[call_sid]
        transcript.log_utterance(Speaker.CALLER, text, state=str(sm.phase))
        self._log_turn_language(call_sid, state, text)

        # The greeting phases end the moment the callee speaks. An outbound
        # call is a conversation we started, not a caller's request to capture.
        if sm.phase in (CallPhase.GREETING, CallPhase.OUTBOUND_GREETING):
            target = CallPhase.FREEFORM if sm.phase is CallPhase.OUTBOUND_GREETING else CallPhase.INTENT_CAPTURE
            sm.transition(target, "caller_spoke")

        # Barge-in (Sprint 5): the caller talking over us makes the previous
        # turn obsolete, so it is cancelled here — before ANY path below can
        # speak or return. The deterministic handlers (the confirmation gate's
        # re-ask, a fully-handled receptionist turn, a mutual-goodbye hangup)
        # all speak and return early, so cancelling after them left the old
        # turn streaming underneath the new audio.
        await self._cancel_prior_turn(call_sid)

        # Opened AFTER the cancellation on purpose: `_cancel_prior_turn` closes
        # whatever trace is registered for this call, so registering the new one
        # first made every turn cancel itself. It also means the wait for the
        # previous turn to stop lands in this turn's `agent_queue_ms`, which is
        # exactly what that metric is for.
        trace = self._open_turn_trace(call_sid, state, arrival_ns, markers)

        # Goodbyes (the receptionist line has its own endings). After the agent
        # already said goodbye a farewell just ends the call; said first, the
        # next turn is the agent's goodbye. Anything else cancels a pending hangup.
        self._farewell_turns.discard(call_sid)
        if self._reception_sessions.get(call_sid) is None:
            call_lang = str(state.language or "en")[:2]
            if call_end.is_farewell(text, call_lang):
                if self._hangup_pending(call_sid) or call_end.last_agent_said_farewell(transcript, call_lang):
                    logger.info("Mutual goodbye [%s] — hanging up", call_sid)
                    self._schedule_hangup(call_sid, sm, "", "mutual_goodbye")
                    self._close_turn_trace(call_sid, "mutual_goodbye", own=trace)
                    return None
                self._farewell_turns.add(call_sid)
            elif self._hangup_pending(call_sid):
                logger.info("Caller continued after goodbye [%s] — hangup cancelled", call_sid)
                self._cancel_hangup(call_sid)

        # Sprint 11: a pending verbal confirmation is parsed BEFORE the LLM
        # turn — yes/no is decided deterministically, never by the model.
        from pincer.voice.in_call_tools import bind_gate

        gate = self._tool_gates.get(call_sid)
        verdict_note = ""
        if gate is not None:
            gate.begin_turn()
            verdict = await gate.handle_caller_utterance(text)
            if verdict.handled:
                self._close_turn_trace(call_sid, "approval_gate", own=trace)
                return None  # the gate re-asked; no LLM turn
            verdict_note = verdict.system_note

        # Sprint 12: the receptionist session handles slot filling, booking,
        # transfer, and deflections deterministically; only intent capture and
        # FAQ answers go to the LLM (with the constrained instruction).
        session = self._reception_sessions.get(call_sid)
        if session is not None:
            plan = await session.on_caller_utterance(text)
            if plan.handled:
                self._close_turn_trace(call_sid, "receptionist", own=trace)
                return None
            if plan.system_note:
                verdict_note = f"{verdict_note}\n\n{plan.system_note}" if verdict_note else plan.system_note
            if plan.override_text:
                text = plan.override_text

        extra_system = self._build_voice_system(state, sm)
        if verdict_note:
            extra_system = f"{extra_system}\n\n{verdict_note}"
        if call_sid in self._farewell_turns:
            from pincer.voice.prompts import get_prompt

            language, formality = self._call_language(call_sid)
            note = str(get_prompt("CALLER_FAREWELL_NOTE", language, formality) or "")
            if note:
                extra_system = f"{extra_system}\n\n{note}"

        # The LLM turn is handed off as its own task on both paths and returned
        # to _handle_speech, which awaits it outside the speech lock — the next
        # utterance or a barge-in cancels it, and an answer that was still being
        # generated is never spoken.
        from pincer.voice.telemetry.tracer import bind_turn_tracer

        if self._stream_agent is not None and self._engine is not None:
            # Sprint 5 streaming path: sentence-by-sentence LLM→TTS pipeline
            run = self._run_streaming_turn(call_sid, state, sm, transcript, metrics, text, extra_system, trace)
        else:
            run = self._run_buffered_turn(call_sid, state, sm, transcript, metrics, text, extra_system, trace, session)
        # The task copies the context at creation, so binding here is what
        # carries the trace into the agent, its tool calls and TTS — none of
        # which take a tracer parameter.
        with bind_gate(gate), bind_turn_tracer(trace):
            turn = asyncio.create_task(run, name=f"voice-turn-{call_sid}")
        self._active_turns[call_sid] = turn
        turn.add_done_callback(lambda t: self._turn_done(call_sid, trace, t))
        return turn

    def _log_turn_language(self, call_sid: str, state: CallState, text: str) -> None:
        """Diagnostics for in-call language switching: the language transcription
        is pinned to, so a garbled request (STT on the wrong language) can be told
        apart from a model that ignored it. The caller's words are call content:
        INFO carries only their length, the (masked) text itself is DEBUG."""
        from pincer.voice.language import relay_language, stt_language
        from pincer.voice.pii_guard import sanitize_for_logs

        language = str(state.language or "en")
        stt = relay_language(language) if state.engine_type == "conversation_relay" else stt_language(language)
        logger.info(
            "Voice turn [%s]: call language %s, STT pinned to %s, caller said %d chars",
            call_sid,
            language,
            stt,
            len(text),
        )
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("Voice turn [%s] text: %r", call_sid, sanitize_for_logs(text)[:80])

    async def _run_buffered_turn(
        self,
        call_sid: str,
        state: CallState,
        sm: CallStateMachine,
        transcript: TranscriptLogger,
        metrics: Any,
        text: str,
        extra_system: str,
        trace: Any,
        session: Any,
    ) -> None:
        """One caller turn without a stream agent: the whole answer is
        generated, guarded, then spoken as one utterance."""
        gate = self._tool_gates.get(call_sid)

        incoming = IncomingMessage(
            user_id=state.caller_number,
            channel="voice",
            text=text,
            channel_type=ChannelType.VOICE,
            extra_system=extra_system,
            session_key=self._session_key(state),
        )

        async def _regenerate(note: str) -> str | None:
            """One-shot drift correction: the corrective note goes through the
            normal handler so the repair is part of the session history."""
            if not self._handler:
                return None
            retry = IncomingMessage(
                user_id=state.caller_number,
                channel="voice",
                text=note,
                channel_type=ChannelType.VOICE,
                extra_system=extra_system,
                session_key=self._session_key(state),
            )
            return await self._handler(retry)

        assert self._handler is not None
        try:
            response = await self._handler(incoming)
            self._error_counts.pop(call_sid, None)
            self._truncation_counts.pop(call_sid, None)
            if gate is not None and gate.suppress_llm_speech:
                # The gate already spoke the outcome (verify question, hold,
                # declined, deferred, error) — the model's wording is dropped.
                response = ""
            if response and session is not None:
                # Sprint 12: [INTENT:…] token parsed/stripped; actionable intents
                # are spoken by the session, the model's wording is dropped.
                response, handled_by_session = await session.process_response(response)
                if handled_by_session:
                    response = ""
            if response and self._engine:
                from pincer.voice.language_guard import check_and_fix
                from pincer.voice.scheduling import process_appointment_response

                response, _switched = await check_and_fix(
                    response,
                    state,
                    engine=self._engine,
                    settings=self._settings,
                    transcript=transcript,
                    regenerate=_regenerate,
                )
                # Appointment token (Sprint 6): validated against the slot
                # whitelist; out-of-slot confirmations are never spoken.
                response = process_appointment_response(response, state, self._settings, transcript)
            end_requested, response = call_end.parse_end_call_token(response or "")
            if response and self._engine:
                metrics.mark_agent_speech_start()
                # Honest transcripts: "text generated" is not "audio heard".
                # An undelivered agent turn is marked so post-call summaries
                # and the truthfulness check reflect what the caller heard.
                await self._say(call_sid, response, sm=sm)
            self._after_agent_turn(call_sid, sm, response or "", end_requested)
            self._close_turn_trace(call_sid, own=trace)
        except asyncio.CancelledError:
            # Barge-in or call end: the answer is never spoken.
            if trace is not None:
                trace.cancel("barge_in")
            raise
        except LLMOutputTruncatedError as e:
            _log_truncated_turn(call_sid, e)
            if trace is not None:
                trace.fail(_OUTPUT_TRUNCATED)
            if self._turn_traces.get(call_sid) is trace:
                self._turn_traces.pop(call_sid, None)
            await self._handle_brain_error(call_sid, sm, truncated=True)
        except Exception:
            logger.exception("Error handling voice input for call %s", call_sid)
            if trace is not None:
                trace.fail("brain_error")
            if self._turn_traces.get(call_sid) is trace:
                self._turn_traces.pop(call_sid, None)
            await self._handle_brain_error(call_sid, sm)

    # ── Streaming turn (Sprint 5, T5.1/T5.2/T5.7) ─────────

    async def _run_streaming_turn(
        self,
        call_sid: str,
        state: CallState,
        sm: CallStateMachine,
        transcript: TranscriptLogger,
        metrics: Any,
        text: str,
        extra_system: str,
        trace: Any = None,
    ) -> None:
        """One caller turn on the streaming pipeline: LLM tokens → sentence
        boundaries → TTS immediately, so the first sentence plays while the
        model writes the next (stage D leaves the critical path).

        Guard interaction (T5.2): the FIRST sentence is gated — switch and
        appointment tokens are parsed/validated, and a clear language mismatch
        flips the turn into buffered mode (nothing spoken; the whole turn is
        post-processed by the existing check_and_fix regeneration). Subsequent
        sentences stream unchecked within the turn.
        """
        import time

        from pincer.core.agent import StreamEventType
        from pincer.voice.language_guard import (
            detect_language,
            log_switch_token,
            parse_switch_token,
            perform_switch,
            unsupported_switch_reply,
        )
        from pincer.voice.prompts import get_prompt
        from pincer.voice.scheduling import get_appointment, process_appointment_response
        from pincer.voice.sentence_stream import SentenceAssembler, strip_tts_markup
        from pincer.voice.voice_tools import get_filler_phrase

        assert self._engine is not None and self._stream_agent is not None
        engine = self._engine
        gate = self._tool_gates.get(call_sid)

        turn_no = self._turn_counters.get(call_sid, 0) + 1
        self._turn_counters[call_sid] = turn_no
        t0 = time.monotonic()
        stamps: dict[str, float] = {}

        def stamp(name: str) -> None:
            stamps.setdefault(name, (time.monotonic() - t0) * 1000.0)

        assembler = SentenceAssembler()
        spoken_any = False
        open_stream = False  # a last=False token was sent (CR utterance open)
        first_gated = False
        buffered_mode = False  # drift detected: collect silently, post-process whole turn
        suppress_rest = False  # decline/deferral already spoken: swallow the rest
        full_text = ""
        end_requested = False  # [END_CALL] seen in the reply
        spoken_text = ""  # what was actually sent to TTS this turn
        canonical_id = state.pincer_user_id or state.caller_number

        # Only ConversationRelay buffers partial tokens and needs an explicit
        # last=True closer; per-utterance engines (Media Streams, harness)
        # synthesize each sentence independently.
        buffering_engine = getattr(engine, "engine_name", "") == "conversation_relay"

        async def speak(sentence: str, *, last: bool) -> None:
            nonlocal spoken_any, open_stream, end_requested, spoken_text
            if sentence:
                token, sentence = call_end.parse_end_call_token(sentence)
                end_requested = end_requested or token
            sentence = strip_tts_markup(sentence) if sentence else sentence
            if not sentence and not (last and open_stream and buffering_engine):
                return
            if not spoken_any and sentence:
                stamp("first_dispatch_ms")
                metrics.mark_agent_speech_start()
            delivered = await self._say(call_sid, sentence, last=last, sm=sm)
            if delivered and buffering_engine:
                open_stream = not last
            if sentence:
                spoken_any = True
                spoken_text = f"{spoken_text} {sentence}".strip()

        async def gate_first_sentence(sentence: str) -> str:
            """Token + drift gate for the first sentence (local, ~0ms)."""
            nonlocal buffered_mode, suppress_rest
            call_lang = str(state.language or "en")[:2]
            requested, stripped = parse_switch_token(sentence)
            log_switch_token(call_sid, "first sentence", requested)
            if requested is not None:
                from pincer.voice.language import de_formality, supported_languages

                if requested == call_lang:
                    sentence = stripped
                elif requested in supported_languages(self._settings):
                    await perform_switch(
                        state, requested, engine=engine, settings=self._settings, transcript=transcript
                    )
                    sentence = stripped or str(
                        get_prompt("LANGUAGE_SWITCH_ACK", requested, de_formality(self._settings))
                    )
                else:
                    suppress_rest = True
                    return unsupported_switch_reply(requested, call_lang, self._settings)

            session = self._reception_sessions.get(call_sid)
            if session is not None:
                # Sprint 12: intent token on the first sentence; the session
                # may take over the turn (message/booking/transfer/unknown).
                sentence, session_spoke = await session.process_response(sentence)
                if session_spoke:
                    suppress_rest = True
                    return ""
                if not sentence:
                    return ""

            task = get_appointment(call_sid)
            before_status = task.status if task else ""
            sentence = process_appointment_response(sentence, state, self._settings, transcript)
            task = get_appointment(call_sid)
            if task and task.status == "out_of_candidates" and before_status != "out_of_candidates":
                suppress_rest = True  # the deferral replaces the whole turn
                return sentence

            detected = detect_language(sentence)
            if detected is not None and detected != str(state.language or "en")[:2]:
                logger.warning(
                    "Language drift on streamed first sentence [%s] (%s != %s) — buffering turn",
                    call_sid,
                    detected,
                    state.language,
                )
                buffered_mode = True
                return ""
            return sentence

        if gate is not None:
            # The gate's deterministic lines go through this turn's speech
            # path (transcript + CR stream bookkeeping stay consistent).
            async def _gate_speak(text: str) -> None:
                await speak(text, last=True)

            gate.set_speaker(_gate_speak, lambda: spoken_any)

        agent_timings: dict[str, Any] = {}
        stream = None
        try:
            stream = self._stream_agent.stream_voice_turn(
                user_id=canonical_id,
                channel="voice",
                text=text,
                extra_system=extra_system,
                channel_user_id=state.caller_number,
                timings=agent_timings,
                session_key=self._session_key(state),
            )
            async for chunk in stream:
                if chunk.type == StreamEventType.TEXT:
                    stamp("llm_first_token_ms")
                    if buffered_mode or suppress_rest:
                        continue  # DONE carries the full text
                    for sentence in assembler.feed(chunk.content):
                        stamp("first_sentence_ms")
                        if not first_gated:
                            first_gated = True
                            sentence = await gate_first_sentence(sentence)
                            if buffered_mode:
                                break
                            if suppress_rest:
                                await speak(sentence, last=True)
                                break
                        if sentence:
                            await speak(sentence, last=False)
                elif chunk.type == StreamEventType.TOOL_START:
                    # T5.7: instant acknowledgment — the caller hears a filler
                    # the moment a tool starts, never dead air while it runs.
                    # With an in-call gate (Sprint 11) the gate owns the
                    # filler (§6.1: only for slow tools) and every other line.
                    if gate is None and not spoken_any:
                        filler = get_filler_phrase(
                            str(getattr(self._settings, "voice_filler_phrases", "") or ""),
                            language=state.language,
                        )
                        await speak(filler, last=True)
                elif chunk.type == StreamEventType.TOOL_DONE:
                    # What follows a tool result is a new reply: an onset
                    # taken during the earlier lines must not cut it off.
                    engine.begin_reply(call_sid)
                    if gate is not None and gate.suppress_llm_speech:
                        suppress_rest = True  # the gate spoke the outcome
                elif chunk.type == StreamEventType.DONE:
                    stamp("llm_done_ms")
                    full_text = chunk.content
            self._error_counts.pop(call_sid, None)
            self._truncation_counts.pop(call_sid, None)
        except asyncio.CancelledError:
            # Barge-in: close any open CR utterance and stop cleanly.
            if open_stream:
                with contextlib.suppress(Exception):
                    await self._say(call_sid, "", last=True)
            if trace is not None:
                trace.cancel("barge_in")
            raise
        except LLMOutputTruncatedError as e:
            _log_truncated_turn(call_sid, e)
            if open_stream:
                with contextlib.suppress(Exception):
                    await self._say(call_sid, "", last=True)
            await self._handle_brain_error(call_sid, sm, truncated=True)
            if trace is not None:
                trace.fail(_OUTPUT_TRUNCATED)
            self._log_turn_latency(call_sid, state, turn_no, t0, {**agent_timings, **stamps}, streamed=True, error=True)
            return
        except Exception:
            logger.exception("Streaming turn failed [%s]", call_sid)
            if open_stream:
                with contextlib.suppress(Exception):
                    await self._say(call_sid, "", last=True)
            await self._handle_brain_error(call_sid, sm)
            if trace is not None:
                trace.fail("streaming_turn_failed")
            self._log_turn_latency(call_sid, state, turn_no, t0, {**agent_timings, **stamps}, streamed=True, error=True)
            return
        finally:
            if stream is not None:
                await stream.aclose()
            if gate is not None:
                gate.set_speaker(None)

        if buffered_mode:
            # Rare drift path: nothing was spoken; run the whole-turn guard
            # (regeneration included) exactly like the blocking pipeline.
            await self._speak_guarded_block(call_sid, state, sm, transcript, metrics, full_text, extra_system)
        elif not suppress_rest:
            remainder = assembler.flush()
            if remainder and not first_gated:
                # Single short utterance without terminator: still gate it
                first_gated = True
                remainder = await gate_first_sentence(remainder)
                if buffered_mode:
                    await self._speak_guarded_block(call_sid, state, sm, transcript, metrics, full_text, extra_system)
                    remainder = ""
            if remainder:
                await speak(remainder, last=True)
            elif open_stream:
                await speak("", last=True)  # close the CR utterance

        if not buffered_mode:  # the guarded block handles its own turn
            self._after_agent_turn(call_sid, sm, spoken_text, end_requested)
        if trace is not None:
            trace.finish()
        self._log_turn_latency(call_sid, state, turn_no, t0, {**agent_timings, **stamps}, streamed=True)

    async def _speak_guarded_block(
        self,
        call_sid: str,
        state: CallState,
        sm: CallStateMachine,
        transcript: TranscriptLogger,
        metrics: Any,
        full_text: str,
        extra_system: str,
    ) -> None:
        """Fallback for the buffered drift path: apply the full non-streaming
        guard (with one regeneration) and speak the result as one utterance."""
        from pincer.voice.language_guard import check_and_fix
        from pincer.voice.scheduling import process_appointment_response

        if not full_text or self._engine is None:
            return

        async def _regenerate(note: str) -> str | None:
            if not self._handler:
                return None
            retry = IncomingMessage(
                user_id=state.caller_number,
                channel="voice",
                text=note,
                channel_type=ChannelType.VOICE,
                extra_system=extra_system,
                session_key=self._session_key(state),
            )
            return await self._handler(retry)

        response, _switched = await check_and_fix(
            full_text,
            state,
            engine=self._engine,
            settings=self._settings,
            transcript=transcript,
            regenerate=_regenerate,
        )
        response = process_appointment_response(response, state, self._settings, transcript)
        from pincer.voice.sentence_stream import strip_tts_markup as _strip

        response = _strip(response) if response else response
        end_requested, response = call_end.parse_end_call_token(response or "")
        if response and self._engine:
            metrics.mark_agent_speech_start()
            await self._say(call_sid, response, sm=sm)
        self._after_agent_turn(call_sid, sm, response or "", end_requested)

    async def _say(
        self,
        call_sid: str,
        text: str,
        *,
        last: bool = True,
        state: str | None = None,
        sm: CallStateMachine | None = None,
    ) -> bool:
        """Speak one agent line and record it. The ONLY path to `send_speech`.

        Logs the line with `state` (default: what `_spoken_state` saw right
        after the send), and on every ``last=True`` send marks the end of the
        provider utterance — including the empty ConversationRelay closer —
        which is what lets `TranscriptLogger.mark_interrupted` tell the
        utterance the caller cut off from the ones that played in full. Each
        call site used to do its own bookkeeping, and the ones that forgot the
        boundary (error/cancel closers, brain-error lines, blocking replies)
        had their lines misattributed on the next barge-in.

        A cancellation mid-send (barge-in) logs the line where the send
        began — the interrupting caller line is logged while the old turn is
        still unwinding, so appending would put the cut sentence after it and
        into the next reply's `mark_interrupted` window. It is "interrupted"
        only when some of its audio reached Twilio; cancelled before the
        first TTS chunk it is "cancelled" — a deliberate cut, never
        "undelivered", which is kept for failed sends. Either way the line
        records why (`barge_in`, `call_ended`). After a hangup the transcript
        belongs to the post-call pipeline and is left alone.
        """
        assert self._engine is not None
        transcript = self._transcripts.get(call_sid)
        mark = len(transcript.entries) if transcript is not None else 0
        try:
            delivered = await self._engine.send_speech(call_sid, text, last=last)
        except asyncio.CancelledError:
            playout_id = current_playout_id()
            if text and transcript is not None and self._transcripts.get(call_sid) is transcript:
                interrupted = self._interrupted_turns.get(call_sid)
                if interrupted is not None and interrupted[0] is asyncio.current_task():
                    # ConversationRelay said what played: log the line as sent
                    # and let the same rule as every other line of the reply
                    # decide whether the caller heard it.
                    phase = sm or self._state_machines.get(call_sid)
                    transcript.log_utterance(
                        Speaker.AGENT, text, state=str(phase.phase) if phase else "", position=mark
                    )
                    transcript.mark_interrupted(interrupted[1])
                else:
                    cause = self._cancel_causes.get(call_sid, "barge_in")
                    reason = CALL_ENDED_REASON if cause in (CALL_ENDED_REASON, "shutdown") else "barge_in"
                    state = INTERRUPTED if self._speech_was_heard(call_sid) else CANCELLED
                    transcript.log_utterance(
                        Speaker.AGENT,
                        text,
                        state=state,
                        position=mark,
                        delivery_reason=reason,
                        playout_id=playout_id,
                    )
                    self._apply_playout_verdicts(call_sid)
            raise
        playout_id = current_playout_id()
        transcript = self._transcripts.get(call_sid)
        if transcript is not None:
            if text:
                reason = ""
                if state is None:
                    state, reason = self._spoken_state(call_sid, delivered, sm)
                transcript.log_utterance(
                    Speaker.AGENT, text, state=state, delivery_reason=reason, playout_id=playout_id
                )
                self._apply_playout_verdicts(call_sid)
            if last:
                transcript.end_agent_utterance()
        return delivered

    def _apply_playout_verdicts(
        self,
        call_sid: str,
        *,
        state: CallState | None = None,
        transcript: TranscriptLogger | None = None,
    ) -> None:
        """Re-mark the agent lines a Media Streams `clear` flushed before they
        played. Idempotent: called after every clear the channel triggers, as
        a cancelled line is logged, and once at call end for the clears the
        engine makes on its own (a re-ask, a TTS retry). Call end passes the
        state and transcript it has already taken off the call."""
        if state is None:
            state = self._engine.get_call_state(call_sid) if self._engine else None
        if transcript is None:
            transcript = self._transcripts.get(call_sid)
        if state is None or transcript is None:
            return
        verdicts = state.metadata.get(PLAYOUT_VERDICTS_KEY)
        if verdicts:
            transcript.apply_playout_verdicts(verdicts)

    def _speech_was_heard(self, call_sid: str) -> bool:
        """Did any of the utterance `send_speech` was just cancelled in reach
        Twilio? Media Streams records it on cancellation; ConversationRelay
        does not, and its interrupt message corrects the line anyway."""
        state = self._engine.get_call_state(call_sid) if self._engine else None
        if state is None:
            return True
        return bool(state.metadata.get("last_speech_cut", True))

    def _spoken_state(self, call_sid: str, delivered: bool, sm: CallStateMachine | None) -> tuple[str, str]:
        """Transcript state and delivery reason for an agent line
        `send_speech` just returned on.

        Must be called right after it returns: the engine's cut flag and
        failure reason are per call and the next utterance overwrites them.
        A barge-in that stopped the line before its first audio is
        "cancelled", and so is a send made after the call was gone (its media
        closed, or the engine has already dropped the call): the hang-up cut
        it, as it cuts a send in flight. Any other False return is a failure,
        "undelivered".
        """
        state = self._engine.get_call_state(call_sid) if self._engine else None
        if not delivered:
            if state is None:
                return CANCELLED, CALL_ENDED_REASON
            reason = str(state.metadata.get(SPEECH_FAILURE_KEY) or "unknown")
            if reason in ("barge_in", CALL_ENDED_REASON):
                return CANCELLED, reason
            return UNDELIVERED, reason
        if state is not None and state.metadata.get("last_speech_cut"):
            return INTERRUPTED, "barge_in"  # a barge-in stopped it partway (Media Streams)
        return (str(sm.phase) if sm is not None else ""), ""

    def _log_turn_latency(
        self,
        call_sid: str,
        state: CallState,
        turn_no: int,
        t0: float,
        stamps: dict[str, float],
        *,
        streamed: bool,
        error: bool = False,
    ) -> None:
        """T5.1: one structured line per turn + a JSONL record for the
        `pincer voice latency-report` CLI. Never raises."""
        import json
        import time
        from datetime import UTC, datetime

        record: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "call_sid": call_sid,
            "turn": turn_no,
            "engine": state.engine_type,
            "language": state.language,
            "streamed": streamed,
            "error": error,
            "total_ms": round((time.monotonic() - t0) * 1000.0, 1),
            **{k: (round(v, 1) if isinstance(v, int | float) else v) for k, v in stamps.items()},
        }
        logger.info(
            "TURN_LATENCY call=%s turn=%d llm_first_token=%sms first_sentence=%sms "
            "first_dispatch=%sms llm_done=%sms total=%sms",
            call_sid,
            turn_no,
            record.get("llm_first_token_ms", "-"),
            record.get("first_sentence_ms", "-"),
            record.get("first_dispatch_ms", "-"),
            record.get("llm_done_ms", "-"),
            record["total_ms"],
        )
        # T9.1: the same numbers as histograms, so p50/p95 are queryable in the
        # metrics backend instead of only greppable out of a JSONL file.
        from pincer.observability.metrics import record_turn_latency

        record_turn_latency(
            total_s=record["total_ms"] / 1000.0,
            engine=state.engine_type,
            language=str(state.language or ""),
            streamed=streamed,
            error=error,
            stages_ms={k: v for k, v in stamps.items() if isinstance(v, int | float)},
        )

        try:
            log_dir = getattr(self._settings, "data_dir", None)
            if log_dir:
                path = log_dir / "logs" / "voice_latency.jsonl"
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            logger.debug("voice_latency.jsonl write failed", exc_info=True)

    async def _handle_brain_error(self, call_sid: str, sm: CallStateMachine, *, truncated: bool = False) -> None:
        """LLM/tool failure mid-call: apologize; after repeated failures, end
        the call gracefully instead of looping (T1.3).

        ``truncated``: the turn was cut off by max_tokens (issue #345). It is
        counted on its own counter against MAX_CONSECUTIVE_TRUNCATIONS and
        leaves the brain-error counter alone.
        """
        from pincer.voice.prompts import get_prompt

        counts, limit, reason = (
            (self._truncation_counts, MAX_CONSECUTIVE_TRUNCATIONS, "repeated_llm_truncations")
            if truncated
            else (self._error_counts, MAX_CONSECUTIVE_ERRORS, "repeated_errors")
        )
        errors = counts.get(call_sid, 0) + 1
        counts[call_sid] = errors
        language, formality = self._call_language(call_sid)
        if self._engine:
            # The apology is a new reply, though the failed turn's task sends
            # it: an onset from the lines spoken before the failure must not
            # cut it off.
            self._engine.begin_reply(call_sid)

        if errors >= limit:
            apology = get_prompt("BRAIN_ERROR_FINAL", language, formality)
            if self._engine:
                with contextlib.suppress(Exception):
                    await self._say(call_sid, apology, state=str(sm.phase))
            sm.force_terminal(CallPhase.FAILED, reason=reason)
            if self._engine:
                with contextlib.suppress(Exception):
                    await self._engine.end_call(call_sid)
            return

        retry_line = get_prompt("BRAIN_ERROR_RETRY", language, formality)
        if self._engine:
            with contextlib.suppress(Exception):
                await self._say(call_sid, retry_line, state=str(sm.phase))

    # ── Call end ──────────────────────────────────────────

    async def _handle_call_end(self, call_sid: str, state: CallState) -> None:
        """Called when a call ends — cleanup must always complete: terminal
        state machine, truthfulness check, metrics, and a final user status."""
        # Nothing may keep talking into a call that is gone: the streamed turn
        # and any utterances still queued behind it are cancelled, not awaited
        # (teardown can be running inside one of them — never cancel that one).
        self._cancel_active_turn(call_sid, reason=CALL_ENDED_REASON)
        for task in self._utterance_tasks.pop(call_sid, set()):
            if task is not asyncio.current_task():
                task.cancel()
        self._speech_locks.pop(call_sid, None)
        sm = self._state_machines.pop(call_sid, None)
        transcript = self._transcripts.pop(call_sid, None)
        self._apply_playout_verdicts(call_sid, state=state, transcript=transcript)
        self._response_queues.pop(call_sid, None)
        # Sprint 15: the listen-in fork normally ends itself (Twilio stops the
        # stream when the call ends); this is the belt-and-braces close so no
        # dashboard listener can outlive the call.
        with contextlib.suppress(Exception):
            from pincer.voice.monitor import get_monitor_hub

            get_monitor_hub().end(call_sid)
        self._error_counts.pop(call_sid, None)
        self._truncation_counts.pop(call_sid, None)
        self._interrupted_turns.pop(call_sid, None)
        self._cancel_causes.pop(call_sid, None)
        self._cancel_hangup(call_sid)
        self._farewell_turns.discard(call_sid)
        # Sprint 11: a hangup while a `user` approval card is open cancels the
        # card ("call ended") — nothing executes after the callee is gone.
        gate = self._tool_gates.pop(call_sid, None)
        if gate is not None:
            await gate.on_call_end()
        session = self._reception_sessions.pop(call_sid, None)
        if session is not None:
            with contextlib.suppress(Exception):
                await session.on_call_end()
        # The call's LLM session is keyed by call, so nothing reuses it once
        # the call is over — drop it from the session cache.
        if self._stream_agent is not None:
            with contextlib.suppress(Exception):
                await self._stream_agent.end_voice_session(self._session_key(state))

        # Whoever learned WHY the call ended (a webhook, shutdown, the reaper)
        # recorded it as `end_code`; that beats anything inferred from the phase.
        end_code = str(state.metadata.get(END_CODE_KEY) or "")
        answered = state.metadata.get("answered_at") is not None
        never_answered_outbound = state.direction == CallDirection.OUTBOUND and not answered

        completed = True
        if end_code and end_code != FailureCode.NONE:
            completed = False
            if sm is not None and not sm.is_terminal:
                # Keeps the state machine, the trace's termination reason and
                # the failure code in agreement.
                sm.force_terminal(CallPhase.FAILED, reason=end_code)
        elif sm is not None:
            if not sm.is_terminal:
                # Hangup before a clean ENDING: in conversation phases that's a
                # NORMAL ending ("thanks, bye" + click) — only a hangup during
                # an action (VERIFY/EXECUTE), an error state, or before any
                # conversation (greeting phases) counts as failed.
                # An owner hanging up from the dashboard is a normal end in
                # any phase. (Before an answer, the endpoint records
                # ENDED_BY_OWNER as the end code instead.)
                by_owner = state.metadata.get(ENDED_BY_KEY) == ENDED_BY_DASHBOARD
                benign = (by_owner or sm.phase in _BENIGN_HANGUP_PHASES) and not never_answered_outbound
                terminal = CallPhase.COMPLETED if benign else CallPhase.FAILED
                sm.force_terminal(terminal, reason="ended_by_dashboard" if by_owner else "call_end_cleanup")
            completed = sm.phase == CallPhase.COMPLETED
        if never_answered_outbound:
            # No human was ever on the line: never a success, whatever phase
            # a state machine reached.
            completed = False

        unverified: list[str] = []
        if transcript:
            unverified = transcript.verify_completion_claims()

        summary = self.metrics.finish_call(call_sid)

        # Sprint 9 (T9.3): one stable failure code per terminated call, derived
        # from the state machine's own terminal reason so the code in the
        # database, the metric label, and the digest are always the same value.
        failure_code = self._classify_call_failure(sm, transcript, completed, state)
        state.metadata["failure_code"] = str(failure_code)

        logger.info(
            "Call ended: %s (%s, %ds, %s, failure_code=%s)",
            call_sid,
            state.direction,
            state.duration_seconds,
            "completed" if completed else "failed",
            failure_code,
        )

        await self._record_call_telemetry(call_sid, state, failure_code, completed, summary)
        await self._close_call_trace(call_sid, state, sm, failure_code, completed)
        # The history row gets its end now, not only from the post-call
        # pipeline: a pipeline that fails or isn't wired left it open forever.
        self._record_call_end(state)

        # Sprint 3: full post-call pipeline (report in the user's language,
        # memory notes, follow-up proposals). Runs as a background task so
        # engine cleanup isn't blocked; the pipeline sends the final message.
        if self._post_call_processor is not None:
            task = asyncio.create_task(
                self._run_post_call(call_sid, state, transcript, completed, unverified),
                name=f"postcall-{call_sid}",
            )
            self._postcall_tasks[call_sid] = task
            task.add_done_callback(lambda _t: self._postcall_tasks.pop(call_sid, None))
            return

        # T1.5 fallback (no processor wired): plain final status, even on failure
        from pincer.voice.status_notify import final_outcome_code, notify_ended

        outcome = f"{'completed' if completed else 'did not complete'} ({state.duration_seconds}s)"
        if end_code:
            from pincer.voice.outcome import not_connected_reason
            from pincer.voice.status_notify import get_call_language

            reason = not_connected_reason(end_code, get_call_language(call_sid))
            outcome = f"{reason} ({state.duration_seconds}s)"
        if unverified:
            outcome += " — note: the agent made a completion claim I could not verify against tool results"
        with contextlib.suppress(Exception):
            await notify_ended(
                call_sid,
                outcome,
                outcome_code=final_outcome_code(
                    completed, end_code, str(state.metadata.get(PROVIDER_STATUS_KEY) or "")
                ),
                state=state,
            )

    async def _close_call_trace(
        self,
        call_sid: str,
        state: CallState,
        sm: CallStateMachine | None,
        failure_code: Any,
        completed: bool,
    ) -> None:
        """Finalise the telephony trace for a terminated call.

        Runs for every call, including one that died before a single turn — a
        failed call with partial telemetry is the case the dashboard exists for,
        so the row is always closed with whatever is known.
        """
        from pincer.voice.telemetry import hooks as telemetry
        from pincer.voice.telemetry.outcomes import STATUS_COMPLETED, STATUS_FAILED

        self._close_turn_trace(call_sid)

        # A code, not display text: the column is read by machines.
        reason = str(state.metadata.get(END_CODE_KEY) or state.metadata.get("remote_end_reason") or "")
        if not reason and sm is not None and sm.state.transitions:
            reason = str(sm.state.transitions[-1].reason or "")
        with contextlib.suppress(Exception):
            await telemetry.call_ended(
                call_sid,
                status=STATUS_COMPLETED if completed else STATUS_FAILED,
                failure_code=str(failure_code),
                termination_reason=reason,
                duration_s=float(state.duration_seconds),
                engine=state.engine_type,
                language=str(state.language or ""),
            )

    def _classify_call_failure(
        self,
        sm: CallStateMachine | None,
        transcript: TranscriptLogger | None,
        completed: bool,
        state: CallState | None = None,
    ) -> Any:
        """Map this call's terminal reason onto the stable taxonomy (T9.3).

        Precedence: an explicit `end_code` on the call (the webhook's word beats
        inference), then the silent-agent check, then `completed`, then an
        unanswered outbound call with no recorded cause, then the state
        machine's last reason.

        A completed call whose agent turns never reached the caller is NOT a
        success: that is the Hotfix-3 "silent agent" shape, where transcripts
        look healthy and the callee heard nothing. It is reclassified as
        `no_audio` so the failure is visible instead of scoring as a win.
        """

        if state is not None:
            end_code = str(state.metadata.get(END_CODE_KEY) or "")
            if end_code and end_code != FailureCode.NONE:
                try:
                    return FailureCode(end_code)
                except ValueError:
                    logger.warning("Unknown end_code %r [%s] — classifying without it", end_code, state.call_sid)
        if transcript is not None and self._call_was_silent(transcript):
            return FailureCode.NO_AUDIO
        if completed:
            return FailureCode.NONE
        if (
            state is not None
            and state.direction == CallDirection.OUTBOUND
            and state.metadata.get("answered_at") is None
        ):
            # Ours until proven otherwise: the warning names the path that
            # still ends an unanswered call without saying why.
            logger.warning("outbound call %s ended unanswered with no recorded cause", state.call_sid)
            return FailureCode.UNKNOWN

        reason = ""
        if sm is not None:
            transitions = sm.state.transitions
            if transitions:
                reason = str(transitions[-1].reason or "")
        return classify_failure(reason, completed=False)

    @staticmethod
    def _call_was_silent(transcript: TranscriptLogger) -> bool:
        """True when no agent turn played and at least one failed to.

        A caller talking into the dead air cancels lines too, so cancelled
        lines count as unplayed; only an all-cancelled call (every line
        barged in, nothing failed) is not silent. A send made after the
        call's media closed is logged cancelled (`call_ended`), so a hang-up
        never counts; a socket that never attached (`no_websocket`) does.
        """
        agent_entries = [e for e in transcript.entries if e.speaker == Speaker.AGENT and e.is_final]
        if not agent_entries:
            return False
        return all(e.state in NOT_PLAYED_STATES for e in agent_entries) and any(
            e.state == UNDELIVERED for e in agent_entries
        )

    async def _record_call_telemetry(
        self,
        call_sid: str,
        state: CallState,
        failure_code: Any,
        completed: bool,
        summary: dict[str, Any] | None,
    ) -> None:
        """Emit the call-ended metric and persist the priced cost record (T9.1).

        Best effort by construction: a metrics or pricing failure must never
        interfere with the post-call pipeline the user is waiting on.
        """
        try:
            from pincer.observability.call_costs import price_call, save_call_cost
            from pincer.observability.metrics import record_call_ended

            record_call_ended(
                direction=str(state.direction),
                outcome="completed" if completed else "failed",
                failure_code=str(failure_code),
                engine=state.engine_type,
                language=str(state.language or ""),
                duration_s=float(state.duration_seconds),
            )
            cost = price_call(
                self._settings,
                call_sid=call_sid,
                direction=str(state.direction),
                engine=state.engine_type,
                language=str(state.language or ""),
                duration_seconds=int(state.duration_seconds),
                tts_characters=int((summary or {}).get("tts_characters") or 0),
            )
            await save_call_cost(self._settings, cost)
        except Exception:
            logger.exception("Call telemetry/cost recording failed for %s", call_sid)

    async def _run_post_call(
        self,
        call_sid: str,
        state: CallState,
        transcript: TranscriptLogger | None,
        completed: bool,
        unverified: list[str],
    ) -> None:
        try:
            await self._post_call_processor.process(call_sid, state, transcript, completed, unverified)
        except Exception:
            logger.exception("Post-call pipeline failed for %s — sending fallback status", call_sid)
            from pincer.voice.status_notify import final_outcome_code, notify_ended

            code = final_outcome_code(
                completed,
                str(state.metadata.get(END_CODE_KEY) or ""),
                str(state.metadata.get(PROVIDER_STATUS_KEY) or ""),
            )
            with contextlib.suppress(Exception):
                await notify_ended(
                    call_sid, "completed" if completed else "did not complete", outcome_code=code, state=state
                )

    def _find_active_call_for_user(self, user_id: str) -> str:
        """Find the active call SID for a given user."""
        if not self._engine:
            return ""
        for call_sid, state in self._engine.get_active_calls().items():
            if state.caller_number == user_id or state.user_id == user_id:
                return call_sid
        return ""

    def get_state_machine(self, call_sid: str) -> CallStateMachine | None:
        return self._state_machines.get(call_sid)

    def set_state_machine(self, call_sid: str, sm: CallStateMachine) -> None:
        self._state_machines[call_sid] = sm
