"""A caption text turned into the internal turn format, or refused with a fixed code.

In this order, before the text leaves the reader:
0. a raw text over `RAW_FACTOR` times the converted limit is refused (`captions_too_long`); the
   text is cleaned as the labels are (`roles.clean`: NFKC, format characters removed);
1. the format (`vtt.text_format`): `plain` (every line a turn line with a role label) passes,
   `unknown` is refused; a WebVTT text is parsed into cues (`vtt.parse`), its display labels kept
   in memory only;
2. the name forms of every label, whatever its role (a device, another script, unmatched): each
   word of 3+ letters (accents folded too; a word joined in camel case or to digits also in its
   parts) that is not a common word, a device, brand, room or generic word or a private keep word;
   such a word too, of any label, but only where written with a capital ("June" or "Sony" the
   speaker, not "in june" or "my sony phone"); never a few role and platform words ("Guest",
   "Zoom", "iPhone": `NEVER_SCRUBBED`);
   two-letter words only with their exact capitals (and not a common English word); the label's
   words as one phrase; for an email label, the words of its local part. A bracketed part of a
   label ("(she/her)") gives no form. The capitalised words before the colon of an "X: text" line
   not taken as a label are forms too. A form or a spoken word holding the replacement character
   U+FFFD matches the name with that character missing or replaced by any one or two letters;
3. the roles (`roles.decide`, given each label's share of the labelled characters of the same
   segments); unlabelled speech over 20% of the characters refuses the call;
4. the speech is scrubbed of every form, staff labels' forms to [PA_NAME] and all others to [NAME]
   (the masker's placeholders). The forms of every label on the confirmed staff list are scrubbed
   to [PA_NAME] in every call, spoken or not (they count apart from the bound on forms). Matching
   is case-insensitive and bounded by letters, so "Asha's", "(Asha)" and "Asha_" lose the name;
5. cues are merged into turns: `Speaker <role> [H:MM:SS.mmm]: text`, consecutive cues of one
   speaker joined by one space; a turn closes when the speaker changes, when it spans 60 seconds
   or when it reaches 1,000 characters. Unlabelled cues become `Speaker Unknown` lines;
6. two self-checks, either refusing the call (`captions_name_left`): the whole output searched for
   every form with the scrub's own matching; and an independent, simpler pass (`_left`): every
   line must start with a role label of the closed vocabulary, and no whitespace-separated chunk of
   the speech, stripped to its letters, may be a label word of 4+ letters or hold a label's letters
   run together. A converted text over the limit is refused (`captions_too_long`). More speakers,
   name forms or broken words than a real call has refuse the call (`captions_malformed`).

`convert` never raises: any exception becomes `captions_error` with only its type kept. A refused
result has no text. `ConvertStats` holds counts and codes only. With `detail=True` (the check
command only) a result that reached the roles also carries `CallDetail`: the speakers as the roles
saw them and the label words the name census looks for, in memory only and never in its repr.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace

from hub_worker.captions import roles as roles_mod
from hub_worker.captions.roles import CallPeople, Roster
from hub_worker.captions.vtt import DISCOURSE, Segment, parse, text_format
from hub_worker.masking import STOP

EMPTY = "captions_empty"
BROKEN = "captions_broken"
UNKNOWN_FORMAT = "captions_unknown_format"
UNLABELLED = "captions_unlabelled"
NAME_LEFT = "captions_name_left"
TOO_LONG = "captions_too_long"
ERROR = "captions_error"
OFF = "captions_off"
MALFORMED = "captions_malformed"  # more forms or broken words than a real call has
REFUSALS = (
    EMPTY, BROKEN, UNKNOWN_FORMAT, UNLABELLED,
    roles_mod.REFUSE_ADVISOR_NOT_FOUND, roles_mod.REFUSE_ADVISOR_AMBIGUOUS, roles_mod.REFUSE_ADVISOR_WEAK,
    roles_mod.REFUSE_LEAD_NOT_FOUND, roles_mod.REFUSE_LEAD_AMBIGUOUS, roles_mod.REFUSE_SINGLE_SPEAKER,
    NAME_LEFT, TOO_LONG, MALFORMED, ERROR, OFF,
)  # fmt: skip

TURN_MAX_S = 60.0
TURN_MAX_CHARS = 1000
UNLABELLED_MAX_SHARE = 0.2
UNKNOWN = "Unknown"

# two-letter words never scrubbed as a name
COMMON_TWO = frozenset(
    (
        "am", "an", "as", "at", "be", "by", "do", "go", "he", "hi", "if", "in", "is", "it", "me", "my",
        "no", "of", "oh", "ok", "on", "or", "so", "to", "up", "us", "we", "ya", "ye", "yo", "ah", "eh",
        "ha", "hm", "mm", "uh", "um", "id", "tv", "pm", "ai", "ml", "hr", "ui", "ux", "qa", "ca",
    )
)  # fmt: skip
_LETTER = r"[^\W\d_]"
_FFFD = "�"
# a combining mark left after NFC (a vowel sign in many scripts) is read as this letter, in the
# forms and the text alike, so a name of letters and marks stays one word
_MARK_AS = "ʰ"
_WILD = rf"(?:{_LETTER}|�){{0,2}}"
_BOUND_L = rf"(?<!{_LETTER})(?<!�)"
_BOUND_R = rf"(?!{_LETTER})(?!�)"
_WORDS = re.compile(rf"(?:{_LETTER}|�)+")
_EMAIL = re.compile(r"^\s*([^@\s]{1,100})@[^@\s]{1,100}\.[^@\s]{1,50}\s*$")
_ROLE_LINE = re.compile(
    r"^Speaker (?:Sales Rep - \d{1,2}|Prospect - 1|Unknown) \[\d{1,4}:\d{2}:\d{2}\.\d{3}\]: "
)
# bounds that only a malformed file reaches: a raw text over RAW_FACTOR times the converted limit,
# more speakers, name forms or distinct words with a replacement character than a real call has
RAW_FACTOR = 4
MAX_SPEAKERS = 30
MAX_FORMS = 600
MAX_BROKEN_WORDS = 300


@dataclass(frozen=True)
class ConvertStats:
    """Counts and codes of one conversion; never a name, a label or text."""

    fmt: str  # vtt | plain | unknown | empty | error
    code: str | None = None
    speakers: int = 0
    turns: int = 0
    names_scrubbed: int = 0
    chars_in: int = 0
    chars_out: int = 0
    unlabelled_share: float = 0.0
    owner_fallback: bool = False
    weak_advisor: bool = False
    staff: int = 0  # speakers taken for more staff
    bad_timing: int = 0
    error: str | None = None  # the exception type of a `captions_error`
    listed_staff: int = 0  # speakers on the confirmed staff list, besides the advisor side
    listed_advisor: bool = False  # a listed person stood in for the absent advisor


@dataclass(frozen=True)
class CallDetail:
    """What the check command reads of one call besides the counts (memory only): its speakers,
    and the label words of 3+ letters the scrub treats as name forms (`capital` ones only where
    written with a capital)."""

    speakers: tuple[roles_mod.Seen, ...] = field(repr=False)
    words: frozenset[str] = field(repr=False)
    capital: frozenset[str] = field(repr=False)
    advisor: int | None = None  # the call's advisor (a person id)


@dataclass(frozen=True)
class Converted:
    text: str = field(repr=False)  # "" when refused
    refused: str | None
    stats: ConvertStats
    detail: CallDetail | None = field(default=None, repr=False, compare=False)


def _fold_char(c: str) -> str:
    """One character without its accent, one for one (so spans line up with the original)."""
    if c == _FFFD or c.isascii():
        return c
    if unicodedata.category(c).startswith("M"):
        return _MARK_AS
    d = unicodedata.normalize("NFD", c)
    base = "".join(x for x in d if not unicodedata.combining(x))
    return base if len(base) == 1 else c


def _folded(text: str) -> str:
    return "".join(_fold_char(c) for c in text)


def _piece(form: str, *, capital: bool = False) -> str:
    out = []
    for i, c in enumerate(form):
        if c == _FFFD:
            out.append(_WILD)
        elif c == " ":
            out.append(r"[\s.\-_]+")
        elif capital and i == 0:
            out.append(re.escape(c.upper()))
        else:
            out.append(re.escape(c))
    if capital:  # the first letter as a capital, the rest in any case
        return out[0] + "(?i:" + "".join(out[1:]) + ")"
    return "".join(out)


class _Malformed(Exception):
    """More forms or broken words than any real caption file has: refused, not scrubbed."""


@dataclass
class Forms:
    """The name forms of a call's labels (memory only) and the placeholder each takes:
    case-insensitive ones; two-letter ones with their exact capitals; and `capital` ones, common,
    month or device words of a label that counts as a person, scrubbed only when written with a
    capital ("June" the speaker, not "in june"). `check` and `check_capital` hold the label words
    of 4+ letters and `joined` each label's letters run together, for the independent self-check."""

    insensitive: dict[str, str] = field(default_factory=dict)  # form (folded, lower) -> placeholder
    exact: dict[str, str] = field(default_factory=dict)  # two-letter form, exact case -> placeholder
    capital: dict[str, str] = field(default_factory=dict)  # form (folded, lower) -> placeholder
    check: set[str] = field(default_factory=set)
    check_capital: set[str] = field(default_factory=set)
    joined: set[str] = field(default_factory=set)
    # the forms of the call's own labels, before the staff list's were added (the bound counts these)
    own: int | None = None
    # (table, form) of forms only the staff list gave: left out of the scrub's patterns for a text
    # in which they cannot match (`_Matcher`), which changes no result
    optional: set[tuple[str, str]] = field(default_factory=set)
    # when set, every add is recorded here as (table, form): the staff list's forms, built once
    log: list[tuple[str, str]] | None = None

    def add(self, form: str, placeholder: str, *, table: str = "insensitive") -> None:
        target: dict[str, str] = getattr(self, table)
        if self.log is not None:
            self.log.append((table, form))
        # a staff placeholder wins over [NAME] for a form two labels share
        if target.get(form) != "[PA_NAME]":
            target[form] = placeholder

    def __len__(self) -> int:
        return len(self.insensitive) + len(self.exact) + len(self.capital)


