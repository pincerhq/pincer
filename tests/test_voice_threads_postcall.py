"""Sprint 13 §6/§8/§10 — what a threaded call does to its thread after hangup.

Drives the real `PostCallProcessor` so the ordering guarantee that matters is
covered end to end: outcome extraction first, thread merge second, decorated
report last.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import aiosqlite
import pytest

from pincer.voice import status_notify
from pincer.voice import threads as th
from pincer.voice.engine import CallDirection, CallState
from pincer.voice.note_user import UNVERIFIED_LABEL, UNVERIFIED_TAG, NoteUser
from pincer.voice.postcall import PostCallProcessor
from pincer.voice.threads import KIND_FOLLOWUP, KIND_ORIGIN, ThreadManager
from pincer.voice.transcript import Speaker, TranscriptLogger

CALL_SID = "CA_thread_1"

OUTCOME_JSON = json.dumps(
    {
        "outcome": "callback_requested",
        "task_result": "Die Praxis meldet sich mit einem Termin zurück.",
        "key_facts": ["Dr. Müller ist bis Freitag im Urlaub."],
        "commitments": [{"who": "callee", "what": "Die Praxis ruft am Freitag zurück", "when": None}],
        "follow_up_suggestions": [],
        "language": "de",
    },
    ensure_ascii=False,
)

MERGE_JSON = json.dumps(
    {
        "summary": "Dienstag angerufen, Praxis meldet sich.\nStand: wartet auf Rückruf bis Freitag.",
        "satisfied_commitments": [],
    },
    ensure_ascii=False,
)

TRANSCRIPT_LINES = [
    (Speaker.AGENT, "Ich rufe wegen eines Termins bei Dr. Müller an."),
    (Speaker.CALLER, "Dr. Müller ist bis Freitag im Urlaub. Die Praxis ruft am Freitag zurück."),
    (Speaker.AGENT, "Sehr gerne, vielen Dank. Auf Wiederhören."),
]


class SequencedLLM:
    """Returns the extraction response first, the merge response second — the
    order the pipeline is required to call them in."""

    def __init__(self, *payloads: str) -> None:
        self._payloads = list(payloads)
        self.calls = 0

    async def complete(
        self,
        messages,
        tools=None,
        model=None,
        max_tokens=None,
        temperature=None,
        system=None,
        reasoning_effort=None,
        thinking=None,
        pinned=False,
    ):
        index = min(self.calls, len(self._payloads) - 1)
        self.calls += 1
        return SimpleNamespace(content=self._payloads[index])


def _settings(tmp_path):
    return SimpleNamespace(
        db_path=str(tmp_path / "pincer.db"),
        voice_auto_followup=False,
        dashboard_url="https://pincer.test",
        default_user_id="tester",
        thread_inbound_context="off",
        thread_match_window_days=7,
        thread_autoclose_days=30,
    )


def _state() -> CallState:
    state = CallState(
        call_sid=CALL_SID,
        direction=CallDirection.OUTBOUND,
        caller_number="+4915212345678",
        target_number="+4930111222",
        target_name="Dr. Müller",
        purpose="Termin bei Dr. Müller",
        language="de",
    )
    # Answered, as the engine stamps it: an outbound call without it never
    # connected and gets the not-connected report.
    state.metadata["answered_at"] = datetime.now(UTC)
    return state


def _transcript() -> TranscriptLogger:
    transcript = TranscriptLogger(CALL_SID)
    for speaker, text in TRANSCRIPT_LINES:
        transcript.log_utterance(speaker, text)
    return transcript


@pytest.fixture
def notify_capture():
    status_notify._reset_for_tests()
    sent: list[str] = []

    async def notifier(user_id, channel, text):
        sent.append(text)
        return True

    status_notify.set_status_notifier(notifier)
    status_notify.register_outbound_call(
        CALL_SID, user_id="tester", channel="telegram", target_number="+4930111222", language="de"
    )
    yield sent
    status_notify._reset_for_tests()


@pytest.fixture
async def memory(tmp_path):
    from pincer.memory.sqlite import SQLiteMemoryBackend

    backend = SQLiteMemoryBackend(tmp_path / "memory.db")
    await backend.initialize()
    yield backend
    await backend.close()


@pytest.fixture
async def threaded(tmp_path, memory):
    """A thread with the call already attached, and the manager installed."""
    settings = _settings(tmp_path)
    manager = ThreadManager(settings.db_path, settings=settings)
    manager.set_memory(memory)
    th.set_thread_manager(manager)
    thread = await manager.create("Termin Dr. Müller", primary_number="+4930111222", language="de")
    await manager.attach(CALL_SID, thread.thread_id, KIND_ORIGIN)
    return SimpleNamespace(settings=settings, manager=manager, thread=thread)


async def test_report_carries_the_thread_header(threaded, notify_capture):
    llm = SequencedLLM(OUTCOME_JSON, MERGE_JSON)
    processor = PostCallProcessor(threaded.settings, llm=llm, memory=None, db_path=threaded.settings.db_path)

    report = await processor.process(CALL_SID, _state(), _transcript(), completed=True)

    assert notify_capture == [report]
    lines = report.splitlines()
    assert lines[0] == "🧵 Termin Dr. Müller — Anruf 1 von 1"
    # The Sprint 3 report is kept intact underneath the thread header.
    assert "Anruf bei Dr. Müller beendet" in report
    assert "Offen: callee: Die Praxis ruft am Freitag zurück" in report
    assert f"https://pincer.test/telephony/threads/{threaded.thread.thread_id}" in report
    assert "✅ Anliegen erledigt." not in report  # a commitment is still open


async def test_summary_and_commitments_land_on_the_thread(threaded):
    processor = PostCallProcessor(
        threaded.settings,
        llm=SequencedLLM(OUTCOME_JSON, MERGE_JSON),
        memory=None,
        db_path=threaded.settings.db_path,
    )
    await processor.process(CALL_SID, _state(), _transcript(), completed=True)

    thread = await threaded.manager.require(threaded.thread.thread_id)
    assert "Stand: wartet auf Rückruf bis Freitag." in thread.rolling_summary
    assert [(c["who"], c["status"]) for c in thread.open_commitments] == [("callee", "open")]
    assert thread.open_commitments[0]["source_call_sid"] == CALL_SID
    assert thread.status == "open"  # callback_requested is not terminal success

    # The member stub carries the outcome, so it survives the transcript purge.
    calls = await threaded.manager.calls(threaded.thread.thread_id)
    assert calls[0].outcome_code == "callback_requested"
    assert calls[0].task_result.startswith("Die Praxis meldet sich")


async def test_call_row_keeps_its_thread_columns_after_persist(threaded):
    """`INSERT OR REPLACE` rewrites the row — the thread link must be restored."""
    processor = PostCallProcessor(
        threaded.settings,
        llm=SequencedLLM(OUTCOME_JSON, MERGE_JSON),
        memory=None,
        db_path=threaded.settings.db_path,
    )
    await processor.process(CALL_SID, _state(), _transcript(), completed=True)

    async with aiosqlite.connect(threaded.settings.db_path) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT thread_id, thread_attach_kind FROM pincer_voice_calls WHERE call_sid = ?", (CALL_SID,)
        )
        row = await cursor.fetchone()
    assert row["thread_id"] == threaded.thread.thread_id
    assert row["thread_attach_kind"] == KIND_ORIGIN


async def test_thread_note_replaces_the_previous_one(threaded, memory):
    """§8: one memory note per thread — the chat answer must not go stale, and
    a five-call thread must not leave five contradicting notes behind."""
    processor = PostCallProcessor(
        threaded.settings,
        llm=SequencedLLM(OUTCOME_JSON, MERGE_JSON),
        memory=memory,
        db_path=threaded.settings.db_path,
    )
    await processor.process(CALL_SID, _state(), _transcript(), completed=True)

    tag = f"thread:{threaded.thread.thread_id}"
    notes = await memory.list_memories(user_id=None, limit=20, tags=[tag])
    # Call notes carry the same thread link (#252); the thread note is the one
    # with the "thread" marker tag.
    notes = [n for n in notes if "thread" in n.tags]
    assert len(notes) == 1
    assert "Termin Dr. Müller" in notes[0].content
    assert "wartet auf Rückruf bis Freitag" in notes[0].content

    # Second call on the same thread: still exactly one note, now updated.
    second_sid = "CA_thread_2"
    await threaded.manager.attach(second_sid, threaded.thread.thread_id, KIND_FOLLOWUP)
    status_notify.register_outbound_call(second_sid, user_id="tester", channel="telegram", language="de")
    updated_merge = json.dumps(
        {"summary": "Praxis hat zurückgerufen.\nStand: erledigt.", "satisfied_commitments": []},
        ensure_ascii=False,
    )
    state = _state()
    state.call_sid = second_sid
    transcript = TranscriptLogger(second_sid)
    transcript.log_utterance(Speaker.CALLER, "Die Praxis ruft am Freitag zurück, das ist erledigt.")
    processor2 = PostCallProcessor(
        threaded.settings,
        llm=SequencedLLM(OUTCOME_JSON, updated_merge),
        memory=memory,
        db_path=threaded.settings.db_path,
    )
    await processor2.process(second_sid, state, transcript, completed=True)

    notes = [n for n in await memory.list_memories(user_id=None, limit=20, tags=[tag]) if "thread" in n.tags]
    assert len(notes) == 1
    assert "erledigt" in notes[0].content


async def test_threadless_call_report_is_unchanged(tmp_path, notify_capture, memory):
    """Every pre-Sprint-13 call still gets exactly the Sprint 3 report."""
    settings = _settings(tmp_path)
    th.set_thread_manager(ThreadManager(settings.db_path, settings=settings))
    processor = PostCallProcessor(
        settings, llm=SequencedLLM(OUTCOME_JSON, MERGE_JSON), memory=memory, db_path=settings.db_path
    )

    report = await processor.process(CALL_SID, _state(), _transcript(), completed=True)

    assert "🧵" not in report
    assert report.startswith("📲") or "Anruf bei Dr. Müller beendet" in report


async def test_thread_update_failure_still_delivers_the_report(threaded, notify_capture, monkeypatch):
    async def _boom(*args, **kwargs):
        raise RuntimeError("thread store down")

    monkeypatch.setattr(ThreadManager, "update_after_call", _boom)
    processor = PostCallProcessor(
        threaded.settings,
        llm=SequencedLLM(OUTCOME_JSON, MERGE_JSON),
        memory=None,
        db_path=threaded.settings.db_path,
    )

    report = await processor.process(CALL_SID, _state(), _transcript(), completed=True)

    assert notify_capture == [report]
    assert "Anruf bei Dr. Müller beendet" in report
    assert "🧵" not in report


# ── §12 integration: the three-call thread ───────────────────────────


async def test_three_call_thread_carries_tuesday_into_call_three(threaded, notify_capture, memory):
    """attempt → voicemail retry → success.

    The point of the whole sprint: by call three the agent's live system prompt
    contains what happened on call one, so it can say "wie am Dienstag
    besprochen" instead of starting from zero.
    """
    from pincer.voice.state_machine import CallStateMachine

    manager = threaded.manager
    manager.set_memory(memory)
    tid = threaded.thread.thread_id

    attempts = [
        (
            CALL_SID,
            json.dumps(
                {
                    "outcome": "callback_requested",
                    "task_result": "Praxis meldet sich wegen des Termins zurück.",
                    "key_facts": ["Dr. Müller ist bis Freitag im Urlaub."],
                    "commitments": [{"who": "callee", "what": "Die Praxis ruft am Freitag zurück", "when": None}],
                    "follow_up_suggestions": [],
                    "language": "de",
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "summary": "Am Dienstag angerufen, Dr. Müller ist im Urlaub.\nStand: Praxis ruft Freitag zurück.",
                    "satisfied_commitments": [],
                },
                ensure_ascii=False,
            ),
        ),
        (
            "CA_thread_2",
            json.dumps(
                {
                    "outcome": "voicemail",
                    "task_result": "Nur der Anrufbeantworter erreicht.",
                    "key_facts": [],
                    "commitments": [],
                    "follow_up_suggestions": [],
                    "language": "de",
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "summary": (
                        "Am Dienstag angerufen, Dr. Müller ist im Urlaub. "
                        "Zweiter Versuch am Mittwoch nur auf dem Anrufbeantworter.\n"
                        "Stand: Praxis ruft Freitag zurück."
                    ),
                    "satisfied_commitments": [],
                },
                ensure_ascii=False,
            ),
        ),
    ]

    for index, (sid, outcome_json, merge_json) in enumerate(attempts):
        if index:
            await manager.attach(sid, tid, KIND_FOLLOWUP)
            status_notify.register_outbound_call(sid, user_id="tester", channel="telegram", language="de")
        state = _state()
        state.call_sid = sid
        transcript = TranscriptLogger(sid)
        transcript.log_utterance(
            Speaker.CALLER, "Dr. Müller ist bis Freitag im Urlaub. Die Praxis ruft am Freitag zurück."
        )
        processor = PostCallProcessor(
            threaded.settings,
            llm=SequencedLLM(outcome_json, merge_json),
            memory=memory,
            db_path=threaded.settings.db_path,
        )
        report = await processor.process(sid, state, transcript, completed=True)
        assert f"— Anruf {index + 1} von {index + 1}" in report

    # Call three is about to be placed on the same matter.
    await manager.attach("CA_thread_3", tid, KIND_FOLLOWUP)
    state = _state()
    state.call_sid = "CA_thread_3"

    from pincer.channels.phone_calls import VoiceChannel

    channel = VoiceChannel(threaded.settings)
    await channel._prepare_thread_context("CA_thread_3", state)
    sm = CallStateMachine("CA_thread_3", is_outbound=True)
    sm.start_call()
    prompt = channel._build_voice_system(state, sm)

    assert "THREAD-KONTEXT" in prompt
    assert "Am Dienstag angerufen" in prompt
    assert "Anrufbeantworter" in prompt
    assert "Die Praxis ruft am Freitag zurück" in prompt  # the open commitment rides along
    assert len(state.metadata["thread_context"]) <= th.MAX_CONTEXT_BLOCK


async def test_chat_can_answer_status_from_memory(threaded, memory):
    """§8: "Was ist der Stand bei Dr. Müller?" is an ordinary memory search."""
    processor = PostCallProcessor(
        threaded.settings,
        llm=SequencedLLM(OUTCOME_JSON, MERGE_JSON),
        memory=memory,
        db_path=threaded.settings.db_path,
    )
    await processor.process(CALL_SID, _state(), _transcript(), completed=True)

    hits = await memory.search_text("Müller", user_id=None, limit=5)
    assert any("wartet auf Rückruf bis Freitag" in m.content for m in hits)


async def test_ambiguous_followup_surfaces_both_threads(threaded, tmp_path):
    """§4.2: two open threads for one contact must both come back, so the agent
    asks which one instead of guessing."""
    await threaded.manager.create("Rechnung Dr. Müller", contact_name="Dr. Müller", primary_number="+4930111222")

    lookup = th.make_thread_lookup(threaded.settings)
    found = json.loads(await lookup("Dr. Müller"))
    assert len(found) == 2
    assert {t["subject"] for t in found} == {"Termin Dr. Müller", "Rechnung Dr. Müller"}


async def test_thread_note_update_keeps_the_calls_linked_notes(threaded, memory):
    """#252: in-call notes carry the same thread:{id} link as the thread note;
    replacing the thread note must not delete them."""
    tag = f"thread:{threaded.thread.thread_id}"
    await memory.store_memory(
        user_id="tester",
        content="[Call note] Pizza arrives at 19:30",
        category="voice_call",
        extra_tags=["source:voice_call", f"call:{CALL_SID}", "in_call_note", tag],
    )
    processor = PostCallProcessor(
        threaded.settings,
        llm=SequencedLLM(OUTCOME_JSON, MERGE_JSON),
        memory=memory,
        db_path=threaded.settings.db_path,
    )
    await processor.process(CALL_SID, _state(), _transcript(), completed=True)

    notes = await memory.list_memories(user_id=None, limit=20, tags=[tag])
    assert any("Pizza arrives" in n.content for n in notes)
    assert len([n for n in notes if "thread" in n.tags]) == 1


# ── Issue #253: the thread note belongs to the call's user ────────────


@pytest.fixture
async def unowned(tmp_path, memory):
    """A thread nobody owns yet, no default user, nothing tracked."""
    status_notify._reset_for_tests()
    settings = _settings(tmp_path)
    settings.default_user_id = ""
    manager = ThreadManager(settings.db_path, settings=settings)
    manager.set_memory(memory)
    th.set_thread_manager(manager)
    thread = await manager.create("Termin Dr. Müller", primary_number="+4930111222", language="de")
    await manager.attach(CALL_SID, thread.thread_id, KIND_ORIGIN)
    yield SimpleNamespace(settings=settings, manager=manager, thread=thread)
    status_notify._reset_for_tests()


def _inbound_state(pincer_user_id: str = "") -> CallState:
    state = CallState(
        call_sid=CALL_SID,
        direction=CallDirection.INBOUND,
        caller_number="+4930111222",
        language="de",
        pincer_user_id=pincer_user_id,
    )
    state.metadata["answered_at"] = datetime.now(UTC)
    return state


async def _run(ctx, memory, state: CallState, outcome_json: str = OUTCOME_JSON) -> None:
    processor = PostCallProcessor(
        ctx.settings, llm=SequencedLLM(outcome_json, MERGE_JSON), memory=memory, db_path=ctx.settings.db_path
    )
    await processor.process(CALL_SID, state, _transcript(), completed=True)


async def _thread_note_users(memory, thread_id: str) -> set[str]:
    notes = await memory.list_memories(user_id=None, limit=50, tags=[f"thread:{thread_id}"])
    return {n.user_id for n in notes if "thread" in n.tags}


EMAIL = "mueller@praxis.de"


async def _users_by_note(memory) -> dict[str, set[str]]:
    """The users of the call's notes, by kind: the thread note, the outcome
    notes (key facts, commitments), proposed and deferred follow-ups, and
    the confirmed `EMAIL`."""
    kinds: dict[str, set[str]] = {}
    for note in await memory.list_memories(user_id=None, limit=100):
        if "thread" in note.tags:
            kind = "thread"
        elif "deferred_in_call" in note.tags:
            kind = "deferred"
        elif "followup" in note.tags:
            kind = "followup"
        elif EMAIL in note.content:
            kind = "email"
        else:
            kind = "outcome"
        kinds.setdefault(kind, set()).add(note.user_id)
    return kinds


async def _call_note_users(memory) -> set[str]:
    """The users of every note the call left: the thread note, the outcome notes."""
    kinds = await _users_by_note(memory)
    assert "thread" in kinds and len(kinds) > 1
    return set().union(*kinds.values())


async def test_create_keeps_only_a_real_identity_as_owner(unowned):
    owned = await unowned.manager.create("Rechnung", owner_user_id="alice")
    synthetic = await unowned.manager.create("Demo", owner_user_id="dashboard")

    assert (await unowned.manager.get(owned.thread_id)).owner_user_id == "alice"
    assert (await unowned.manager.get(synthetic.thread_id)).owner_user_id == ""


async def test_claim_owner_never_replaces_an_owner(unowned):
    assert await unowned.manager.claim_owner(unowned.thread.thread_id, "alice") is True
    assert await unowned.manager.claim_owner(unowned.thread.thread_id, "bob") is False
    assert await unowned.manager.claim_owner(unowned.thread.thread_id, "dashboard") is False
    assert (await unowned.manager.get(unowned.thread.thread_id)).owner_user_id == "alice"


async def test_outbound_call_puts_the_thread_note_under_the_initiator(unowned, memory):
    """Case 1: a chat user's call, no PINCER_DEFAULT_USER_ID."""
    status_notify.register_outbound_call(CALL_SID, user_id="12345", channel="telegram", pincer_user_id="alice")

    await _run(unowned, memory, _state())

    assert await _call_note_users(memory) == {"alice"}
    assert (await unowned.manager.get(unowned.thread.thread_id)).owner_user_id == "alice"


