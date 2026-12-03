"""
Email addresses said out loud (issue #295): pure parsing, no I/O.

``parse`` turns what speech recognition wrote ("m punkt müller ät praxis punkt
de", "M wie Martha, A wie Anton … at web dot de") into an address. It never
settles a doubt on its own: an umlaut, several words with nothing said between
them, or a letter that does not match its spelling word comes back with
``options`` and ``certain=False``. Even a certain result is only what we heard;
``voice/call_emails.py`` has the caller confirm it before anything uses it.
"""

from __future__ import annotations

import itertools
import re
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pincer.voice.safety_gates import ConfirmationStatus, parse_confirmation

if TYPE_CHECKING:
    from collections.abc import Callable

DIGIT_WORDS: dict[str, dict[str, str]] = {
    "de": {
        "null": "0",
        "eins": "1",
        "ein": "1",
        "eine": "1",
        "zwei": "2",
        "zwo": "2",
        "drei": "3",
        "vier": "4",
        "fünf": "5",
        "fuenf": "5",
        "sechs": "6",
        "sieben": "7",
        "acht": "8",
        "neun": "9",
    },
    "en": {
        "zero": "0",
        "oh": "0",
        "one": "1",
        "two": "2",
        "three": "3",
        "four": "4",
        "five": "5",
        "six": "6",
        "seven": "7",
        "eight": "8",
        "nine": "9",
    },
    "uk": {
        "нуль": "0",
        "один": "1",
        "одна": "1",
        "два": "2",
        "дві": "2",
        "три": "3",
        "чотири": "4",
        "п'ять": "5",
        "шість": "6",
        "сім": "7",
        "вісім": "8",
        "дев'ять": "9",
    },
}

# Articles and "oh" are too often just words to be read as digits here.
_DIGITS = {w: d for table in DIGIT_WORDS.values() for w, d in table.items() if w not in ("ein", "eine", "oh")}
_TEENS = {
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "zehn": 10, "elf": 11, "zwölf": 12, "dreizehn": 13, "vierzehn": 14,
    "fünfzehn": 15, "sechzehn": 16, "siebzehn": 17, "achtzehn": 18, "neunzehn": 19,
}  # fmt: skip
_EN_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}  # fmt: skip
_DE_TENS = {
    "zwanzig": 20, "dreißig": 30, "vierzig": 40, "fünfzig": 50,
    "sechzig": 60, "siebzig": 70, "achtzig": 80, "neunzig": 90,
}  # fmt: skip
_DE_COMPOUND_RE = re.compile(
    r"(ein|zwei|drei|vier|fünf|sechs|sieben|acht|neun)und(" + "|".join(_DE_TENS) + r")", re.IGNORECASE
)

# What the symbols are called. The first name is the one a read-back uses.
_SYMBOL_NAMES: dict[str, dict[str, tuple[str, ...]]] = {
    "de": {
        "@": ("at", "ät", "aet", "Klammeraffe", "Affenschwanz"),
        ".": ("Punkt",),
        "-": ("Minus", "Bindestrich"),
        "_": ("Unterstrich",),
        "+": ("Plus", "Pluszeichen"),
    },
    "en": {"@": ("at",), ".": ("dot",), "-": ("dash", "hyphen"), "_": ("underscore",), "+": ("plus",)},
    "uk": {
        "@": ("собака",),
        ".": ("крапка",),
        "-": ("мінус", "дефіс"),
        "_": ("підкреслення",),
        "+": ("плюс",),
    },
}
_SYMBOL_WORDS = {symbol: symbol for symbol in "@.-_+"} | {
    name.lower(): symbol for table in _SYMBOL_NAMES.values() for symbol, names in table.items() for name in names
}
# Two spoken words that are one symbol or letter.
_PAIRS = {
    ("klammer", "affe"): "klammeraffe",
    ("at", "sign"): "at",
    ("at", "zeichen"): "at",
    ("ät", "zeichen"): "at",
    ("under", "score"): "underscore",
    ("unter", "strich"): "unterstrich",
    ("binde", "strich"): "bindestrich",
    ("plus", "sign"): "plus",
    ("plus", "zeichen"): "plus",
    ("double", "u"): "w",
    ("double", "you"): "w",
    ("scharfes", "s"): "ß",
    ("e", "mail"): "email",
}
_LETTER_NAMES = {
    "ypsilon": "y",
    "jot": "j",
    "jott": "j",
    "zett": "z",
    "zet": "z",
    "zed": "z",
    "vau": "v",
    "eszett": "ß",
}
_DOUBLERS = frozenset({"doppel", "doppelt", "double"})
_CASE_WORDS = frozenset({"groß", "großes", "kleines", "klein", "capital", "uppercase", "lowercase"})
_EXAMPLE_WORDS = frozenset({"wie", "for", "like"})  # "M wie Martha", "B for Bravo"; also "as in"