def _possible(form: str, present: frozenset[str]) -> bool:
    """Whether `form` can match anywhere in texts whose letter runs (lower case) are `present`: a
    form of plain ASCII letters matches only whole runs, word by word, so every one of its words
    must be a run there. Any other form is kept."""
    if not form.isascii() or _FFFD in form:
        return True
    return all(w.lower() in present for w in form.split(" "))


# letter runs every converted text may hold besides the speech's own: the role labels and the
# placeholders (the self-check scans the whole output)
_OUTPUT_RUNS = frozenset(("speaker", "sales", "rep", "prospect", "unknown", "name", "pa"))


def _present(texts: Iterable[str]) -> frozenset[str] | None:
    """The letter runs (lower case) of `texts` as the scrub sees them, with `_OUTPUT_RUNS`; None
    when a run is not plain ASCII even after folding (then no form is left out)."""
    seen: set[str] = set(_OUTPUT_RUNS)
    for text in texts:
        runs = _WORDS.findall(text)
        if not all(r.isascii() for r in runs):
            runs = _WORDS.findall(_folded(text))
            if not all(r.isascii() for r in runs):
                return None
        seen.update(r.lower() for r in runs)
    return frozenset(seen)


class _Matcher:
    """Finds the spans of every form in a text (the scrub; the self-check is `_left`). `present`:
    the letter runs of every text this matcher will scan (`_present`); a staff-list form that
    cannot match in them is left out of the patterns (an alternative that matches nowhere changes
    no match). None: every form is in."""

    def __init__(self, forms: Forms, present: frozenset[str] | None = None) -> None:
        if (len(forms) if forms.own is None else forms.own) > MAX_FORMS:
            raise _Malformed
        self.forms = forms
        skip = forms.optional if present is not None else set()
        # one pattern per placeholder and case rule; staff forms first, so a shared form is [PA_NAME]
        self._patterns: list[tuple[re.Pattern[str], str]] = []
        for placeholder in ("[PA_NAME]", "[NAME]"):
            for name, table, flags, capital in (
                ("insensitive", forms.insensitive, re.IGNORECASE, False), ("exact", forms.exact, 0, False),
                ("capital", forms.capital, 0, True),
            ):  # fmt: skip
                words = [
                    f
                    for f, p in table.items()
                    if p == placeholder and ((name, f) not in skip or _possible(f, present))  # type: ignore[arg-type]
                ]
                if not words:
                    continue
                alts = "|".join(_piece(f, capital=capital) for f in sorted(words, key=lambda f: (-len(f), f)))
                self._patterns.append((re.compile(rf"{_BOUND_L}(?:{alts}){_BOUND_R}", flags), placeholder))
        # forms of letters only, for spoken words holding the replacement character
        self._plain = [f for f in forms.insensitive if _FFFD not in f and " " not in f]
        self._broken_hits: dict[str, str | None] = {}  # a broken word -> its first form (any call)

    def spans(self, text: str) -> list[tuple[int, int, str]]:
        folded = _folded(text)
        found: list[tuple[int, int, str]] = []
        for pattern, placeholder in self._patterns:
            for m in pattern.finditer(folded):
                found.append((m.start(), m.end(), placeholder))
        if self._plain and _FFFD in folded:
            broken: set[str] = set()
            for m in _WORDS.finditer(folded):
                word = m.group(0)
                if _FFFD not in word or sum(c != _FFFD for c in word) < 2 or len(word) > 60:
                    continue
                if word not in broken:
                    if len(broken) >= MAX_BROKEN_WORDS:
                        raise _Malformed
                    broken.add(word)
                if word in self._broken_hits:
                    hit = self._broken_hits[word]
                else:
                    rx = re.compile(
                        "".join(_WILD if c == _FFFD else re.escape(c) for c in word), re.IGNORECASE
                    )
                    # a form it can match is as long as its letters, plus up to two per broken one
                    lo = sum(c != _FFFD for c in word)
                    hi = lo + 2 * word.count(_FFFD)
                    hit = next((f for f in self._plain if lo <= len(f) <= hi and rx.fullmatch(f)), None)
                    self._broken_hits[word] = hit
                if hit is not None:
                    found.append((m.start(), m.end(), self.forms.insensitive[hit]))
        found.sort(key=lambda s: (s[0], -s[1]))
        merged: list[tuple[int, int, str]] = []
        for a, b, p in found:
            if merged and a < merged[-1][1]:
                last = merged[-1]
                merged[-1] = (last[0], max(last[1], b), "[PA_NAME]" if "[PA_NAME]" in (p, last[2]) else p)
            else:
                merged.append((a, b, p))
        return merged

    def scrub(self, text: str) -> tuple[str, int]:
        spans = self.spans(text)
        if not spans:
            return text, 0
        parts: list[str] = []
        at = 0
        for a, b, p in spans:
            parts += [text[at:a], p]
            at = b
        parts.append(text[at:])
        return "".join(parts), len(spans)


