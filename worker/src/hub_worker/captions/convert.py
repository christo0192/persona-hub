"""A caption text turned into the internal turn format, or refused with a fixed code.

In this order, before the text leaves the reader:
1. the format (`vtt.text_format`): `plain` (already turn lines with role labels) passes unchanged,
   `unknown` is refused; a WebVTT text is parsed into cues (`vtt.parse`), its display labels kept
   in memory only;
2. the name forms of every label, whatever its role (a device, another script, unmatched): each
   word of 3+ letters (accents folded too) that is not a common word, a device or generic word or
   a private keep word, two-letter words only with their exact capitals (and not a common English
   word), and the label's words as one phrase; for an email label, the words of its local part.
   The capitalised words before the colon of an "X: text" line not taken as a label are forms too.
   A form or a spoken word holding the replacement character U+FFFD matches the name with that
   character missing or replaced by any one or two letters;
3. the roles (`roles.decide`); unlabelled speech over 20% of the characters refuses the call;
4. the speech is scrubbed of every form, staff labels' forms to [PA_NAME] and all others to [NAME]
   (the masker's placeholders). Matching is case-insensitive and bounded by letters, so "Asha's",
   "(Asha)" and "Asha_" lose the name;
5. cues are merged into turns: `Speaker <role> [H:MM:SS.mmm]: text`, consecutive cues of one
   speaker joined by one space; a turn closes when the speaker changes, when it spans 60 seconds
   or when it reaches 1,000 characters. Unlabelled cues become `Speaker Unknown` lines;
6. the self-check: the whole output, labels included, is searched for every form with the same
   matching; any hit refuses the call (`captions_name_left`); a converted text over the limit is
   refused (`captions_too_long`).

`convert` never raises: any exception becomes `captions_error` with only its type kept. A refused
result has no text. `ConvertStats` holds counts and codes only.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from hub_worker.captions import roles as roles_mod
from hub_worker.captions.roles import DEVICE_WORDS, GENERIC_WORDS, CallPeople, Roster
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
REFUSALS = (
    EMPTY, BROKEN, UNKNOWN_FORMAT, UNLABELLED,
    roles_mod.REFUSE_ADVISOR_NOT_FOUND, roles_mod.REFUSE_ADVISOR_AMBIGUOUS, roles_mod.REFUSE_ADVISOR_WEAK,
    roles_mod.REFUSE_LEAD_NOT_FOUND, roles_mod.REFUSE_LEAD_AMBIGUOUS, roles_mod.REFUSE_SINGLE_SPEAKER,
    NAME_LEFT, TOO_LONG, ERROR, OFF,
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
_EMAIL = re.compile(r"^\s*([^@\s]+)@[^@\s]+\.[^@\s]+\s*$")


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
    bad_timing: int = 0
    error: str | None = None  # the exception type of a `captions_error`


@dataclass(frozen=True)
class Converted:
    text: str = field(repr=False)  # "" when refused
    refused: str | None
    stats: ConvertStats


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


def _piece(form: str) -> str:
    out = []
    for c in form:
        if c == _FFFD:
            out.append(_WILD)
        elif c == " ":
            out.append(r"[\s.\-_]+")
        else:
            out.append(re.escape(c))
    return "".join(out)


@dataclass
class Forms:
    """The name forms of a call's labels (memory only): case-insensitive ones, two-letter ones
    with their exact capitals, and the placeholder each takes."""

    insensitive: dict[str, str] = field(default_factory=dict)  # form (folded, lower) -> placeholder
    exact: dict[str, str] = field(default_factory=dict)  # two-letter form, exact case -> placeholder

    def add(self, form: str, placeholder: str, *, exact: bool = False) -> None:
        target = self.exact if exact else self.insensitive
        # a staff placeholder wins over [NAME] for a form two labels share
        if target.get(form) != "[PA_NAME]":
            target[form] = placeholder

    def __bool__(self) -> bool:
        return bool(self.insensitive or self.exact)


class _Matcher:
    """Finds the spans of every form in a text (the scrub and the self-check use the same one)."""

    def __init__(self, forms: Forms) -> None:
        self.forms = forms
        # one pattern per placeholder and case rule; staff forms first, so a shared form is [PA_NAME]
        self._patterns: list[tuple[re.Pattern[str], str]] = []
        for placeholder in ("[PA_NAME]", "[NAME]"):
            for table, flags in ((forms.insensitive, re.IGNORECASE), (forms.exact, 0)):
                words = [f for f, p in table.items() if p == placeholder]
                if not words:
                    continue
                alts = "|".join(_piece(f) for f in sorted(words, key=lambda f: (-len(f), f)))
                self._patterns.append((re.compile(rf"{_BOUND_L}(?:{alts}){_BOUND_R}", flags), placeholder))
        # forms of letters only, for spoken words holding the replacement character
        self._plain = [f for f in forms.insensitive if _FFFD not in f and " " not in f]

    def spans(self, text: str) -> list[tuple[int, int, str]]:
        folded = _folded(text)
        found: list[tuple[int, int, str]] = []
        for pattern, placeholder in self._patterns:
            for m in pattern.finditer(folded):
                found.append((m.start(), m.end(), placeholder))
        if self._plain and _FFFD in folded:
            for m in _WORDS.finditer(folded):
                word = m.group(0)
                if _FFFD not in word or sum(c != _FFFD for c in word) < 2:
                    continue
                rx = re.compile("".join(_WILD if c == _FFFD else re.escape(c) for c in word), re.IGNORECASE)
                hit = next((f for f in self._plain if rx.fullmatch(f)), None)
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
        for a, b, p in reversed(spans):
            text = text[:a] + p + text[b:]
        return text, len(spans)


def _word_forms(label: str, keep: frozenset[str]) -> tuple[list[str], list[str]]:
    """(case-insensitive forms, exact two-letter forms) of one display label."""
    m = _EMAIL.match(unicodedata.normalize("NFKC", label))
    text = re.sub(r"[._\-\d]+", " ", m.group(1)) if m is not None else label
    words = _WORDS.findall(_folded(unicodedata.normalize("NFKC", text)))
    block = STOP | keep | DEVICE_WORDS | GENERIC_WORDS
    insensitive: list[str] = []
    exact: list[str] = []
    kept_words: list[str] = []
    for w in words:
        low = _folded(w).lower()
        if low in block or roles_mod.fold(w) in block:
            continue
        if len(w) >= 3:
            insensitive.append(low)
            kept_words.append(low)
        elif len(w) == 2 and _FFFD not in w and low not in COMMON_TWO and w[0].isupper():
            exact.append(_folded(w))
    if len(kept_words) >= 2:
        insensitive.append(" ".join(kept_words))
    return insensitive, exact


def _suspect_forms(prefix: str, keep: frozenset[str]) -> list[str]:
    """Capitalised words of an "X: text" prefix that was not taken as a speaker label."""
    block = STOP | keep | DEVICE_WORDS | GENERIC_WORDS | DISCOURSE
    out = []
    for w in _WORDS.findall(_folded(unicodedata.normalize("NFKC", prefix))):
        low = _folded(w).lower()
        if len(w) >= 3 and w[0].isupper() and low not in block:
            out.append(low)
    return out


def name_forms(
    labels: Iterable[str],
    staff: Iterable[str] = (),
    keep: frozenset[str] = frozenset(),
    suspects: Iterable[str] = (),
) -> Forms:
    """The forms of every label; `staff` labels' forms become [PA_NAME], all others [NAME]."""
    staff_set = set(staff)
    forms = Forms()
    for label in labels:
        placeholder = "[PA_NAME]" if label in staff_set else "[NAME]"
        insensitive, exact = _word_forms(label, keep)
        for f in insensitive:
            forms.add(f, placeholder)
        for f in exact:
            forms.add(f, placeholder, exact=True)
    for prefix in suspects:
        for f in _suspect_forms(prefix, keep):
            forms.add(f, "[NAME]")
    return forms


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
) -> Converted:
    """See the module text. Never raises."""
    try:
        return _convert(raw, people, roster, keep, max_chars)
    except Exception as exc:  # the type only: a message could hold text of the call
        stats = ConvertStats("error", ERROR, chars_in=len(raw or ""), error=type(exc).__name__)
        return Converted("", ERROR, stats)