_NATO = (
    "alpha alfa bravo charlie delta echo foxtrot golf hotel india juliet juliett kilo lima mike november oscar "
    "papa quebec romeo sierra tango uniform victor whiskey whisky xray yankee zulu"
)
_DIN = (
    "anton berta cäsar dora emil friedrich gustav heinrich ida julius kaufmann konrad ludwig martha nordpol otto "
    "paula quelle samuel siegfried theodor ulrich viktor wilhelm xanthippe zacharias zeppelin richard "
    "aachen berlin chemnitz düsseldorf essen frankfurt goethe hamburg ingelheim jena köln leipzig münchen nürnberg "
    "offenbach potsdam quickborn rostock salzwedel tübingen unna völklingen wuppertal xanten zwickau"
)
_ALPHABET = {word: word[0] for word in f"{_NATO} {_DIN}".split()}
# From this many spelling words in a row the caller is spelling, not naming people or cities.
_SURE_ALPHABET_RUN = 3

# What introduces an address. The address starts after the last of these.
_LEAD_INS = frozenset(
    {
        "ist", "is", "it's", "its", "lautet", "wäre", "adresse", "address", "email", "emailadresse", "mailadresse",
        "mail", "unter", "an", "to", "use", "nehmen", "spell", "spelled", "spelling",
        "buchstabiere", "buchstabiert", "buchstabieren", "lowercase", "kleingeschrieben", "адреса", "пошта",
    }
)  # fmt: skip
# Said around an address. Dropped at the edges; in the middle they are a doubt.
_FILLERS = frozenset(
    {
        "ja", "yes", "yeah", "also", "äh", "ähm", "öh", "hm", "hmm", "um", "uh", "er", "so", "okay", "ok", "well",
        "und", "and", "dann", "then", "das", "that", "that's", "the", "die", "der", "my", "meine", "mein", "bitte",
        "please", "nein", "no", "nicht", "not", "nee", "genau", "gerne", "sure", "now", "jetzt", "nochmal", "again",
        "es", "it", "с", "так", "це", "моя", "klar", "gern", "natürlich", "selbstverständlich", "добре", "звісно",
    }
)  # fmt: skip

_PROVIDERS = {
    "gmail": "gmail", "googlemail": "googlemail", "gmx": "gmx", "web": "web", "tonline": "t-online",
    "hotmail": "hotmail", "outlook": "outlook", "yahoo": "yahoo", "icloud": "icloud", "protonmail": "protonmail",
    "proton": "proton", "freenet": "freenet", "ukr": "ukr", "live": "live", "aol": "aol",
}  # fmt: skip
_TLDS = frozenset(
    {
        "de", "com", "net", "org", "eu", "at", "ch", "uk", "co", "io", "ai", "info", "biz", "ua", "fr", "it",
        "es", "nl", "pl", "be", "dk", "se", "no", "fi", "cz", "us", "ca", "au", "ie", "lu", "li", "me", "tv",
        "app", "dev", "online", "shop", "berlin", "hamburg", "koeln", "bayern", "digital", "tech", "cloud",
        "email", "agency", "gmbh", "edu", "gov", "mil",
    }
)  # fmt: skip
_UMLAUTS = {"ä": ("ae", "a"), "ö": ("oe", "o"), "ü": ("ue", "u")}
_MAX_OPTIONS = 4
_MAX_JOINED_WORDS = 3

# ASCII: with IGNORECASE alone, [a-z] also matches "ſ" and "ı", which a read-back says as S and I.
_ADDRESS_RE = re.compile(
    r"[a-z0-9_+-]+(?:\.[a-z0-9_+-]+)*@(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}", re.ASCII | re.IGNORECASE
)
# Anything written like an address, other letters included: matching only the
# ASCII end of "müller@web.de" would find a different address. It starts with a
# letter, digit or "_", so quotes and Markdown around an address are not part of it.
# The length limit (an address allows 64) keeps long text without an "@" fast.
_WRITTEN_RE = re.compile(r"\w[\w.!#$%&'*+/=?^`{|}~-]{0,63}@[\w.-]+\.[^\W\d_]{2,}")
_TOKEN_RE = re.compile(r"[^\W_]+(?:['’][^\W\d_]+)?|[@._+,;:!?-]")

