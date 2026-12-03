"""
The email addresses of one call: which were heard, and which the caller
confirmed (issue #295).

``EmailDialog`` is the deterministic conversation around an address, shared by
the in-call tool gate and the receptionist: collect the pieces, ask about what
is in doubt, read the address back, take only a clean yes. It decides what to
do next; the caller of ``hear`` speaks.

The results are plain data in ``CallState.metadata``, so the post-call report
still has them after the gate is gone.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from pincer.voice import spoken_email
from pincer.voice.prompts import get_prompt

if TYPE_CHECKING:
    from pincer.voice.engine import CallState
    from pincer.voice.outcome import CallOutcome

META_CALL_EMAILS = "call_emails"  # {address: confirmed}

# Not confirmed after this many tries: carry on without the address.
MAX_FAILURES = 2
MAX_FRAGMENTS = 8
# Corrections and replayed read-backs are progress, but not for ever.
MAX_ROUNDS = 4
# A short plain answer ("Max") that may turn out to be the start of an address.
_MAX_PLAIN_WORDS = 3

_MAIL = r"(?:e-?mail|mail)\b(?![ -](?:provider|client|app|program|anbieter|service|server|about))"
_UK_MAIL = r"(?:пошт[ауи]|імейл\w*|емейл\w*|e-?mail)\b"
# The address as the thing asked for. Email as a way to send something ("shall I
# email you?") or as a message ("did you get my email?") is not.
_ADDRESS_ASKED_RE = re.compile(
    "|".join(
        (
            # "email address", "E-Mail-Adresse", "Mailadresse", "електронна адреса", "адреса пошти"
            r"\be-?mail[ -]?(?:address|adress)|\bmail-?adress",
            r"\bелектронн\w* (?:адрес|пошт[ауи]\b)|\bадрес\w* (?:електронної )?пошти",
            # "your email", "Ihre Mail", "вашу пошту"
            rf"\b(?:your|ihre|deine) {_MAIL}|\b(?:ваш\w*|тво\w+) {_UK_MAIL}",
            # "what email", "what's the best email", "an welche Mail", "wie schreibt sich die E-Mail", "яка у вас пошта"
            rf"\b(?:what|which)(?:'s| is| would be)? (?:(?:the|a|best|good|right|correct|other) ){{0,3}}{_MAIL}",
            rf"\bwelcher? {_MAIL}|\bwelche adresse (?:\w+ ){{1,5}}{_MAIL}",
            rf"\bwie (?:lautet|ist|schreib\w*) (?:\w+ ){{0,3}}{_MAIL}",
            rf"\bяк\w* (?:(?:у|в|вас|вам|є|це|пишеться|краща|кращу) ){{0,3}}{_UK_MAIL}",
            # "where should I send the email", "wohin soll ich die E-Mail schicken"
            rf"\b(?:where|wohin) (?:\w+ ){{2,5}}{_MAIL}",
            # "do you have an email", "could I get an email", "haben Sie eine E-Mail", "у вас є пошта"
            rf"\b(?:do you have|have you got|(?:can|could|may) (?:i|we) (?:have|get)|is there) an? (?:\w+ )?{_MAIL}",
            rf"\b(?:haben sie|hast du|hätten sie|gibt es) (?:\w+ )?eine {_MAIL}",
            rf"\bє (?:\w+ )?{_UK_MAIL}",
            # "give me an email", "ich brauche noch eine Mail", "скажіть пошту"
            rf"\b(?:need|give me|tell me) an? {_MAIL}",
            rf"\b(?:brauche|benötige|nennen sie|geben sie|sagen sie)(?: mir)?(?: noch)? eine {_MAIL}",
            rf"\b(?:потріб\w+|назв\w+|скаж\w+) (?:\w+ )?{_UK_MAIL}",
        )
    ),
    re.IGNORECASE,
)
# The same words about a message or a mailbox: "check your email", "haben Sie Ihre Mail bekommen".
_MESSAGE_RE = re.compile(
    rf"\b(?:check|checked|read|see|seen|open|opened|received|you get|you got) (?:your|an?) {_MAIL}(?! address)"
    rf"|\b(?:haben sie|hast du|ist) (?:\w+ ){{0,3}}{_MAIL}.*"
    r"\b(?:bekommen|erhalten|gelesen|gesehen|geprüft|angekommen)\b"
    rf"|\b{_MAIL} (?:\w+ ){{0,2}}(?:checken|prüfen|lesen)\b|\b(?:checken|prüfen) sie (?:\w+ ){{0,2}}{_MAIL}"
    rf"|\b(?:перевір|прочита|отрима)\w* (?:\w+ )?{_UK_MAIL}",
    re.IGNORECASE,
)
# Any mention: enough for "Would you like it by email? Then please spell the address."
_EMAIL_WORD_RE = re.compile(rf"\be-?mail|\bmail(?:adresse)?\b|\b{_UK_MAIL}|\bелектронн", re.IGNORECASE)
_SPELL_RE = re.compile(r"\b(?:spell|dictate|buchstabier|diktier|продикту|по літерах|по буквах)", re.IGNORECASE)
_REQUEST_RE = re.compile(
    r"\b(?:need(?! to)|give me|tell me|brauche|benötige|nennen|geben sie|gib mir|sagen sie|sag mir|потріб|назв|скаж|"
    r"підкаж)",
    re.IGNORECASE,
)
# Something else to spell. "Could you spell it?" has none and means what came before.
_OTHER_NOUN_RE = re.compile(
    r"\b(?:your|the|ihren?|deinen?|den|ваш\w*) (?!address|adresse|адрес|e-?mail|mail|пошт|електронн)\w+"
    r"|name|\b(?:street|straße|company|firma|ім['’]я|прізвищ|вулиц)",
    re.IGNORECASE,
)
_SENTENCE_RE = re.compile(r"[^.!?]+[.!?]*")
# "Friday at 2" is a time, not the start of an address.
_AT_DIGIT_RE = re.compile(r"@\d")


def record_heard(state: CallState, address: str) -> None:
    """``address`` was said on the call; nobody has confirmed it yet."""
    if address:
        state.metadata.setdefault(META_CALL_EMAILS, {}).setdefault(address.lower(), False)


def record_confirmed(state: CallState, address: str) -> None:
    if address:
        state.metadata.setdefault(META_CALL_EMAILS, {})[address.lower()] = True


def call_emails(state: CallState) -> dict[str, bool]:
    """Every address of the call, and whether the caller confirmed it."""
    found = state.metadata.get(META_CALL_EMAILS)
    return dict(found) if isinstance(found, dict) else {}


def trusted_addresses(state: CallState) -> frozenset[str]:
    """Addresses that may be used without reading them back: confirmed on this
    call, or part of the task the owner placed it with.

    In chat the assistant words that task, so the text is the owner's by
    approval, not by authorship: placing a call is approved with its purpose,
    instructions and attendees shown. Reading such an address back would not
    help either: the person called cannot vouch for an address the owner chose.
    Memory and thread context are left out, because nobody approved what is in
    them and an address there may have been misheard on an earlier call.
    """
    from pincer.voice import scheduling, tool_policy

    trusted = {address for address, confirmed in call_emails(state).items() if confirmed}
    if tool_policy.principal_of(state) == tool_policy.PRINCIPAL_OWNER:
        trusted.update(spoken_email.extract_addresses(f"{state.purpose or ''}\n{state.instructions or ''}"))
    task = scheduling.get_appointment(state.call_sid)
    if task is not None:
        trusted.update(spoken_email.extract_addresses(task.attendees))
    return frozenset(a for a in trusted if a.isascii())  # no look-alike letters


def strip_unconfirmed(value: Any, trusted: frozenset[str]) -> tuple[Any, list[str]]:
    """``value`` (tool arguments) without the addresses nobody confirmed, and those addresses."""
    removed: list[str] = []

    def _clean(item: Any) -> Any:
        if isinstance(item, dict):
            return {k: _clean(v) for k, v in item.items()}
        if isinstance(item, list):
            cleaned = [_clean(v) for v in item]
            return [c for c, v in zip(cleaned, item, strict=True) if c or not v]
        if not isinstance(item, str):
            return item
        before = len(removed)
        item = spoken_email.replace_addresses(item, _drop)
        if len(removed) == before:
            return item
        if not re.search(r"\w", item):  # only the quotes around it are left
            return ""
        return re.sub(r"\s*,(?:\s*,)+\s*", ", ", re.sub(r"\s*<>", "", item)).strip(" ,;")

    def _drop(address: str, written: str) -> str:
        if _is_trusted(address, written, trusted):
            return written
        removed.append(address)
        return ""

    return _clean(value), list(dict.fromkeys(removed))


def _is_trusted(address: str, written: str, trusted: frozenset[str]) -> bool:
    """Lower-casing turns the Kelvin sign into a plain "k", so the original has to be ASCII too."""
    return address in trusted and written.isascii()


def mark_unconfirmed(text: str, trusted: frozenset[str], mark: str) -> str:
    """``text`` with ``mark`` after every address nobody confirmed."""
    return spoken_email.replace_addresses(
        text, lambda address, written: written if _is_trusted(address, written, trusted) else f"{written} {mark}"
    )


def guard_outcome(outcome: CallOutcome, state: CallState, language: str) -> None:
    """Keep addresses nobody confirmed out of the follow-up drafts (a plain
    "yes" in chat would send to them), and mark them where they are mentioned.
    The extractor writes addresses from the raw transcript, so it may have
    misread one even when the call itself got it right."""
    trusted = trusted_addresses(state)
    mark = get_prompt("EMAIL_REPORT", language)["mark"]
    outcome.task_result = mark_unconfirmed(outcome.task_result, trusted, mark)
    outcome.key_facts = [mark_unconfirmed(fact, trusted, mark) for fact in outcome.key_facts]
    for commitment in outcome.commitments:
        commitment["what"] = mark_unconfirmed(str(commitment.get("what", "")), trusted, mark)
    for suggestion in outcome.follow_up_suggestions:
        suggestion["draft_args"], removed = strip_unconfirmed(suggestion.get("draft_args") or {}, trusted)
        reason = str(suggestion.get("reason") or "")
        missing = [a for a in removed if a not in spoken_email.extract_addresses(reason)]
        suggestion["reason"] = mark_unconfirmed(" ".join([reason, *missing]).strip(), trusted, mark)


def render_report_line(state: CallState, language: str) -> str:
    """The call's addresses for the owner's report; "" for none."""
    emails = call_emails(state)
    confirmed = [a for a, ok in emails.items() if ok]
    # Next to a confirmed address, the others are mostly its earlier misreadings.
    listed = confirmed or list(emails)
    if not listed:
        return ""
    texts = get_prompt("EMAIL_REPORT", language)
    return str(texts["confirmed" if confirmed else "heard"]).format(emails=", ".join(listed))


StepKind = Literal["none", "partial", "umlaut", "uncertain", "readback", "confirmed", "rejected", "failed"]


@dataclass(frozen=True)
class Step:
    """What the caller's words call for next."""

    kind: StepKind
    address: str = ""
    options: tuple[str, ...] = ()
    so_far: str = ""
    reask: bool = False  # readback: the reply to the last one was unclear