async def test_each_owner_gets_their_own_threads_note(unowned, memory):
    """Case 2: the owner, not the default user, keys each thread's note."""
    other = await unowned.manager.create("Rechnung Praxis", primary_number="+4930999", owner_user_id="bob")
    await unowned.manager.attach("CA_bob", other.thread_id, KIND_ORIGIN)
    status_notify.register_outbound_call(CALL_SID, user_id="12345", channel="telegram", pincer_user_id="alice")
    await _run(unowned, memory, _state())
    await unowned.manager.update_after_call(
        "CA_bob", outcome=None, llm=SequencedLLM(MERGE_JSON), language="de", note_user=NoteUser("guest")
    )

    assert await _thread_note_users(memory, unowned.thread.thread_id) == {"alice"}
    assert await _thread_note_users(memory, other.thread_id) == {"bob"}


OUTCOME_WITH_FOLLOWUP_JSON = json.dumps(
    {
        **json.loads(OUTCOME_JSON),
        "follow_up_suggestions": [
            {"tool": "google__create_event", "reason": "Rückruf eintragen", "draft_args": {"title": "Rückruf"}}
        ],
    },
    ensure_ascii=False,
)


@pytest.mark.parametrize("direction", ["outbound", "inbound", "reminder"])
async def test_registered_caller_on_an_owned_thread_keeps_their_call_notes(unowned, memory, direction):
    """Issue #451: bob calls on alice's thread. The thread note stays alice's
    and the thread keeps its owner; every other note of bob's call is bob's.
    A reminder is an outbound call to bob's own phone with no initiator on record."""
    from pincer.voice import call_emails
    from pincer.voice.tool_policy import META_REMOTE_USER

    await unowned.manager.claim_owner(unowned.thread.thread_id, "alice")
    if direction == "outbound":
        status_notify.register_outbound_call(CALL_SID, user_id="777", channel="telegram", pincer_user_id="bob")
        state = _state()
    elif direction == "reminder":
        state = _state()
        state.metadata[META_REMOTE_USER] = "bob"
    else:
        state = _inbound_state(pincer_user_id="bob")
    state.metadata["deferred_actions"] = [{"tool": "x", "summary": "Termin eintragen", "reason": "tool_timeout"}]
    call_emails.record_confirmed(state, EMAIL)

    await _run(unowned, memory, state, OUTCOME_WITH_FOLLOWUP_JSON)

    assert await _users_by_note(memory) == {
        "thread": {"alice"},
        "outcome": {"bob"},
        "followup": {"bob"},
        "deferred": {"bob"},
        "email": {"bob"},
    }
    assert (await unowned.manager.get(unowned.thread.thread_id)).owner_user_id == "alice"
    bobs = await memory.list_memories(user_id="bob", limit=100)
    assert all(UNVERIFIED_TAG not in n.tags and UNVERIFIED_LABEL not in n.content for n in bobs)


