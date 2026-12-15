"""One masking module for transcripts (design 7.5, 10.3), ported from the approved two-pass
redaction (pipeline 05, 05b and the 06 audit).

Order of work on every utterance (speaker labels are split off first and never touched):
  1. patterns: email, spoken email, UPI (known providers, then any handle@provider without a
     domain ending), card, Aadhaar, PAN, phone, runs of 8+ digits, then spoken digit runs
     ("nine eight four five ...");
  2. the advisor roster: full names and name parts become [PA_NAME];
  3. person names found by spaCy become [NAME], when spaCy and its model are installed;
  4. the second pass: greeting and introduction slots ("hi X", "this is X", "my name is X" ...)
     and names harvested from such slots become [NAME].
Rupee amounts are kept: they are the analytical payload, not personal data.

Without spaCy the regex layers still run and the result says so (`ner_applied` False, with the
reason). `check_sendable` is the gate before any text goes to a model: it refuses text with a
structured-PII leak, and text masked without name detection unless the caller says that is
allowed (setting HUB_MASK_REQUIRE_NER).

Only `Masker` issues `MaskedTranscript` values; prompt assembly refuses anything else.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hub_worker.private_content import MASK_WORDS, PrivateContentError, PrivateDir, require_keys

# ------------------------------------------------------------------ patterns (pass 1)
_EMAIL = re.compile(r"\b[\w.\-+]+@[\w\-]+\.[a-zA-Z]{2,}\b")
_SPOKEN_EMAIL = re.compile(
    r"\b[a-z0-9._]+(?:\s+(?:dot|underscore)\s+[a-z0-9._]+)*"
    r"\s+(?:at\s+the\s+rate(?:\s+of)?|at)\s+[a-z]{2,15}\s+dot\s+(?:com|in|co|org|net|edu)\b",
    re.IGNORECASE,
)
_UPI_KNOWN = re.compile(r"\b[\w.\-]+@(?:ybl|okaxis|oksbi|okhdfcbank|okicici|paytm|upi|ibl|apl|axl)\b", re.I)
# any handle@provider left after the email pass: an @ with no domain ending after it
_UPI_ANY = re.compile(r"\b[\w.\-]{2,}@[a-z][a-z0-9]{1,20}\b(?!\.\w)", re.IGNORECASE)

PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    # (tag counted, placeholder written, pattern)
    ("EMAIL", "[EMAIL]", _EMAIL),
    ("SPOKEN_EMAIL", "[EMAIL]", _SPOKEN_EMAIL),
    ("UPI", "[UPI]", _UPI_KNOWN),
    ("UPI", "[UPI]", _UPI_ANY),
    ("CARD", "[CARD]", re.compile(r"\b\d{4}[\s-]?\d{4}[\s-]?\d{4}[\s-]?\d{4}\b")),
    ("AADHAAR", "[AADHAAR]", re.compile(r"\b\d{4}\s?\d{4}\s?\d{4}\b")),
    ("PAN", "[PAN]", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b", re.IGNORECASE)),
    ("PHONE", "[PHONE]", re.compile(r"(?:\+?91[\s\-]?)?\b[6-9]\d{9}\b")),
    ("DIGITS", "[DIGITS]", re.compile(r"\b\d{8,}\b")),
)

# spoken digits: a run of digit words (and short numerals between them) carrying 7+ digits
_DIGIT_WORDS = {
    "zero": 1, "oh": 1, "o": 1, "one": 1, "two": 1, "three": 1, "four": 1,
    "five": 1, "six": 1, "seven": 1, "eight": 1, "nine": 1,
}  # fmt: skip
_REPEAT = {"double": 2, "triple": 3}
_TOKEN = re.compile(r"[A-Za-z]+|\d+")
_GAP = re.compile(r"[\s,\-.]*")
SPOKEN_MIN_DIGITS = 7
SPOKEN_MIN_WORDS = 2

# speaker labels, any form ("Speaker Prospect - 1 [0:00:01.119]:", "Speaker A [..]:")
_LABEL = re.compile(r"^(Speaker\s+[^\[\n]{0,40}\[[^\]]*\]\s*:)(.*)$", re.IGNORECASE)
# raw meeting captions: a WEBVTT header line, or a cue timing line ("00:01.000 --> 00:02.500")
_RAW_CAPTIONS = re.compile(
    r"^﻿?[ \t]{0,10}WEBVTT\b|(?:\d{1,3}:)?\d{1,2}:\d{2}[.,]\d{1,3}"
    r"[ \t]{0,10}-->[ \t]{0,10}(?:\d{1,3}:)?\d{1,2}:\d{2}",
    re.MULTILINE,
)

# ------------------------------------------------------------------ second pass
_NAME = r"([A-Z][a-zA-Z]{2,})"
_SLOTS = (
    re.compile(rf"\b((?i:hi|hello|hey))\s+{_NAME}\b"),
    re.compile(rf"\b((?i:this is))\s+{_NAME}\b"),
    re.compile(rf"\b((?i:am i|are you)\s+(?i:speaking|talking)\s+(?i:to|with))\s+{_NAME}\b"),
    re.compile(rf"\b((?i:speaking|talking)\s+(?i:to|with))\s+{_NAME}\b"),
    re.compile(rf"\b((?i:my name is|myself|is this))\s+{_NAME}\b"),
)
# common words that follow a greeting and are not names (pipeline 05b STOP)
STOP = frozenset(
    [
        "there",
        "sir",
        "madam",
        "maam",
        "team",
        "good",
        "morning",
        "afternoon",
        "evening",
        "everyone",
        "guys",
        "yes",
        "yeah",
        "hello",
        "hi",
        "hey",
        "how",
        "what",
        "this",
        "that",
        "the",
        "and",
        "but",
        "can",
        "could",
        "would",
        "actually",
        "just",
        "okay",
        "thanks",
        "thank",
        "sorry",
        "please",
        "welcome",
        "one",
        "two",
        "sure",
        "right",
        "well",
        "now",
        "then",
        "again",
        "also",
        "from",
        "with",
        "for",
        "you",
        "your",
        "our",
        "her",
        "his",
        "they",
        "them",
        "india",
        "indian",
        "english",
        "hindi",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "january",
        "february",
        "march",
        "april",
        "may",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
        "today",
        "tomorrow",
        "yesterday",
    ]
)
HARVEST_MIN_COUNT = 2


def _is_name_token(word: str, block: frozenset[str]) -> bool:
    return len(word) >= 3 and word.isalpha() and word.lower() not in block


# ------------------------------------------------------------------ results
# A per-process key seals what the masker issued: a value built any other way, or a sealed value
# copied with different text or flags (dataclasses.replace), fails `is_issued`.
_SEAL_KEY = secrets.token_bytes(32)


def _seal(text: str, ner_applied: bool, leaks: Mapping[str, int]) -> str:
    payload = f"{int(ner_applied)}|{sorted(leaks.items())}|{text}".encode()
    return hmac.new(_SEAL_KEY, payload, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class MaskedTranscript:
    """Masked call text. Only `Masker.mask` makes these (see `is_issued`)."""

    text: str
    counts: Mapping[str, int]
    ner_applied: bool
    ner_note: str
    leaks: Mapping[str, int]
    seal: str = field(default="", repr=False, compare=False)


def is_issued(value: object) -> bool:
    if not isinstance(value, MaskedTranscript):
        return False
    return hmac.compare_digest(value.seal, _seal(value.text, value.ner_applied, value.leaks))


class MaskingGateError(RuntimeError):
    """Text may not be sent to a model."""


def check_sendable(masked: object, require_ner: bool) -> MaskedTranscript:
    if not isinstance(masked, MaskedTranscript) or not is_issued(masked):
        raise MaskingGateError("text was not produced by the masker")
    if masked.leaks:
        raise MaskingGateError(f"structured personal data left after masking: {sorted(masked.leaks)}")
    if require_ner and not masked.ner_applied:
        raise MaskingGateError(f"name detection did not run ({masked.ner_note}); refusing to send")
    return masked


@dataclass(frozen=True)
class MaskResult:
    masked: MaskedTranscript
    # capitalised words seen in greeting slots, for the harvested name list (these are names:
    # keep them only where the masking word lists are kept, never in logs or the dashboard)
    slot_candidates: Counter[str]


# ------------------------------------------------------------------ helpers
def mask_spoken_digits(text: str) -> tuple[str, int]:
    """Replace runs of spoken digits ("nine eight double four ...") holding 7+ digits."""
    tokens = list(_TOKEN.finditer(text))
    spans: list[tuple[int, int]] = []
    i = 0
    while i < len(tokens):
        start = i
        digits = words = 0
        j = i
        while j < len(tokens):
            tok = tokens[j].group(0).lower()
            if j > start and not _GAP.fullmatch(text[tokens[j - 1].end() : tokens[j].start()]):
                break
            if tok in _REPEAT and j + 1 < len(tokens) and tokens[j + 1].group(0).lower() in _DIGIT_WORDS:
                digits += _REPEAT[tok]
                words += 2
                j += 2
                continue
            if tok in _DIGIT_WORDS:
                digits += 1
                words += 1
            elif tok.isdigit() and len(tok) <= 4:
                digits += len(tok)
            else:
                break
            j += 1
        if j > start and digits >= SPOKEN_MIN_DIGITS and words >= SPOKEN_MIN_WORDS:
            spans.append((tokens[start].start(), tokens[j - 1].end()))
            i = j
        else:
            i = start + 1
    for a, b in reversed(spans):
        text = text[:a] + "[DIGITS]" + text[b:]
    return text, len(spans)


def leak_scan(text: str) -> dict[str, int]:
    """Structured personal data still present (pipeline 06 audit, plus the additions), and raw
    meeting captions (`RAW_CAPTIONS`: a WEBVTT header line or a cue timing line), whose speaker
    names were never replaced: every gate refuses any finding, so a caption text that did not go
    through the caption reader (hub_worker.captions) is never sent or stored."""
    found: dict[str, int] = {}
    for tag, _, pattern in PATTERNS:
        n = len(pattern.findall(text))
        if n:
            found[tag] = found.get(tag, 0) + n
    _, spoken = mask_spoken_digits(text)
    if spoken:
        found["SPOKEN_DIGITS"] = spoken
    raw = len(_RAW_CAPTIONS.findall(text))
    if raw:
        found["RAW_CAPTIONS"] = raw
    return found


def roster_forms(names: Iterable[str], keep: frozenset[str]) -> set[str]:
    """Advisor names as full names plus parts of 3+ characters (pipeline 05 gazetteer)."""
    forms: set[str] = set()
    for raw in names:
        n = unicodedata.normalize("NFKC", str(raw)).strip()
        if len(n) < 3:
            continue
        forms.add(n.lower())
        for part in re.split(r"[\s.]+", n):
            if len(part) >= 3 and part.lower() not in keep:
                forms.add(part.lower())
    return forms


def _alternation(words: Iterable[str], flags: int) -> re.Pattern[str] | None:
    ordered = sorted(set(words), key=lambda w: (-len(w), w))
    if not ordered:
        return None
    return re.compile(r"\b(" + "|".join(re.escape(w) for w in ordered) + r")\b", flags)


def load_spacy(model: str) -> tuple[Any | None, str]:
    """The spaCy pipeline, or None with the reason it is not available."""
    try:
        import spacy  # type: ignore[import-not-found]
    except Exception:
        return None, "spacy not installed"
    try:
        nlp = spacy.load(model, disable=["parser", "lemmatizer", "tagger"])
    except Exception:
        return None, f"spacy model {model} not installed"
    nlp.max_length = 400_000
    return nlp, f"spacy {model}"


# ------------------------------------------------------------------ the masker
@dataclass(frozen=True)
class MaskWords:
    keep: frozenset[str]  # lower case; words and phrases never masked as names

    @classmethod
    def load(cls, private_dir: Path) -> MaskWords:
        data = PrivateDir(private_dir).json(MASK_WORDS)
        require_keys(MASK_WORDS, data, ("keep",))
        if not all(isinstance(w, str) and w.strip() for w in data["keep"]):
            raise PrivateContentError(f"{MASK_WORDS}: keep must be a list of non-empty strings")
        return cls(frozenset(w.strip().lower() for w in data["keep"]))


class Masker:
    def __init__(
        self,
        words: MaskWords,
        roster_names: Iterable[str] = (),
        harvested_names: Iterable[str] = (),
        nlp: Any | None = None,
        ner_note: str = "no name model configured",
    ) -> None:
        self.keep = words.keep
        self.block = STOP | words.keep
        self._roster = _alternation(roster_forms(roster_names, self.keep), re.IGNORECASE)
        harvested = {n for n in harvested_names if _is_name_token(n, self.block)}
        self._harvested = _alternation(harvested, 0)  # case-sensitive, as pass 2
        self._nlp = nlp
        self._ner_note = ner_note if nlp is None else (ner_note or "name model loaded")

    @property
    def ner_available(self) -> bool:
        return self._nlp is not None

    def _patterns(self, body: str, counts: Counter[str]) -> str:
        for tag, placeholder, pattern in PATTERNS:
            body, k = pattern.subn(placeholder, body)
            counts[tag] += k
        body, k = mask_spoken_digits(body)
        counts["SPOKEN_DIGITS"] += k
        if self._roster is not None:
            body, k = self._roster.subn("[PA_NAME]", body)
            counts["PA_NAME"] += k
        return body

    def _ner(self, bodies: list[str], counts: Counter[str]) -> list[str]:
        assert self._nlp is not None
        out = []
        for doc in self._nlp.pipe(bodies, batch_size=512):
            txt = doc.text
            spans = [
                (e.start_char, e.end_char)
                for e in doc.ents
                if e.label_ == "PERSON" and e.text.lower().strip() not in self.keep and "[" not in e.text
            ]
            for a, b in sorted(spans, reverse=True):
                txt = txt[:a] + "[NAME]" + txt[b:]
            counts["NAME"] += len(spans)
            out.append(txt)
        return out

    def _second_pass(self, body: str, counts: Counter[str], candidates: Counter[str]) -> str:
        for slot in _SLOTS:
            for m in slot.finditer(body):
                if _is_name_token(m.group(2), self.block):
                    candidates[m.group(2)] += 1

            def sub(m: re.Match[str]) -> str:
                if m.group(2).lower() in self.keep:
                    return m.group(0)
                counts["NAME_SLOT"] += 1
                return f"{m.group(1)} [NAME]"

            body = slot.sub(sub, body)
        if self._harvested is not None:
            body, k = self._harvested.subn("[NAME]", body)
            counts["NAME_HARVESTED"] += k
        return body

    def mask(self, text: str) -> MaskResult:
        labels: list[str] = []
        bodies: list[str] = []
        for line in text.split("\n"):
            m = _LABEL.match(line)
            labels.append(m.group(1) if m else "")
            bodies.append(m.group(2) if m else line)
        counts: Counter[str] = Counter()
        bodies = [self._patterns(b, counts) for b in bodies]
        if self._nlp is not None:
            bodies = self._ner(bodies, counts)
        candidates: Counter[str] = Counter()
        bodies = [self._second_pass(b, counts, candidates) for b in bodies]
        out = "\n".join(label + body for label, body in zip(labels, bodies, strict=True))
        leaks = leak_scan(out)
        ner_applied = self._nlp is not None
        masked = MaskedTranscript(
            text=out,
            counts={k: v for k, v in counts.items() if v},
            ner_applied=ner_applied,
            ner_note=self._ner_note,
            leaks=leaks,
            seal=_seal(out, ner_applied, leaks),
        )
        return MaskResult(masked, candidates)


def harvested_names(counts: Mapping[str, int], min_count: int = HARVEST_MIN_COUNT) -> set[str]:
    """Names seen in greeting slots at least `min_count` times (pipeline 05b keeps 2+)."""
    return {w for w, c in counts.items() if c >= min_count}
