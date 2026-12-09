"""Which stored transcript passages a chat prompt carries, and how they are written into it.

Input: the answer of `worker.chat_transcript` (the lead's call index and its stored passages, each
with a full-text rank against the request's own masked question), the record context and the
question. Output: a `TxBlock`, the text of the prompt's transcript part, its refs (`T<call>.<n>`,
kind `transcript`) and the normalised text that was sent (it grounds the answer).

Two modes, both deterministic (no randomness):
- `whole`: the lead's whole stored story (every passage of every stored call) is at most
  `whole_max_chars` long: all of it is sent, in date order, with no ranking.
- `passages`: the index of every call plus chosen passages. Named calls ("call 3", "the first
  call", "last call", "2 Dec", "yesterday") come first, up to half the budget; then by score:
  rank / best rank, + 0.3 when the passage holds the quote of one of the record's newest 10 items
  or exchanges, + 0.15 x recency (1 for the newest call, falling by call), + 0.5 in a named call.
  When fewer than two passages rank above 0 (a generic question), the first and the last two
  passages of the newest stored call and the last passage of the stored call before it go first.
  At most `per_call` passages per call unless the call is named; a passage that does not fit the
  budget is skipped and a smaller one may still fit.
In both modes passages are written in date order (call start, then position), never rank order:
the model reads one story with gaps ("…" marks a gap). Each passage carries its ref on its first
line. Every line is neutralised, so data can never close its block. No id is written.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from hub_worker.chat.context import Ref, day_text, neutralise
from hub_worker.extraction.transcript import norm
from hub_worker.workdays import IST

LEGEND = "Speakers: L = the lead, A = the advisor, S1/S2 = a speaker the transcript does not name."
INDEX_MAX = 30
HEADER_COST = 50  # characters a passage's ref line adds, counted against the budget
_WS = re.compile(r"[ \t\f\v\r]+")

# answer.transcripts.missing keys, from the call index's missing reasons
MISSING_KEYS = ("not_loaded", "not_found", "masking", "over_cap", "no_transcript")
_MISSING = {
    "not_found": "not_found",
    "masking_refused": "masking",
    "sql_refused": "masking",
    "over_query_cap": "over_cap",
    "over_fill_cap": "over_cap",
    "over_cap": "over_cap",
    "too_long": "over_cap",
    "no_transcript": "no_transcript",
}
_MISSING_WORDS = {
    "not_loaded": "transcript not loaded",
    "not_found": "transcript not found",
    "masking": "transcript left out (it could not be cleaned of personal details)",
    "over_cap": "transcript not loaded (over a size limit)",
    "no_transcript": "no transcript",
}

_ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
    "eighth": 8, "ninth": 9, "tenth": 10, "1st": 1, "2nd": 2, "3rd": 3, "4th": 4, "5th": 5,
}  # fmt: skip
_MONTHS = {
    m: i
    for i, names in enumerate(
        (
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ),
        1,
    )
    for m in names
}
_MONTH_RE = "|".join(sorted(_MONTHS, key=len, reverse=True))
_CALL_NO = re.compile(r"\bcall\s*(?:no\.?|number|#)?\s*(\d{1,3})\b", re.IGNORECASE)
_ORDINAL = re.compile(r"\b(" + "|".join(_ORDINALS) + r")\s+call\b", re.IGNORECASE)
_LAST = re.compile(r"\b(?:last|latest|newest|most recent|recent)\s+call\b", re.IGNORECASE)
_PREVIOUS = re.compile(r"\b(?:previous|earlier|prior)\s+call\b|\bcall\s+before\b", re.IGNORECASE)
_DAY_MONTH = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MONTH_RE})\b", re.IGNORECASE)
_MONTH_DAY = re.compile(rf"\b({_MONTH_RE})\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", re.IGNORECASE)
_YESTERDAY = re.compile(r"\byesterday\b", re.IGNORECASE)


# ------------------------------------------------------------------ the call index
@dataclass(frozen=True)
class CallEntry:
    """One call of the lead, oldest first; `no` is the number shown (the call's own, or the next
    free one in date order when it has none, then `numbered` is False)."""

    call_id: str
    no: int
    numbered: bool
    call_no: int | None
    started_at: str | None
    day: date | None
    duration_ms: int | None
    connected: bool | None
    stored: bool
    missing: str | None  # a MISSING_KEYS key when not stored


def _when(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(IST) if dt.tzinfo is not None else dt


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def call_index(calls: Iterable[Mapping[str, Any]]) -> list[CallEntry]:
    """The calls oldest first, each with the number it is shown under."""
    rows = [c for c in calls if isinstance(c, Mapping) and isinstance(c.get("call_id"), str)]
    rows.sort(key=lambda c: (str(c.get("started_at") or ""), str(c.get("call_id"))))
    used = {n for c in rows if (n := _int(c.get("call_no"))) is not None}
    out: list[CallEntry] = []
    top = 0
    for c in rows:
        no = _int(c.get("call_no"))
        numbered = no is not None
        if no is None:
            no = top + 1
            while no in used:
                no += 1
            used.add(no)
        top = max(top, no)
        when = _when(c.get("started_at"))
        stored = bool(c.get("stored"))
        missing = None
        if not stored:
            reason = c.get("missing_reason")
            missing = _MISSING.get(str(reason), "not_loaded") if reason else "not_loaded"
        out.append(CallEntry(
            c["call_id"], no, numbered, _int(c.get("call_no")),
            c.get("started_at") if isinstance(c.get("started_at"), str) else None,
            when.date() if when is not None else None, _int(c.get("duration_ms")),
            c.get("connected") if isinstance(c.get("connected"), bool) else None, stored, missing,
        ))  # fmt: skip
    return out


def _today(value: object) -> date | None:
    if isinstance(value, str) and len(value) >= 10:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def named_calls(question: str, index: Sequence[CallEntry], today: object = None) -> list[int]:
    """The shown numbers of the calls the question names, at most 5, in the order named."""
    if not index:
        return []
    out: list[int] = []

    def add(no: int) -> None:
        if no not in out and any(e.no == no for e in index):
            out.append(no)

    for m in _CALL_NO.finditer(question):
        add(int(m.group(1)))
    for m in _ORDINAL.finditer(question):
        k = _ORDINALS[m.group(1).lower()]
        if k <= len(index):
            add(index[k - 1].no)
    if _LAST.search(question):
        add(index[-1].no)
    if _PREVIOUS.search(question) and len(index) >= 2:
        add(index[-2].no)
    days: list[tuple[int, int]] = []
    for m in _DAY_MONTH.finditer(question):
        days.append((_MONTHS[m.group(2).lower()], int(m.group(1))))
    for m in _MONTH_DAY.finditer(question):
        days.append((_MONTHS[m.group(1).lower()], int(m.group(2))))
    t = _today(today)
    if t is not None and _YESTERDAY.search(question):
        y = t - timedelta(days=1)
        days.append((y.month, y.day))
    for month, day in days:
        for e in index:
            if e.day is not None and (e.day.month, e.day.day) == (month, day):
                add(e.no)
    return out[:5]


# ------------------------------------------------------------------ passages
@dataclass(frozen=True)
class Passage:
    call_id: str
    seq: int
    at_s: int
    text: str
    rank: float

    @property
    def cost(self) -> int:
        return len(self.text) + HEADER_COST


def _passages(found: Mapping[str, Any], index: Sequence[CallEntry]) -> list[Passage]:
    known = {e.call_id for e in index if e.stored}
    out = []
    for p in found.get("passages") or []:
        if not isinstance(p, Mapping) or p.get("call_id") not in known:
            continue
        seq, text = _int(p.get("seq")), p.get("text")
        if seq is None or not isinstance(text, str) or not text.strip():
            continue
        at = _int(p.get("at_s"))
        rank = p.get("rank")
        r = float(rank) if isinstance(rank, int | float) and not isinstance(rank, bool) else 0.0
        out.append(Passage(str(p["call_id"]), seq, -1 if at is None else at, text, max(0.0, r)))
    return out


@dataclass
class TxBlock:
    """The transcript part of one prompt and what the checks and the stored answer need."""

    text: str  # the data inside the block (the caller wraps it in the nonce markers)
    refs: dict[str, Ref]
    hay: str  # normalised text of the passages sent (with their speaker codes)
    sent: list[str]  # the passages sent, as written (for the quote check)
    mode: str  # whole | passages
    calls: int
    calls_stored: int
    calls_used: int
    passages: int
    chars: int  # characters of the passages sent
    missing: dict[str, int] = field(default_factory=dict)


def _quotes(context: Mapping[str, Any]) -> list[str]:
    """Normalised quotes of the record's newest 10 items and exchanges."""
    items = [x for x in context.get("items") or [] if isinstance(x, Mapping)]
    items.sort(key=lambda x: str(x.get("call_started_at") or ""), reverse=True)
    out = [norm(str(x.get("quote"))) for x in items[:10] if x.get("quote")]
    ex = [x for x in context.get("exchanges") or [] if isinstance(x, Mapping)]
    out += [norm(str(x.get("lead_quote"))) for x in ex[:10] if x.get("lead_quote")]
    return [q for q in out if len(q) >= 8]