async def test_registered_receptionist_caller_on_an_owned_thread(unowned, memory):
    """A receptionist call stores only the thread note: the owner's (#451)."""
    await unowned.manager.claim_owner(unowned.thread.thread_id, "alice")
    state = _inbound_state(pincer_user_id="bob")
    state.metadata["receptionist"] = True

    await _run(unowned, memory, state)

    assert await _users_by_note(memory) == {"thread": {"alice"}}


async def test_registered_inbound_caller_claims_the_thread(unowned, memory):
    """Case 4: the caller's number is a confirmed phone of alice."""
    await _run(unowned, memory, _inbound_state(pincer_user_id="alice"))

    assert await _call_note_users(memory) == {"alice"}
    assert (await unowned.manager.get(unowned.thread.thread_id)).owner_user_id == "alice"


async def test_unknown_callback_on_an_owned_thread_goes_to_the_owner(unowned, memory):
    """Case 5: the practice calls back from an unknown number."""
    await unowned.manager.claim_owner(unowned.thread.thread_id, "alice")

    await _run(unowned, memory, _inbound_state())

    assert await _call_note_users(memory) == {"alice"}


@pytest.mark.parametrize("default_user", ["", "owner"])
async def test_unknown_caller_with_no_thread_owner_is_a_guest_and_logged(unowned, memory, caplog, default_user):
    """Case 5 without an owned thread: a guest bucket, never the default user,
    so a stranger's call does not write into the owner's memory."""
    caplog.set_level("INFO", logger="pincer.voice.note_user")
    unowned.settings.default_user_id = default_user

    await _run(unowned, memory, _inbound_state())

    assert await _call_note_users(memory) == {"+4930111222"}
    # The number is masked in the log.
    assert f"call {CALL_SID}: notes stored as guest +49…22" in caplog.text
    assert (await unowned.manager.get(unowned.thread.thread_id)).owner_user_id == ""


