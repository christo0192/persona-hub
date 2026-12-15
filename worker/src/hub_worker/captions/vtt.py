"""Reading a caption text: which format it has, and its cues (WebVTT, tolerant, line based).

Formats a fetched caption-key text can have (`text_format`):
- `vtt`: the first non-blank line (after a byte-order mark) starts with WEBVTT, or there is no
  header but at least one cue timing line (`... --> ...`);
- `plain`: already the internal turn format: every non-blank line is a turn line whose label is in
  the known label vocabulary (Prospect, Sales Rep, Unknown, a single letter or number). One line
  that is not, or whose label is anything else (a person's name), fails: labels are never masked;
- `unknown`: anything else.

Parsing (`parse`): blocks are separated by blank lines; NOTE, STYLE and REGION blocks and the
header block are dropped; lines of a block before its timing line (the cue identifier) are
dropped. The timing's start and end are read (`H:MM:SS.mmm` with any hour, or `MM:SS.mmm`; cue
settings ignored); a timing line that does not parse takes the previous cue's start (counted in
`bad_timing`). A block without a timing line continues the previous cue's speech.

Payload lines: inline tags are stripped (`<v Name>` gives the speaker), entities unescaped. A line
`Label: text` names its speaker when the label has at most 5 words, no `?` or `!`, at least one
letter, and does not start with a common discourse word ("Note: ...", "So: ..."); such a line
inside a cue switches the speaker there. A line without a label continues the speaker before it;
a cue with no label at all is unlabelled (speaker None).

A cue whose text equals the previous one of the same speaker, or is a prefix of it, and that starts
within 2 seconds of that one's end is a rolling repeat and is dropped; when the previous one is a
prefix of the new one, the previous one takes the longer text.

Every pattern runs in linear time: tags are bounded in length, and a line longer than `LINE_MAX`
  characters is speech, never a label (the converter also caps the whole file).

Everything here stays in memory: the labels are display names. Nothing is logged.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

from hub_worker.extraction.transcript import LINE_RE

_BOM = "﻿"
_TIME_HMS = r"(\d{1,3}):([0-5]\d):([0-5]\d)[.,](\d{1,3})"
_TIME_MS = r"([0-5]?\d):([0-5]\d)[.,](\d{1,3})"
_TIME = re.compile(rf"^\s*(?:{_TIME_HMS}|{_TIME_MS})\s*$")
_ARROW = "-->"
_SKIP_BLOCKS = re.compile(r"^(?:NOTE|STYLE|REGION)(?:\s|$)")
_HEADER = re.compile(r"^WEBVTT(?:\s|$)")
_VOICE = re.compile(r"<v(?:\.[^\s<>]{0,40})?[ \t]{1,20}([^<>\n]{0,200})>", re.IGNORECASE)
# a voice tag never closed
_VOICE_OPEN = re.compile(r"<v(?:\.[^\s<>]{0,40})?[ \t]{1,20}([^<>\n]{0,200})$", re.IGNORECASE)
_TAG = re.compile(r"<[^<>\n]{0,500}>")
_TAG_SPAN = re.compile(r"<[^<>]{0,500}>")
_SENTENCE = re.compile(r"[.?!,;]")
_LABELLED = re.compile(r"^(?P<label>[^:\n]{1,60}?)\s*:\s+(?P<text>.+)$")
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_LETTER = re.compile(r"[^\W\d_]")
# first words of a "Word: text" line that is speech, not a speaker label
DISCOURSE = frozenset(
    (
        "note", "so", "okay", "ok", "yes", "no", "example", "question", "answer", "point", "step",
        "price", "time", "like", "well", "and", "but", "then", "also", "because", "fees", "fee",
        "cost", "total", "amount", "date", "day", "days", "week", "month", "year", "batch", "course",
        "program", "programme", "module", "topic", "agenda", "summary", "result", "results", "reason",
        "problem", "issue", "update", "important", "remember", "tip", "hint", "warning", "option",
        "options", "plan", "plans", "offer", "discount", "emi", "salary", "package", "ctc", "role",
        "title", "status", "level", "score", "link", "email", "phone", "number", "address", "url",
        "website", "password", "otp", "code", "id", "the", "a", "an", "my", "your", "our", "this",
        "that", "these", "those", "first", "second", "third", "next", "last", "finally", "now",
        "here", "there", "what", "why", "how", "when", "where", "who", "which", "actually",
        "basically", "right", "sure", "fine", "great", "good", "hello", "hi", "hey", "thanks",
        "thank", "sorry", "please", "see", "look", "listen", "i", "we", "you", "he", "she", "they",
        "it", "me", "us", "them",
    )
)  # fmt: skip
ROLL_GAP_S = 2.0
# a payload line longer than this is speech: never read as a speaker label
LINE_MAX = 5000
_PLAIN_LABEL = re.compile(
    r"^(?:prospect(?:\s*-?\s*\d{1,3})?|sales\s+rep(?:\s*-?\s*\d{1,3})?|unknown|[a-z]|\d{1,3})$", re.IGNORECASE
)


@dataclass
class Segment:
    """Speech of one speaker in one cue. `label`: the display label (a name: memory only)."""

    start_s: float
    end_s: float
    label: str | None
    text: str


@dataclass
class Parsed:
    segments: list[Segment] = field(default_factory=list)
    timing_lines: int = 0  # lines holding `-->`
    timed: int = 0  # of those, how many gave a start time
    bad_timing: int = 0
    rolled: int = 0  # rolling repeats dropped
    content_lines: int = 0  # non-blank lines outside the header
    # the part before the colon of "X: text" lines that were not taken as a speaker label (they may
    # still hold a name: the converter scrubs their capitalised words; memory only)
    suspects: list[str] = field(default_factory=list)


def _strip_bom(text: str) -> str:
    return text[1:] if text.startswith(_BOM) else text


def _lines(text: str) -> list[str]:
    return _strip_bom(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")


def is_timing_line(line: str) -> bool:
    return _ARROW in line


def text_format(text: str) -> str:
    """`vtt`, `plain` or `unknown` (module text)."""
    lines = [ln for ln in _lines(text) if ln.strip()]
    if not lines:
        return "vtt" if _HEADER.match(_strip_bom(text).lstrip()) else "unknown"
    if _HEADER.match(lines[0].strip()) or any(is_timing_line(ln) for ln in lines):
        return "vtt"
    for ln in lines:
        m = LINE_RE.match(ln) if len(ln) <= 4 * LINE_MAX else None
        if m is None or not _PLAIN_LABEL.match(m.group(1).strip()):
            return "unknown"  # a line unchecked, or a label that may be a name: never handed on
    return "plain"


def _seconds(value: str) -> float | None:
    value = value.strip()
    if len(value) > 20:
        return None
    m = _TIME.match(value)
    if m is None:
        return None
    g = m.groups()
    if g[0] is not None:
        h, mi, s, frac = int(g[0]), int(g[1]), int(g[2]), g[3]
    else:
        h, mi, s, frac = 0, int(g[4]), int(g[5]), g[6]
    return h * 3600 + mi * 60 + s + int(frac.ljust(3, "0")[:3]) / 1000


def _timing(line: str) -> tuple[float | None, float | None]:
    left, _, right = line.partition(_ARROW)
    start = _seconds(left)
    end_part = right.strip().split()
    end = _seconds(end_part[0]) if end_part else None
    return start, end


def speaker_label(line: str) -> tuple[str, str] | None:
    """(label, text) when the line starts with a speaker label (module text), else None."""
    line = line.strip()
    if len(line) > LINE_MAX:
        return None
    m = _LABELLED.match(line)
    if m is None:
        return None
    label = m.group("label").strip()
    if not label or "?" in label or "!" in label or not _LETTER.search(label):
        return None
    words = _WORD.findall(label)
    if not words or len(label.split()) > 5:
        return None
    if words[0].casefold() in DISCOURSE:
        return None
    return label, m.group("text").strip()


def _clean(line: str) -> tuple[str | None, str]:
    """(voice name of a `<v>` tag or None, the line without tags and entities)."""
    voice = None
    line = html.unescape(line).replace("\xa0", " ")
    m = _VOICE.search(line)
    if m is None:
        m = _VOICE_OPEN.search(line)
    if m is not None:
        voice = m.group(1).strip() or None
    text = _TAG.sub("", _VOICE_OPEN.sub("", line))
    return voice, " ".join(text.split())


def _wrapped(line: str) -> bool:
    """A line of one to three capitalised words, no colon and no punctuation: possibly the first
    part of a speaker label wrapped onto two lines ("First" / "Last: text")."""
    words = line.split()
    return (
        ":" not in line
        and 1 <= len(words) <= 3
        and not _SENTENCE.search(line)
        and all(w[:1].isupper() for w in words)
    )


def _payload(
    lines: list[str],
    start: float,
    end: float,
    parsed: Parsed,
    out: list[Segment],
    speaker: str | None = None,
) -> str | None:
    """Append the segments of a cue's payload lines; returns the speaker at its end."""
    # a tag broken over two lines is joined first, so its name is read as one
    joined = _TAG_SPAN.sub(lambda m: " ".join(m.group(0).split()), "\n".join(lines))
    cleaned = [_clean(ln) for ln in joined.split("\n")]
    current: Segment | None = None
    i = 0
    while i < len(cleaned):
        voice, text = cleaned[i]
        i += 1
        if voice is not None:
            speaker = voice
            current = None
        if not text:
            continue
        found = speaker_label(text)
        if found is None and i < len(cleaned) and _wrapped(text):
            nxt = speaker_label(cleaned[i][1]) if cleaned[i][0] is None else None
            if nxt is not None:
                found = speaker_label(f"{text} {cleaned[i][1]}")
                if found is not None:
                    i += 1
        if found is not None:
            speaker, text = found
            current = None
            if not text:
                continue
        else:
            m = _LABELLED.match(text) if len(text) <= LINE_MAX else None
            if m is not None:
                parsed.suspects.append(m.group("label"))  # "X: ..." not taken as a speaker
        if current is None or current.label != speaker:
            current = Segment(start, end, speaker, text)
            out.append(current)
        else:
            current.text = f"{current.text} {text}"
    return speaker