@dataclass
class EmailDialog:
    """One call's conversation about an address."""

    address: str = ""  # read back, waiting for a yes
    failures: int = 0
    _rounds: int = 0
    _reasked: bool = False  # the read-back was repeated after an unclear reply
    _retry: bool = False  # the last address was rejected: the next words are likely a new try
    _umlauts: str = ""  # waiting for "ue or u?"
    _options: tuple[str, ...] = ()  # waiting for an answer to an open question
    _fragments: list[str] = field(default_factory=list)
    _opening: str = ""  # a plain answer that may be the start of an address

    @property
    def awaiting_yes(self) -> bool:
        return bool(self.address)

    @property
    def collecting(self) -> bool:
        return bool(self._fragments or self._umlauts or self._options)

    @property
    def active(self) -> bool:
        """Whether the caller's next words are about an address."""
        return self.awaiting_yes or self.collecting or self._retry

    def read_back(self, address: str) -> Step:
        """Wait for the yes to ``address``, which the caller is about to hear."""
        self._clear()
        self.address = address
        return Step("readback", address)

    def reset(self) -> None:
        self._clear()
        self.failures = self._rounds = 0

    def _clear(self) -> None:
        self.address = self._umlauts = self._opening = ""
        self._retry = self._reasked = False
        self._options = ()
        self._fragments = []

    def hear(self, text: str, *, expecting: bool = False, heard_question: bool = True) -> Step:
        """Take in one caller utterance.

        ``expecting``: the agent just asked for an address, so loose letters
        are one. ``heard_question``: the last read-back was played in full; a
        yes to half an address confirms nothing.
        """
        if self.address:
            return self._answer(text, heard_question)
        if self._umlauts:
            resolved = spoken_email.resolve_umlauts(self._umlauts, text)
            if resolved:
                return self.read_back(resolved)
            found = spoken_email.parse(text)
            self._umlauts = ""
            return self._take(found) if found and found.complete else self._fail()
        if self._options:
            chosen = spoken_email.choose_option(self._options, text)
            self._options = ()
            if chosen:
                return self.read_back(chosen)
            expecting = True
        return self._collect(text, expecting or self._retry)

    def _answer(self, text: str, heard_question: bool) -> Step:
        address = self.address
        self._rounds += 1
        if spoken_email.is_clean_yes(text) and heard_question:
            self.reset()
            return Step("confirmed", address)
        if self._rounds >= MAX_ROUNDS:
            return self._give_up()
        if spoken_email.is_clean_yes(text):
            return self.read_back(address)
        found = spoken_email.parse(text)
        if found is not None and found.complete:
            return self._take(found)
        corrected = spoken_email.correct_umlaut(address, text)
        if corrected:
            return self.read_back(corrected)
        if not self._reasked and spoken_email.is_unclear(text):
            step = self.read_back(address)
            self._reasked = True
            return replace(step, reask=True)
        return self._fail()

    def _fail(self) -> Step:
        """Nothing usable: ask again, or give up."""
        self._clear()
        self.failures += 1
        if self.failures >= MAX_FAILURES:
            return self._give_up()
        self._retry = True
        return Step("rejected")

    def unusable(self) -> bool:
        """An answer to "what is the address?" that held none. True when it is time to stop asking."""
        self.failures += 1
        return self.failures >= MAX_FAILURES

    def _give_up(self) -> Step:
        self.reset()
        return Step("failed")

    def _collect(self, text: str, expecting: bool) -> Step:
        found = spoken_email.parse(text)
        if self._fragments:
            # The pieces belong together even when the last one looks whole
            # ("M A X" … "mustermann at web.de").
            if spoken_email.is_filler(text):  # "ja …" to our "go on"
                return Step("partial")
            joined = spoken_email.parse(" , ".join([*self._fragments, text]))
            if joined is not None and (found is not None or len(text.split()) == 1):
                found = joined
        elif self._opening and (found is None or not found.complete):
            joined = spoken_email.parse(f"{self._opening} , {text}")
            found = joined if joined is not None and joined.complete else found
        active = expecting or bool(self._fragments) or bool(self._opening)
        self._opening = ""
        if found is None:
            self._clear()
            if expecting and 0 < len(text.split()) <= _MAX_PLAIN_WORDS:
                self._opening = text
            return Step("none")
        if found.complete:
            return self._take(found)
        if not active and not spoken_email.names_provider(text):
            return Step("none")
        if not self._fragments and _AT_DIGIT_RE.search(found.so_far):
            return Step("none")
        self._fragments.append(text)
        if len(self._fragments) > MAX_FRAGMENTS:
            return self._fail()
        return Step("partial", so_far=found.so_far)

    def _take(self, found: spoken_email.SpokenEmail) -> Step:
        """A whole address: read it back, or ask about what is in doubt."""
        self._clear()
        if found.certain:
            return self.read_back(found.address)
        if found.only_umlauts and len(found.options) == 2:
            self._umlauts = found.raw
            return Step("umlaut", found.address, found.options)
        if not found.options:
            return self._fail()
        self._options = found.options
        return Step("uncertain", found.address, found.options)


