"""Masked transcript parsing and the deterministic quote checks.

Normalisation (the approved one, pipeline 08 `norm`): collapse every run of whitespace to one
space, trim, lower-case. A quote passes when its normalised text is a substring of the
normalised masked transcript of the same call. Nothing else is forgiven: no punctuation folding,
no fuzzy matching, and no length exemption (the approved scorer left quotes under 12 characters
unchecked; here every quote must match).

Transcript lines look like `Speaker Prospect - 1 [0:12:34.567]: text` or
`Speaker Sales Rep [0:12:40.120]: text`; generic labels (`Speaker A`) occur. A line without a
label is kept as an utterance with no speaker.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

LINE_RE = re.compile(r"^\s*Speaker\s+([^\[\n]{1,40}?)\s*\[([0-9:.]+)\]\s*:\s?(.*)$", re.IGNORECASE)
WS_RE = re.compile(r"\s+")

# A minute given by the model is rounded to 0.1; allow that much either side when matching.
MINUTE_TOLERANCE = 0.1
MAX_REPLY_WINDOW_MIN = 5.0
MAX_REPLY_CHARS = 2000


def norm(text: str | None) -> str:
    return WS_RE.sub(" ", text or "").strip().lower()


def parse_timestamp(ts: str) -> float | None:
    """'0:12:34.567' or '12:34.5' -> minutes; None when not a timestamp."""
    parts = ts.split(":")
    if not 2 <= len(parts) <= 3:
        return None
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        nums = [0.0, *nums]
    h, m, s = nums
    if m >= 60 or s >= 60 or min(nums) < 0:
        return None
    return h * 60 + m + s / 60


def role_of(label: str | None) -> str:
    if not label:
        return "unknown"
    low = label.lower()
    if "prospect" in low:
        return "lead"
    if "sales rep" in low or re.search(r"\brep\b", low):
        return "advisor"
    return "generic"


@dataclass(frozen=True)
class Utterance:
    index: int
    label: str | None
    role: str  # lead | advisor | generic | unknown
    minute: float | None
    text: str
    norm_text: str


@dataclass(frozen=True)
class Transcript:
    """A parsed masked transcript."""

    text: str
    norm_text: str
    utterances: tuple[Utterance, ...]

    @classmethod
    def parse(cls, text: str) -> Transcript:
        utts = []
        for line in text.splitlines():
            if not line.strip():
                continue
            m = LINE_RE.match(line)
            if m:
                label, ts, body = m.group(1).strip(), m.group(2), m.group(3)
                utts.append(
                    Utterance(len(utts), label, role_of(label), parse_timestamp(ts), body, norm(body))
                )
            else:
                utts.append(Utterance(len(utts), None, "unknown", None, line, norm(line)))
        return cls(text, norm(text), tuple(utts))

    @property
    def roles_explicit(self) -> bool:
        return any(u.role in ("lead", "advisor") for u in self.utterances)

    def contains(self, quote: str | None) -> bool:
        q = norm(quote)
        return bool(q) and q in self.norm_text

    def find(self, quote: str | None) -> list[Utterance]:
        """Utterances that hold the whole quote."""
        q = norm(quote)
        if not q:
            return []
        return [u for u in self.utterances if q in u.norm_text]

    def speaker_of(self, quote: str | None) -> str | None:
        """Role of the first utterance holding the quote; None if it spans utterances."""
        found = self.find(quote)
        return found[0].role if found else None

    def only_in_advisor_turns(self, quote: str | None) -> bool:
        """True when every utterance that holds the whole quote is labelled as the advisor's.
        False when any holder is the lead's, generic or unlabelled, and when the quote spans
        utterances (its speaker is then not certain, and the item is not taken away from the lead)."""
        found = self.find(quote)
        return bool(found) and all(u.role == "advisor" for u in found)

    def minute_of(self, quote: str | None) -> float | None:
        found = self.find(quote)
        return found[0].minute if found else None

    def confirmed_pair(self, advisor_quote: str, lead_quote: str) -> bool:
        """The lead's quote is in the utterance directly after the one holding the advisor's quote,
        and the two utterances have different speakers (advisor then lead when roles are labelled)."""
        a, b = norm(advisor_quote), norm(lead_quote)
        if not a or not b:
            return False
        for u in self.utterances[:-1]:
            nxt = self.utterances[u.index + 1]
            if a not in u.norm_text or b not in nxt.norm_text:
                continue
            if u.label is None or nxt.label is None or u.label.lower() == nxt.label.lower():
                continue
            labelled = u.role in ("lead", "advisor") or nxt.role in ("lead", "advisor")
            if labelled and (u.role, nxt.role) != ("advisor", "lead"):
                continue
            return True
        return False

    def cut_reply(
        self, start_minute: float | None, end_minute: float | None, after_minute: float | None
    ) -> tuple[str | None, str]:
        """The advisor's reply cut from the transcript by position.

        Returns (text, reason). Text is the advisor's utterances whose timestamps fall in
        [start, end] (with the rounding tolerance), joined with a space, cut at an utterance
        boundary to MAX_REPLY_CHARS. With generic labels, utterances by any speaker other than
        the one at `after_minute` (the objection) are taken. Reason is "ok" or why nothing was cut.
        """
        if start_minute is None or end_minute is None:
            return None, "no_position"
        if end_minute < start_minute or end_minute - start_minute > MAX_REPLY_WINDOW_MIN:
            return None, "bad_window"
        if after_minute is not None and start_minute < after_minute - MINUTE_TOLERANCE:
            return None, "before_objection"
        lo, hi = start_minute - MINUTE_TOLERANCE, end_minute + MINUTE_TOLERANCE
        in_window = [u for u in self.utterances if u.minute is not None and lo <= u.minute <= hi]
        if self.roles_explicit:
            picked = [u for u in in_window if u.role == "advisor"]
        else:
            objector = None
            if after_minute is not None:
                near = [
                    u
                    for u in self.utterances
                    if u.minute is not None and u.minute <= after_minute + MINUTE_TOLERANCE
                ]
                objector = near[-1].label if near else None
            picked = [u for u in in_window if u.label is not None and u.label != objector]
        if not picked:
            return None, "not_found"
        parts: list[str] = []
        size = 0
        for u in picked:
            body = u.text.strip()
            if parts and size + len(body) + 1 > MAX_REPLY_CHARS:
                break
            parts.append(body)
            size += len(body) + 1
        return " ".join(parts)[:MAX_REPLY_CHARS], "ok"
