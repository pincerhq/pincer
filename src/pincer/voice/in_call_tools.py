"""
In-call tool gate (Sprint 11) — the runtime around ``tool_policy.decide``.

One gate per live call. The agent loop hands every LLM tool_use in call
context to ``gate.run(...)``; the gate decides (§5), speaks the deterministic
lines (§6/§8), executes under the per-tool timeout, renders the result for
speech (§7), records the CallAction (§9), and tells the channel whether the
LLM's remaining text this turn should be suppressed (because the gate already
spoke the outcome).

Flows (§6):
- Tier R: optional filler → execute → ``[TOOL RESULT: …]`` into the LLM context.
- Tier W / verbal (every guest write; a registered caller's write that the
  approval policy gates): speak VERIFY_ACTION, park the pending write; the
  next caller utterance is parsed (yes/no/unclear), a YES sets the
  fingerprinted verbal confirmation and the LLM is told to re-emit the tool
  call, which then executes.
- Tier W / auto (a registered caller's write the approval policy lets
  through): execute immediately (budgeted).
- Tier W / user (only when trusted code pins it, e.g. the receptionist's
  booking approval): speak TOOL_HOLD, post the approval card to the
  initiating user, reassure every 8s, then approved → execute / denied →
  TOOL_DECLINED / timeout → TOOL_TIMEOUT_DEFER + post-call follow-up.
- Tier W / off (pinned the same way): execute immediately (budgeted),
  disclosed in the report.

The gate is bound to the turn through a ContextVar (``bind_gate``) so both
agent paths — streaming and blocking — find it without new plumbing, exactly
like the Sprint 9 call-cost binding.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import secrets
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import cache, cached_property
from typing import TYPE_CHECKING, Any

from pincer.integrations.google.calendar_conflicts import UNCHECKED_MARKER
from pincer.integrations.google.calendar_tz import is_date_only, localize, needs_zone
from pincer.tools.approval import asks_for_consent
from pincer.utils.csv_list import split_csv
from pincer.voice import approvals, call_emails, spoken_email, tool_policy
from pincer.voice.engine import CallDirection
from pincer.voice.localtime import get_voice_timezone
from pincer.voice.prompts import get_prompt
from pincer.voice.safety_gates import ConfirmationStatus, parse_confirmation
from pincer.voice.state_machine import CallPhase
from pincer.voice.tool_speech import (
    describe_action,
    is_overlap_refusal,
    render,
    render_denied,
    render_duplicate,
    render_pending,
)
from pincer.voice.transcript import Speaker

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator
    from pathlib import Path
    from zoneinfo import ZoneInfo

    from pincer.config import Settings
    from pincer.voice.engine import CallState, VoiceEngine
    from pincer.voice.state_machine import CallStateMachine
    from pincer.voice.transcript import CallAction, TranscriptLogger

logger = logging.getLogger(__name__)


def _open_approval_span(tool_name: str) -> Any:
    """Span for a dashboard approval hold, or None outside a traced turn."""
    from pincer.voice.telemetry.schema import SpanName
    from pincer.voice.telemetry.tracer import current_turn_tracer

    trace = current_turn_tracer()
    if trace is None:
        return None
    try:
        return trace.open_span(SpanName.APPROVAL, tool=tool_name)
    except Exception:  # pragma: no cover - defensive
        logger.debug("approval span failed", exc_info=True)
        return None


def _trace_tool_timeout(tool_name: str, limit_s: float) -> None:
    """A tool that ran out of time is an OUTCOME, not an error — it is counted
    separately so "the calendar is slow" never reads as "the calendar broke"."""
    from pincer.voice.telemetry.schema import EventName
    from pincer.voice.telemetry.tracer import current_turn_tracer

    trace = current_turn_tracer()
    if trace is None:
        return
    try:
        trace.bump("tool_timeouts")
        trace.call.timeout("tool", limit_s=limit_s, tool=tool_name)
        trace.call.event(
            EventName.TOOL_END,
            turn_id=trace.turn.turn_id,
            span_id=trace.span_id,
            tool=tool_name,
            outcome="timeout",
        )
    except Exception:  # pragma: no cover - defensive
        logger.debug("tool timeout trace failed", exc_info=True)


# §6.3: while the initiating user is deciding, the callee hears this every N s.
HOLD_REASSURE_INTERVAL_S = 8.0

# §6.1: per-tool static latency hints. Anything expected to exceed the
# threshold gets a spoken filler FIRST (only when nothing was spoken yet this
# turn — a model that already said "let me check" needs no second filler).
FILLER_THRESHOLD_S = 1.5
TOOL_LATENCY_HINTS_S: dict[str, float] = {
    "google__check_freebusy": 2.0,
    "google__list_events": 2.0,
    "google__create_event": 2.5,
    "google__update_event": 2.5,
    "call_memory_search": 1.0,
    "business_profile_lookup": 0.5,
    "contact_lookup": 0.3,
    "send_owner_message": 0.5,
    "memory_note": 0.5,
    "websearch__search": 3.0,
}
# Reads only worth anything while the caller is on the line: a timeout or an
# error says so instead of promising a post-call follow-up nobody would act on.
NO_FOLLOW_UP_TOOLS: frozenset[str] = frozenset({"websearch__search"})

# Deny reason used when the callee hangs up while a `user` approval is open
# (no execution, card edited to "call ended"). Not in §5.2's list because
# nothing was refused — it is recorded so the row explains itself.
REASON_CALL_ENDED = "call_ended"

META_DEFERRED = "deferred_actions"

# Tools whose create is made idempotent per call: a yes said twice, or a turn
# retried, finds the event made the first time instead of booking it again.
IDEMPOTENT_CREATE_TOOLS = frozenset({"google__create_event"})

# A deferred write is replayed later, off the call, where offset-less times would be read in the
# calendar's zone: its draft pins the call's zone into these (see draft_in_call_zone).
CALL_LOCAL_TIME_ARGS = ("start", "end", "time_min", "time_max")
# The arguments that make a tool send email to someone (issue #295).
EMAIL_ARGS: dict[str, str] = {"google__create_event": "attendees"}
# Creates whose event is stored in the call's zone when made on the call (tools_calendar._write_zone).
CALL_ZONED_CREATE_TOOLS = frozenset({"google__create_event"})

# Call idempotency keys (CallKeySigner): pincer-call-{nonce}-{tag}, the tag signed with a key
# derived from the JWT secret under this label.
CALL_KEY_PREFIX = "pincer-call-"
_CALL_KEY_NONCE_LEN = 12
_CALL_KEY_TAG_LEN = 16
_CALL_KEY_LABEL = b"pincer-call-idempotency"
# Signs call keys when no JWT secret can be loaded: they then verify only until a restart.
_PROCESS_SECRET = secrets.token_urlsafe(48)


def draft_in_call_zone(tool_name: str, args: dict[str, Any], zone: ZoneInfo) -> dict[str, Any]:
    """``args`` as they would run on the call, for a replay off it: offset-less times get the
    call zone's offset (bare dates stay whole days), and a timed create gets the call's zone,
    so it is stored as the same create made on the call would be. A ``timezone`` the model
    named already says how its times are read, on the call and off it: kept as is."""
    draft = dict(args)
    if str(draft.get("timezone") or "").strip():
        return draft
    for key in CALL_LOCAL_TIME_ARGS:
        value = draft.get(key)
        if isinstance(value, str) and needs_zone(value):
            draft[key] = localize(value, zone)
    timed = not is_date_only(str(draft.get("start") or ""))
    if tool_name in CALL_ZONED_CREATE_TOOLS and timed:
        draft["timezone"] = zone.key
    return draft


def call_key_secret(settings: Settings) -> bytes:
    """The key that signs call idempotency keys, derived from the JWT secret (as the
    storage presign key is), so a key issued on one call still verifies on a later
    one, across restarts and replicas that share ``PINCER_JWT_SECRET``."""
    return _call_key_secret(settings.jwt_secret.get_secret_value(), settings.data_dir)


@cache
def _call_key_secret(configured: str, data_dir: Path | None) -> bytes:
    """Resolved once per process, the fallback included: every call in a process signs and
    verifies with the same key. (A fallback retried per call would sign a call made during a
    brief data-dir failure with one key and verify its replay with another: a duplicate.)

    Without a usable JWT secret a per-process one is used: keys then verify only until a
    restart, and a replay after that gets a fresh key (a possible duplicate, never a wrong
    match)."""
    from pincer.security.credentials import derived_key, jwt_derived_key

    if configured or data_dir is not None:
        try:
            return jwt_derived_key(configured, data_dir, _CALL_KEY_LABEL)
        except (OSError, ValueError) as exc:
            reason = f"the JWT secret cannot be loaded ({type(exc).__name__}: {exc})"
    else:
        reason = "no JWT secret is configured and there is no data dir"
    logger.warning("Call idempotency keys use a per-process secret until a restart: %s", reason)
    return derived_key(_PROCESS_SECRET, _CALL_KEY_LABEL)


@dataclass(frozen=True)
class CallKeySigner:
    """Issues and checks call idempotency keys: ``pincer-call-{nonce}-{tag}``.

    The nonce (``sha1(call_sid + fingerprint)``) keeps the key the same for a yes said
    twice or a retried turn on one call. The tag signs the nonce with the action, so a
    later call can check that Pincer issued the key for exactly these arguments. It is
    bound to the zone-pinned draft, which is what a deferred replay re-emits; pinning is
    a no-op on args that are already pinned, so a draft verifies on any later call,
    whatever that call's zone."""

    secret: bytes = field(repr=False)
    zone: ZoneInfo

    def issue(self, call_sid: str, tool_name: str, args: dict[str, Any]) -> str:
        """The key for this action on this call."""
        fingerprint = tool_policy.action_fingerprint(tool_name, args)
        digest = hashlib.sha1((call_sid + fingerprint).encode("utf-8"), usedforsecurity=False).hexdigest()
        nonce = digest[:_CALL_KEY_NONCE_LEN]
        return f"{CALL_KEY_PREFIX}{nonce}-{self._tag(nonce, tool_name, args)}"

    def verifies(self, key: str, tool_name: str, args: dict[str, Any]) -> bool:
        """Whether ``key`` was issued (on any call) for exactly ``args``. A key copied onto a
        different booking, a foreign key, or a made-up one does not."""
        if not key.startswith(CALL_KEY_PREFIX):
            return False
        nonce, sep, tag = key.removeprefix(CALL_KEY_PREFIX).partition("-")
        if not sep or len(nonce) != _CALL_KEY_NONCE_LEN or len(tag) != _CALL_KEY_TAG_LEN:
            return False
        # Issued keys are hex. Anything else is refused before it is encoded: a lone surrogate
        # (valid in JSON tool arguments) would raise there and fail the whole tool call.
        if not (nonce.isascii() and tag.isascii()):
            return False
        return hmac.compare_digest(tag.encode(), self._tag(nonce, tool_name, args).encode())

    def _tag(self, nonce: str, tool_name: str, args: dict[str, Any]) -> str:
        bound = tool_policy.action_fingerprint(tool_name, draft_in_call_zone(tool_name, args, self.zone))
        message = "\x1f".join((nonce, tool_name, bound)).encode("utf-8")
        return hmac.new(self.secret, message, hashlib.sha256).hexdigest()[:_CALL_KEY_TAG_LEN]