_PLACEHOLDER_LETTERS = frozenset(("name", "names", "paname", "panames"))
_POSSESSIVE_END = re.compile(r"(?:['\u2019\u2018`\u00b4\u02bc]|\ufffd)s\W*$")
# first names that are everyday words: scrubbed only where written with a capital
VERB_NAMES = frozenset(("meet",))
# label words never scrubbed: role and meeting-platform words that are no one's name, and the
# words of the role labels themselves
NEVER_SCRUBBED = frozenset(
    (
        "guest", "host", "user", "speaker", "unknown", "participant", "admin", "zoom", "teams",
        "iphone", "ipad", "android", "phone", "mobile", "laptop", "room", "conference",
        "sales", "rep",
        "prospect",
    )
)  # fmt: skip


def _letters(chunk: str) -> str:
    """A chunk or a form reduced to its letters, folded (marks and the replacement character go)."""
    return "".join(c for c in roles_mod.fold(chunk.replace(_MARK_AS, "")) if c.isalpha())


def _left(out: str, forms: Forms) -> bool:
    """The independent self-check: every line starts with a role label of the closed vocabulary,
    and no whitespace-separated chunk of the speech, stripped to its letters, is a label word of 4+
    letters (with a possessive 's or not) or holds a label's letters run together. Simpler than
    the scrub on purpose, so a mistake in one is caught by the other."""
    words, capital = forms.check, forms.check_capital
    # the joined strings by their first six letters (each holds six or more): "is any of them in
    # these letters" becomes a look-up per position instead of a scan of every string
    by_head: dict[str, list[str]] = {}
    short: list[str] = []
    for j in forms.joined:
        (by_head.setdefault(j[:6], []) if len(j) >= 6 else short).append(j)

    def holds_joined(letters: str) -> bool:
        if any(j in letters for j in short):
            return True
        heads = (by_head.get(letters[i : i + 6], ()) for i in range(len(letters) - 5))
        return any(letters.startswith(j, i) for i, found in enumerate(heads) for j in found)

    for line in out.split("\n"):
        m = _ROLE_LINE.match(line)
        if m is None:
            return True
        for chunk in line[m.end() :].split():
            letters = _letters(chunk)
            if len(letters) < 4 or letters in _PLACEHOLDER_LETTERS:
                continue
            # a possessive ("Mira's", "Mira’s") also when the scrub missed it; a plural ("marks")
            # is a word of its own, never a name
            stem = letters[:-1] if _POSSESSIVE_END.search(chunk) else letters
            if letters in words or stem in words or holds_joined(letters):
                return True
            if (letters in capital or stem in capital) and next(c for c in chunk if c.isalpha()).isupper():
                return True
    return False