async def test_untracked_outbound_call_uses_the_default_user_and_logs(unowned, memory, caplog):
    """Case 6: a single-user install, a call with no initiator on record."""
    caplog.set_level("INFO", logger="pincer.voice.note_user")
    unowned.settings.default_user_id = "owner"

    await _run(unowned, memory, _state())

    assert await _call_note_users(memory) == {"owner"}
    assert f"call {CALL_SID}: notes stored under the default user" in caplog.text


async def test_untracked_outbound_call_to_a_registered_callee_is_theirs(unowned, memory):
    """A reminder call to the user's own phone, no initiator on record: the
    callee's identity is the call's user, and claims the thread."""
    from pincer.voice.tool_policy import META_REMOTE_USER

    state = _state()
    state.metadata[META_REMOTE_USER] = "alice"

    await _run(unowned, memory, state)

    assert await _call_note_users(memory) == {"alice"}
    assert (await unowned.manager.get(unowned.thread.thread_id)).owner_user_id == "alice"


async def test_synthetic_initiator_keeps_its_notes_even_to_a_registered_callee(unowned, memory):
    """A demo visitor calling alice's number: nothing lands in alice's memory,
    and nobody owns the thread."""
    from pincer.voice.tool_policy import META_REMOTE_USER

    status_notify.register_outbound_call(CALL_SID, user_id="website-demo", channel="web")
    state = _state()
    state.metadata[META_REMOTE_USER] = "alice"

    await _run(unowned, memory, state)

    assert await _call_note_users(memory) == {"website-demo"}
    assert (await unowned.manager.get(unowned.thread.thread_id)).owner_user_id == ""


