"""The output schema of one call under prompt v6 (design 7.6), and of a batch of up to 3 calls.

Shape, per call (the v5 item lists, read one call at a time, with these additions: a taxonomy
code and a primary flag on every persona item, lead-confirmed advisor summaries, promises and
updates to earlier promises, next step and callback, the advisor's reply to each objection as
start and end minutes, current and expected pay, price and discount, logistics flag and a
best-fit persona hint):

    call_key            "C1".."C3", the key the prompt gave the call
    summary             one line, free text (checked: numbers, dates, program names)
    role_source         explicit | inferred | unavailable
    logistics_only      the call held no career talk from the lead at all
    persona_hint        an approved persona code, "NONE", or null
    pain_points, motivations, target_outcomes      [{what, quote, minute, category, is_primary}]
    skill_gaps          the same plus source (self_stated | advisor_diagnosed | ai_assessed) and
                        confidence (high | medium), see "Skill gaps" below
    objections          the same plus outcome and reply_start_minute / reply_end_minute
    questions           [{what, quote, minute, answered}]
    confirmed_summaries [{kind, what, category, advisor_quote, advisor_minute, lead_quote, lead_minute}]
    promises            [{made_by, what, quote, minute, due_text}]
    promise_updates     [{key, status, quote, minute}]
    next_step           {what, quote, minute, callback_text} or null
    ctc                 {current, expected}: each {raw, min, max, quote, minute} or null
    price               {quoted, monthly_emi, discounts, discount_asks}
    lead_story          optional: {story, what_changed} or null (design 7.6, owner decision of
                        2 December 2026). Asked once per prompt, in the section of the latest call.

`lead_story` is not part of CALL_OUTPUT: a section is checked against CALL_OUTPUT without it, and
the story is checked on its own against LEAD_STORY, so a story that fails its checks is dropped
without rejecting the rest of the call. BATCH_OUTPUT documents the whole shape, story included.

Category codes look like PAIN_X01 (letters, underscore, a letter and two digits) or "none"; the
validator checks each against the taxonomy of its list.

Skill gaps (owner decision of 3 December 2026). Three sources, each with its own quote:
  self_stated        the lead names the gap; the quote is the lead's
  advisor_diagnosed  the advisor names it and the lead does not dispute it; the quote is the advisor's
  ai_assessed        the lead never names it outright, but the lead's own words in this call make it
                     highly likely; the quote is the one line of the lead that supports it most
`confidence` (high | medium) is required on every skill gap. Code keeps an ai_assessed gap only at
high confidence and only when its quote sits on one line that is not the advisor's; every other
one is dropped and counted by reason, never an error. self_stated and advisor_diagnosed ignore
`confidence`. An ai_assessed gap is the model's judgement, not the lead's words: it is stored
apart (lead_item.source = ai_assessed), is never counted as stated and never feeds the persona
rule. Changing this shape changes the prompt version (extraction.prompt hashes this schema).
"""

from __future__ import annotations

from typing import Any

from hub_worker.extraction.schema_check import check_schema

CATEGORY_RE = r"[A-Z]{2,6}_[A-Z][0-9]{2}|none"
MAX_TEXT = 200
MAX_QUOTE = 600
MAX_MINUTE = 600


def _s(lo: int = 1, hi: int = MAX_TEXT) -> dict[str, Any]:
    return {"type": "string", "minLength": lo, "maxLength": hi}


def _s_or_null(hi: int = MAX_TEXT) -> dict[str, Any]:
    return {"type": ["string", "null"], "minLength": 1, "maxLength": hi}


MINUTE = {"type": "number", "minimum": 0, "maximum": MAX_MINUTE}
MINUTE_OR_NULL = {"type": ["number", "null"], "minimum": 0, "maximum": MAX_MINUTE}
NUM_OR_NULL = {"type": ["number", "null"], "minimum": 0}


def _obj(props: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}


def _list(item: dict[str, Any], max_items: int) -> dict[str, Any]:
    return {"type": "array", "maxItems": max_items, "items": item}


PERSONA_ITEM_FIELDS = {
    "what": _s(),
    "quote": _s(1, MAX_QUOTE),
    "minute": MINUTE,
    "category": {"type": "string", "pattern": CATEGORY_RE},
    "is_primary": {"type": "boolean"},
}

ITEM = _obj(PERSONA_ITEM_FIELDS)

# skill-gap sources and confidence levels (see "Skill gaps" above)
SELF_STATED = "self_stated"
ADVISOR_DIAGNOSED = "advisor_diagnosed"
AI_ASSESSED = "ai_assessed"
GAP_SOURCES = (SELF_STATED, ADVISOR_DIAGNOSED, AI_ASSESSED)
CONFIDENCES = ("high", "medium")
KEEP_AI_ASSESSED_AT = "high"