def _label_forms(label: str, keep: frozenset[str]) -> tuple[list[str], list[str], list[str]]:
    """(case-insensitive forms, capital-only forms, exact two-letter forms) of one display label;
    words joined in camel case or to digits give their parts as forms as well as the whole."""
    s = roles_mod.clean(label)[: roles_mod.LABEL_MAX]
    m = _EMAIL.match(s)
    if m is not None:
        s = re.sub(r"[._\-\d]+", " ", m.group(1))
    outer = roles_mod.BRACKETS.sub(" ", s)  # a bracketed part ("(she/her)", "(Acme)") is no name
    if any(c.isalpha() for c in outer):
        s = outer
    block = STOP | keep | roles_mod.NOT_PERSON | roles_mod.HONORIFICS | VERB_NAMES
    insensitive: list[str] = []
    capital: list[str] = []
    exact: list[str] = []
    kept: list[str] = []
    for piece in _WORDS.findall(_folded(s)):
        parts = roles_mod.split_joined(piece)
        for w in [piece, *parts] if len(parts) > 1 else [piece]:
            low = w.lower()
            if low in NEVER_SCRUBBED or roles_mod.fold(w) in NEVER_SCRUBBED:
                continue
            if low in block or roles_mod.fold(w) in block:
                # a device, brand, room, month or common word of any label is a name where it is
                # written with a capital ("Sony" the speaker, not "my sony phone")
                if len(w) >= 3:
                    capital.append(low)
                continue
            if len(w) >= 3 or (len(w) >= 2 and not w.isascii()):
                insensitive.append(low)
                if w is piece:
                    kept.append(low)
            elif len(w) == 2 and _FFFD not in w and low not in COMMON_TWO and w[0].isupper():
                exact.append(w)
    if len(kept) >= 2:
        insensitive.append(" ".join(kept))
    return insensitive, capital, exact