_current_gate: ContextVar[InCallToolGate | None] = ContextVar("pincer_in_call_tool_gate", default=None)
# The idempotency key run() settled for the tool use in progress: read where a draft is
# deferred, so no path between them has to pass it along. Per task, so a tool use that
# waits (an owner approval) keeps its own key while another turn runs.
_settled_key: ContextVar[str] = ContextVar("pincer_in_call_settled_key", default="")


@contextmanager
def bind_gate(gate: InCallToolGate | None) -> Iterator[None]:
    """Bind the call's gate to the current task context (inherited by tasks
    created inside the block — the streaming turn task included)."""
    token = _current_gate.set(gate)
    try:
        yield
    finally:
        _current_gate.reset(token)


def current_gate() -> InCallToolGate | None:
    return _current_gate.get()


@dataclass
class GateResult:
    """What the agent loop feeds back to the LLM for one tool_use."""

    content: str
    is_error: bool = False
    executed: bool = False
    decision: tool_policy.ToolDecision | None = None
    deny_reason: str = ""
    # The gate already spoke the outcome (verify question, hold, declined,
    # deferred, error) — the channel must not speak the LLM's follow-up text.
    suppress_llm_speech: bool = False


@dataclass
class PendingWrite:
    tool_name: str
    arguments: dict[str, Any]
    description: str
    fingerprint: str
    asked_turn: int
    reasks: int = 0
    confirm_action: CallAction | None = field(default=None, repr=False)
    # An address read back in the same question: the yes has to cover it too.
    email: str = ""