async def test_initiator_survives_a_restart_before_post_call(unowned, memory):
    status_notify.set_report_store(unowned.settings.db_path)
    await status_notify.track_outbound_call(CALL_SID, "12345", channel="telegram", pincer_user_id="alice")
    status_notify._outbound_calls.clear()  # the restart
    assert await status_notify.hydrate(600) == [CALL_SID]

    await _run(unowned, memory, _state())

    assert await _call_note_users(memory) == {"alice"}


async def test_placed_call_owns_its_new_thread_and_claims_an_unowned_one(unowned):
    """Cases 1 and 3: chat and scheduled calls both reach `_attach_thread` with
    the initiator's `pincer_user_id`."""
    from pincer.voice.outbound import _attach_thread

    common = {"kind": "", "subject": "Termin Zahnarzt", "number": "+4930555", "contact_name": "", "language": "de"}
    await _attach_thread(unowned.settings, "CA_new", thread_id="", owner_user_id="alice", **common)
    new_id = await unowned.manager.thread_for_call("CA_new")
    assert (await unowned.manager.get(new_id)).owner_user_id == "alice"

    await _attach_thread(
        unowned.settings, "CA_followup", thread_id=unowned.thread.thread_id, owner_user_id="bob", **common
    )
    assert (await unowned.manager.get(unowned.thread.thread_id)).owner_user_id == "bob"