def _suspect_forms(prefix: str, keep: frozenset[str]) -> list[str]:
    """Capitalised words of an "X: text" prefix that was not taken as a speaker label."""
    block = STOP | keep | roles_mod.NOT_PERSON | DISCOURSE
    out = []
    for w in _WORDS.findall(_folded(roles_mod.clean(prefix))):
        low = w.lower()
        if len(w) >= 3 and w[0].isupper() and low not in block:
            out.append(low)
    return out


def _add_label(forms: Forms, label: str, placeholder: str, keep: frozenset[str]) -> None:
    """Every form of one label into `forms`, with its self-check words."""
    insensitive, capital, exact = _label_forms(label, keep)
    for f in insensitive:
        forms.add(f, placeholder)
        letters = _letters(f)
        if " " in f and len(letters) >= 6:
            forms.joined.add(letters)
        elif " " not in f and len(letters) >= 4:
            forms.check.add(letters)
    for f in capital:
        forms.add(f, placeholder, table="capital")
        if len(_letters(f)) >= 4:
            forms.check_capital.add(_letters(f))
    for f in exact:
        forms.add(f, placeholder, table="exact")


@dataclass(frozen=True)
class ListedForms:
    """The staff list's forms, built once per list and keep words (`listed_forms`): every add in
    order, and the self-check's words. Memory only."""

    adds: tuple[tuple[str, str], ...] = field(repr=False)
    check: frozenset[str] = field(repr=False)
    check_capital: frozenset[str] = field(repr=False)
    joined: frozenset[str] = field(repr=False)


