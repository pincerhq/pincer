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


def test_lookalike_letters_are_no_address():
    """Read back, "ſ" sounds like S: the caller would confirm a different address."""
    assert not spoken_email.is_valid_address("jo\u017fn@gmail.com")
    assert not spoken_email.is_valid_address("g\u0131na@gmail.com")
    found = spoken_email.parse("jo\u017fn at gmail dot com")
    assert found is not None and not found.certain and not found.address


@pytest.mark.parametrize(
    "text", ["Richtig, ne?", "Ja, o.k.", "O.K.", "Ja.", "Ja, genau, danke", "Yes, that's right", "Так, правильно"]
)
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


@pytest.mark.parametrize("text", ["Mhm", "Exactly", "uh-huh", "mm-hmm", "Wie bitte?", "Was?"])
def test_unclear_reply(text):
    assert spoken_email.is_unclear(text) and not spoken_email.is_clean_yes(text)


@pytest.mark.parametrize(
    "text", ["Nein", "Ne", "Ні", "Нет", "Неправда", "Ja", "Da fehlt was", "mit ue", "max at web punkt de"]
)
def test_not_an_unclear_reply(text):
    assert not spoken_email.is_unclear(text)


@pytest.mark.parametrize("language", ["de", "en", "uk"])
def test_the_parser_understands_every_symbol_a_read_back_says(language):
    address = "a.b-c_d+1@web.de"
    names = spoken_email.spell_email(address, language)
    found = spoken_email.parse(names)
    assert found is not None and (found.address, found.certain) == (address, True)


@pytest.mark.parametrize(
    "text",
    [
        "Kein Problem, M A X",
        "No problem, M A X",
        "Nee, warte, M A X",
        "No wait: M A X",
        "Ja, kein Problem, M A X",
        "Sure, no problem, M A X",
        "Klar, kein Problem. M A X",
        "Gern, kein Problem, M A X",
        "Yes no problem M A X",
        "M A X, kein Problem",
        "Das ist kein Problem, M A X",
        "Of course, no problem, M A X",
    ],
)
def test_a_polite_opening_is_no_refusal(text):
    assert not spoken_email.declines(text)
    found = spoken_email.parse(text)
    assert found is not None and found.so_far == "max"


@pytest.mark.parametrize(
    "text",
    [
        "Nein danke",
        "Ne, danke",
        "No problem, but no thanks",
        "Ja, kein Problem, aber nein danke",
        "Нет, спасибо",
        "Не треба",
    ],
)
def test_declines(text):
    assert spoken_email.declines(text)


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


@pytest.mark.parametrize("reply", ["Mhm", "Exactly", "uh-huh"])
def test_dialog_asks_once_more_after_an_unclear_reply(reply):
    dialog = EmailDialog()
    dialog.read_back("john@gmail.com")
    step = dialog.hear(reply)
    assert (step.kind, step.address, step.reask) == ("readback", "john@gmail.com", True)
    assert dialog.hear("yes").kind == "confirmed"
    dialog.read_back("john@gmail.com")
    assert [dialog.hear(reply).kind for _ in range(2)] == ["readback", "rejected"]


@pytest.mark.parametrize("text", ["Friday at 2", "at 2", "Friday at 2 pm", "Freitag at two"])
def test_dialog_a_time_is_no_address(text):
    dialog = EmailDialog()
    assert dialog.hear(text, expecting=True).kind == "none"
    assert not dialog.collecting


@pytest.mark.parametrize(
    "said",
    [
        "What's your email address?",
        "What is the best email to reach you?",
        "I need your email address. Could you spell it?",
        "Please spell your email address letter by letter.",
        "Wie ist Ihre E-Mail-Adresse?",
        "Wie schreibt sich die E-Mail?",
        "Dann brauche ich noch Ihre Mailadresse.",
        "Яка ваша електронна адреса?",
        "Продиктуйте, будь ласка, вашу електронну пошту.",
        "Який у вас імейл?",
        "What email should I send the invite to?",
        "Do you have an email I can send my invitation to?",
        "Could I get an email for the invite?",
        "Could I get your email?",
        "Where should I send the email?",
        "Wohin soll ich die E-Mail schicken?",
        "Unter welcher E-Mail erreiche ich Sie?",
        "Підкажіть вашу електронну адресу.",
        "Could you read out your mail?",
        "An welche Mail soll ich unsere Einladung schicken?",
        "Haben Sie eine E-Mail, an die ich das schicken kann?",
        "Would you like the confirmation by email? Then please spell the address.",
        "Möchten Sie eine Bestätigung per E-Mail? Dann buchstabieren Sie bitte die Adresse.",
        "Бажаєте підтвердження електронною поштою? Тоді продиктуйте адресу по буквах.",
        "У вас є електронна пошта?",
        "Do you have an email I can send the invitation to?",
        "Wie lautet Ihre Mail?",
        "An welche E-Mail möchten Sie die Einladung bekommen?",
        "Скажіть вашу пошту.",
        "На яку пошту надіслати запрошення?",
        "What's your email address? You can spell it.",
        "Dann brauche ich Ihre Mailadresse. Können Sie die bitte buchstabieren?",
    ],
)
def test_asks_for_email(said):
    assert call_emails.asks_for_email(said)