def _roll(segments: list[Segment]) -> tuple[list[Segment], int]:
    kept: list[Segment] = []
    dropped = 0
    for seg in segments:
        prev = kept[-1] if kept else None
        if prev is not None and prev.label == seg.label and seg.start_s - prev.end_s <= ROLL_GAP_S:
            a, b = prev.text.strip(), seg.text.strip()
            if a.startswith(b):
                dropped += 1
                prev.end_s = max(prev.end_s, seg.end_s)
                continue
            if b.startswith(a):
                prev.text = seg.text
                prev.end_s = max(prev.end_s, seg.end_s)
                dropped += 1
                continue
        kept.append(seg)
    return kept, dropped


def parse(text: str) -> Parsed:
    """The cues of a caption text, as segments of one speaker each (module text)."""
    out = Parsed()
    blocks: list[list[str]] = [[]]
    for line in _lines(text):
        if line.strip():
            blocks[-1].append(line)
        elif blocks[-1]:
            blocks.append([])
    raw: list[Segment] = []
    last_start: float | None = None
    last_end: float | None = None
    last_speaker: str | None = None
    first = True
    for block in blocks:
        if not block:
            continue
        head = block[0].strip()
        if first and _HEADER.match(head):
            first = False
            continue
        first = False
        if _SKIP_BLOCKS.match(head):
            continue
        out.content_lines += len(block)
        at = next((i for i, ln in enumerate(block) if is_timing_line(ln)), None)
        if at is None:
            if last_start is not None:  # speech continued after a blank line
                end = last_end if last_end is not None else last_start
                last_speaker = _payload(block, last_start, end, out, raw, last_speaker)
            continue
        out.timing_lines += 1
        start, end = _timing(block[at])
        if start is None:
            out.bad_timing += 1
            if last_start is None:
                continue
            start = last_start
        else:
            out.timed += 1
        if end is None or end < start:
            end = start
        last_start, last_end = start, end
        last_speaker = _payload(block[at + 1 :], start, end, out, raw)
    out.segments, out.rolled = _roll(raw)
    return out