def listed_forms(staff: roles_mod.StaffList, keep: frozenset[str] = frozenset()) -> ListedForms | None:
    """The staff list's forms, cached on the list (None when it holds no label)."""
    labels = staff.label_texts()
    if not labels:
        return None

    def build() -> ListedForms:
        forms = Forms(log=[])
        for label in labels:
            _add_label(forms, label, "[PA_NAME]", keep)
        return ListedForms(tuple(forms.log or ()), frozenset(forms.check), frozenset(forms.check_capital),
                           frozenset(forms.joined))  # fmt: skip

    return staff.memo(("forms", keep), build)


def name_forms(
    labels: Iterable[str],
    staff: Iterable[str] = (),
    keep: frozenset[str] = frozenset(),
    suspects: Iterable[str] = (),
    listed: Sequence[str] | ListedForms | None = (),
) -> Forms:
    """The forms of every label, whatever its kind; `staff` labels' forms become [PA_NAME], all
    others [NAME]. Device, brand, room, month and common words are forms written with a capital
    only; the words of `NEVER_SCRUBBED` are never forms. `listed`: the confirmed staff list's
    forms (`listed_forms`) or labels, whose forms become [PA_NAME] too, outside the bound on
    forms; the forms only the list gives are marked `optional`."""
    staff_set = set(staff)
    forms = Forms()
    for label in labels:
        _add_label(forms, label, "[PA_NAME]" if label in staff_set else "[NAME]", keep)
    for prefix in suspects:
        for f in _suspect_forms(prefix, keep):
            forms.add(f, "[NAME]")
    if isinstance(listed, ListedForms):
        forms.own = len(forms)
        for table, f in listed.adds:
            if f not in getattr(forms, table):
                forms.optional.add((table, f))
            forms.add(f, "[PA_NAME]", table=table)
        forms.check |= listed.check
        forms.check_capital |= listed.check_capital
        forms.joined |= listed.joined
    elif listed:
        forms.own = len(forms)
        for label in listed:
            _add_label(forms, label, "[PA_NAME]", keep)
    return forms


