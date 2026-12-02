"""Email addresses said on a call (issue #295): the parser against a text corpus,
and the dialogue that has an address confirmed.

The corpus is written text as speech recognition would return it. It measures
parsing, not recognition of audio.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from pincer.voice import call_emails, spoken_email
from pincer.voice import tool_policy as tp
from pincer.voice.call_emails import EmailDialog
from pincer.voice.engine import CallDirection, CallState
from pincer.voice.outcome import CallOutcome

CORPUS = json.loads((Path(__file__).parent / "fixtures" / "spoken_emails.json").read_text(encoding="utf-8"))
MIN_ACCURACY = 0.95


def _heard(text: str) -> spoken_email.SpokenEmail | None:
    found = spoken_email.parse(text)
    return found if found is not None and found.complete else None


def test_corpus_accuracy():
    wrong = [
        (case["text"], case["expected"], found.address if found else None)
        for case in CORPUS
        if (found.address if (found := _heard(case["text"])) else None) != case["expected"]
    ]
    assert 1 - len(wrong) / len(CORPUS) >= MIN_ACCURACY, wrong


def test_corpus_never_wrong_and_certain():
    wrong = [c["text"] for c in CORPUS if (f := _heard(c["text"])) and f.certain and f.address != c["expected"]]
    assert wrong == []


@pytest.mark.parametrize("case", [c for c in CORPUS if "certain" in c], ids=lambda c: c["text"][:40])
def test_corpus_certainty(case):
    found = _heard(case["text"])
    assert found is not None
    assert found.certain is case["certain"]
    if not found.certain:
        assert case["expected"] in found.options


def test_options_show_what_is_in_doubt():
    assert _heard("john smith at gmail dot com").options == (
        "johnsmith@gmail.com",
        "john.smith@gmail.com",
        "smith@gmail.com",
    )
    assert _heard("B wie Paula, A at web punkt de").options == ("ba@web.de", "pa@web.de")
    assert _heard("müller at web punkt de").options == ("mueller@web.de", "muller@web.de")


@pytest.mark.parametrize("bad", ["a@b", "a..b@c.de", ".a@c.de", "a@-c.de", "a b@c.de", "a@c.d", "müller@web.de", ""])
def test_syntax_is_checked_not_repaired(bad):
    assert not spoken_email.is_valid_address(bad)


@pytest.mark.parametrize("text", ["Ja.", "Ja, genau, danke", "Yes, that's right", "Так, правильно"])
def test_clean_yes(text):
    assert spoken_email.is_clean_yes(text)


@pytest.mark.parametrize(
    "text",
    [
        "Ja, aber mit ue",
        "Yes, but with a b",
        "Yes, b as in bravo",
        "Ja, Punkt statt Minus",
        "Nein",
        "Ні",
        "Wie bitte?",
        "",
    ],
)
def test_not_a_clean_yes(text):
    assert not spoken_email.is_clean_yes(text)


def test_spell_email():
    assert spoken_email.spell_email("a.b@c.de", "de") == "A Punkt B at C Punkt D E"
    assert spoken_email.spell_email("a+b_1@c.de", "en") == "A plus B underscore 1 at C dot D E"


# ── Dialogue ─────────────────────────────────────────────────────────


def _kinds(dialog: EmailDialog, *texts: str) -> list[str]:
    return [dialog.hear(t, expecting=i == 0).kind for i, t in enumerate(texts)]


def test_dialog_joins_pieces_and_resets():
    dialog = EmailDialog()
    assert _kinds(dialog, "M A X", "mustermann", "at web punkt de")[-1] == "readback"
    assert dialog.address == "maxmustermann@web.de"
    assert dialog.hear("Ja").kind == "confirmed"
    assert not dialog.active


def test_dialog_plain_first_word_belongs_to_the_address():
    dialog = EmailDialog()
    assert _kinds(dialog, "Mustermann", "at web punkt de") == ["none", "readback"]
    assert dialog.address == "mustermann@web.de"


def test_dialog_unrelated_turn_drops_the_pieces():
    dialog = EmailDialog()
    assert _kinds(dialog, "M A X", "Moment, da klingelt gerade jemand an der Tür") == ["partial", "none"]
    assert not dialog.collecting


def test_dialog_yes_to_a_cut_off_read_back_does_not_count():
    dialog = EmailDialog()
    dialog.read_back("max@web.de")
    assert dialog.hear("Ja", heard_question=False).kind == "readback"
    assert dialog.hear("Ja").kind == "confirmed"


def test_dialog_option_chosen_then_read_back():
    dialog = EmailDialog()
    assert _kinds(dialog, "john smith at gmail dot com", "john dot smith") == ["uncertain", "readback"]
    assert dialog.address == "john.smith@gmail.com"


@pytest.mark.parametrize("answer", ["no", "b o b at web dot de", "yes but with ue"])
def test_dialog_always_ends(answer):
    dialog = EmailDialog()
    kinds = []
    for _ in range(12):
        if not dialog.awaiting_yes:
            dialog.read_back("muller@web.de")  # the next try
        kinds.append(dialog.hear(answer, expecting=True).kind)
    assert "failed" in kinds


# ── Trust and follow-up drafts ───────────────────────────────────────


def _state(**kwargs) -> CallState:
    return CallState(
        call_sid="CA_mail", direction=CallDirection.OUTBOUND, caller_number="+491", target_number="+492", **kwargs
    )


def test_owner_task_is_trusted_only_on_owner_calls():
    state = _state(purpose="Invite Ann@x.de", instructions="cc bob@y.com.")
    assert call_emails.trusted_addresses(state) == frozenset()
    state.metadata[tp.META_PRINCIPAL] = tp.PRINCIPAL_OWNER
    assert call_emails.trusted_addresses(state) == {"ann@x.de", "bob@y.com"}


def test_a_longer_trusted_address_does_not_vouch_for_its_tail():
    args, removed = call_emails.strip_unconfirmed({"to": "ann@x.de"}, frozenset({"joann@x.de"}))
    assert (args, removed) == ({"to": ""}, ["ann@x.de"])


def test_drafts_lose_unconfirmed_addresses():
    state = _state()
    call_emails.record_confirmed(state, "ann@x.de")
    call_emails.record_heard(state, "bob@y.de")
    outcome = CallOutcome(
        key_facts=["Bob is at bob@y.de."],
        follow_up_suggestions=[
            {
                "tool": "email_send",
                "reason": "send the offer",
                "draft_args": {"to": "bob@y.de, ann@x.de", "cc": ["bob@y.de"]},
            }
        ],
    )
    call_emails.guard_outcome(outcome, state, "en")
    draft = outcome.follow_up_suggestions[0]
    assert draft["draft_args"] == {"to": "ann@x.de", "cc": []}
    assert draft["reason"] == "send the offer bob@y.de (not confirmed)"
    assert outcome.key_facts == ["Bob is at bob@y.de (not confirmed)."]


def test_report_line():
    state = SimpleNamespace(metadata={})
    assert call_emails.render_report_line(state, "en") == ""
    call_emails.record_heard(state, "bob@y.de")
    assert "NOT confirmed" in call_emails.render_report_line(state, "en")
    call_emails.record_confirmed(state, "bob@y.de")
    assert "bob@y.de" in (line := call_emails.render_report_line(state, "en")) and "NOT" not in line
