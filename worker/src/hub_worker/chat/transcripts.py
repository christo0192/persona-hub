"""Masked call transcripts in the compact form the chat's transcript store keeps.

A stored call is the whole masked call, one line per utterance: a speaker code (`L` the lead, `A`
the advisor, `S1`, `S2` ... a speaker the transcript labels but does not name, `-` no label), a
space and the utterance text with its line breaks turned into spaces. The words themselves are
not changed, so quotes the analysis checked against the same masked text are still found in it.
The body is split into passages of about `passage_chars` characters, cut between lines; a line
over twice that is cut at a sentence end into continuation lines with the same code. `starts`
holds the character offset of each passage in the body (the first is 0) and `at_s` the second of
the call where it starts (-1 when the transcript gives no time).

Only masked text can become a `StoredCall`: `StoredCall.from_masked` is the only constructor. It
takes a `MaskedTranscript` the masker issued (anything else: TypeError; a forged one: refused),
passes it through the masking gate, masks phone numbers written in groups twice (the chat's own
pass, then a port of the database's rule, so the database's check finds nothing to change), and
scans the final body once more. Any finding refuses the call (`MaskingRefused`); nothing of the
text is ever put in an exception, a log line or a repr.

Bodies are capped at `BODY_MAX` characters, 200 passages and 5,000 lines: a longer call is cut at a
line and its last line says that the rest was left out (`too_long`).
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from typing import Any

from hub_worker.chat.phone import grouped_phones, mask_grouped_phones
from hub_worker.extraction.transcript import Transcript
from hub_worker.masking import MaskedTranscript, MaskingGateError, check_sendable, is_issued, leak_scan

# The masking code's version: rows stored under another version count as missing and are
# replaced as questions come (change it whenever the masking or the compact form changes).
MASK_VERSION = "m1"
BODY_MAX = 60_000
PASSAGES_MAX = 200
TURNS_MAX = 5_000
CUT_NOTE = "- (the rest of this call is too long and was left out)"
PASSAGE_CHARS_DEFAULT = 1200

# The database's rule for phone numbers typed in groups (private.chat_mask_grouped_phone): digit
# groups joined by single spaces, dots or hyphens, 10 to 13 digits in all, not continued by a
# colon or slash. Ported step by step, so a body this module passes is one the database keeps.
_SQL_GROUPED = re.compile(r"(?:\+|(?<!\w))\d+(?:[ .-]\d+)+(?!\w)")
_SQL_AFTER = re.compile(r"[:/]\d")
_SQL_BEFORE = re.compile(r"\d[:/]$")
_BREAKS = re.compile(r"[\r\n  \x0b\x0c\x85]+")
_SENTENCE_END = re.compile(r"[.?!…](?:\s)")


class MaskingRefused(Exception):
    """The call cannot be stored. `code` is a short reason; the text is never included."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def mask_sql_grouped(text: str) -> tuple[str, int]:
    """(text with the database's grouped phone rule applied, how many were masked)."""
    out: list[str] = []
    rest = text
    count = 0
    while True:
        m = _SQL_GROUPED.search(rest)
        if m is None:
            break
        before, match, after = rest[: m.start()], m.group(0), rest[m.end() :]
        digits = sum(c.isdigit() for c in match)
        out.append(before)
        if 10 <= digits <= 13 and not _SQL_AFTER.match(after) and not _SQL_BEFORE.search(before):
            out.append("[PHONE]")
            count += 1
        else:
            out.append(match)
        rest = after
    out.append(rest)
    return "".join(out), count


def sql_grouped(text: str) -> int:
    """How many grouped phone numbers the database's rule would still mask in `text`."""
    return mask_sql_grouped(text)[1]


def mask_numbers(text: str) -> tuple[str, int]:
    """Both grouped-number passes: the chat's (chat.phone), then the database's port."""
    first, a = mask_grouped_phones(text)
    second, b = mask_sql_grouped(first)
    return second, a + b


def final_findings(body: str) -> int:
    """Structured personal data a body still holds by any of the three scans (0: clean)."""
    return sum(leak_scan(body).values()) + grouped_phones(body) + sql_grouped(body)


@dataclass(frozen=True)
class Compact:
    body: str
    starts: tuple[int, ...]
    at_s: tuple[int, ...]
    turns: int
    too_long: bool
    numbers_masked: int