def census_fold(word: str) -> str:
    """A word as the names census compares it, in a label and in a text alike: character by
    character as the scrub folds it (an accented letter to its base letter, every mark, such as a
    vowel sign, to `_MARK_AS`), anything else that is not a letter dropped (a joiner, the
    replacement character), case-folded. So "José" is "jose", and a name in an Indian script keeps
    a letter for each of its vowel signs."""
    return "".join(c for c in map(_fold_char, word) if c.isalpha()).casefold()


def census_words(labels: Iterable[str], keep: frozenset[str] = frozenset()) -> tuple[set[str], set[str]]:
    """The label words of 3+ letters the scrub treats as name forms: (case-insensitive ones,
    capital-only ones), as `census_fold` gives them, without the words that are never scrubbed."""
    words: set[str] = set()
    capital: set[str] = set()
    for label in labels:
        insensitive, cap, _ = _label_forms(label, keep)
        words.update(w for f in insensitive if " " not in f and len(w := census_fold(f)) >= 3)
        capital.update(w for f in cap if len(w := census_fold(f)) >= 3)
    return words - NEVER_SCRUBBED, capital - NEVER_SCRUBBED - words


def stamp(seconds: float) -> str:
    ms = max(0, round(seconds * 1000))
    h, rest = divmod(ms, 3_600_000)
    m, rest = divmod(rest, 60_000)
    s, ms = divmod(rest, 1000)
    return f"{h}:{m:02d}:{s:02d}.{ms:03d}"


def _turns(segments: Sequence[Segment], role_of: dict[str, str]) -> list[str]:
    lines: list[str] = []
    role: str | None = None
    start = 0.0
    parts: list[str] = []
    size = 0

    def close() -> None:
        if role is not None and parts:
            lines.append(f"Speaker {role} [{stamp(start)}]: {' '.join(parts)}")

    for seg in segments:
        text = " ".join(seg.text.split())
        if not text:
            continue
        r = role_of[seg.label] if seg.label is not None else UNKNOWN
        if r != role or seg.start_s - start >= TURN_MAX_S or size >= TURN_MAX_CHARS:
            close()
            role, start, parts, size = r, seg.start_s, [], 0
        parts.append(text)
        size += len(text) + (1 if len(parts) > 1 else 0)
    close()
    return lines


def _refused(code: str, fmt: str, chars_in: int, **kw: object) -> Converted:
    return Converted("", code, ConvertStats(fmt, code, chars_in=chars_in, **kw))  # type: ignore[arg-type]


def convert(
    raw: str,
    people: CallPeople,
    roster: Roster,
    *,
    keep: frozenset[str] = frozenset(),
    max_chars: int = 150_000,
    detail: bool = False,
) -> Converted:
    """See the module text. Never raises."""
    try:
        return _convert(raw, people, roster, keep, max_chars, detail)
    except Exception as exc:  # the type only: a message could hold text of the call
        stats = ConvertStats("error", ERROR, chars_in=len(raw or ""), error=type(exc).__name__)
        return Converted("", ERROR, stats)