def _convert(raw: str, people: CallPeople, roster: Roster, keep: frozenset[str], max_chars: int) -> Converted:
    chars_in = len(raw)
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
    decision = roles_mod.decide(labels, people, roster, keep)
    base.update(speakers=decision.speakers, owner_fallback=decision.owner_fallback,
                weak_advisor=decision.weak_advisor)  # fmt: skip
    if decision.refused is not None:
        return _refused(decision.refused, fmt, chars_in, **base)
    staff = [label for label, role in decision.roles.items() if role != roles_mod.LEAD]
    matcher = _Matcher(name_forms(labels, staff, keep, parsed.suspects))
    scrubbed = 0
    clean: list[Segment] = []
    for seg in segments:
        text, n = matcher.scrub(seg.text)
        scrubbed += n
        clean.append(Segment(seg.start_s, seg.end_s, seg.label, text))
    lines = _turns(clean, decision.roles)
    out = "\n".join(lines)
    del clean, segments
    if matcher.spans(out):
        return _refused(NAME_LEFT, fmt, chars_in, names_scrubbed=scrubbed, **base)
    if len(out) > max_chars:
        return _refused(TOO_LONG, fmt, chars_in, names_scrubbed=scrubbed, turns=len(lines), **base)
    stats = ConvertStats(fmt, None, turns=len(lines), names_scrubbed=scrubbed, chars_in=chars_in,
                         chars_out=len(out), **base)  # type: ignore[arg-type]  # fmt: skip
    return Converted(out, None, stats)