async def _store_thread_note(ctx, memory, user_id: str) -> None:
    await memory.store_memory(
        user_id=user_id,
        content="[Thread Termin Dr. Müller] Angerufen.",
        category="voice_call",
        extra_tags=["source:voice_call", "thread", f"thread:{ctx.thread.thread_id}"],
    )


@pytest.mark.parametrize(
    ("previous", "expected"),
    [
        ("owner", "owner"),  # a thread from before owners: the note stays findable
        ("voice", "+4930111222"),  # the old fallback, nobody's
        ("+4930999", "+4930111222"),  # another guest's
    ],
)
async def test_unknown_caller_leaves_an_unowned_threads_note_with_its_person(unowned, memory, previous, expected):
    await _store_thread_note(unowned, memory, previous)

    await _run(unowned, memory, _inbound_state())

    assert await _thread_note_users(memory, unowned.thread.thread_id) == {expected}
    notes = await memory.list_memories(user_id=None, limit=100)
    # What the stranger said stays in the stranger's own bucket.
    assert {n.user_id for n in notes if "thread" not in n.tags} == {"+4930111222"}


async def test_notes_of_an_unverified_caller_are_marked_for_the_owner(unowned, memory):
    """A registered caller's notes are their own and unmarked: see
    `test_registered_caller_on_an_owned_thread_keeps_their_call_notes`."""
    await unowned.manager.claim_owner(unowned.thread.thread_id, "alice")
    state = _inbound_state()
    state.metadata["deferred_actions"] = [{"tool": "x", "summary": "Termin eintragen", "reason": "tool_timeout"}]

    await _run(unowned, memory, state)

    notes = [n for n in await memory.list_memories(user_id="alice", limit=100) if "thread" not in n.tags]
    assert any("deferred_in_call" in n.tags for n in notes) and any("deferred_in_call" not in n.tags for n in notes)
    for note in notes:
        assert f"{UNVERIFIED_LABEL}]" in note.content
        assert UNVERIFIED_TAG in note.tags