def _asks_address(sentence: str) -> bool:
    return bool(_ADDRESS_ASKED_RE.search(sentence)) and not _MESSAGE_RE.search(sentence)


def asks_for_email(agent_text: str) -> bool:
    """Whether the agent's last reply asks for an email address. One that only
    mentions email, or goes on to ask something else, does not."""
    sentences = [s.strip() for s in _SENTENCE_RE.findall(agent_text)]
    asking = [
        i
        for i, s in enumerate(sentences)
        if s.endswith("?") or _SPELL_RE.search(s) or (_REQUEST_RE.search(s) and _asks_address(s))
    ]
    if not asking:
        return False
    last = sentences[asking[-1]]
    if _asks_address(last):
        return True
    if not _SPELL_RE.search(last) or _OTHER_NOUN_RE.search(last):
        return False
    if _EMAIL_WORD_RE.search(last):
        return True
    # "Could you spell it?": the last thing named is meant.
    for sentence in reversed(sentences[: asking[-1]]):
        if _EMAIL_WORD_RE.search(sentence):
            return True
        if _OTHER_NOUN_RE.search(sentence):
            return False
    return False


def umlaut_question(template: str, options: tuple[str, ...]) -> str:
    """ "With U E, or just U?" for an address whose two spellings are ``options``."""
    with_e, plain = options
    at = next(i for i, (a, b) in enumerate(zip(with_e, plain, strict=False)) if a != b)
    base = with_e[at - 1].upper()
    return template.format(with_e=f"{base} E", plain=base)


__all__ = [
    "MAX_FAILURES",
    "META_CALL_EMAILS",
    "EmailDialog",
    "Step",
    "asks_for_email",
    "call_emails",
    "guard_outcome",
    "mark_unconfirmed",
    "record_confirmed",
    "record_heard",
    "render_report_line",
    "strip_unconfirmed",
    "trusted_addresses",
    "umlaut_question",
]
