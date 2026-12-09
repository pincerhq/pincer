"""
Post-call pipeline (Sprint 3): persist transcript → extract outcome → write
memory notes → report to the initiating user → propose follow-ups.

Runs after `_handle_call_end`; every step degrades gracefully — extraction
failure falls back to the basic summary, a missing memory store skips notes,
and the user always gets a final report message (T3.2). Follow-up suggestions
are proposals only: execution happens through the normal agent loop with its
approval gates when the user answers (PINCER_VOICE_AUTO_FOLLOWUP is reserved
and off by default).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pincer.llm.cost_tracker import MeteredLLM
from pincer.services.voice import CallsService
from pincer.voice import analytics as an
from pincer.voice import call_emails, scheduling, status_notify, threads
from pincer.voice.briefing import briefing_from_state, report_adherence
from pincer.voice.engine import END_CODE_KEY, PROVIDER_STATUS_KEY, CallDirection
from pincer.voice.in_call_tools import draft_in_call_zone
from pincer.voice.localtime import get_voice_timezone
from pincer.voice.note_user import NoteUser, log_fallback, note_user_for_call
from pincer.voice.outcome import (
    CallOutcome,
    extract_outcome,
    not_connected_reason,
    render_fallback_report,
    render_not_connected_report,
    render_report,
)
from pincer.voice.transcript import Speaker

if TYPE_CHECKING:
    from pincer.llm.base import BaseLLMProvider
    from pincer.llm.cost_tracker import CostTracker
    from pincer.memory.base import BaseMemoryBackend
    from pincer.voice.engine import CallState
    from pincer.voice.transcript import TranscriptLogger

logger = logging.getLogger(__name__)

MEMORY_CATEGORY = "voice_call"


def _talk_time_context(call_analytics: an.CallAnalytics) -> str:
    """Speaking-time summary for the extraction prompt.

    Labelled with its method, because an estimate presented to the model as a
    measurement invites conclusions the data cannot carry.
    """
    if call_analytics.agent_speech_ms is None or call_analytics.caller_speech_ms is None:
        return ""
    parts = [
        f"agent spoke {call_analytics.agent_speech_ms / 1000:.0f}s",
        f"caller spoke {call_analytics.caller_speech_ms / 1000:.0f}s",
        f"silence {(call_analytics.silence_ms or 0) / 1000:.0f}s",
        f"{call_analytics.interruptions} interruption(s)",
    ]
    return f"SPEAKING TIME ({call_analytics.method}): " + ", ".join(parts)


class PostCallProcessor:
    """Closes the loop after a call ends."""

    def __init__(
        self,
        settings: Any,
        llm: BaseLLMProvider | None = None,
        memory: BaseMemoryBackend | None = None,
        db_path: str | None = None,
        tool_registry: Any = None,
        cost_tracker: CostTracker | None = None,
    ) -> None:
        self._settings = settings
        # Every request goes through the daily budget check and is recorded (issue #357)
        self._llm = (
            MeteredLLM(llm, cost_tracker, str(getattr(settings, "default_provider", "") or ""))
            if llm is not None and cost_tracker is not None
            else llm
        )
        self._memory = memory
        self._db_path = str(db_path or getattr(settings, "db_path", "") or "")
        # Sprint 6: the appointment executor writes the calendar event through
        # the normal tool registry (OAuth, backoff, quota stay single-source).
        self._tools = tool_registry

    async def process(
        self,
        call_sid: str,
        state: CallState,
        transcript: TranscriptLogger | None,
        completed: bool,
        unverified_claims: list[str] | None = None,
    ) -> str:
        """Run the full pipeline; returns the report text that was sent."""
        info = status_notify.get_call_info(call_sid)
        language = (info.language if info and info.language else "") or state.language or "en"
        target_label = state.target_name or state.target_number or state.caller_number or "unknown"

        # Memory is keyed by the canonical id the owner's chat recall searches
        # under (#252), not the channel-native id the status push uses. Whose
        # memory each note goes to: `note_user` (#253, #451).
        note_user = await note_user_for_call(call_sid, self._settings, state)

        # Sprint 12: receptionist calls report to the OWNER with the §12 template
        if isinstance(state.metadata, dict) and state.metadata.get("receptionist") is True:
            return await self._process_receptionist(call_sid, state, transcript, completed, note_user)

        failure_code = str(state.metadata.get("failure_code") or "")
        conversational = an.was_conversational(failure_code=failure_code)
        never_connected = self._never_connected(state, conversational)

        # Talk time is closed BEFORE extraction so the sentiment pass can see
        # it: long silences and a lopsided ratio are signals about how the call
        # went, and the extractor gets them as context rather than guessing.
        # A call nobody answered has nothing to measure, whatever its code says.
        call_analytics = self._finalize_analytics(state, completed, conversed=conversational and not never_connected)

        # Nobody was ever on the line: there is nothing to extract, nothing to
        # remember, and no transcript to link.
        if never_connected:
            return await self._process_not_connected(
                call_sid, state, transcript, call_analytics, target_label, failure_code, language, note_user
            )

        # Answered by a machine (voicemail detected after pickup): the
        # transcript is our greeting and its greeting, so an extracted outcome
        # would be made up. No outcome means no memory notes and the fallback
        # report, which still gets the reason line below.
        outcome: CallOutcome | None = None
        if conversational and transcript is not None and self._llm is not None:
            transcript_text = transcript.get_full_transcript()
            actions_text = "\n".join(
                f"{action.tool_name or action.action_type}: {action.output_summary[:200]}"
                for action in transcript.actions
            )
            outcome = await extract_outcome(
                self._llm,
                transcript_text,
                actions_text,
                language=language,
                purpose=state.purpose,
                talk_time=_talk_time_context(call_analytics),
            )

        if outcome is not None:
            call_emails.guard_outcome(outcome, state, language)
        if outcome is not None and transcript is not None:
            # Audit trail: the structured outcome joins the call's action log
            transcript.log_action("outcome", output_summary=outcome.to_json())

        persisted = await self._persist(call_sid, state, transcript)

        # T8.3 + Sprint 13 §6 + analytics: the steps every call type shares.
        # A callee who asked never to be called again is added to the shared
        # do-not-call list here, so the block applies to every user and every
        # channel from the next dial attempt onward.
        opt_out_note, thread_update = await self._run_shared_pipeline(
            call_sid, state, transcript, outcome, call_analytics, language, note_user
        )

        # The same thread/session links the in-call notes carry (#252).
        link_tags: list[str] = []
        if thread_update is not None and thread_update.thread.thread_id:
            link_tags.append(f"thread:{thread_update.thread.thread_id}")
        if info is not None and info.session_key:
            link_tags.append(f"session:{info.session_key}")
        if outcome is not None:
            await self._write_memory_notes(call_sid, note_user, target_label, outcome, link_tags)
        await self._write_email_notes(call_sid, state, note_user, target_label, link_tags)

        # Did the agent actually open the call with the task it was given?
        # A smoke detector, never a gate: it only logs and counts.
        briefing = briefing_from_state(state)
        if briefing is not None:
            report_adherence(
                call_sid,
                briefing.task,
                transcript,
                task_result=outcome.task_result if outcome is not None else "",
            )

        if outcome is not None:
            report = render_report(outcome, target_label, state.duration_seconds, call_sid, language)
        else:
            report = render_fallback_report(target_label, state.duration_seconds, call_sid, completed, language)

        # An answered call that still ended without a conversation (voicemail
        # detected after pickup) says so, in the report language.
        end_code = str(state.metadata.get(END_CODE_KEY) or "")
        if end_code and not an.was_conversational(failure_code=end_code):
            report = f"{report}\nℹ️ {not_connected_reason(end_code, language)}"
        outcome_code = status_notify.final_outcome_code(
            completed, end_code, str(state.metadata.get(PROVIDER_STATUS_KEY) or "")
        )

        note = await self._appointment_note(call_sid, language)
        if note:
            report = f"{report}\n{note}"

        email_line = call_emails.render_report_line(state, language)
        if email_line:
            report = f"{report}\n{email_line}"

        if opt_out_note:
            report = f"{report}\n{opt_out_note}"

        # Sprint 11 (§6.4 / §6.3): disclose autonomous writes verbatim, and
        # list what was deferred to a follow-up (approval timeout, tool
        # timeout/error) — the deferred items also land in memory as
        # follow-up drafts (T3.4), so "yes, do it" later can pick them up.
        autonomy_note = self._render_autonomous_actions(transcript, language)
        if autonomy_note:
            report = f"{report}\n{autonomy_note}"
        deferred = list(state.metadata.get("deferred_actions") or [])
        if deferred:
            report = f"{report}\n{self._render_deferred(deferred, language)}"
            await self._write_deferred_followups(call_sid, note_user, target_label, deferred, link_tags)

        if not persisted:
            report = f"{report}\n{self._persist_failure_note(language)}"

        if unverified_claims:
            if language.startswith("de"):
                caveat = (
                    "⚠️ Hinweis: Eine Erfolgsaussage im Gespräch konnte nicht durch ein Tool-Ergebnis belegt werden."
                )
            elif language.startswith("uk"):
                caveat = (
                    "⚠️ Увага: заяву про виконання, зроблену під час дзвінка, не підтверджено результатами інструментів."
                )
            else:
                caveat = "⚠️ Note: a completion claim made during the call could not be verified against tool results."
            report = f"{report}\n{caveat}"

        if (
            outcome is not None
            and outcome.follow_up_suggestions
            and getattr(self._settings, "voice_auto_followup", False)
        ):
            # Reserved: auto-execution ships only once the reliability data
            # supports it. This build always proposes and waits for the user.
            logger.info("voice_auto_followup=true is reserved; proposing follow-ups instead of executing")

        # §5: only a negative reading earns a line. A note on every call is
        # noise the owner learns to skip, and then misses the one that mattered.
        negative_line = an.render_report_line(call_analytics, language)
        if negative_line:
            report = f"{report}\n{negative_line}"

        return await self._deliver(call_sid, report, thread_update, language, outcome_code)

    @staticmethod
    def _never_connected(state: CallState, conversational: bool) -> bool:
        """Nobody was ever on the line.

        An OUTBOUND call that was never answered did not connect, whatever
        ended it — busy, a deploy drain (`shutdown`), the watchdog (`stuck`) or
        an unrecorded cause (`unknown`). The failure code alone cannot decide
        this: `shutdown` on a 4-minute call is a cut conversation, `shutdown`
        on a ringing call is a call that never happened. Inbound calls are
        answered by definition (`_register_call` stamps `answered_at`), so for
        them only a code that rules out a conversation counts.
        """
        if state.metadata.get("answered_at") is not None:
            return False
        return state.direction == CallDirection.OUTBOUND or not conversational

    async def _process_not_connected(
        self,
        call_sid: str,
        state: CallState,
        transcript: TranscriptLogger | None,
        call_analytics: an.CallAnalytics,
        target_label: str,
        failure_code: str,
        language: str,
        note_user: NoteUser,
    ) -> str:
        """A call that reached nobody (busy, no answer, voicemail, not placed).

        No outcome extraction — an LLM asked about an empty transcript invents
        one — and no memory notes. The call row, analytics and thread
        bookkeeping still happen: they are what the success numbers read.
        """
        provider_status = str(state.metadata.get(PROVIDER_STATUS_KEY) or "")
        report = render_not_connected_report(target_label, call_sid, failure_code, language)
        persisted = await self._persist(call_sid, state, transcript)
        opt_out_note, thread_update = await self._run_shared_pipeline(
            call_sid, state, transcript, None, call_analytics, language, note_user
        )
        # Retries were already scheduled by handle_call_not_connected; this
        # only reports what happened to the appointment.
        note = await self._appointment_note(call_sid, language)
        if note:
            report = f"{report}\n{note}"
        if opt_out_note:
            report = f"{report}\n{opt_out_note}"
        if not persisted:
            report = f"{report}\n{self._persist_failure_note(language)}"
        # Nobody answered: never "completed", whatever the (missing) code says.
        outcome_code = status_notify.outcome_code_for(provider_status, failure_code or "unknown")
        return await self._deliver(call_sid, report, thread_update, language, outcome_code)

    async def _appointment_note(self, call_sid: str, language: str) -> str:
        """Sprint 6: appointment scheduling calls get their post-call chain —
        confirmed slot → idempotent calendar write + invitations; every failure
        path lands in the report honestly, never silently."""
        appointment_task = scheduling.get_appointment(call_sid)
        if appointment_task is None:
            return ""
        try:
            note = await scheduling.finalize_appointment(
                self._tools, self._settings, appointment_task, call_sid, language
            )
        except Exception:
            logger.exception("Appointment finalization crashed [%s]", call_sid)
            from pincer.voice.prompts import get_prompt

            note = str(get_prompt("APPOINTMENT_POSTCALL_FAILED", language))
        scheduling.clear_appointment(call_sid)
        return str(note or "")

    async def _deliver(
        self, call_sid: str, report: str, thread_update: Any, language: str, outcome_code: str = ""
    ) -> str:
        # Sprint 13 §10: which matter this call belongs to, what is still
        # open, and whether the matter is now settled — wrapped around the
        # Sprint 3 report rather than replacing any of it.
        report = threads.decorate_report(report, thread_update, self._settings, language)

        # Final user message — replaces the plain "call ended" status (still ≤3
        # msgs/call). Also lands in the chat session that asked for the call,
        # and is stored once on its origin row (issue #303).
        delivered = await status_notify.finalize_report(call_sid, report, outcome_code)

        # T9.5: the report-delivery SLI is the gap between hangup and this
        # moment. Stamped only on actual delivery — an undelivered report must
        # not be recorded as a fast one.
        if delivered:
            await self._stamp_report_delivered(call_sid)

        return report

    # ── Conversation analytics ────────────────────────────

    def _finalize_analytics(self, state: CallState, completed: bool, *, conversed: bool) -> an.CallAnalytics:
        """Close the talk-time books for this call.

        A call nobody had a conversation on (voicemail, no answer, or never
        answered) still gets a row — with null speech fields, saying "nothing
        to measure" rather than leaving the UI to guess whether zero means
        silent or unmeasured.
        """
        accumulator = an.get_accumulator(state)
        if accumulator is None:
            return an.CallAnalytics(
                method=an.METHOD_ESTIMATED,
                sentiment_reason=an.REASON_NOT_CONVERSED if not conversed else an.REASON_EXTRACTION_FAILED,
                created_at=datetime.now(UTC).isoformat(),
            )
        return accumulator.finalize(state.duration_seconds * 1000.0, conversed=conversed)

    # ── Call threads (Sprint 13) ──────────────────────────

    async def _update_thread(
        self,
        call_sid: str,
        outcome: CallOutcome | None,
        language: str,
        note_user: NoteUser,
    ) -> threads.ThreadUpdate | None:
        """Fold the finished call into its thread; None when threadless.

        The thread note's user is `ThreadManager._thread_note_user`'s, not
        necessarily ``note_user`` (#451).

        Best effort on purpose: thread bookkeeping is a convenience layer over
        the call, and a failure in it must never cost the user the report they
        are waiting for.
        """
        try:
            manager = threads.get_thread_manager(self._settings)
            return await manager.update_after_call(
                call_sid, outcome=outcome, llm=self._llm, language=language, note_user=note_user
            )
        except Exception:
            logger.exception("Thread update failed for call %s", call_sid)
            return None

    async def _stamp_report_delivered(self, call_sid: str) -> None:
        if not self._db_path:
            return
        try:
            calls = await CallsService.for_path(Path(str(self._db_path)))
            await calls.set_fields(call_sid, {"report_delivered_at": datetime.now(UTC).isoformat()})
        except Exception:
            logger.debug("report_delivered_at stamp failed [%s]", call_sid, exc_info=True)

    # ── Do-not-call opt-out (T8.3) ────────────────────────

    async def _honor_opt_out(
        self,
        call_sid: str,
        state: CallState,
        transcript: TranscriptLogger | None,
        outcome: CallOutcome | None,
        language: str,
    ) -> str:
        """Add the callee to the do-not-call list when they asked to be left alone.

        Reads the callee's own turns plus the extractor's key facts, so both
        the deterministic transcript signal and the LLM's reading count.

        CALLER turns only — not merely "not the agent". The agent's lines quote
        the request back when apologising, and the SYSTEM lines carry the
        outbound `[BRIEFING]` text: a user briefing the agent to "tell them to
        stop calling me" would otherwise blacklist the number they asked us to
        call, on the strength of their own instruction.
        """
        number = state.target_number or state.caller_number
        if not number:
            return ""

        sources: list[str] = []
        if transcript is not None:
            sources.extend(entry.text for entry in transcript.entries if entry.speaker == Speaker.CALLER)
        if outcome is not None:
            sources.extend(outcome.key_facts)
            sources.append(outcome.task_result)
        haystack = "\n".join(t for t in sources if t)

        try:
            from pincer.voice.safety_gates import honor_opt_out

            added = await honor_opt_out(self._settings, number, haystack, call_sid=call_sid)
        except Exception:
            logger.exception("Do-not-call opt-out handling failed [%s]", call_sid)
            return ""
        if not added:
            return ""

        from pincer.voice.pii_guard import mask_phone_number

        masked = mask_phone_number(number)
        logger.warning("Callee opted out during call %s — %s added to do-not-call list", call_sid, masked)
        if language.startswith("de"):
            return f"🚫 {masked} hat um keinen weiteren Kontakt gebeten und steht jetzt auf der Sperrliste."
        if language.startswith("uk"):
            return f"🚫 {masked} попросив більше не телефонувати — номер додано до списку заборонених."
        return f"🚫 {masked} asked not to be called again and has been added to the do-not-call list."

    # ── Receptionist (Sprint 12 §11/§12) ──────────────────

    async def _run_shared_pipeline(
        self,
        call_sid: str,
        state: CallState,
        transcript: TranscriptLogger | None,
        outcome: CallOutcome | None,
        call_analytics: Any,
        language: str,
        note_user: NoteUser,
    ) -> tuple[str, Any]:
        """The post-call steps EVERY call type owes, whatever its report looks like.

        One place on purpose. These used to live only in the outbound body, so
        a receptionist call produced no `call_analytics` row and an inbound
        caller asking never to be called again was never added to the shared
        do-not-call list that an outbound callee would land on. Each new call
        type otherwise has to rediscover the whole list.

        Returns (opt_out_note, thread_update) for the caller's report.
        """
        opt_out_note = await self._honor_opt_out(call_sid, state, transcript, outcome, language)
        thread_update = await self._update_thread(call_sid, outcome, language, note_user)
        # Sentiment rides on the extraction that already ran — no second LLM call.
        an.apply_sentiment(call_analytics, outcome)
        await an.save_analytics(self._db_path, call_sid, call_analytics)
        an.record_metrics(
            call_analytics,
            engine=state.engine_type,
            direction=state.direction.value,
            language=language,
        )
        return opt_out_note, thread_update

    async def _process_receptionist(
        self,
        call_sid: str,
        state: CallState,
        transcript: TranscriptLogger | None,
        completed: bool,
        note_user: NoteUser,
    ) -> str:
        from pincer.voice.receptionist import report as rp
        from pincer.voice.receptionist.profile import get_profile

        reception = dict(state.metadata.get("reception") or {})
        profile = get_profile()
        owner_language = str(getattr(self._settings, "voice_default_language", "") or "") or (
            profile.default_language if profile else "en"
        )

        # Talk time is closed before extraction, same as the outbound path, so
        # the sentiment pass sees the ratio rather than guessing at it.
        call_analytics = self._finalize_analytics(
            state,
            completed,
            conversed=an.was_conversational(failure_code=str(state.metadata.get("failure_code") or "")),
        )

        # Abuse flag from the extractor (best effort; a failed extraction is simply "not abusive")
        outcome: CallOutcome | None = None
        abusive = False
        if transcript is not None and self._llm is not None and transcript.entries:
            try:
                outcome = await extract_outcome(
                    self._llm,
                    transcript.get_full_transcript(),
                    "",
                    language=owner_language,
                    purpose="inbound",
                    talk_time=_talk_time_context(call_analytics),
                )
                if outcome is not None:
                    call_emails.guard_outcome(outcome, state, owner_language)
                abusive = bool(outcome.abusive) if outcome is not None else False
            except Exception:
                logger.debug("receptionist outcome extraction failed [%s]", call_sid, exc_info=True)

        persisted = await self._persist(call_sid, state, transcript)

        # An inbound caller is owed the same handling as an outbound callee:
        # the do-not-call list is shared, and a receptionist call is a call.
        opt_out_note, _thread_update = await self._run_shared_pipeline(
            call_sid, state, transcript, outcome, call_analytics, owner_language, note_user
        )
        delivered = False
        report = ""
        if rp.should_report(reception) or abusive:
            await rp.persist_inbound_message(self._db_path, call_sid, reception)
            report = rp.render_owner_report(
                reception,
                call_sid=call_sid,
                profile=profile,
                language=owner_language,
                ended_at=state.ended_at,
                abusive=abusive,
                caller_number=state.caller_number,
            )
            email_line = call_emails.render_report_line(state, owner_language)
            if email_line:
                report = f"{report}\n{email_line}"
            if opt_out_note:
                report = f"{report}\n{opt_out_note}"
            if not persisted:
                report = f"{report}\n{self._persist_failure_note(owner_language)}"
            delivered = await rp.deliver_owner_report(self._settings, call_sid, report)
            if delivered:
                await rp.stamp_delivered(self._db_path, call_sid)
                await self._stamp_report_delivered(call_sid)
        else:
            # Even a pure FAQ call keeps its intent on the call row
            await rp.persist_inbound_message(self._db_path, call_sid, reception) if reception.get("intent") else None
        status_notify.clear_call(call_sid)
        return report

    # ── In-call tool disclosure (Sprint 11) ───────────────

    @staticmethod
    def _render_autonomous_actions(transcript: TranscriptLogger | None, language: str) -> str:
        """§6.4: every write nobody confirmed — `off` mode, and a registered
        caller's write the approval policy let through (`policy`) — verbatim,
        under a fixed heading."""
        if transcript is None:
            return ""
        unconfirmed = ("off", "policy")
        rows = [a for a in transcript.actions if a.action_type == "tool_execute" and a.approval_mode in unconfirmed]
        if not rows:
            return ""
        if language.startswith("de"):
            header = "🤖 Während des Anrufs eigenständig ausgeführt:"
        elif language.startswith("uk"):
            header = "🤖 Виконано самостійно під час дзвінка:"
        else:
            header = "🤖 Executed autonomously during the call:"
        lines = [header]
        for action in rows:
            detail = f" — {action.output_summary}" if action.output_summary else ""
            args = f" {action.input_summary}" if action.input_summary else ""
            lines.append(f"  • {action.tool_name}{args}{detail}")
        return "\n".join(lines)

    @staticmethod
    def _render_deferred(deferred: list[dict[str, Any]], language: str) -> str:
        if language.startswith("de"):
            header = "⏳ Im Anruf zurückgestellt (Vorschlag zur Nachbearbeitung):"
        elif language.startswith("uk"):
            header = "⏳ Відкладено під час дзвінка (пропозиція для подальших дій):"
        else:
            header = "⏳ Deferred during the call (suggested follow-up):"
        lines = [header]
        for item in deferred:
            summary = str(item.get("summary") or item.get("tool") or "")
            reason = str(item.get("reason") or "")
            lines.append(f"  • {summary} ({reason})" if reason else f"  • {summary}")
        return "\n".join(lines)

    def _followup_call(self, item: dict[str, Any]) -> str:
        """``tool=…, args=…`` of a remembered follow-up (deferred in the call, or proposed by the
        outcome extractor), its times pinned to the call's zone: a later "yes, do it" in chat would
        otherwise read offset-less times in the calendar's zone, hours off."""
        tool = str(item.get("tool", ""))
        draft = item.get("draft_args")
        args = draft_in_call_zone(tool, draft, get_voice_timezone(self._settings)) if isinstance(draft, dict) else {}
        return f"tool={tool}, args={json.dumps(args, ensure_ascii=False)}"

    async def _write_deferred_followups(
        self,
        call_sid: str,
        note_user: NoteUser,
        target_label: str,
        deferred: list[dict[str, Any]],
        link_tags: list[str] | None = None,
    ) -> None:
        """Deferred in-call actions become follow-up drafts in memory — the
        same T3.4 shape the outcome extractor uses, so the agent loop (with
        its approval gates) can execute them when the user says so."""
        if self._memory is None or not deferred:
            return
        log_fallback(note_user, f"call {call_sid}")
        label = f"[Call with {target_label}{note_user.label_suffix}]"
        tags = [
            "source:voice_call",
            f"call:{call_sid}",
            "followup",
            "deferred_in_call",
            *note_user.tags,
            *(link_tags or ()),
        ]
        try:
            for item in deferred:
                await self._memory.store_memory(
                    user_id=note_user.user_id,
                    content=(
                        f"{label} Proposed follow-up (deferred during the call, "
                        f"{item.get('reason', '')}): {item.get('summary', '')} — {self._followup_call(item)}"
                    ),
                    category=MEMORY_CATEGORY,
                    extra_tags=tags,
                )
        except Exception:
            logger.exception("Failed to write deferred follow-ups for call %s", call_sid)

    # ── Persistence ───────────────────────────────────────

    async def _persist(self, call_sid: str, state: CallState, transcript: TranscriptLogger | None) -> bool:
        """Save the call row + transcript + actions for /transcript and audit.
        Rows age out via the Sprint 0 retention purge.

        Returns False when the write did not fully land. The exception is still
        swallowed — losing the record must not also cost the user their report —
        but the caller has to SAY so: a locked database or a full disk otherwise
        produced a normal-looking report for a call that `/transcript` will
        never find.
        """
        if not self._db_path:
            # No store configured: nothing was meant to be written, so this is
            # not a failure to report. Warning on every call here would train
            # the user to ignore the line that matters.
            return True
        try:
            calls = await CallsService.for_path(Path(str(self._db_path)))
            # Sprint 9 (T9.3): failure_code, engine and language ride along on
            # the same row — they are what the golden signals and the weekly
            # digest group by, and writing them here keeps the call row the
            # single source of truth for "how did it go".
            values: dict[str, Any] = state.history_row()
            # The briefing is stored verbatim so the dashboard can show exactly
            # what the agent was told — not our rendering of it.
            briefing = briefing_from_state(state)
            if briefing is not None:
                values["briefing_json"] = briefing.to_json()
            # Sprint 13: the thread columns are re-derived from
            # call_thread_members (the durable membership record) rather than
            # carried along, and the member row's call facts are backfilled, so
            # a purged call still shows a date in its thread.
            await calls.save_call(values, thread_columns_from_members=True)
            if transcript is not None:
                await transcript.save_to_db(calls)
        except Exception:
            logger.exception("Failed to persist call %s", call_sid)
            return False
        return True

    @staticmethod
    def _persist_failure_note(language: str) -> str:
        """Told to the user, not just the log: the record of this call is gone."""
        if language.startswith("de"):
            return (
                "⚠️ Hinweis: Dieser Anruf konnte nicht vollständig gespeichert werden — "
                "Transkript und Gesprächsdaten sind nicht abrufbar."
            )
        if language.startswith("uk"):
            return "⚠️ Увага: цей дзвінок не вдалося повністю зберегти — стенограма та дані дзвінка недоступні."
        return (
            "⚠️ Note: this call could not be fully saved — its transcript and record are unavailable "
            "(/transcript will not find it)."
        )

    # ── Memory notes (T3.3) ───────────────────────────────

    async def _write_email_notes(
        self,
        call_sid: str,
        state: CallState,
        note_user: NoteUser,
        target_label: str,
        link_tags: list[str],
    ) -> None:
        """The addresses the caller confirmed, as confirmed. Not left to the
        extractor: it may fail, and its grounding check compares words with a
        transcript in which the address is spelled out."""
        confirmed = [address for address, ok in call_emails.call_emails(state).items() if ok]
        if self._memory is None or not confirmed:
            return
        try:
            for address in confirmed:
                await self._memory.store_memory(
                    user_id=note_user.user_id,
                    content=(
                        f"[Call with {target_label}{note_user.label_suffix}] "
                        f"Email address given and confirmed on the call (it may be someone else's): {address}"
                    ),
                    category=MEMORY_CATEGORY,
                    extra_tags=["source:voice_call", f"call:{call_sid}", *note_user.tags, *link_tags],
                )
        except Exception:
            logger.exception("Failed to write email notes for call %s", call_sid)

    async def _write_memory_notes(
        self,
        call_sid: str,
        note_user: NoteUser,
        target_label: str,
        outcome: CallOutcome,
        link_tags: list[str] | None = None,
    ) -> None:
        """Key facts and commitments land in cross-channel memory, tagged with
        the call. If the transcript is later purged (retention), the notes keep
        the fact — only the raw transcript reference goes stale."""
        if self._memory is None or not (outcome.key_facts or outcome.commitments or outcome.follow_up_suggestions):
            return
        log_fallback(note_user, f"call {call_sid}")
        label = f"[Call with {target_label}{note_user.label_suffix}]"
        tags = ["source:voice_call", f"call:{call_sid}", *note_user.tags, *(link_tags or ())]
        try:
            for fact in outcome.key_facts:
                await self._memory.store_memory(
                    user_id=note_user.user_id,
                    content=f"{label} {fact}",
                    category=MEMORY_CATEGORY,
                    extra_tags=tags,
                )
            for commitment in outcome.commitments:
                who = commitment.get("who", "callee")
                when = commitment.get("when")
                when_part = f" (by {when})" if when else ""
                await self._memory.store_memory(
                    user_id=note_user.user_id,
                    content=f"{label} Commitment ({who}): {commitment.get('what', '')}{when_part}",
                    category=MEMORY_CATEGORY,
                    extra_tags=tags,
                )
            # Follow-up drafts are remembered so a later "yes, do it" turn can
            # recover the details and execute via the normal agent loop +
            # approval gates (T3.4).
            for suggestion in outcome.follow_up_suggestions:
                await self._memory.store_memory(
                    user_id=note_user.user_id,
                    content=(
                        f"{label} Proposed follow-up: {suggestion.get('reason', '')} — "
                        f"{self._followup_call(suggestion)}"
                    ),
                    category=MEMORY_CATEGORY,
                    extra_tags=[*tags, "followup"],
                )
        except Exception:
            logger.exception("Failed to write memory notes for call %s", call_sid)
