"""The lead card (`lead_insight.card`) rebuilt from all of the lead's stored items, call summaries
and pay quotes. A pure function of those inputs: the order they arrive in never matters.

Keys (design 5.1): summary, situation, pains, motivations, gaps, outcomes, objections, questions,
call_summaries, pay_quotes, and `story` when there is one (design 7.6).
- `summary` is the one-line summary of the latest call (by start time) that has one.
- `situation` came from the earlier whole-lead read; a per-call read does not produce it, so it is
  carried over from the previous card unchanged when there is one, else None.
- `story` = {text, what_changed, as_of_call_id, as_of_call_at, calls_covered, model, stale}: the
  story this run's read wrote, when it passed its checks; otherwise the previous card's story,
  carried over with `stale` true (a call was analysed after it and did not replace it); absent
  when there was never one. Display only: nothing else reads it.
- Item lists hold the lead's own items only; lead-confirmed advisor summaries stay out (they are
  the advisor's words and only feed the persona rule under owner decision O3), and so do skill
  gaps the model assessed (`ai_assessed`: its judgement, not the lead's words; the lead page reads
  them from lead_item beside the advisor's gaps).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from hub_worker.analysis.rows import LeadItemRow

CARD_LISTS = {
    "pain": "pains",
    "motivation": "motivations",
    "gap": "gaps",
    "outcome": "outcomes",
    "objection": "objections",
    "question": "questions",
}


@dataclass(frozen=True)
class CallSummary:
    call_id: str
    started_at: datetime
    summary: str | None


@dataclass(frozen=True)
class PayQuote:
    call_id: str
    started_at: datetime
    quote: Mapping[str, Any]  # {"field", "raw", "quote", "minute"}


def _item_key(it: LeadItemRow) -> tuple[Any, ...]:
    minute = it.minute if it.minute is not None else float("inf")
    return (it.call_started_at, it.call_id, minute, it.item_id)


def _item_entry(it: LeadItemRow) -> dict[str, Any]:
    return {
        "item_id": it.item_id,
        "call_id": it.call_id,
        "call_started_at": it.call_started_at.isoformat(),
        "what": it.what,
        "quote": it.quote,
        "minute": it.minute,
        "category": it.category,
        "is_primary": it.is_primary,
        "method": it.method,
        "detail": dict(sorted(it.detail.items())),
    }


def build_lead_card(
    items: Iterable[LeadItemRow],
    summaries: Iterable[CallSummary],
    pay_quotes: Iterable[PayQuote],
    previous_card: Mapping[str, Any] | None = None,
    story: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    stated = sorted((it for it in items if it.source == "stated"), key=_item_key)
    card: dict[str, Any] = {
        "summary": None,
        "situation": (previous_card or {}).get("situation"),
    }
    for kind, key in CARD_LISTS.items():
        card[key] = [_item_entry(it) for it in stated if it.kind == kind]

    ordered: Sequence[CallSummary] = sorted(
        (s for s in summaries if s.summary), key=lambda s: (s.started_at, s.call_id)
    )
    card["call_summaries"] = [
        {"call_id": s.call_id, "started_at": s.started_at.isoformat(), "summary": s.summary} for s in ordered
    ]
    card["summary"] = ordered[-1].summary if ordered else None

    pays = sorted(
        pay_quotes,
        key=lambda p: (p.started_at, p.call_id, str(p.quote.get("field")), str(p.quote.get("quote"))),
    )
    card["pay_quotes"] = [
        {"call_id": p.call_id, "started_at": p.started_at.isoformat(), **dict(p.quote)} for p in pays
    ]
    previous_story = (previous_card or {}).get("story")
    if story is not None:
        card["story"] = dict(story)
    elif isinstance(previous_story, Mapping):
        card["story"] = {**previous_story, "stale": True}
    return card