def _convert(
    raw: str, people: CallPeople, roster: Roster, keep: frozenset[str], max_chars: int, detail: bool = False
) -> Converted:
    chars_in = len(raw)
    if chars_in > RAW_FACTOR * max_chars:
        return _refused(TOO_LONG, "unknown", chars_in)
    # labels and speech cleaned alike: full-width letters folded, format characters removed
    raw = roles_mod.clean(raw)
    if not raw.strip():
        return _refused(EMPTY, "empty", chars_in)
    fmt = text_format(raw)
    if fmt == "plain":
        if len(raw) > max_chars:
            return _refused(TOO_LONG, fmt, chars_in)
        return Converted(raw, None, ConvertStats(fmt, chars_in=chars_in, chars_out=len(raw)))
    if fmt != "vtt":
        return _refused(UNKNOWN_FORMAT, fmt, chars_in)
    parsed = parse(raw)
    if parsed.timing_lines == 0:
        return _refused(BROKEN if parsed.content_lines else EMPTY, fmt, chars_in)
    if parsed.timed == 0:
        return _refused(BROKEN, fmt, chars_in, bad_timing=parsed.bad_timing)
    # composed characters (NFC), so an accent typed as a separate mark folds with its letter
    segments = [
        Segment(s.start_s, s.end_s, s.label, unicodedata.normalize("NFC", s.text))
        for s in parsed.segments
        if s.text.strip()
    ]
    if not segments:
        return _refused(EMPTY, fmt, chars_in, bad_timing=parsed.bad_timing)
    total = sum(len(s.text) for s in segments)
    share = sum(len(s.text) for s in segments if s.label is None) / total
    labels = list(dict.fromkeys(s.label for s in segments if s.label is not None))
    base = {"bad_timing": parsed.bad_timing, "unlabelled_share": round(share, 4)}
    if share > UNLABELLED_MAX_SHARE:
        return _refused(UNLABELLED, fmt, chars_in, speakers=len(labels), **base)
    if len(labels) > MAX_SPEAKERS:
        return _refused(roles_mod.REFUSE_LEAD_AMBIGUOUS, fmt, chars_in, speakers=len(labels), **base)
    # each label's share of the labelled characters, from the same segments the turns are built of
    chars: dict[str, int] = dict.fromkeys(labels, 0)
    for s in segments:
        if s.label is not None:
            chars[s.label] += len(s.text)
    labelled = sum(chars.values()) or 1
    shares = {label: n / labelled for label, n in chars.items()}
    decision = roles_mod.decide(labels, people, roster, keep, shares=shares)
    base.update(speakers=decision.speakers, owner_fallback=decision.owner_fallback,
                weak_advisor=decision.weak_advisor, staff=decision.staff,
                listed_staff=decision.listed_staff, listed_advisor=decision.listed_advisor)  # fmt: skip
    seen: CallDetail | None = None
    if detail:
        words, capital = census_words(labels, keep)
        seen = CallDetail(roles_mod.speakers_seen(labels, people, roster, keep, shares),
                          frozenset(words), frozenset(capital), people.advisor_id)  # fmt: skip
    if decision.refused is not None:
        return replace(_refused(decision.refused, fmt, chars_in, **base), detail=seen)
    staff = [label for label, role in decision.roles.items() if role != roles_mod.LEAD]
    forms = name_forms(labels, staff, keep, parsed.suspects, listed_forms(roster.staff, keep))
    try:
        # the staff list's forms that cannot match in this call's speech (nor in its output) are
        # left out of the patterns: the same spans, without scanning for hundreds of absent names
        matcher = _Matcher(forms, _present(s.text for s in segments) if forms.optional else None)
        scrubbed = 0
        clean: list[Segment] = []
        for seg in segments:
            text, n = matcher.scrub(seg.text)
            scrubbed += n
            clean.append(Segment(seg.start_s, seg.end_s, seg.label, text))
        lines = _turns(clean, decision.roles)
        out = "\n".join(lines)
        del clean, segments
        # two self-checks: the scrub's own matching, and the independent letters-only pass
        left = bool(matcher.spans(out)) or _left(out, forms)
    except _Malformed:
        return replace(_refused(MALFORMED, fmt, chars_in, **base), detail=seen)
    if left:
        return replace(_refused(NAME_LEFT, fmt, chars_in, names_scrubbed=scrubbed, **base), detail=seen)
    if len(out) > max_chars:
        refused = _refused(TOO_LONG, fmt, chars_in, names_scrubbed=scrubbed, turns=len(lines), **base)
        return replace(refused, detail=seen)
    stats = ConvertStats(fmt, None, turns=len(lines), names_scrubbed=scrubbed, chars_in=chars_in,
                         chars_out=len(out), **base)  # type: ignore[arg-type]  # fmt: skip
    return Converted(out, None, stats, seen)