@pytest.mark.parametrize(
    "said",
    [
        "I'll send you an email. What time works for you?",
        "Did you get my email?",
        "I have your email address. When suits you?",
        "Ich schicke Ihnen eine E-Mail. Wann passt es Ihnen?",
        "Haben Sie meine E-Mail bekommen?",
        "Wie ist Ihre Adresse?",
        "Thanks, I have your email address. Could you spell your last name?",
        "I have your email address. Please spell your last name.",
        "I have your email address. And what was your name? Could you spell it?",
        "Danke, Ihre E-Mail-Adresse habe ich. Können Sie Ihren Nachnamen buchstabieren?",
        "Дякую, вашу електронну адресу я маю. Продиктуйте, будь ласка, ваше прізвище.",
        "I need to check my email first.",
        "Would you like a confirmation by email?",
        "Shall I email you?",
        "Is email okay?",
        "Чи зручно вам електронною поштою?",
        "Shall I send you an email?",
        "Which mail provider do you use?",
        "What's the email about?",
        "Do you want to send it by mail?",
        "Will you check your email later?",
        "Haben Sie Ihre E-Mail schon gelesen?",
        "Haben Sie eine E-Mail von uns bekommen?",
        "Soll ich Ihnen eine E-Mail schicken?",
        "Ви перевіряли пошту?",
        "Ви вже перевіряли вашу пошту?",
        "Яке відділення Нової пошти вам зручне?",
        "I'll send you an email. Could you spell your last name?",
        "Вам зручно отримати це Новою поштою?",
        "Яка ваша адреса?",
        "Яка ваша поштова адреса?",
        "Я надішлю вам імейл. О котрій вам зручно?",
        "",
    ],
)
def test_does_not_ask_for_email(said):
    assert not call_emails.asks_for_email(said)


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


@pytest.mark.parametrize(
    ("value", "kept", "removed"),
    [
        ("joanna@x.de, anna@x.de", "joanna@x.de", ["anna@x.de"]),
        ("Anna <anna@x.de>, joanna@x.de", "Anna, joanna@x.de", ["anna@x.de"]),
        ("müller@x.de", "", ["müller@x.de"]),  # not "mü": the whole address goes
        ("die anna@x.de-Adresse", "die -Adresse", ["anna@x.de"]),
        ("...anna@x.de", "", ["anna@x.de"]),
        ("'anna@x.de'", "", ["anna@x.de"]),
        ("'joanna@x.de'", "'joanna@x.de'", []),
        ("joanna@x.de/anna@x.de", "joanna@x.de/", ["anna@x.de"]),
        ("joanna@x.de_anna@x.de", "joanna@x.de", ["_anna@x.de"]),
    ],
)
def test_strip_unconfirmed_takes_whole_addresses(value, kept, removed):
    assert call_emails.strip_unconfirmed(value, frozenset({"joanna@x.de"})) == (kept, removed)


@pytest.mark.parametrize("text", ["'ann@x.de'", "`ann@x.de`", "**ann@x.de**", '"ann@x.de"', "(ann@x.de)"])
def test_quotes_and_markdown_are_not_part_of_an_address(text):
    assert call_emails.mark_unconfirmed(text, frozenset({"ann@x.de"}), "(?)") == text
    assert "(?)" in call_emails.mark_unconfirmed(text, frozenset(), "(?)")


def test_a_lookalike_of_a_confirmed_address_is_not_confirmed():
    kelvin, trusted = "\u212aelvin@x.de", frozenset({"kelvin@x.de"})
    assert call_emails.strip_unconfirmed({"to": kelvin}, trusted) == ({"to": ""}, ["kelvin@x.de"])
    assert call_emails.mark_unconfirmed(kelvin, trusted, "(?)") == f"{kelvin} (?)"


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