# Replies to a read-back or a question.
_NO_WORDS = "nein|nee|no|kein|keine|ні"
# A no only as the first word: "Richtig, ne?" is a yes.
_OPENING_NO = r"^\W*(?:ne|нет|неправда)\b"
_DECLINE_RE = re.compile(rf"{_OPENING_NO}|\b(?:{_NO_WORDS}|nicht nötig|not needed|не треба)\b", re.IGNORECASE)
_OPENING_NO_RE = re.compile(_OPENING_NO, re.IGNORECASE)
# "Ja, kein Problem, M A X …", "Nee, warte, …": no refusal, and no part of an
# address (unless "at" or "dot" follows).
_NO_PROBLEM_RE = re.compile(
    r"\b(?:(?:(?:das ist|that's|alles klar|of course)\W+)?(?:(?:no|kein) problem|no worries|keine ursache|без проблем)|"
    r"(?:nein|nee|ne|no|ні)\W+(?:warte|warten sie|moment|wait|зачекайте))\b"
    r"[\s,.;:!-]*+(?!@|(?:at|ät|dot|punkt)\b)",
    re.IGNORECASE,
)
_UK_YES_RE = re.compile(r"\b(?:так|правильно|вірно|саме так)\b", re.IGNORECASE)
_UK_NO_RE = re.compile(r"\b(?:ні|не|неправильно|невірно)\b", re.IGNORECASE)
_BUT_RE = re.compile(
    rf"\b(?:{_NO_WORDS}|aber|but|mit|with|without|ohne|nur|only|just|except|außer|instead|statt|sondern|not|nicht|"
    r"almost|fast|nearly|wie|change|ändern|fehlt|missing|але|тільки|без|замість)\b",
    re.IGNORECASE,
)
# Written with a dot or a hyphen, these would look like dictated letters.
_OKAY_RE = re.compile(r"\bo\.\s?k\b\.?", re.IGNORECASE)
_MURMUR_RE = re.compile(r"\b(?:u[hm]-hu[hm]|a-ha|m+-?hm+|wie bitte)\b", re.IGNORECASE)
_WITH_E_RE = {
    v: re.compile(rf"\b{v}\s?e\b|\b(?:mit|with)(?: an?| einem)? e\b|\b{v} (?:und|and) e\b", re.IGNORECASE)
    for v in "aou"
}
_WITHOUT_E_RE = re.compile(
    r"\b(?:ohne|without)(?: an?)? e\b|\b(?:nur|just|only|einfach|einfaches|normales|plain|simple)"
    r"(?: mit| with)?(?: an?| einem)? [aou]\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SpokenEmail:
    """What was heard. ``complete`` means it has a local part and a domain."""

    address: str = ""  # best reading; "" while incomplete or when it cannot be written in an address
    options: tuple[str, ...] = ()  # the possible readings when not certain
    complete: bool = False
    certain: bool = False
    so_far: str = ""  # a partial address, for a "go on"
    raw: str = ""  # with umlauts still in, when they are the only doubt

    @property
    def only_umlauts(self) -> bool:
        return bool(self.raw)


@dataclass(frozen=True)
class _Atom:
    kind: str  # at | sep | letters | word | pause
    text: str
    other: str = ""  # letters: what it may be instead ("B wie Paula")


def is_valid_address(address: str) -> bool:
    return len(address) <= 254 and _ADDRESS_RE.fullmatch(address) is not None


def extract_addresses(text: object) -> list[str]:
    """Every written address in ``text``, lower-cased, in order, once each."""
    return list(dict.fromkeys(_written(m) for m in _WRITTEN_RE.finditer(str(text or ""))))


def replace_addresses(text: str, replace: Callable[[str, str], str]) -> str:
    """``text`` with every written address replaced by ``replace(address, as written)``.
    Finds exactly what ``extract_addresses`` finds."""
    return _WRITTEN_RE.sub(lambda m: replace(_written(m), m.group(0)), text)


def _written(match: re.Match[str]) -> str:
    return match.group(0).lower()


# ── Tokens ───────────────────────────────────────────────────────────


def _tokens(text: str) -> list[str]:
    """Lower-cased words and symbols. A "." or "-" counts as said only when it
    is glued to both sides ("john.smith"); else it is punctuation (",")."""
    text = unicodedata.normalize("NFC", str(text or "")).lower().replace("’", "'").replace("ex-ray", "xray")
    text = re.sub(r"\be-mail-?", "email ", text).replace("x-ray", "xray")
    matches = list(_TOKEN_RE.finditer(text))
    out: list[str] = []
    for i, match in enumerate(matches):
        tok = match.group(0)
        if tok in ".-":
            glued = (
                match.start() > 0
                and match.end() < len(text)
                and not (text[match.start() - 1].isspace() or text[match.end()].isspace())
            )
            around = [matches[j].group(0) for j in (i - 1, i + 1) if 0 <= j < len(matches)]
            # "M-A-X" and "doppel-l" are pauses, "t-online" is a hyphen.
            spelled = (
                tok == "-"
                and len(around) == 2
                and (all(len(a) == 1 for a in around) or around[0] in _DOUBLERS | _CASE_WORDS)
            )
            tok = tok if glued and not spelled else ","
        elif tok in ",;:!?":
            tok = ","
        out.append(tok)
    return out


def _merge_pairs(tokens: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(tokens):
        pair = _PAIRS.get((tokens[i], tokens[i + 1])) if i + 1 < len(tokens) else None
        out.append(pair or tokens[i])
        i += 2 if pair else 1
    return out


def _number(tokens: list[str], i: int) -> tuple[str, int]:
    """Digits said at ``i`` and how many tokens they took; ("", 0) for none."""
    tok = tokens[i]
    if tok in _DIGITS:
        return _DIGITS[tok], 1
    if tok in _TEENS:
        return str(_TEENS[tok]), 1
    if tok in _DE_TENS:
        return str(_DE_TENS[tok]), 1
    if tok in _EN_TENS:
        unit = DIGIT_WORDS["en"].get(tokens[i + 1], "") if i + 1 < len(tokens) else ""
        if unit and unit != "0":
            return str(_EN_TENS[tok] + int(unit)), 2
        return str(_EN_TENS[tok]), 1
    compound = _DE_COMPOUND_RE.fullmatch(tok)
    if compound:
        unit = "1" if compound[1] == "ein" else _DIGITS[compound[1]]
        return str(_DE_TENS[compound[2]] + int(unit)), 1
    return "", 0


def _letter(token: str) -> str:
    if len(token) == 1 and token.isalpha():
        return token
    return _LETTER_NAMES.get(token, "")


def _atoms(text: str) -> list[_Atom]:
    tokens = _merge_pairs(_tokens(_NO_PROBLEM_RE.sub(" , ", text)))
    atoms: list[_Atom] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        following = tokens[i + 1] if i + 1 < len(tokens) else ""
        if tok in _CASE_WORDS and _letter(following):
            i += 1
            continue
        if tok in _DOUBLERS and following == ",":
            following, i = (tokens[i + 2] if i + 2 < len(tokens) else ""), i + 1
        if tok in _DOUBLERS and (_letter(following) or following in _DIGITS):
            atoms.append(_Atom("letters", (_letter(following) or _DIGITS[following]) * 2))
            i += 2
            continue
        letter = _letter(tok)
        if letter:
            # "M wie Martha" / "M as in Mike"
            skip = 2 if following in _EXAMPLE_WORDS else 3 if tokens[i + 1 : i + 3] == ["as", "in"] else 0
            example = tokens[i + skip] if skip and i + skip < len(tokens) else ""
            if len(example) > 1:
                same = _plain(example[0]) == _plain(letter)
                atoms.append(_Atom("letters", letter, "" if same else _plain(example[0])))
                i += skip + 1
                continue
            atoms.append(_Atom("letters", letter))
            i += 1
            continue
        digits, used = _number(tokens, i)
        if used:
            atoms.append(_Atom("letters", digits))
            i += used
            continue
        if tok in _SYMBOL_WORDS:
            symbol = _SYMBOL_WORDS[tok]
            atoms.append(_Atom("at" if symbol == "@" else "sep", symbol))
        elif tok == ",":
            atoms.append(_Atom("pause", ","))
        elif tok.isdigit():
            atoms.append(_Atom("letters", tok))
        else:
            atoms.append(_Atom("word", tok))
        i += 1
    return atoms


def _plain(text: str) -> str:
    """Without accents; umlauts and ß stay out of it only as a last resort."""
    return "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))


# ── Segments: what was said between two symbols ──────────────────────


@dataclass(frozen=True)
class _Reading:
    """The possible texts of one segment, best first."""

    texts: tuple[str, ...]

    @property
    def certain(self) -> bool:
        return len(self.texts) == 1


def _unique(texts: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(t for t in texts if t))


def _spelling_runs(atoms: list[_Atom], spelling: bool) -> tuple[list[_Atom], list[_Atom] | None]:
    """Spelling words as letters: (best reading, the other one when in doubt)."""
    letters: list[_Atom] = []
    doubt = False
    for is_run, group in itertools.groupby(
        atoms, key=lambda a: a.kind == "letters" or (a.kind == "word" and a.text in _ALPHABET)
    ):
        run = list(group)
        words = sum(a.kind == "word" for a in run)
        if not is_run or not words:
            letters += run
            continue
        as_letters = [_Atom("letters", _ALPHABET[a.text]) if a.kind == "word" else a for a in run]
        if words >= _SURE_ALPHABET_RUN:
            letters += as_letters
        elif len(run) == 1 and not spelling:
            letters += run
        else:
            doubt = True
            letters += as_letters
    return (letters, atoms) if doubt else (letters, None)


def _join(atoms: list[_Atom]) -> list[str]:
    """Readings of a run of letters and words with nothing said between them."""
    words = [a.text for a in atoms if a.kind == "word"]
    if not words:
        base = "".join(a.text for a in atoms)
        others = [
            "".join(b.other if i == j else b.text for j, b in enumerate(atoms)) for i, a in enumerate(atoms) if a.other
        ]
        return [base, *others]
    joined = "".join(a.text for a in atoms)
    if len(words) == 1:
        at = next(i for i, a in enumerate(atoms) if a.kind == "word")
        before = "".join(a.text for a in atoms[:at])
        after = "".join(a.text for a in atoms[at + 1 :])
        if not after or after.isdigit():  # "j smith", "john two three"
            return [joined]
        if after == words[0] and not before:  # "Schmidt, S C H M I D T"
            return [after]
        return [after, joined] if len(after) > 2 else [joined, words[0]]
    after = "".join(a.text for a in atoms[max(i for i, a in enumerate(atoms) if a.kind == "word") + 1 :])
    spelled = after if len(after) > 2 else ""
    if len(words) > _MAX_JOINED_WORDS:
        return [spelled or words[-1], ""]
    if spelled:
        return [spelled, joined]
    return [joined, ".".join(a.text for a in atoms), atoms[-1].text]


def _read(atoms: list[_Atom], spelling: bool) -> _Reading:
    atoms = [a for a in atoms if a.kind != "pause"]
    best, other = _spelling_runs(atoms, spelling)
    texts = _join(best)
    if other is not None:
        texts += _join(other)
    unique = _unique(texts)
    # A cut-off reading ("" above) is a doubt even with one option left.
    return _Reading((*unique, unique[0]) if "" in texts and len(unique) == 1 else unique)


def _trim_lead(atoms: list[_Atom]) -> tuple[list[_Atom], bool]:
    """The part of the first segment that is the address, and whether what was
    cut off leaves a doubt ("rock und roll")."""
    for i in range(len(atoms) - 2, -1, -1):
        if atoms[i].kind == "word" and atoms[i].text in _LEAD_INS and any(a.kind != "pause" for a in atoms[i + 1 :]):
            atoms = atoms[i + 1 :]
            break
    while atoms and (atoms[0].kind == "pause" or (atoms[0].kind == "word" and atoms[0].text in _FILLERS)):
        if not any(a.kind in ("word", "letters") for a in atoms[1:]):
            break
        atoms = atoms[1:]
    doubt = any(a.kind == "word" and a.text in _FILLERS for a in atoms[1:])
    return atoms, doubt


def _segments(atoms: list[_Atom]) -> list[list[_Atom]]:
    """Split at separators: [segment, separator, segment, …]."""
    out: list[list[_Atom]] = [[]]
    for atom in atoms:
        if atom.kind == "sep":
            out += [[atom], []]
        else:
            out[-1].append(atom)
    return out


def _combine(parts: list[_Reading]) -> _Reading:
    combos = itertools.islice(itertools.product(*(p.texts for p in parts)), 32)
    texts = ["".join(c) for c in combos]
    if len(texts) == 1:
        return _Reading((texts[0],))
    unique = _unique(texts)
    return _Reading((*unique, unique[0]) if len(unique) == 1 else unique)


def _local(atoms: list[_Atom], spelling: bool) -> _Reading | None:
    segments = _segments(atoms)
    segments[0], doubt = _trim_lead(segments[0])
    parts: list[_Reading] = []
    for i, segment in enumerate(segments):
        if i % 2:
            parts.append(_Reading((segment[0].text,)))
            continue
        content = [a for a in segment if a.kind != "pause"]
        if not content:
            return None
        parts.append(_read(content, spelling))
    reading = _combine(parts)
    return _Reading((*reading.texts, reading.texts[0])) if doubt else reading


def _domain_label(atoms: list[_Atom], spelling: bool) -> _Reading:
    joined = "".join(a.text for a in atoms if a.kind != "pause")
    if joined in _PROVIDERS:
        return _Reading((_PROVIDERS[joined],))
    reading = _read(atoms, spelling)
    words = [a for a in atoms if a.kind == "word"]
    if len(words) > 1 and len(reading.texts) > 1:  # in a domain, a missing dot is no option
        dashed = "-".join(a.text for a in atoms if a.kind != "pause")
        return _Reading(_unique([joined, dashed, *(t for t in reading.texts if "." not in t and t != words[-1].text)]))
    return reading


def _tld(atoms: list[_Atom]) -> tuple[_Reading, int] | None:
    """The ending at the start of ``atoms`` and how many atoms it took."""
    start = next((i for i, a in enumerate(atoms) if a.kind != "pause"), None)
    if start is None:
        return None
    first = atoms[start]
    # "at" is also Austria's ending: "praxis punkt at".
    if first.kind == "at":
        return _Reading(("at",)), start + 1
    if first.kind == "word":
        if first.text in _TLDS:
            return _Reading((first.text,)), start + 1
        if first.text in _ALPHABET:
            run = list(itertools.takewhile(lambda a: a.kind == "word" and a.text in _ALPHABET, atoms[start:]))
            spelled = "".join(_ALPHABET[a.text] for a in run)
            if spelled in _TLDS:
                return _Reading((spelled,)), start + len(run)
        if first.text.isascii() and first.text.isalpha():
            return _Reading((first.text, first.text)), start + 1  # unknown ending: a doubt
        return None
    if first.kind != "letters":
        return None
    spelled, best, end = "", "", start
    for i in range(start, len(atoms)):
        if atoms[i].kind == "pause":
            continue
        if atoms[i].kind != "letters" or not atoms[i].text.isalpha():
            break
        spelled += atoms[i].text
        if spelled in _TLDS:
            best, end = spelled, i + 1
    return (_Reading((best,)), end) if best else None


def _domain(atoms: list[_Atom], spelling: bool) -> _Reading | None:
    """The domain at the start of ``atoms``; None while it has no ending."""
    parts: list[_Reading] = []
    found: _Reading | None = None
    i = 0
    while i < len(atoms):
        end = next((j for j in range(i, len(atoms)) if atoms[j].kind in ("sep", "at")), len(atoms))
        after_dot = bool(parts) and parts[-1].texts == (".",)
        if after_dot:
            tld = _tld(atoms[i:])
            if tld is not None:
                reading, used = tld
                rest = next((a for a in atoms[i + used :] if a.kind != "pause"), None)
                if rest is None or rest.kind != "sep" or rest.text not in ".-":
                    return _combine([*parts, reading])
                found = _combine([*parts, reading])
        label = [a for a in atoms[i:end] if a.kind != "pause"]
        if not label or sum(a.kind == "word" for a in label) > _MAX_JOINED_WORDS:
            return found
        if end >= len(atoms) or atoms[end].kind != "sep" or atoms[end].text not in ".-":
            return found
        parts += [_domain_label(label, spelling), _Reading((atoms[end].text,))]
        i = end + 1
    return found


# ── Addresses ────────────────────────────────────────────────────────


def _ascii_forms(text: str) -> list[str]:
    """``text`` as an address can carry it, every umlaut choice; [] if it cannot."""
    text = text.replace("ß", "ss").replace("'", "")
    choices = [_UMLAUTS.get(c, (c if c.isascii() else _plain(c),)) for c in text]
    forms = ["".join(c) for c in itertools.islice(itertools.product(*choices), 16)]
    # ue everywhere, then u everywhere, then the mixes
    forms = list(dict.fromkeys([forms[0], forms[-1], *forms]))
    return [f for f in forms if is_valid_address(f)]


def _finish(local: _Reading, domain: _Reading) -> SpokenEmail:
    heard = _combine([local, _Reading(("@",)), domain])
    forms = [form for text in heard.texts for form in _ascii_forms(text)]
    options = tuple(dict.fromkeys(forms))
    if not options:
        return SpokenEmail(complete=True)
    if heard.certain and len(options) == 1:
        # A dropped accent or apostrophe ("josé", "o'neil") is a doubt.
        certain = heard.texts[0].replace("ß", "ss") == options[0]
        return SpokenEmail(address=options[0], options=options, complete=True, certain=certain)
    umlauts_only = heard.certain and any(c in heard.texts[0] for c in _UMLAUTS)
    return SpokenEmail(
        address=options[0],
        options=options[:_MAX_OPTIONS],
        complete=True,
        raw=heard.texts[0] if umlauts_only else "",
    )


def _is_spelling(atoms: list[_Atom], text: str) -> bool:
    """Whether the caller uses a spelling alphabet anywhere in this utterance."""
    run = 0
    for atom in atoms:
        run = run + 1 if atom.kind == "word" and atom.text in _ALPHABET else 0
        if run >= _SURE_ALPHABET_RUN:
            return True
    return bool(re.search(r"\b\w (?:wie|as in) \w{2,}", text.lower()))


def parse(text: str) -> SpokenEmail | None:
    """The address said in ``text``; None when there is none, not even part of one."""
    atoms = _atoms(text)
    spelling = _is_spelling(atoms, text)
    ats = [i for i, a in enumerate(atoms) if a.kind == "at"]
    for pos, i in enumerate(ats):
        domain = _domain(atoms[i + 1 :], spelling)
        if domain is None or _is_preposition(atoms, ats[pos:], spelling):
            continue
        before = atoms[(ats[pos - 1] + 1 if pos else 0) : i]
        local = _local(before, spelling)
        if local is not None:
            return _finish(local, domain)
        if pos == 0:
            return SpokenEmail(so_far=_so_far(atoms[i:]))
    return _partial(atoms)


def _is_preposition(atoms: list[_Atom], ats: list[int], spelling: bool) -> bool:
    """ "Email me at t dot jones at bigco dot com": the first "at" is no symbol."""
    if len(ats) < 2:
        return False
    between = atoms[ats[0] + 1 : ats[1]]
    words = sum(a.kind == "word" for a in between)
    return words <= sum(a.kind == "sep" for a in between) + 1 and _domain(atoms[ats[1] + 1 :], spelling) is not None


def _partial(atoms: list[_Atom]) -> SpokenEmail | None:
    """Part of an address: some spelling, a symbol, or an "@ provider"."""
    spoken = [a for a in atoms if a.kind != "pause" and not (a.kind == "word" and a.text in _FILLERS)]
    words = sum(a.kind == "word" and a.text not in _ALPHABET for a in spoken)
    marks = sum(a.kind in ("sep", "at") for a in spoken)
    spelled = sum(a.kind == "letters" or (a.kind == "word" and a.text in _ALPHABET) for a in spoken)
    if words and not marks:  # "okay, I see" is no spelling
        spelled -= sum(a.text in ("a", "i") for a in spoken)
    if not spoken or words > marks + 1 or (marks == 0 and spelled < 1):
        return None
    return SpokenEmail(so_far=_so_far(spoken))


def _so_far(atoms: list[_Atom]) -> str:
    return "".join(a.text for a in atoms if a.kind != "pause")


def names_provider(text: str) -> bool:
    """ "… at gmail": an address in the making even without its ending."""
    atoms = [a for a in _atoms(text) if a.kind != "pause"]
    return any(
        a.kind == "at" and "".join(b.text for b in atoms[i + 1 : i + 1 + n]) in _PROVIDERS
        for i, a in enumerate(atoms)
        for n in (1, 2)
        if i + 1 < len(atoms)
    )


def is_filler(text: str) -> bool:
    return all(a.kind == "pause" or a.text in _FILLERS for a in _atoms(text))


# ── Replies to a read-back or a question ─────────────────────────────


def is_clean_yes(text: str) -> bool:
    """A yes with nothing in it that could correct the address. "Ja, aber mit
    ue" is a yes to ``parse_confirmation`` and a correction here."""
    text = _OKAY_RE.sub("okay", text)
    status = parse_confirmation(text)
    if status != ConfirmationStatus.CONFIRMED and not (_UK_YES_RE.search(text) and not _UK_NO_RE.search(text)):
        return False
    if _BUT_RE.search(text):
        return False
    return not any(a.kind in ("letters", "sep") for a in _atoms(re.sub(r"\b[ai]\b", " ", text.lower())))


def is_unclear(text: str) -> bool:
    """Neither a yes, a no, nor a correction ("Mhm", "Wie bitte?"): worth asking once more."""
    text = _MURMUR_RE.sub(" ", _OKAY_RE.sub("okay", text))
    return (
        parse_confirmation(text) == ConfirmationStatus.UNCLEAR
        and not _UK_NO_RE.search(text)
        and not _OPENING_NO_RE.search(text)
        and not _BUT_RE.search(text)
        and parse(text) is None
    )


def declines(text: str) -> bool:
    """Whether there is a no in the answer to "would you like to give an address?".
    It may still hold an address ("no, it is x@y.de")."""
    return _DECLINE_RE.search(_NO_PROBLEM_RE.sub(" , ", text)) is not None


def resolve_umlauts(raw: str, text: str) -> str:
    """``raw`` (an address with umlauts) as the caller's reply wants it written; "" when it does not say."""
    with_e = any(p.search(text) for p in _WITH_E_RE.values()) or bool(
        re.search(r"\b(?:erste\w*|first)\b", text.lower())
    )
    without_e = bool(_WITHOUT_E_RE.search(text)) or bool(re.search(r"\b(?:zweite\w*|second)\b", text.lower()))
    if not with_e and not without_e:
        bare = re.fullmatch(r"(?:ein |an? |mit |with )?([aou])[.!]?", text.strip().lower())
        without_e = bare is not None
    if with_e == without_e:
        return ""
    forms = _ascii_forms(raw)
    return (forms[0] if with_e else forms[1]) if len(forms) > 1 else ""


def correct_umlaut(address: str, text: str) -> str:
    """``address`` with the one vowel the caller wants as ae/oe/ue changed; "" when that is not clear."""
    local, _, domain = address.partition("@")
    for vowel, pattern in _WITH_E_RE.items():
        if re.search(rf"\b{vowel}\s?e\b", text, re.IGNORECASE) and pattern.search(text):
            spots = list(re.finditer(rf"{vowel}(?!e)", local))
            if len(spots) == 1:
                return f"{local[: spots[0].end()]}e{local[spots[0].end() :]}@{domain}"
    return ""


def choose_option(options: tuple[str, ...], text: str) -> str:
    """The option a short answer picks ("john dot smith", "zusammen geschrieben"); "" when unclear."""
    atoms = _atoms(text)
    if not any(a.kind == "at" for a in atoms):
        local = _local(atoms, _is_spelling(atoms, text)) if atoms else None
        if local is not None and local.certain:
            picked = [o for o in options if o.partition("@")[0] == local.texts[0]]
            if len(picked) == 1:
                return picked[0]
    lowered = text.lower()
    dotted = [o for o in options if "." in o.partition("@")[0]]
    if re.search(r"\b(?:mit|with)(?: a| einem)? (?:punkt|dot)\b", lowered) and len(dotted) == 1:
        return dotted[0]
    joined = [o for o in options if o not in dotted]
    one_word = re.search(r"\b(?:zusammen|zusammengeschrieben|ein wort|one word|together)\b", lowered)
    return max(joined, key=len) if one_word and joined else ""


# ── Saying an address ────────────────────────────────────────────────


def spell_email(email: str, language: str = "de") -> str:
    """'a.b@c.de' → 'A Punkt B at C Punkt D E'."""
    names = _SYMBOL_NAMES.get(str(language or "de")[:2], _SYMBOL_NAMES["en"])
    return " ".join(names[ch][0] if ch in names else ch.upper() for ch in email)


__all__ = [
    "DIGIT_WORDS",
    "SpokenEmail",
    "choose_option",
    "correct_umlaut",
    "declines",
    "extract_addresses",
    "is_clean_yes",
    "is_filler",
    "is_unclear",
    "is_valid_address",
    "names_provider",
    "parse",
    "replace_addresses",
    "resolve_umlauts",
    "spell_email",
]