GAP_ITEM = _obj(
    {
        **PERSONA_ITEM_FIELDS,
        "source": {"enum": list(GAP_SOURCES)},
        "confidence": {"enum": list(CONFIDENCES)},
    }
)
OBJECTION_ITEM = _obj(
    {
        **PERSONA_ITEM_FIELDS,
        "outcome": {"enum": ["advanced", "neutral", "pushback", "unanswered"]},
        "reply_start_minute": MINUTE_OR_NULL,
        "reply_end_minute": MINUTE_OR_NULL,
    }
)
QUESTION_ITEM = _obj(
    {"what": _s(), "quote": _s(1, MAX_QUOTE), "minute": MINUTE, "answered": {"type": "boolean"}}
)
CONFIRMED_SUMMARY = _obj(
    {
        "kind": {"enum": ["pain_point", "motivation"]},
        "what": _s(),
        "category": {"type": "string", "pattern": CATEGORY_RE},
        "advisor_quote": _s(1, MAX_QUOTE),
        "advisor_minute": MINUTE,
        "lead_quote": _s(1, MAX_QUOTE),
        "lead_minute": MINUTE,
    }
)
PROMISE = _obj(
    {
        "made_by": {"enum": ["advisor", "lead"]},
        "what": _s(),
        "quote": _s(1, MAX_QUOTE),
        "minute": MINUTE,
        "due_text": _s_or_null(80),
    }
)
PROMISE_UPDATE = _obj(
    {
        "key": {"type": "string", "pattern": r"PR-[0-9]{1,3}"},
        "status": {"enum": ["delivered", "replaced", "still_open"]},
        "quote": _s_or_null(MAX_QUOTE),
        "minute": MINUTE_OR_NULL,
    }
)
NEXT_STEP = {
    "type": ["object", "null"],
    "additionalProperties": False,
    "required": ["what", "quote", "minute", "callback_text"],
    "properties": {
        "what": _s(),
        "quote": _s(1, MAX_QUOTE),
        "minute": MINUTE,
        "callback_text": _s_or_null(80),
    },
}
QUANTITY = {
    "type": ["object", "null"],
    "additionalProperties": False,
    "required": ["raw", "min", "max", "quote", "minute"],
    "properties": {
        "raw": _s(1, 80),
        "min": NUM_OR_NULL,
        "max": NUM_OR_NULL,
        "quote": _s(1, MAX_QUOTE),
        "minute": MINUTE,
    },
}
PRICE = {
    "type": ["object", "null"],
    "additionalProperties": False,
    "required": ["raw", "amount", "range_min", "range_max", "currency", "quote", "minute"],
    "properties": {
        "raw": _s(1, 80),
        "amount": NUM_OR_NULL,
        "range_min": NUM_OR_NULL,
        "range_max": NUM_OR_NULL,
        "currency": {"enum": ["INR", "USD", "other"]},
        "quote": _s(1, MAX_QUOTE),
        "minute": MINUTE,
    },
}
DISCOUNT = _obj(
    {
        "label": _s(1, 80),
        "firm": {"type": "boolean"},
        "amount": NUM_OR_NULL,
        "pct": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
        "quote": _s(1, MAX_QUOTE),
        "minute": MINUTE,
    }
)
DISCOUNT_ASK = _obj({"quote": _s(1, MAX_QUOTE), "minute": MINUTE})

CALL_OUTPUT: dict[str, Any] = _obj(
    {
        "call_key": {"type": "string", "pattern": r"C[1-9]"},
        "summary": _s(1, 300),
        "role_source": {"enum": ["explicit", "inferred", "unavailable"]},
        "logistics_only": {"type": "boolean"},
        "persona_hint": {"type": ["string", "null"], "pattern": r"[A-Z0-9_]{1,8}"},
        "pain_points": _list(ITEM, 15),
        "motivations": _list(ITEM, 15),
        "target_outcomes": _list(ITEM, 15),
        "skill_gaps": _list(GAP_ITEM, 15),
        "objections": _list(OBJECTION_ITEM, 15),
        "questions": _list(QUESTION_ITEM, 25),
        "confirmed_summaries": _list(CONFIRMED_SUMMARY, 6),
        "promises": _list(PROMISE, 10),
        "promise_updates": _list(PROMISE_UPDATE, 20),
        "next_step": NEXT_STEP,
        "ctc": _obj({"current": QUANTITY, "expected": QUANTITY}),
        "price": _obj(
            {
                "quoted": PRICE,
                "monthly_emi": PRICE,
                "discounts": _list(DISCOUNT, 6),
                "discount_asks": _list(DISCOUNT_ASK, 6),
            }
        ),
    }
)

# The lead story (design 7.6): free text, so it cannot be quote-checked; code checks its lengths,
# masking, and that every number, date, amount word and program name in it was in the prompt.
STORY_FIELD = "lead_story"
MAX_STORY = 600
MAX_WHAT_CHANGED = 240
LEAD_STORY: dict[str, Any] = {
    "type": ["object", "null"],
    "additionalProperties": False,
    "required": ["story", "what_changed"],
    "properties": {"story": _s(1, MAX_STORY), "what_changed": _s_or_null(MAX_WHAT_CHANGED)},
}

# one call section as the model may return it: CALL_OUTPUT plus the optional story
CALL_SECTION: dict[str, Any] = {
    **CALL_OUTPUT,
    "properties": {**CALL_OUTPUT["properties"], STORY_FIELD: LEAD_STORY},
}

BATCH_OUTPUT: dict[str, Any] = _obj(
    {"calls": {"type": "array", "minItems": 1, "maxItems": 3, "items": CALL_SECTION}}
)

# item lists that carry a taxonomy code, and the taxonomy dimension each one uses
CODED_LISTS = {
    "pain_points": "pain_points",
    "motivations": "motivations",
    "target_outcomes": "target_outcomes",
    "skill_gaps": "skill_gaps",
    "objections": "objections",
}
# list name -> item kind in lead_item and the persona rules
KIND_OF = {
    "pain_points": "pain",
    "motivations": "motivation",
    "target_outcomes": "outcome",
    "skill_gaps": "gap",
    "objections": "objection",
    "questions": "question",
}

check_schema(CALL_OUTPUT)
check_schema(LEAD_STORY)
check_schema(BATCH_OUTPUT)