@dataclass(frozen=True)
class ParkedCall:
    """A tool call waiting only for the spelling of an address in it. The
    caller's yes confirms the address, never the write itself."""

    tool_name: str
    arguments: dict[str, Any]
    address: str

    def with_address(self, address: str) -> dict[str, Any]:
        """The arguments with the address the caller ended up confirming."""
        key = EMAIL_ARGS[self.tool_name]
        entries = [address if entry.lower() == self.address else entry for entry in _recipients(self.arguments[key])]
        return {**self.arguments, key: ",".join(dict.fromkeys(entries))}


def _recipients(value: Any) -> list[str]:
    return split_csv(",".join(map(str, value)) if isinstance(value, (list, tuple)) else str(value or ""))


@dataclass
class CallerVerdict:
    """Outcome of parsing the caller's utterance while a verify is pending."""

    status: str = "none"  # none | confirmed | rejected | unclear
    handled: bool = False  # the gate spoke (re-ask); no LLM turn needed
    system_note: str = ""  # extra system instruction for this LLM turn


class InCallToolGate:
    """Per-call runtime for in-call tool execution."""

    def __init__(
        self,
        *,
        call_sid: str,
        state: CallState,
        sm: CallStateMachine,
        settings: Any,
        transcript: TranscriptLogger | None = None,
        engine: VoiceEngine | None = None,
        approval_target: tuple[str, str] | None = None,
        allowed_tools: frozenset[str] | set[str] | None = None,
        requires_approval: Callable[[str, dict[str, Any] | None], bool] | None = None,
    ) -> None:
        self.call_sid = call_sid
        self.state = state
        self.sm = sm
        self.settings = settings
        self.transcript = transcript
        self.engine = engine
        self.approval_target = approval_target  # (user_id, channel) of the initiating user
        # The standard tool approval policy (ToolRegistry.requires_approval);
        # decides a registered caller's writes.
        self.requires_approval = requires_approval
        if allowed_tools is not None:
            state.metadata[tool_policy.META_ALLOWED_TOOLS] = frozenset(allowed_tools)
        state.metadata.setdefault(tool_policy.META_WRITES_USED, 0)
        self.pending: PendingWrite | None = None
        self.suppress_llm_speech = False
        self._speaker: Callable[[str], Awaitable[Any]] | None = None
        self._spoken_any: Callable[[], bool] | None = None
        self._verify_spoken_turn = -1
        self._filler_spoken_turn = -1
        self._approval_request: approvals.VoiceApprovalRequest | None = None
        self.executed_count = 0
        self._emails = call_emails.EmailDialog()
        self._email_words = ""  # what the caller said along with the address being confirmed
        self._offered = ""  # an address the model was told how to read back
        self._parked: ParkedCall | None = None
        self._given_up: set[str] = set()  # addresses the caller did not confirm after several tries

    # ── Turn plumbing ────────────────────────────────────

    @property
    def turn_no(self) -> int:
        return int(self.state.metadata.get(tool_policy.META_TURN_NO, 0) or 0)

    @property
    def allowed_tools(self) -> frozenset[str]:
        return frozenset(self.state.metadata.get(tool_policy.META_ALLOWED_TOOLS) or ())

    @property
    def writes_used(self) -> int:
        return int(self.state.metadata.get(tool_policy.META_WRITES_USED, 0) or 0)

    def begin_turn(self) -> int:
        """Called by the channel on every caller utterance."""
        self.suppress_llm_speech = False
        return tool_policy.begin_turn(self.state)

    def set_speaker(
        self,
        speak: Callable[[str], Awaitable[Any]] | None,
        spoken_any: Callable[[], bool] | None = None,
    ) -> None:
        """The channel's per-turn speech path (keeps CR stream state and the
        transcript in sync). Without one, the gate speaks via the engine."""
        self._speaker = speak
        self._spoken_any = spoken_any

    def filter_schemas(self, tool_schemas: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The EXACT schema set for this call (§4 rule)."""
        return tool_policy.call_context_schemas(tool_schemas, self.allowed_tools)

    @property
    def call_zone(self) -> ZoneInfo:
        """The call's (voice) zone: the one the agent gives the calendar tools on this call."""
        return get_voice_timezone(self.settings)

    def language(self) -> tuple[str, str]:
        from pincer.voice.language import de_formality

        return str(self.state.language or "en")[:2], de_formality(self.settings)

    def prompt(self, key: str) -> str:
        lang, formality = self.language()
        return str(get_prompt(key, lang, formality) or "")

    def repeated_call_result(self, tool_name: str, arguments: dict[str, Any] | None) -> str:
        """Fed back instead of re-running a tool call already made this turn;
        logged like a denial so the call's actions show the model looping."""
        lang, _ = self.language()
        args = dict(arguments or {})
        tier = tool_policy.tier_of(tool_name)
        reason = tool_policy.REASON_REPEATED_CALL
        self._log_action(
            "tool_denied",
            tool_name,
            input_summary=tool_policy.canonical_json(args)[:500],
            output_summary=reason,
            tier=tier,
            approval_mode="",
            deny_reason=reason,
        )
        self._metric(tool_name, tool_policy.ToolDecision("deny", reason, tier, ""), "deny", reason)
        return f"[TOOL RESULT: {render_duplicate(lang)}]"

    async def speak(self, text: str) -> None:
        """Deterministic gate speech: through the channel's turn speaker when
        one is set (transcript + CR bookkeeping there), else engine-direct."""
        if not text:
            return
        if self._speaker is not None:
            await self._speaker(text)
            return
        if self.transcript is not None:
            self.transcript.log_utterance(Speaker.AGENT, text, state=str(self.sm.phase))
        if self.engine is not None:
            with contextlib.suppress(Exception):
                await self.engine.send_speech(self.call_sid, text)

    def _log_action(self, action_type: str, tool_name: str, **kwargs: Any) -> CallAction | None:
        if self.transcript is None:
            return None
        return self.transcript.log_action(action_type, tool_name, **kwargs)

    def _metric(self, tool_name: str, decision: tool_policy.ToolDecision, action: str, reason: str) -> None:
        try:
            from pincer.observability.metrics import record_tool_decision

            record_tool_decision(tool=tool_name, action=action, reason=reason, tier=decision.tier, mode=decision.mode)
        except Exception:
            logger.debug("tool decision metric failed", exc_info=True)

    # ── Entry point ──────────────────────────────────────

    async def run(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        execute: Callable[[], Awaitable[tuple[str, bool]]],
        *,
        trusted_key: bool = True,
    ) -> GateResult:
        """Decide and act on one LLM tool_use. ``execute`` runs the real tool
        and returns ``(content, is_error)``; it is only awaited when the policy
        says execute.

        An idempotent create gets a key derived from the call and the action.
        It is written into ``arguments`` in place — that dict is what
        ``execute`` sends — and left out of the decision, so the fingerprint a
        verbal yes authorized still matches the model's re-emitted call. With
        ``trusted_key=False`` (the model's own tool calls) a key in the
        arguments is kept only if it verifies (``CallKeySigner.verifies``): one this
        gate, or a gate on an earlier call, issued for exactly these arguments,
        as in a deferred draft replayed on a later call. Any other key is
        replaced: the model can see a key in its history and copy it onto a
        different booking, which the calendar would then answer with "already
        exists". Trusted code (the receptionist) keeps its own key.
        """
        args = dict(arguments or {})
        if not trusted_key:
            args.pop("idempotency_key", None)
        # Before any branch: every path that can reach `execute` (direct,
        # confirmed, owner-approved) sends `arguments`, so the key is settled
        # there first. A deferred draft carries the same key (see _add_deferred),
        # so its replay finds an event this call's timed-out write committed
        # ("already created") instead of booking it again.
        key = self._settle_key(tool_name, arguments, args, trusted_key=trusted_key)
        token = _settled_key.set(key)
        try:
            return await self._dispatch(tool_name, args, execute)
        finally:
            _settled_key.reset(token)

    async def _dispatch(
        self,
        tool_name: str,
        args: dict[str, Any],
        execute: Callable[[], Awaitable[tuple[str, bool]]],
    ) -> GateResult:
        decision = tool_policy.decide(tool_name, self.state, self.settings, args, self.requires_approval)
        logger.info(
            "In-call tool decision [%s]: %s -> %s (%s, tier=%s, mode=%s)",
            self.call_sid,
            tool_name,
            decision.action,
            decision.reason,
            decision.tier,
            decision.mode or "-",
        )
        if decision.action == "deny":
            return await self._deny(tool_name, args, decision, decision.reason)
        unconfirmed, malformed = self._unconfirmed_emails(tool_name, args)
        # The receptionist confirms the address itself, before it books. Here its model
        # called the tool: nobody would hear the answer to a read-back.
        unasked = bool(unconfirmed) and bool(self.state.metadata.get("receptionist"))
        if malformed or unasked or any(a in self._given_up for a in unconfirmed):
            return await self._refuse_email(tool_name, args, decision, malformed)
        if decision.action == "need_verbal" and len(unconfirmed) <= 1:
            return await self._start_verify(tool_name, args, decision, "".join(unconfirmed))
        if unconfirmed:
            return await self._verify_email(tool_name, args, unconfirmed[0])
        if decision.action == "need_user_approval":
            return await self._user_approval(tool_name, args, execute, decision)
        approval_mode = "auto" if decision.tier == tool_policy.TIER_R else decision.mode
        user_confirmed = True if decision.mode == "verbal" else None
        return await self._execute(tool_name, args, execute, decision, approval_mode, user_confirmed)

    # ── Idempotency keys ─────────────────────────────────

    @cached_property
    def _keys(self) -> CallKeySigner:
        return CallKeySigner(call_key_secret(self.settings), self.call_zone)

    def _settle_key(
        self, tool_name: str, arguments: dict[str, Any] | None, args: dict[str, Any], *, trusted_key: bool
    ) -> str:
        """Write the idempotency key into ``arguments`` (the dict ``execute`` sends) and return it;
        ``""`` for a tool that takes none. ``args`` is the action, without any key. An untrusted
        key is kept only if it verifies for exactly this action; otherwise this call's is used."""
        if tool_name not in IDEMPOTENT_CREATE_TOOLS or not isinstance(arguments, dict):
            return ""
        if not trusted_key:
            supplied = str(arguments.pop("idempotency_key", "") or "")
            if supplied and self._keys.verifies(supplied, tool_name, args):
                arguments["idempotency_key"] = supplied
        if not arguments.get("idempotency_key"):
            arguments["idempotency_key"] = self._keys.issue(self.call_sid, tool_name, args)
        return str(arguments["idempotency_key"])

    # ── Deny ─────────────────────────────────────────────

    async def _deny(
        self,
        tool_name: str,
        args: dict[str, Any],
        decision: tool_policy.ToolDecision,
        reason: str,
        *,
        speak_key: str = "",
        approval_mode: str = "",
    ) -> GateResult:
        lang, _ = self.language()
        logger.warning("In-call tool denied [%s]: %s (%s)", self.call_sid, tool_name, reason)
        self._log_action(
            "tool_denied",
            tool_name,
            input_summary=tool_policy.canonical_json(args)[:500],
            output_summary=reason,
            user_confirmed=False if reason == tool_policy.REASON_APPROVAL_DENIED else None,
            tier=decision.tier,
            approval_mode=approval_mode or decision.mode,
            deny_reason=reason,
        )
        self._metric(tool_name, decision, "deny", reason)
        suppress = False
        if speak_key:
            await self.speak(self.prompt(speak_key))
            self.suppress_llm_speech = True
            suppress = True
        return GateResult(
            content=f"[TOOL DENIED: {reason}] {render_denied(lang)}",
            is_error=True,
            decision=decision,
            deny_reason=reason,
            suppress_llm_speech=suppress,
        )

    # ── Execute (R, off, confirmed verbal, approved user) ─

    async def _execute(
        self,
        tool_name: str,
        args: dict[str, Any],
        execute: Callable[[], Awaitable[tuple[str, bool]]],
        decision: tool_policy.ToolDecision,
        approval_mode: str,
        user_confirmed: bool | None,
    ) -> GateResult:
        lang, _ = self.language()
        self._metric(tool_name, decision, "execute", decision.reason)
        # §6.1 filler: only for slow tools, only if the caller heard nothing yet
        # this turn, and at most once per turn (a read followed by a write is
        # one "moment please", not two).
        if (
            TOOL_LATENCY_HINTS_S.get(tool_name, 0.0) > FILLER_THRESHOLD_S
            and not self._already_spoken()
            and self._filler_spoken_turn != self.turn_no
        ):
            self._filler_spoken_turn = self.turn_no
            await self.speak(self.prompt("TOOL_WAIT_FILLER"))

        timeout = float(getattr(self.settings, "voice_tool_timeout_s", 10) or 10)
        started = time.monotonic()
        try:
            content, is_error = await asyncio.wait_for(execute(), timeout=timeout)
        except TimeoutError:
            logger.warning("In-call tool %s timed out after %.0fs [%s]", tool_name, timeout, self.call_sid)
            _trace_tool_timeout(tool_name, timeout)
            if tool_name in NO_FOLLOW_UP_TOOLS:
                return await self._deny(
                    tool_name,
                    args,
                    decision,
                    tool_policy.REASON_TOOL_TIMEOUT,
                    speak_key="TOOL_NO_PROGRESS",
                    approval_mode=approval_mode,
                )
            return await self._defer(tool_name, args, decision, tool_policy.REASON_TOOL_TIMEOUT, approval_mode)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # the executor normally catches; belt and braces
            logger.exception("In-call tool %s raised [%s]", tool_name, self.call_sid)
            content, is_error = f"Error: {type(e).__name__}: {e}", True
        elapsed_ms = (time.monotonic() - started) * 1000.0

        if is_error:
            logger.warning("In-call tool %s failed [%s]: %s", tool_name, self.call_sid, content[:200])
            result = await self._deny(
                tool_name,
                args,
                decision,
                tool_policy.REASON_TOOL_ERROR,
                speak_key="TOOL_NO_PROGRESS" if tool_name in NO_FOLLOW_UP_TOOLS else "TOOL_ERROR",
                approval_mode=approval_mode,
            )
            if decision.tier == tool_policy.TIER_W:
                self._add_deferred(tool_name, args, tool_policy.REASON_TOOL_ERROR)
            return result

        spoken = render(tool_name, content, lang, args, self.call_zone)
        if is_overlap_refusal(tool_name, content):
            # Nothing was written: not a write against the budget, and the confirmation was for that time.
            unchecked = content.startswith(UNCHECKED_MARKER)
            reason = tool_policy.REASON_CALENDAR_UNCHECKED if unchecked else tool_policy.REASON_CALENDAR_OVERLAP
            refused = await self._deny(tool_name, args, decision, reason, approval_mode=approval_mode)
            tool_policy.clear_verbal_confirmation(self.state)
            self.pending = None
            if unchecked:
                self._add_deferred(tool_name, args, reason)
                advice = "Tell the caller it is not booked and that it will be followed up."
            else:
                advice = "Tell the caller and offer another time; do not book over it."
            return replace(refused, content=f"[TOOL DENIED: {reason}] {spoken} {advice}")
        if decision.tier == tool_policy.TIER_W:
            self.state.metadata[tool_policy.META_WRITES_USED] = self.writes_used + 1
            tool_policy.clear_verbal_confirmation(self.state)
            self.pending = None
            if self.sm.phase in (CallPhase.EXECUTE, CallPhase.VERIFY):
                if self.sm.phase == CallPhase.VERIFY:
                    self.sm.transition(CallPhase.EXECUTE, "tool_execute")
                self.sm.transition(CallPhase.CONFIRM, "tool_executed")
        self.executed_count += 1
        self._log_action(
            "tool_execute",
            tool_name,
            input_summary=tool_policy.canonical_json(args)[:500],
            output_summary=spoken,
            user_confirmed=user_confirmed,
            tier=decision.tier,
            approval_mode=approval_mode,
        )
        logger.info(
            "In-call tool executed [%s]: %s in %.0fms (%s)", self.call_sid, tool_name, elapsed_ms, approval_mode
        )
        return GateResult(content=f"[TOOL RESULT: {spoken}]", executed=True, decision=decision)

    def _already_spoken(self) -> bool:
        if self._spoken_any is None:
            return False
        try:
            return bool(self._spoken_any())
        except Exception:
            return False

    async def _defer(
        self,
        tool_name: str,
        args: dict[str, Any],
        decision: tool_policy.ToolDecision,
        reason: str,
        approval_mode: str,
    ) -> GateResult:
        """Timeouts: speak the deferral line, record the denial, and queue the
        action as a post-call follow-up suggestion (Sprint 3 T3.4 mechanism)."""
        result = await self._deny(
            tool_name, args, decision, reason, speak_key="TOOL_TIMEOUT_DEFER", approval_mode=approval_mode
        )
        self._add_deferred(tool_name, args, reason)
        return result

    def _add_deferred(self, tool_name: str, args: dict[str, Any], reason: str) -> None:
        """Queue a follow-up draft. It carries the idempotency key run() settled for this tool use
        (the one the call's own attempt sent): the replay, in chat or on a later call, reuses it as
        its dedup seed, so a write that committed despite timing out is found."""
        lang, _ = self.language()
        draft = draft_in_call_zone(tool_name, args, self.call_zone)
        key = _settled_key.get() if tool_name in IDEMPOTENT_CREATE_TOOLS else ""
        if key:
            draft["idempotency_key"] = key
        deferred = self.state.metadata.setdefault(META_DEFERRED, [])
        deferred.append(
            {
                "tool": tool_name,
                "draft_args": draft,
                "reason": reason,
                # What the caller heard: the same wall clock as the pinned draft.
                "summary": describe_action(tool_name, args, lang, self.call_zone),
            }
        )

    def deferred_actions(self) -> list[dict[str, Any]]:
        return list(self.state.metadata.get(META_DEFERRED) or [])

    # ── Verbal mode (§6.2) ───────────────────────────────

    async def _start_verify(
        self,
        tool_name: str,
        args: dict[str, Any],
        decision: tool_policy.ToolDecision,
        email: str = "",
    ) -> GateResult:
        lang, _ = self.language()
        description = describe_action(tool_name, args, lang, self.call_zone)
        fingerprint = tool_policy.action_fingerprint(tool_name, args)
        self._metric(tool_name, decision, "need_verbal", decision.reason)

        already_asked = (
            self.pending is not None
            and self.pending.fingerprint == fingerprint
            and self._verify_spoken_turn == self.turn_no
        )
        if not already_asked:
            self.pending = PendingWrite(
                tool_name=tool_name,
                arguments=dict(args),
                description=description,
                fingerprint=fingerprint,
                asked_turn=self.turn_no,
                email=email,
            )
            self._parked = None
            if email:
                call_emails.record_heard(self.state, email)
                self._emails.read_back(email)
            else:
                self._emails.reset()
            self.state.metadata[tool_policy.META_PENDING_ARGS] = dict(args)
            self._enter_verify(tool_name, args, description)
            await self.speak(self._verify_question(self.pending))
            self._verify_spoken_turn = self.turn_no
            self.pending.confirm_action = self._log_action(
                "confirm",
                tool_name,
                input_summary=description,
                user_confirmed=None,
                tier=decision.tier,
                approval_mode="verbal",
            )
        self.suppress_llm_speech = True
        return GateResult(
            content=f"[TOOL RESULT: {render_pending(description, lang)}]",
            decision=decision,
            suppress_llm_speech=True,
        )

    def _verify_question(self, pending: PendingWrite) -> str:
        if pending.email:
            spelled = spoken_email.spell_email(pending.email, self.language()[0])
            return self.prompt("VERIFY_ACTION_EMAIL").format(action=pending.description, email=spelled)
        return self.prompt("VERIFY_ACTION").format(action=pending.description)

    def _enter_verify(self, tool_name: str, args: dict[str, Any], description: str) -> None:
        """Move the state machine to VERIFY along valid transitions only (a
        write can be proposed from any conversational phase, and a re-proposal
        with changed args arrives while we are still in EXECUTE)."""
        if self.sm.phase != CallPhase.VERIFY:
            for hop in self._route_to(CallPhase.VERIFY):
                if not self.sm.transition(hop, "tool_verify"):
                    break
        self.sm.set_pending_action(tool_name, args, description)

    def _route_to(self, target: CallPhase, max_depth: int = 4) -> list[CallPhase]:
        """Shortest valid transition path from the current phase (BFS)."""
        from pincer.voice.state_machine import VALID_TRANSITIONS

        start = self.sm.phase
        if start == target:
            return []
        frontier: list[tuple[CallPhase, list[CallPhase]]] = [(start, [])]
        seen = {start}
        while frontier:
            phase, path = frontier.pop(0)
            if len(path) >= max_depth:
                continue
            for nxt in VALID_TRANSITIONS.get(phase, set()):
                if nxt in seen or nxt in (CallPhase.COMPLETED, CallPhase.FAILED):
                    continue
                if nxt == target:
                    return [*path, nxt]
                seen.add(nxt)
                frontier.append((nxt, [*path, nxt]))
        return []

    async def handle_caller_utterance(self, text: str) -> CallerVerdict:
        """Called by the channel BEFORE the LLM turn. Parses yes/no/unclear
        while a verbal confirmation is pending."""
        pending = self.pending
        if pending is None or pending.email:
            # The receptionist asks for the address itself (receptionist/session.py).
            return CallerVerdict() if self.state.metadata.get("receptionist") else await self._hear_email(text)
        status = parse_confirmation(text)

        if status == ConfirmationStatus.CONFIRMED:
            return self._write_confirmed(pending)

        if status == ConfirmationStatus.UNCLEAR and pending.reasks < 1:
            pending.reasks += 1
            await self.speak(self.prompt("VERIFY_REASK").format(question=self._verify_question(pending)))
            return CallerVerdict(status="unclear", handled=True)

        # REJECTED, or a second UNCLEAR (= NO)
        self._drop_pending(pending)
        why = "declined" if status == ConfirmationStatus.REJECTED else "gave no clear confirmation"
        note = (
            f"[DECLINED] The call partner {why} for: {pending.description}. Do NOT perform it and do not "
            "ask again now. Acknowledge briefly that nothing has been changed and continue with the call."
        )
        logger.info("Verbal confirmation %s [%s]: %s", why, self.call_sid, pending.tool_name)
        return CallerVerdict(status="rejected", system_note=note)

    def _write_confirmed(self, pending: PendingWrite) -> CallerVerdict:
        """The call partner said yes to exactly this write."""
        tool_policy.set_verbal_confirmation(self.state, pending.tool_name, pending.arguments)
        if pending.confirm_action is not None:
            pending.confirm_action.user_confirmed = True
        self.sm.confirm_action()
        if self.sm.phase == CallPhase.VERIFY:
            self.sm.transition(CallPhase.EXECUTE, "verbal_confirmed")
        note = (
            "[CONFIRMED] The call partner just said YES to: "
            f"{pending.description}. Call the tool {pending.tool_name} NOW with exactly these arguments: "
            f"{json.dumps(pending.arguments, ensure_ascii=False)}. Do not ask again, do not change them."
        )
        logger.info("Verbal confirmation captured [%s]: %s", self.call_sid, pending.tool_name)
        return CallerVerdict(status="confirmed", system_note=note)

    def _drop_pending(self, pending: PendingWrite) -> None:
        """No yes to this write: forget it and go back to the conversation."""
        tool_policy.clear_verbal_confirmation(self.state)
        if pending.confirm_action is not None:
            pending.confirm_action.user_confirmed = False
        self.sm.reject_action()
        if self.sm.phase == CallPhase.VERIFY:
            # Back to the conversation phase this call came from: an outbound
            # call must not fall into the inbound "what does the caller want" phase.
            outbound = self.state.direction == CallDirection.OUTBOUND
            self.sm.transition(CallPhase.FREEFORM if outbound else CallPhase.INTENT_CAPTURE, "verbal_rejected")
        self.pending = None

    # ── Email addresses (issue #295) ─────────────────────

    def _unconfirmed_emails(self, tool_name: str, args: dict[str, Any]) -> tuple[list[str], bool]:
        """The addresses this call would write to that nobody confirmed, and
        whether one of its recipients is no address at all."""
        value = args.get(EMAIL_ARGS[tool_name]) if tool_name in EMAIL_ARGS else None
        if not value:
            return [], False
        trusted = call_emails.trusted_addresses(self.state)
        unconfirmed: list[str] = []
        for entry in _recipients(value):
            address = entry.lower()
            if address in trusted and entry.isascii():
                continue
            if not spoken_email.is_valid_address(entry):
                return [], True
            unconfirmed.append(address)
        return list(dict.fromkeys(unconfirmed)), False

    async def _refuse_email(
        self, tool_name: str, args: dict[str, Any], decision: tool_policy.ToolDecision, malformed: bool
    ) -> GateResult:
        refused = await self._deny(tool_name, args, decision, tool_policy.REASON_EMAIL_UNCONFIRMED)
        advice = (
            f"'{EMAIL_ARGS[tool_name]}' must hold complete email addresses. Ask the caller for the address, or call "
            "the tool without it."
            if malformed
            else "The caller did not confirm this email address. Call the tool again without it, and say that no "
            "invitation goes out by email."
        )
        return replace(refused, content=f"[TOOL DENIED: {refused.deny_reason}] {advice}")

    async def _verify_email(self, tool_name: str, args: dict[str, Any], address: str) -> GateResult:
        """Read ``address`` back and park the call until the caller confirmed it."""
        if not (self._parked and self._emails.address == address and self._verify_spoken_turn == self.turn_no):
            self._parked = ParkedCall(tool_name, dict(args), address)
            self._emails.read_back(address)  # keeps the failures: re-emitting an address is no new start
            await self._speak_read_back(address)
        self.suppress_llm_speech = True
        return GateResult(
            content=(
                f"[TOOL RESULT: Nothing has been done yet. The caller is being asked whether the address {address} is "
                "right. Wait for the answer.]"
            ),
            suppress_llm_speech=True,
        )

    async def _speak_read_back(self, address: str) -> None:
        call_emails.record_heard(self.state, address)
        self._verify_spoken_turn = self.turn_no
        await self.speak(self.prompt("EMAIL_READBACK").format(email=self._read_back_text(address)))

    def _read_back_text(self, address: str) -> str:
        return spoken_email.spell_email(address, self.language()[0])

    def confirm_email(self, address: str) -> None:
        """The caller said yes to exactly this address."""
        call_emails.record_confirmed(self.state, address)
        self._given_up.discard(address.lower())
        self._log_action("confirm", "email_address", input_summary=address, output_summary=address, user_confirmed=True)

    def _last_agent_reply(self) -> tuple[str, bool]:
        """What the agent said last, and whether the caller could hear all of it."""
        if self.transcript is None:
            return "", True
        reply = self.transcript.current_reply(skip_trailing_caller=True)
        return " ".join(e.text for e in reply), self.transcript.last_reply_heard()

    async def _hear_email(self, text: str) -> CallerVerdict:
        """An address in the caller's words, or their answer to a read-back."""
        said, heard = self._last_agent_reply()
        offered, self._offered = self._offered, ""
        if offered and self._read_back_text(offered).lower() in said.lower():
            self._emails.read_back(offered)  # the model read it back as it was told to
        expecting = call_emails.asks_for_email(said)
        solicited = expecting or self._emails.active
        asked = self._emails.address
        step = self._emails.hear(text, expecting=expecting, heard_question=heard)
        if step.kind == "none":
            if not self._emails.collecting:
                self._parked = None  # the caller moved on
            return CallerVerdict()
        if not solicited:
            return self._email_mentioned(step)
        pending = self.pending
        if step.kind == "confirmed":
            return self._email_confirmed(step.address, pending)
        if pending is not None:
            if step.kind == "readback" and step.address == pending.email:
                question = self._verify_question(pending)
                await self.speak(self.prompt("VERIFY_REASK").format(question=question) if step.reask else question)
                return CallerVerdict(status="unclear", handled=True)
            self._drop_pending(pending)
            self._parked = ParkedCall(pending.tool_name, pending.arguments, pending.email)
        if not asked and not self._parked and step.kind != "partial":
            self._email_words = text
        if step.kind == "readback":
            if step.address in call_emails.trusted_addresses(self.state):
                return self._email_confirmed(step.address, None, log=False)
            await self._speak_read_back(step.address)
            return CallerVerdict(status="unclear", handled=True)
        if step.kind == "umlaut":
            call_emails.record_heard(self.state, step.address)
            await self.speak(call_emails.umlaut_question(self.prompt("EMAIL_UMLAUT"), step.options))
            return CallerVerdict(status="unclear", handled=True)
        if step.kind == "partial":
            await self.speak(self.prompt("EMAIL_GO_ON"))
            return CallerVerdict(status="unclear", handled=True)
        if step.kind == "uncertain":
            note = (
                f"[EMAIL UNCLEAR] The caller gave an email address that can be read as: {', '.join(step.options)}. Use "
                "the conversation to see what is in doubt and ask ONE short question about exactly that. Do not use "
                "any of them yet."
            )
            return CallerVerdict(status="unclear", system_note=note)
        self._parked = None
        if step.kind == "failed":
            if asked:
                self._given_up.add(asked)
            note = (
                "[EMAIL NOT CONFIRMED] The caller did not confirm an email address after several tries. Stop asking "
                "for it and carry on without it. Say honestly that nothing will be sent by email."
            )
        else:
            note = (
                f"[EMAIL NOT CONFIRMED] The caller did not confirm the address {asked or 'they gave'}. If they said "
                "what is wrong, or want to go on, ask them to spell the email address letter by letter. If they do "
                "not want to give one, carry on without it. Do not use the address."
            )
        logger.info("Email address not confirmed [%s]: %s", self.call_sid, step.kind)
        return CallerVerdict(status="rejected", system_note=note)

    def _email_mentioned(self, step: call_emails.Step) -> CallerVerdict:
        """An address nobody asked for, inside some request. Reading it back
        now would sound like a yes to the request, so the model decides."""
        self._emails.reset()
        if not step.address or step.address in call_emails.trusted_addresses(self.state):
            return CallerVerdict()
        call_emails.record_heard(self.state, step.address)
        note = f"[EMAIL HEARD] The caller mentioned an email address, heard as {step.address}. It is NOT confirmed. "
        if step.kind == "readback":
            self._offered = step.address
            question = self.prompt("EMAIL_READBACK").format(email=self._read_back_text(step.address))
            note += (
                "Only if you will do what they ask and the address is needed for it, have it confirmed by saying "
                f"exactly: {json.dumps(question, ensure_ascii=False)}"
            )
        else:
            note += (
                f"It can also be read as: {', '.join(step.options)}. Only if you will do what they ask and the address "
                "is needed for it, ask them to spell the email address."
            )
        return CallerVerdict(system_note=note)

    def _email_confirmed(self, address: str, pending: PendingWrite | None, *, log: bool = True) -> CallerVerdict:
        if log:
            self.confirm_email(address)
        self._emails.reset()
        parked, self._parked = self._parked, None
        words, self._email_words = self._email_words, ""
        logger.info("Email address confirmed [%s]", self.call_sid)
        if pending is not None:
            return self._write_confirmed(pending)
        note = f"[EMAIL CONFIRMED] The caller confirmed the address {address}. Use exactly this; do not ask again."
        if parked is not None:
            note += (
                f" Call the tool {parked.tool_name} NOW with exactly these arguments: "
                f"{json.dumps(parked.with_address(address), ensure_ascii=False)}."
            )
        elif words:
            note += f" They gave it when they said: {json.dumps(words, ensure_ascii=False)}. Continue from there."
        return CallerVerdict(status="confirmed", system_note=note)

    # ── User mode (§6.3 / §6.5) ──────────────────────────

    async def _user_approval(
        self,
        tool_name: str,
        args: dict[str, Any],
        execute: Callable[[], Awaitable[tuple[str, bool]]],
        decision: tool_policy.ToolDecision,
    ) -> GateResult:
        lang, _ = self.language()
        description = describe_action(tool_name, args, lang, self.call_zone)
        if asks_for_consent(args):
            description = f"{description} {self.prompt('OVERLAP_CONSENT_NOTE')}"
        user_id, channel = self.approval_target or ("", "")
        timeout = float(getattr(self.settings, "voice_approval_timeout_s", 25) or 25)
        self._metric(tool_name, decision, "need_user_approval", decision.reason)

        await self.speak(self.prompt("TOOL_HOLD"))
        self.suppress_llm_speech = True

        # The hold is wall-clock inside the turn, but it is a human waiting on a
        # dashboard card — not latency anything can optimise. Its own span keeps
        # it out of the LLM and tool numbers while still explaining a 20 s turn.
        approval_span = _open_approval_span(tool_name)

        req = await approvals.request(
            call_sid=self.call_sid,
            tool_name=tool_name,
            summary=description,
            language=lang,
            args_preview=args,
            user_id=user_id,
            channel=channel,
            timeout_s=timeout,
        )
        self._approval_request = req
        outcome = approvals.EXPIRED
        if req.extra.get("presented"):
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    approved = await asyncio.wait_for(
                        asyncio.shield(req.future), timeout=min(HOLD_REASSURE_INTERVAL_S, remaining)
                    )
                except TimeoutError:
                    if req.final_state:
                        outcome = req.final_state
                        break
                    await self.speak(self.prompt("TOOL_HOLD_REASSURE"))
                    continue
                except asyncio.CancelledError:
                    raise
                outcome = approvals.APPROVED if approved else (req.final_state or approvals.DENIED)
                break
        self._approval_request = None
        if approval_span is not None:
            approval_span.close(outcome=str(outcome))

        if outcome == approvals.APPROVED:
            await approvals.finalize(req, approvals.APPROVED)
            self.suppress_llm_speech = False  # the LLM phrases the result
            return await self._execute(tool_name, args, execute, decision, "user", True)
        if outcome == approvals.CALL_ENDED:
            await approvals.finalize(req, approvals.CALL_ENDED)
            return await self._deny(tool_name, args, decision, REASON_CALL_ENDED, approval_mode="user")
        if outcome == approvals.DENIED:
            await approvals.finalize(req, approvals.DENIED)
            return await self._deny(
                tool_name,
                args,
                decision,
                tool_policy.REASON_APPROVAL_DENIED,
                speak_key="TOOL_DECLINED",
                approval_mode="user",
            )
        await approvals.finalize(req, approvals.EXPIRED)
        return await self._defer(tool_name, args, decision, tool_policy.REASON_APPROVAL_TIMEOUT, "user")

    # ── Call end ─────────────────────────────────────────

    async def on_call_end(self) -> None:
        """Callee hung up: cancel any open approval card (no execution)."""
        with contextlib.suppress(Exception):
            await approvals.cancel_for_call(self.call_sid)
        self.pending = None
        self._speaker = None


__all__ = [
    "FILLER_THRESHOLD_S",
    "HOLD_REASSURE_INTERVAL_S",
    "META_DEFERRED",
    "REASON_CALL_ENDED",
    "TOOL_LATENCY_HINTS_S",
    "CallerVerdict",
    "GateResult",
    "InCallToolGate",
    "PendingWrite",
    "bind_gate",
    "current_gate",
]
