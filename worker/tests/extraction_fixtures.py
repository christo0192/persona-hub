"""Invented transcripts and model answers for the extraction tests."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from typing import Any

CALL_1 = "\n".join(
    [
        "Speaker Sales Rep - 1 [0:00:05.000]: Hello, this is the advisor from Acme Academy. How are you?",
        "Speaker Prospect [0:00:09.500]: I am fine. I lost my job last month and I am still at home.",
        "Speaker Sales Rep - 1 [0:01:10.000]: So you are looking for a fresh start quickly?",
        "Speaker Prospect [0:01:15.000]: Yes, exactly, I need a job fast.",
        "Speaker Prospect [0:02:00.000]: The fee of 2.5 lakh is too high for me right now.",
        "Speaker Sales Rep - 1 [0:02:30.000]: We have an EMI option of 12,000 per month.",
        "Speaker Sales Rep - 1 [0:03:00.000]: Many people in your place joined and found roles.",
        "Speaker Prospect [0:04:00.000]: I am weak at puzzles honestly.",
        "Speaker Prospect [0:05:00.000]: My current pay was 8 LPA and I want 12 LPA.",
        "Speaker Sales Rep - 1 [0:06:00.000]: I will send you the fee plan in writing by Monday.",
        "Speaker Prospect [0:06:30.000]: Okay, call me on Saturday morning then.",
        "Speaker Prospect [0:07:00.000]: Can you give some discount?",
        "Speaker Sales Rep - 1 [0:07:20.000]: For you I can do 20,000 off, so the fee becomes 2.3 lakh.",
    ]
)

CALL_2 = "\n".join(
    [
        "Speaker A [0:00:03.000]: Hi, calling about the Cloud Track you asked about.",
        "Speaker B [0:00:08.000]: My commute is three hours a day and it is killing me.",
        "Speaker A [0:00:20.000]: So the travel is the main thing pushing you?",
        "Speaker B [0:00:25.000]: Yes, that is it.",
    ]
)

# Monday 30 Nov 2026, 11:00 IST
CALL_1_START = datetime(2026, 11, 30, 5, 30, tzinfo=UTC)
CALL_2_START = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)


def item(
    what: str, quote: str, minute: float, category: str = "none", primary: bool = False
) -> dict[str, Any]:
    return {"what": what, "quote": quote, "minute": minute, "category": category, "is_primary": primary}


def gap(
    quote: str,
    source: str,
    confidence: str = "high",
    *,
    category: str = "GAP_E01",
    minute: float = 1.0,
    primary: bool = False,
) -> dict[str, Any]:
    """One skill-gap item as the model returns it (prompt v6.1)."""
    base = item(f"gap: {quote[:20]}", quote, minute, category, primary)
    return dict(base, source=source, confidence=confidence)


def section_1() -> dict[str, Any]:
    """A fully valid answer section for CALL_1 under key C1."""
    return {
        "call_key": "C1",
        "summary": "Lead lost a job, found the 2.5 lakh fee high and was offered 20,000 off.",
        "role_source": "explicit",
        "logistics_only": False,
        "persona_hint": None,
        "pain_points": [
            item(
                "lost job, still at home",
                "I lost my job last month and I am still at home",
                0.2,
                "PAIN_E01",
                True,
            )
        ],
        "motivations": [],
        "target_outcomes": [],
        "skill_gaps": [
            dict(
                item("weak at puzzles", "I am weak at puzzles honestly", 4.0, "GAP_E01"),
                source="self_stated",
                confidence="high",
            )
        ],
        "objections": [
            dict(
                item("fee too high", "The fee of 2.5 lakh is too high for me", 2.0, "OBJ_E01", True),
                outcome="neutral",
                reply_start_minute=2.5,
                reply_end_minute=3.0,
            )
        ],
        "questions": [
            {
                "what": "asks for a discount",
                "quote": "Can you give some discount?",
                "minute": 7.0,
                "answered": True,
            }
        ],
        "confirmed_summaries": [
            {
                "kind": "motivation",
                "what": "wants a fresh start fast",
                "category": "MOT_E01",
                "advisor_quote": "So you are looking for a fresh start quickly?",
                "advisor_minute": 1.2,
                "lead_quote": "Yes, exactly, I need a job fast.",
                "lead_minute": 1.3,
            }
        ],
        "promises": [
            {
                "made_by": "advisor",
                "what": "send the fee plan in writing",
                "quote": "I will send you the fee plan in writing by Monday",
                "minute": 6.0,
                "due_text": "by Monday",
            }
        ],
        "promise_updates": [],
        "next_step": {
            "what": "callback on Saturday",
            "quote": "call me on Saturday morning then",
            "minute": 6.5,
            "callback_text": "Saturday morning",
        },
        "ctc": {
            "current": {
                "raw": "8 LPA",
                "min": 8,
                "max": 8,
                "quote": "My current pay was 8 LPA",
                "minute": 5.0,
            },
            "expected": {"raw": "12 LPA", "min": 12, "max": 12, "quote": "I want 12 LPA", "minute": 5.0},
        },
        "price": {
            "quoted": {
                "raw": "2.5 lakh",
                "amount": 250000,
                "range_min": None,
                "range_max": None,
                "currency": "INR",
                "quote": "The fee of 2.5 lakh is too high",
                "minute": 2.0,
            },
            "monthly_emi": {
                "raw": "12,000 per month",
                "amount": 12000,
                "range_min": None,
                "range_max": None,
                "currency": "INR",
                "quote": "We have an EMI option of 12,000 per month.",
                "minute": 2.5,
            },
            "discounts": [
                {
                    "label": "personal discount",
                    "firm": True,
                    "amount": 20000,
                    "pct": None,
                    "quote": "For you I can do 20,000 off",
                    "minute": 7.3,
                }
            ],
            "discount_asks": [{"quote": "Can you give some discount?", "minute": 7.0}],
        },
        "advisor_factors": [],
    }


def section_2() -> dict[str, Any]:
    s = section_1()
    s.update(
        call_key="C2",
        summary="Lead asked about the Cloud Track and named a long commute.",
        role_source="inferred",
        pain_points=[item("long commute", "My commute is three hours a day", 0.1, "PAIN_E09", True)],
        skill_gaps=[],
        objections=[],
        questions=[],
        confirmed_summaries=[],
        promises=[],
        next_step=None,
        ctc={"current": None, "expected": None},
        price={"quoted": None, "monthly_emi": None, "discounts": [], "discount_asks": []},
    )
    return s


def answer(*sections: dict[str, Any]) -> str:
    return json.dumps({"calls": [copy.deepcopy(s) for s in sections]})