def pick(
    found: Mapping[str, Any],
    question: str,
    context: Mapping[str, Any],
    *,
    budget: int,
    per_call: int,
    whole_max: int,
) -> tuple[list[Passage], str, list[CallEntry]]:
    """(passages to send in date order, mode, the call index)."""
    index = call_index(found.get("calls") or [])
    passages = _passages(found, index)
    order = {e.call_id: i for i, e in enumerate(index)}
    in_date_order = sorted(passages, key=lambda p: (order[p.call_id], p.seq))
    stored_parts = sum(
        _int(c.get("parts")) or 0
        for c in found.get("calls") or []
        if isinstance(c, Mapping) and c.get("stored")
    )
    whole_cost = sum(p.cost for p in passages)
    if whole_max > 0 and passages and whole_cost <= whole_max and len(passages) >= stored_parts:
        return in_date_order, "whole", index
    if not passages or budget <= 0:
        return [], "passages", index

    by_no = {e.no: e for e in index}
    named_ids = {by_no[n].call_id for n in named_calls(question, index, context.get("today")) if n in by_no}
    stored_order = [e.call_id for e in index if e.stored]
    recency = {cid: 1.0 / (1 + k) for k, cid in enumerate(reversed(stored_order))}
    best = max((p.rank for p in passages), default=0.0)
    quotes = _quotes(context)

    def score(p: Passage) -> float:
        s = p.rank / best if best > 0 else 0.0
        if quotes:
            t = norm(p.text)
            if any(q in t for q in quotes):
                s += 0.3
        s += 0.15 * recency.get(p.call_id, 0.0)
        if p.call_id in named_ids:
            s += 0.5
        return s

    def key(p: Passage) -> tuple[float, int, int]:
        return (-score(p), -order[p.call_id], p.seq)

    chosen: dict[tuple[str, int], Passage] = {}
    per: Counter[str] = Counter()
    used = 0

    def take(p: Passage, cap: int) -> None:
        nonlocal used
        k = (p.call_id, p.seq)
        if k in chosen or used + p.cost > cap:
            return
        if p.call_id not in named_ids and per[p.call_id] >= per_call:
            return
        chosen[k] = p
        per[p.call_id] += 1
        used += p.cost

    # 1. named calls, their best passages first, up to half the budget
    for p in sorted((p for p in passages if p.call_id in named_ids), key=key):
        take(p, budget // 2)
    # 2. a generic question: how the newest calls began and ended
    if sum(1 for p in passages if p.rank > 0) < 2 and stored_order:
        newest = [p for p in in_date_order if p.call_id == stored_order[-1]]
        generic = [*newest[:1], *newest[-2:]]
        if len(stored_order) >= 2:
            before = [p for p in in_date_order if p.call_id == stored_order[-2]]
            generic += before[-1:]
        for p in generic:
            take(p, budget)
    # 3. the rest by score
    for p in sorted(passages, key=key):
        take(p, budget)
    picked = sorted(chosen.values(), key=lambda p: (order[p.call_id], p.seq))
    return picked, "passages", index


# ------------------------------------------------------------------ rendering
def _line(text: str) -> str:
    return _WS.sub(" ", neutralise(text)).strip()


def _minutes(ms: int | None) -> str:
    return "" if ms is None else f"{max(1, round(ms / 60000))} min"


def _call_words(e: CallEntry) -> str:
    day = day_text(e.started_at, year=False)
    if e.numbered:
        return f"call {e.no}" + (f", {day}" if day else "")
    return f"a call on {day} (refs T{e.no})" if day else f"a call (refs T{e.no})"


def _label(e: CallEntry, minute: int | None) -> str:
    day = day_text(e.started_at, year=False)
    if e.numbered:
        head = f"Call {e.no}, {day}" if day else f"Call {e.no}"
    else:
        head = f"Call on {day}" if day else "Call"
    return head + (f", at minute {minute}" if minute is not None else "")


def _index_lines(index: Sequence[CallEntry]) -> list[str]:
    shown = list(index[-INDEX_MAX:])
    lines = ["Calls (oldest first):"]
    if len(index) > len(shown):
        lines.append(f"and {len(index) - len(shown)} older calls")
    for e in shown:
        parts = [_call_words(e)]
        if e.duration_ms is not None:
            parts.append(_minutes(e.duration_ms))
        if e.stored:
            parts.append("transcript stored")
        elif e.connected is False and e.missing in ("not_loaded", "no_transcript"):
            parts.append("not connected, no transcript")
        else:
            parts.append(_MISSING_WORDS[e.missing or "not_loaded"])
        lines.append(_line(" · ".join(parts)))
    return lines


def render_block(
    found: Mapping[str, Any], picked: Sequence[Passage], mode: str, index: Sequence[CallEntry]
) -> TxBlock:
    """The transcript part (unwrapped), its refs and figures."""
    by_id = {e.call_id: e for e in index}
    refs: dict[str, Ref] = {}
    lines = [LEGEND, *_index_lines(index)]
    if mode == "whole":
        lines.append("## The call transcripts (every stored call, date order)")
    else:
        lines.append("## Transcript passages (date order; … marks parts left out)")
    sent: list[str] = []
    prev: tuple[str, int] | None = None
    chars = 0
    for p in picked:
        e = by_id[p.call_id]
        minute = p.at_s // 60 if p.at_s >= 0 else None
        ref = f"T{e.no}.{p.seq}"
        refs[ref] = Ref(
            ref, "transcript", _label(e, minute), e.call_id, e.call_no, e.started_at, minute=minute
        )
        adjacent = prev is not None and prev == (p.call_id, p.seq - 1)
        if prev is not None and not adjacent and mode != "whole":
            lines.append("…")
        where = f"from minute {minute}" if minute is not None else "time not known"
        if adjacent:
            lines.append(f"{ref} · {where}")
        else:
            lines.append(_line(f"{ref} · {_call_words(e)}, {where}"))
        body = [_line(x) for x in p.text.split("\n")]
        body = [x for x in body if x]
        lines.extend(body)
        text = "\n".join(body)
        sent.append(text)
        chars += len(text)
        prev = (p.call_id, p.seq)
    if not picked:
        lines.append("(no passages)")
    missing: Counter[str] = Counter(e.missing for e in index if not e.stored and e.missing)
    stored = sum(1 for e in index if e.stored)
    return TxBlock(
        text="\n".join(lines), refs=refs, hay=norm(" ".join(sent)), sent=sent, mode=mode, calls=len(index),
        calls_stored=stored, calls_used=len({p.call_id for p in picked}), passages=len(picked), chars=chars,
        missing={k: int(missing[k]) for k in MISSING_KEYS if missing[k]},
    )  # fmt: skip


def build(
    found: Mapping[str, Any],
    question: str,
    context: Mapping[str, Any],
    *,
    budget: int,
    per_call: int,
    whole_max: int,
) -> TxBlock:
    """`pick`, then `render_block`."""
    picked, mode, index = pick(
        found, question, context, budget=budget, per_call=per_call, whole_max=whole_max
    )
    return render_block(found, picked, mode, index)
