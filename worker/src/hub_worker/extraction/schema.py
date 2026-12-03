"""The output schema of one call under prompt v6 (design 7.6, v6.2), and of a batch of up to 3 calls.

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
    advisor_factors     [{what, category, quote, minute, quote_speaker, is_primary}], see "Advisor
                        factors" below (prompt v6.2)
    lead_story          optional: {story, what_changed} or null (design 7.6, owner decision of
                        2 December 2026). Asked once per prompt, in the section of the latest call.
    not_enrolled        optional: {side, lead_reason, advisor_reason, reasoning, confidence} or null,
                        asked in the same section as the story, see "Why not enrolled" below

`lead_story` and `not_enrolled` are not part of CALL_OUTPUT: a section is checked against
CALL_OUTPUT without them, and each is checked on its own (LEAD_STORY, NOT_ENROLLED), so one that
fails its checks is dropped without rejecting the rest of the call. BATCH_OUTPUT documents the whole
shape, both included.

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

Advisor factors (owner decision of 3 December 2026, prompt v6.2). Every section lists what the
ADVISOR said or failed to do in THIS call that made enrolling less likely, and that the transcript
itself shows; `[]` when there is none (a correct answer). Each has a code of the taxonomy dimension
`advisor_factors` (prefix ADV_) or "none", a verbatim quote and `quote_speaker`:
  advisor  the quote is the advisor's own line
  lead     only for something the advisor did NOT do: the lead's line that got no answer
Code checks the quote as for every item and the speaker against `quote_speaker` (an "advisor"
quote must lie only in the advisor's turns; a "lead" quote on one line that is not the advisor's);
a factor that fails is dropped and counted by reason, never an error. At most one is primary. Code
keeps at most MAX_ADVISOR_FACTORS per call (the primary first, then in the answer's order) and
counts the rest; more than MAX_ADVISOR_FACTORS_SHAPE is a malformed answer. Advisor factors are
never items of the lead: they are stored apart and never feed the persona rule or any list or
statistic of what the lead said.

Why not enrolled (same decision). In the section that carries the story, `not_enrolled` is the
model's reading of why this lead has not enrolled so far, across all of its calls:
  side            lead | advisor | both | unclear
  lead_reason     the objection category (an OBJ code of the existing taxonomy) that most stands
                  between the lead and enrolling, "none" (a reason on the lead's side that fits no
                  category), or null (none on the lead's side)
  advisor_reason  the same for the advisor's side, with an ADV code
  reasoning       2 to 4 plain sentences, at most MAX_REASONING characters
  confidence      high | medium | low
null in every other section, and null when the calls give too little to judge. Code checks the
reasoning as it checks the story; code grounds both reasons in the lead's stored or just-extracted
objection items and advisor factors and sets `side` from them (the pipeline). No reasoning without
its evidence: a given reason that is unknown or does not ground refuses the whole note.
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

# advisor factors (see "Advisor factors" above)
ADVISOR_FACTORS_FIELD = "advisor_factors"
MAX_ADVISOR_FACTORS = 3  # kept per call by code
MAX_ADVISOR_FACTORS_SHAPE = 6  # more than this in one section is a malformed answer
QUOTE_SPEAKERS = ("advisor", "lead")
ADVISOR_FACTOR = _obj(
    {
        "what": _s(),
        "category": {"type": "string", "pattern": CATEGORY_RE},
        "quote": _s(1, MAX_QUOTE),
        "minute": MINUTE,
        "quote_speaker": {"enum": list(QUOTE_SPEAKERS)},
        "is_primary": {"type": "boolean"},
    }
)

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
        ADVISOR_FACTORS_FIELD: _list(ADVISOR_FACTOR, MAX_ADVISOR_FACTORS_SHAPE),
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

# Why the lead has not enrolled (see "Why not enrolled" above): asked with the story, checked on
# its own like the story, grounded by the pipeline.
NOT_ENROLLED_FIELD = "not_enrolled"
SIDES = ("lead", "advisor", "both", "unclear")
NOTE_CONFIDENCES = ("high", "medium", "low")
MAX_REASONING = 500
_REASON = {"type": ["string", "null"], "pattern": CATEGORY_RE}
NOT_ENROLLED: dict[str, Any] = {
    "type": ["object", "null"],
    "additionalProperties": False,
    "required": ["side", "lead_reason", "advisor_reason", "reasoning", "confidence"],
    "properties": {
        "side": {"enum": list(SIDES)},
        "lead_reason": _REASON,
        "advisor_reason": _REASON,
        "reasoning": _s(1, MAX_REASONING),
        "confidence": {"enum": list(NOTE_CONFIDENCES)},
    },
}

# one call section as the model may return it: CALL_OUTPUT plus the optional story and note
CALL_SECTION: dict[str, Any] = {
    **CALL_OUTPUT,
    "properties": {**CALL_OUTPUT["properties"], STORY_FIELD: LEAD_STORY, NOT_ENROLLED_FIELD: NOT_ENROLLED},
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
check_schema(NOT_ENROLLED)
check_schema(BATCH_OUTPUT)