async def test_a_lost_claim_puts_the_thread_note_under_the_winner(unowned, memory, monkeypatch):
    """Two calls on one unowned thread end together: bob's loaded the thread
    before alice's claimed it."""
    merge = th.merge_summary

    async def alice_claims_meanwhile(*args, **kwargs):
        await unowned.manager.claim_owner(unowned.thread.thread_id, "alice")
        return await merge(*args, **kwargs)

    monkeypatch.setattr(th, "merge_summary", alice_claims_meanwhile)

    await _run(unowned, memory, _inbound_state(pincer_user_id="bob"))

    assert await _thread_note_users(memory, unowned.thread.thread_id) == {"alice"}


async def test_a_call_that_stores_no_note_logs_no_fallback(unowned, memory, caplog):
    caplog.set_level("INFO", logger="pincer.voice.note_user")
    unowned.settings.default_user_id = "owner"
    state = _state()
    state.metadata.pop("answered_at", None)
    state.metadata["failure_code"] = "busy"
    # Threadless, so not even a thread note is written.
    processor = PostCallProcessor(unowned.settings, llm=SequencedLLM(), memory=memory, db_path=unowned.settings.db_path)
    await processor.process("CA_busy", state, _transcript(), completed=False)

    assert await memory.list_memories(user_id=None, limit=10) == []
    assert "No identity for" not in caplog.text


async def test_a_failed_owner_lookup_is_a_warning(unowned, memory, caplog, monkeypatch):
    async def boom(self, call_sid):
        raise RuntimeError("db down")

    monkeypatch.setattr(ThreadManager, "owner_for_call", boom)

    await _run(unowned, memory, _inbound_state())

    assert any(r.levelname == "WARNING" and "Thread owner lookup failed" in r.message for r in caplog.records)