def _split_long(text: str, passage_chars: int) -> list[str]:
    """A line over twice the passage size cut at sentence ends (else a space, else hard)."""
    pieces: list[str] = []
    limit = 2 * passage_chars
    while len(text) > limit:
        window = text[:limit]
        cut = -1
        for m in _SENTENCE_END.finditer(window):
            if m.end() >= passage_chars // 2:
                cut = m.end()
        if cut <= 0:
            cut = window.rfind(" ", passage_chars // 2)
        if cut <= 0:
            cut = limit
        pieces.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        pieces.append(text)
    return [p for p in pieces if p]


def compact(masked_text: str, passage_chars: int = PASSAGE_CHARS_DEFAULT) -> Compact:
    """The compact body of a masked transcript and its passages (see the module text)."""
    parsed = Transcript.parse(masked_text)
    generic: dict[str, str] = {}
    lines: list[tuple[str, int]] = []  # (line, second of the call or -1)
    masked_numbers = 0
    for u in parsed.utterances:
        text = _BREAKS.sub(" ", u.text).strip()
        if not text:
            continue
        text, n = mask_numbers(text)
        masked_numbers += n
        if u.role == "lead":
            code = "L"
        elif u.role == "advisor":
            code = "A"
        elif u.label:
            key = u.label.lower()
            if key not in generic:
                generic[key] = f"S{len(generic) + 1}"
            code = generic[key]
        else:
            code = "-"
        second = -1 if u.minute is None else max(0, int(u.minute * 60))
        for piece in _split_long(text, passage_chars):
            lines.append((f"{code} {piece}", second))

    body_parts: list[str] = []
    starts: list[int] = []
    at_s: list[int] = []
    size = 0  # characters of the body so far (lines joined by newlines)
    current = 0  # characters of the open passage
    turns = 0
    too_long = False
    room = BODY_MAX - len(CUT_NOTE) - 1
    for line, second in lines:
        added = len(line) + (1 if body_parts else 0)
        opens = not starts or current + added > passage_chars
        if size + added > room or turns + 1 > TURNS_MAX - 1 or (opens and len(starts) >= PASSAGES_MAX):
            too_long = True
            break
        if opens:
            starts.append(size + (1 if body_parts else 0))
            at_s.append(second)
            current = len(line)
        else:
            current += added
        body_parts.append(line)
        size += added
        turns += 1
    if too_long and body_parts:
        body_parts.append(CUT_NOTE)
        turns += 1
    body = "\n".join(body_parts)
    return Compact(body, tuple(starts), tuple(at_s), turns, too_long, masked_numbers)


# set only while from_masked builds a value: any other construction (a direct call, or
# dataclasses.replace with another body) fails in __post_init__
_MINTING = threading.local()


@dataclass(frozen=True)
class StoredCall:
    """One call ready for the store: masked, compact, scanned. Made by `from_masked` only."""

    call_id: str
    transcript_id: str
    body: str = field(repr=False)
    starts: tuple[int, ...]
    at_s: tuple[int, ...]
    turns: int
    masker: str
    too_long: bool = False
    numbers_masked: int = 0

    def __post_init__(self) -> None:
        if not getattr(_MINTING, "on", False):
            raise TypeError("a StoredCall is made by StoredCall.from_masked only")

    @classmethod
    def from_masked(
        cls,
        masked: MaskedTranscript,
        *,
        call_id: str,
        transcript_id: str,
        require_ner: bool,
        passage_chars: int = PASSAGE_CHARS_DEFAULT,
    ) -> StoredCall:
        if not isinstance(masked, MaskedTranscript):
            raise TypeError("only a MaskedTranscript issued by the masker can be stored")
        if not isinstance(call_id, str) or not call_id or len(call_id) > 64:
            raise ValueError("bad call id")
        if not isinstance(transcript_id, str) or not 1 <= len(transcript_id) <= 128:
            raise ValueError("bad transcript id")
        if not is_issued(masked):
            raise MaskingRefused("not_issued")
        try:
            check_sendable(masked, require_ner)
        except MaskingGateError:
            raise MaskingRefused("gate") from None
        c = compact(masked.text, passage_chars)
        if not c.body.strip() or not c.starts:
            raise MaskingRefused("empty")
        if final_findings(c.body):
            raise MaskingRefused("final_scan")
        _MINTING.on = True
        try:
            return cls(call_id, transcript_id, c.body, c.starts, c.at_s, c.turns, MASK_VERSION, c.too_long,
                       c.numbers_masked)  # fmt: skip
        finally:
            _MINTING.on = False

    def as_json(self) -> dict[str, Any]:
        """The shape the store's put functions take."""
        return {
            "call_id": self.call_id,
            "transcript_id": self.transcript_id,
            "body": self.body,
            "starts": list(self.starts),
            "at_s": list(self.at_s),
            "turns": self.turns,
            "masker": self.masker,
        }
