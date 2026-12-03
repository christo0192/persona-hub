"""Strict validation of the model's answer for a prompt of 1 to 3 calls (design 7.6, 7.8).

Two levels:
1. Shape. The answer must be one JSON object `{"calls": [...]}` and every call section must match
   the v6 schema exactly (no missing or extra fields, right types and ranges). A call whose
   section fails, is missing, or appears twice is rejected whole and can be retried alone.
   Sections with keys the prompt did not use are ignored and counted.
2. Content, per call, all deterministic, against that call's own masked transcript only:
   - every quote must be verbatim after normalisation; an item whose quote fails is dropped and
     counted, so a quote attributed to the wrong call in a batch is caught;
   - a category code that is not in the approved taxonomy for its list becomes "none" (counted);
   - at most one primary per list: later flags are cleared (counted);
   - a skill gap the model assessed (`ai_assessed`, schema "Skill gaps") is kept only at high
     confidence and only when its verbatim quote sits on one line that is not the advisor's
     (one line of the lead's; generic labels are accepted as for `self_stated`). Otherwise it
     is dropped and counted by reason: `gap_ai_dropped_medium`, `gap_ai_dropped_not_one_line`,
     `gap_ai_dropped_advisor_line`; kept ones are counted as `gap_ai_kept`. `self_stated` and
     `advisor_diagnosed` gaps are checked as before and their `confidence` is ignored;
   - a lead-confirmed summary needs both quotes verbatim and the lead's turn directly after the
     advisor's, else it is dropped;
   - the advisor's reply to an objection is cut from the transcript by code from the minutes the
     model gives; the model never supplies that text;
   - promise update keys must be keys the prompt passed; "delivered" and "replaced" need a
     verbatim quote; anything else is dropped and the promise stays open;
   - due and callback dates are resolved by code, and only from wording found in the call;
   - quantities keep their value only when the quote is verbatim and the spoken figure (`raw`)
     is inside the quote;
   - the one-line summary is dropped if it holds a number, a month or weekday, an amount word or
     a program name that the call does not contain;
   - the lead story (design 7.6), asked in one section only, goes through the same check against
     what was sent: the masked text of every call in the prompt (all of one lead) and the lead
     digest. It is dropped, never the call, when its shape or lengths are wrong or a fact is not
     found; a story in a section that was not asked for one is dropped. Each drop is counted.
     A missing story is not an error. Masking of the story is checked by the pipeline.
   - advisor factors (prompt v6.2, schema "Advisor factors"): the quote must be verbatim and on
     one line, and its speaker must agree with `quote_speaker` (an "advisor" quote only in the
     advisor's turns; a "lead" quote on a line that is not the advisor's). Otherwise the factor is
     dropped and counted: `advisor_factor_dropped_quote`, `advisor_factor_dropped_not_one_line`,
     `advisor_factor_dropped_speaker`. A code outside the advisor dimension becomes "none"
     (counted as `unknown_category`), later primary flags are cleared, and at most 3 are kept (the
     primary first, then in the answer's order; the rest counted as
     `advisor_factor_dropped_over_cap`). Kept ones are counted as `advisor_factor_kept`;
   - why the lead has not enrolled (`not_enrolled`, schema "Why not enrolled"), asked in the story's
     section only, is checked like the story: dropped, never the call, when its shape or length is
     wrong, its reasoning holds a fact not found in what was sent, or it comes in a section that
     was not asked for it (each counted as `not_enrolled_dropped_*`). A reason code that is not an
     objection code (lead side) or an advisor-factor code (advisor side) of the taxonomy refuses
     the whole note (`not_enrolled_<side>_reason_unknown` and
     `not_enrolled_dropped_unknown_reason`): its reasoning was written for that reason. Grounding
     the reasons in the lead's items and setting the side is the pipeline's job.
Item minutes are taken from the transcript line that holds the quote where there is one.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from hub_worker.extraction.dates import resolve_due
from hub_worker.extraction.prompt import CallInput, Prompt
from hub_worker.extraction.schema import (
    ADVISOR_FACTORS_FIELD,
    AI_ASSESSED,
    CALL_OUTPUT,
    CODED_LISTS,
    KEEP_AI_ASSESSED_AT,
    KIND_OF,
    LEAD_STORY,
    MAX_ADVISOR_FACTORS,
    NOT_ENROLLED,
    NOT_ENROLLED_FIELD,
    STORY_FIELD,
)
from hub_worker.extraction.schema_check import validate as schema_validate
from hub_worker.extraction.taxonomy import ADVISOR_FACTORS, SummaryTerms, Taxonomy
from hub_worker.extraction.transcript import Transcript, norm
from hub_worker.persona import HINT_NONE, CallSignal, Item

# "may" is left out: in a summary it is almost always the verb
_MONTH_WORDS = frozenset(
    [
        "january",
        "february",
        "march",
        "april",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
        "jan",
        "feb",
        "mar",
        "apr",
        "jun",
        "jul",
        "aug",
        "sep",
        "sept",
        "oct",
        "nov",
        "dec",
    ]
)
_DAY_WORDS = frozenset("monday tuesday wednesday thursday friday saturday sunday".split())  # noqa: SIM905
_AMOUNT_WORDS = frozenset(("lakh", "lakhs", "crore", "crores", "lpa"))
_CHECKED_WORDS = _MONTH_WORDS | _DAY_WORDS | _AMOUNT_WORDS
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
# codes and keys in the digest carry digits that were never said: they do not vouch for a number
_DIGEST_CODES = re.compile(r"\b(?:[a-z]{2,6}_[a-z][0-9]{2}|pr-[0-9]{1,3})\b")


def parse_json_answer(text: str | None) -> Any | None:
    """The JSON object in a model answer (pipeline 08 `extract_json`: tolerate a fence or prose
    around one object; nothing else is repaired)."""
    if not text:
        return None
    t = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        return json.loads(t)
    except ValueError:
        pass
    i, j = t.find("{"), t.rfind("}")
    if 0 <= i < j:
        try:
            return json.loads(t[i : j + 1])
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class ExtractedItem:
    list_name: str
    kind: str
    what: str
    quote: str
    minute: float | None
    category: str | None  # None for questions and for "none"
    is_primary: bool
    speaker: str | None  # lead | advisor | generic | unknown, or None when not on one line
    source: str | None = None  # skill gaps: self_stated | advisor_diagnosed | ai_assessed
    confidence: str | None = None  # skill gaps: high | medium (kept ai_assessed gaps are high)
    # the quote lies only in advisor turns: not the lead's words, so never scored for a persona
    in_advisor_turn: bool = False
    outcome: str | None = None  # objections
    advisor_turn: str | None = None  # objections: cut from the transcript by code
    advisor_turn_check: str | None = None
    answered: bool | None = None  # questions


@dataclass(frozen=True)
class ConfirmedSummary:
    kind: str  # pain | motivation
    what: str
    category: str | None
    advisor_quote: str
    lead_quote: str
    minute: float | None


@dataclass(frozen=True)
class ExtractedPromise:
    made_by: str
    what: str
    quote: str
    minute: float | None
    made_on: date
    due_on: date | None  # only when stated in the call; else the read-time default applies
    due_source: str  # stated | default_2_working_days


@dataclass(frozen=True)
class PromiseUpdate:
    key: str
    status: str  # delivered | replaced | still_open
    quote: str | None


@dataclass(frozen=True)
class NextStep:
    what: str
    quote: str
    minute: float | None
    callback_on: date | None


@dataclass(frozen=True)
class LeadStory:
    """The model's story of the lead across calls, after the validator's checks (display only)."""

    text: str
    what_changed: str | None


@dataclass(frozen=True)
class AdvisorFactor:
    """Something the advisor said or failed to do on the call that made enrolling less likely,
    after the validator's checks (schema "Advisor factors"). Never an item of the lead."""

    what: str
    category: str | None  # an ADV code, or None for "none" and unknown codes
    quote: str
    minute: float | None
    quote_speaker: str  # advisor | lead (the lead's line that got no answer)
    is_primary: bool


@dataclass(frozen=True)
class NotEnrolled:
    """The model's reading of why the lead has not enrolled, after the validator's checks. Each
    reason is a taxonomy code of its side, "none" (a reason that fits no category) or None (no
    reason on that side). `side` is as the model gave it: the pipeline grounds the reasons in the
    lead's items and recomputes it."""

    side: str
    lead_reason: str | None
    advisor_reason: str | None
    reasoning: str
    confidence: str


@dataclass(frozen=True)
class CallAnalysis:
    call_id: str
    call_key: str
    summary: str | None
    role_source: str
    logistics_only: bool
    persona_hint: str | None
    items: tuple[ExtractedItem, ...]
    confirmed: tuple[ConfirmedSummary, ...]
    promises: tuple[ExtractedPromise, ...]
    promise_updates: tuple[PromiseUpdate, ...]
    next_step: NextStep | None
    ctc: Mapping[str, Any]
    price: Mapping[str, Any]
    checks: Mapping[str, int] = field(default_factory=dict)
    lead_story: LeadStory | None = None
    advisor_factors: tuple[AdvisorFactor, ...] = ()
    not_enrolled: NotEnrolled | None = None

    @property
    def quote_pass_rate(self) -> float | None:
        checked = self.checks.get("quotes_checked", 0)
        return None if not checked else self.checks.get("quotes_passed", 0) / checked

    def persona_items(self, lead_id: str, started_at: datetime) -> list[Item]:
        # a gap the model assessed is its judgement, not the lead's words: it never feeds the rule
        out = [
            Item(
                lead_id,
                self.call_id,
                started_at,
                x.kind,
                x.category,
                x.is_primary,
                "advisor_turn" if x.in_advisor_turn else "stated",
            )
            for x in self.items
            if x.source != AI_ASSESSED
        ]
        out += [
            Item(lead_id, self.call_id, started_at, c.kind, c.category, False, "confirmed_summary")
            for c in self.confirmed
        ]
        return out

    def call_signal(self, started_at: datetime) -> CallSignal:
        return CallSignal(self.call_id, started_at, self.logistics_only, self.persona_hint)


@dataclass(frozen=True)
class CallRejected:
    call_id: str
    call_key: str
    errors: tuple[str, ...]


@dataclass(frozen=True)
class BatchResult:
    results: Mapping[str, CallAnalysis | CallRejected]  # by call id
    unexpected_sections: int = 0
    answer_error: str | None = None

    @property
    def rejected(self) -> list[str]:
        return [cid for cid, r in self.results.items() if isinstance(r, CallRejected)]


class _Checker:
    def __init__(self, call: CallInput, transcript: Transcript) -> None:
        self.call = call
        self.t = transcript
        self.counts: Counter[str] = Counter()

    def quote_ok(self, quote: str | None) -> bool:
        self.counts["quotes_checked"] += 1
        ok = self.t.contains(quote)
        self.counts["quotes_passed"] += ok
        return ok

    def minute(self, quote: str, fallback: float | None) -> float | None:
        found = self.t.minute_of(quote)
        return found if found is not None else fallback

    def in_call(self, text: str | None) -> bool:
        return bool(norm(text)) and norm(text) in self.t.norm_text


def _category(value: str, dimension: str, taxonomy: Taxonomy, chk: _Checker) -> str | None:
    if value == "none":
        return None
    if value in taxonomy.codes(dimension):
        return value
    chk.counts["unknown_category"] += 1
    return None


def _assessed_gap_kept(x: dict[str, Any], chk: _Checker) -> bool:
    """An `ai_assessed` gap whose quote passed: kept only at high confidence and only when the quote
    is one line that is not the advisor's (the lead's own words). Each drop is counted by reason."""
    if x["confidence"] != KEEP_AI_ASSESSED_AT:
        chk.counts["gap_ai_dropped_medium"] += 1
        return False
    if not chk.t.find(x["quote"]):
        chk.counts["gap_ai_dropped_not_one_line"] += 1
        return False
    if chk.t.only_in_advisor_turns(x["quote"]):
        chk.counts["gap_ai_dropped_advisor_line"] += 1
        return False
    chk.counts["gap_ai_kept"] += 1
    return True


def _items(section: dict[str, Any], taxonomy: Taxonomy, chk: _Checker) -> list[ExtractedItem]:
    out: list[ExtractedItem] = []
    for list_name, kind in KIND_OF.items():
        kept: list[ExtractedItem] = []
        has_primary = False
        for x in section[list_name]:
            if not chk.quote_ok(x["quote"]):
                chk.counts[f"dropped_quote_{list_name}"] += 1
                continue
            assessed = list_name == "skill_gaps" and x["source"] == AI_ASSESSED
            if assessed and not _assessed_gap_kept(x, chk):
                continue
            minute = chk.minute(x["quote"], x["minute"])
            category = (
                _category(x["category"], CODED_LISTS[list_name], taxonomy, chk)
                if list_name in CODED_LISTS
                else None
            )
            primary = bool(x.get("is_primary"))
            if primary and has_primary:
                chk.counts["extra_primary"] += 1
                primary = False
            has_primary = has_primary or primary
            advisor_turn = check = None
            if list_name == "objections":
                advisor_turn, check = chk.t.cut_reply(x["reply_start_minute"], x["reply_end_minute"], minute)
                chk.counts[f"reply_{check}"] += 1
            kept.append(
                ExtractedItem(
                    list_name=list_name,
                    kind=kind,
                    what=x["what"],
                    quote=x["quote"],
                    minute=minute,
                    category=category,
                    is_primary=primary,
                    speaker=chk.t.speaker_of(x["quote"]),
                    in_advisor_turn=chk.t.only_in_advisor_turns(x["quote"]),
                    source=x.get("source"),
                    # kept only where it decided something: the other sources ignore it
                    confidence=x["confidence"] if assessed else None,
                    outcome=x.get("outcome"),
                    advisor_turn=advisor_turn,
                    advisor_turn_check=check,
                    answered=x.get("answered"),
                )
            )
        out.extend(kept)
    return out


def _speaker_agrees(quote: str, speaker: str, t: Transcript) -> bool:
    """An "advisor" quote lies only in the advisor's turns; a "lead" quote lies on a line that is
    not the advisor's (generic labels are accepted, as for a gap the model assessed)."""
    if speaker == "advisor":
        return t.only_in_advisor_turns(quote)
    return not t.only_in_advisor_turns(quote)


def _advisor_factors(section: dict[str, Any], taxonomy: Taxonomy, chk: _Checker) -> list[AdvisorFactor]:
    kept: list[AdvisorFactor] = []
    has_primary = False
    for x in section[ADVISOR_FACTORS_FIELD]:
        if not chk.quote_ok(x["quote"]):
            chk.counts["advisor_factor_dropped_quote"] += 1
            continue
        if not chk.t.find(x["quote"]):
            chk.counts["advisor_factor_dropped_not_one_line"] += 1
            continue
        if not _speaker_agrees(x["quote"], x["quote_speaker"], chk.t):
            chk.counts["advisor_factor_dropped_speaker"] += 1
            continue
        primary = bool(x["is_primary"])
        if primary and has_primary:
            chk.counts["advisor_factor_extra_primary"] += 1
            primary = False
        has_primary = has_primary or primary
        kept.append(
            AdvisorFactor(
                what=x["what"],
                category=_category(x["category"], ADVISOR_FACTORS, taxonomy, chk),
                quote=x["quote"],
                minute=chk.minute(x["quote"], x["minute"]),
                quote_speaker=x["quote_speaker"],
                is_primary=primary,
            )
        )
    if len(kept) > MAX_ADVISOR_FACTORS:
        # the primary first, then in the answer's order; the kept ones stay in the answer's order
        order = sorted(range(len(kept)), key=lambda i: (not kept[i].is_primary, i))
        chosen = sorted(order[:MAX_ADVISOR_FACTORS])
        chk.counts["advisor_factor_dropped_over_cap"] += len(kept) - MAX_ADVISOR_FACTORS
        kept = [kept[i] for i in chosen]
    chk.counts["advisor_factor_kept"] += len(kept)
    return kept


def _confirmed(section: dict[str, Any], taxonomy: Taxonomy, chk: _Checker) -> list[ConfirmedSummary]:
    out = []
    for x in section["confirmed_summaries"]:
        both = chk.quote_ok(x["advisor_quote"]) & chk.quote_ok(x["lead_quote"])
        if not both or not chk.t.confirmed_pair(x["advisor_quote"], x["lead_quote"]):
            chk.counts["confirmed_dropped"] += 1
            continue
        dim = "pain_points" if x["kind"] == "pain_point" else "motivations"
        out.append(
            ConfirmedSummary(
                kind="pain" if x["kind"] == "pain_point" else "motivation",
                what=x["what"],
                category=_category(x["category"], dim, taxonomy, chk),
                advisor_quote=x["advisor_quote"],
                lead_quote=x["lead_quote"],
                minute=chk.minute(x["advisor_quote"], x["advisor_minute"]),
            )
        )
    return out


def _promises(section: dict[str, Any], chk: _Checker) -> list[ExtractedPromise]:
    out = []
    made_on = chk.call.call_date
    for x in section["promises"]:
        if not chk.quote_ok(x["quote"]):
            chk.counts["promise_dropped"] += 1
            continue
        due_on = None
        if x["due_text"]:
            if chk.in_call(x["due_text"]):
                due_on = resolve_due(x["due_text"], made_on)
                if due_on is None:
                    chk.counts["due_text_unresolved"] += 1
            else:
                chk.counts["due_text_not_in_call"] += 1
        out.append(
            ExtractedPromise(
                made_by=x["made_by"],
                what=x["what"],
                quote=x["quote"],
                minute=chk.minute(x["quote"], x["minute"]),
                made_on=made_on,
                due_on=due_on,
                due_source="stated" if due_on else "default_2_working_days",
            )
        )
    return out


def _updates(section: dict[str, Any], chk: _Checker) -> list[PromiseUpdate]:
    allowed = {p.key for p in chk.call.context.open_promises}
    out: list[PromiseUpdate] = []
    seen: set[str] = set()
    for x in section["promise_updates"]:
        key, status, quote = x["key"], x["status"], x["quote"]
        if key not in allowed or key in seen:
            chk.counts["update_dropped"] += 1
            continue
        if status in ("delivered", "replaced") and not chk.quote_ok(quote):
            chk.counts["update_dropped"] += 1
            continue
        seen.add(key)
        out.append(PromiseUpdate(key, status, quote if status != "still_open" else None))
    return out


def _next_step(section: dict[str, Any], chk: _Checker) -> NextStep | None:
    x = section["next_step"]
    if x is None:
        return None
    if not chk.quote_ok(x["quote"]):
        chk.counts["next_step_dropped"] += 1
        return None
    callback = None
    if x["callback_text"]:
        if chk.in_call(x["callback_text"]):
            callback = resolve_due(x["callback_text"], chk.call.call_date)
        else:
            chk.counts["callback_text_not_in_call"] += 1
    return NextStep(x["what"], x["quote"], chk.minute(x["quote"], x["minute"]), callback)


def _value(x: dict[str, Any] | None, chk: _Checker, lo: str, hi: str) -> dict[str, Any] | None:
    if x is None:
        return None
    ok = chk.quote_ok(x["quote"]) and norm(x["raw"]) in norm(x["quote"])
    if ok and x.get(lo) is not None and x.get(hi) is not None and x[lo] > x[hi]:
        ok = False
    if not ok:
        chk.counts["value_dropped"] += 1
        return None
    return dict(x, minute=chk.minute(x["quote"], x["minute"]))


def _price(section: dict[str, Any], chk: _Checker) -> dict[str, Any]:
    p = section["price"]
    discounts = []
    for d in p["discounts"]:
        if chk.quote_ok(d["quote"]):
            discounts.append(dict(d, minute=chk.minute(d["quote"], d["minute"])))
        else:
            chk.counts["value_dropped"] += 1
    asks = []
    for a in p["discount_asks"]:
        if chk.quote_ok(a["quote"]):
            asks.append(dict(a, minute=chk.minute(a["quote"], a["minute"])))
        else:
            chk.counts["value_dropped"] += 1
    return {
        "quoted": _value(p["quoted"], chk, "range_min", "range_max"),
        "monthly_emi": _value(p["monthly_emi"], chk, "range_min", "range_max"),
        "discounts": discounts,
        "discount_asks": asks,
    }


def said_text(transcript: Transcript) -> str:
    """What was said in a call, normalised: speaker labels and timestamps are left out."""
    return " ".join(u.norm_text for u in transcript.utterances)


def facts_ok(text: str, hay: str, program_names: Iterable[str]) -> bool:
    """Every number, month or weekday, amount word and program name in `text` must be in `hay`
    (normalised text that was sent to the model)."""
    said = set(_NUMBER.findall(hay))
    said_plain = {n.replace(",", "") for n in said}
    for num in _NUMBER.findall(text):
        if num not in said and num.replace(",", "") not in said_plain:
            return False
    words = set(re.findall(r"[a-z]+", text.lower()))
    hay_words = set(re.findall(r"[a-z]+", hay))
    for w in words & _CHECKED_WORDS:
        if w not in hay_words:
            return False
    low = norm(text)
    return all(not (norm(name) in low and norm(name) not in hay) for name in program_names)


def summary_ok(summary: str, transcript: Transcript, program_names: Iterable[str]) -> bool:
    """Numbers, dates, amount words and program names in the summary must be in the call. Only
    what was said counts: speaker labels and timestamps are left out."""
    return facts_ok(summary, said_text(transcript), program_names)


def story_hay(prompt: Prompt) -> str:
    """What the lead story may draw facts from: the masked speech of every call in the prompt
    (all of one lead) and the lead digest that was sent, without its category codes and keys."""
    calls = " ".join(said_text(Transcript.parse(c.transcript.text)) for c in prompt.keys.values())
    return calls + " " + _DIGEST_CODES.sub(" ", norm(prompt.digest_text))


def _one_paragraph(text: str) -> str:
    return " ".join(text.split())


def _lead_story(
    raw: Any, key: str, prompt: Prompt, hay: str, terms: SummaryTerms, chk: _Checker
) -> LeadStory | None:
    """The checked story of the section `key`, or None (a drop is counted; a missing story is
    counted as missing, not as an error)."""
    if raw is None:
        if key == prompt.story_key:
            chk.counts["story_missing"] += 1
        return None
    if key != prompt.story_key:
        chk.counts["story_not_requested"] += 1
        return None
    if isinstance(raw, dict) and isinstance(raw.get("what_changed"), str) and not raw["what_changed"].strip():
        raw = dict(raw, what_changed=None)  # an empty "what changed" means none
    errors = schema_validate(raw, LEAD_STORY)
    if errors:
        why = "length" if all("longer than" in e for e in errors) else "shape"
        chk.counts[f"story_dropped_{why}"] += 1
        return None
    text = _one_paragraph(raw["story"])
    changed = None if raw["what_changed"] is None else _one_paragraph(raw["what_changed"])
    if not text:
        chk.counts["story_dropped_shape"] += 1
        return None
    if changed is not None and prompt.story_first:
        # nothing can have changed on a lead's first analysed call
        chk.counts["story_what_changed_cleared"] += 1
        changed = None
    if not facts_ok(text, hay, terms.program_names) or (
        changed is not None and not facts_ok(changed, hay, terms.program_names)
    ):
        chk.counts["story_dropped_facts"] += 1
        return None
    return LeadStory(text, changed or None)


def _reason(value: str | None, dimension: str, side: str, taxonomy: Taxonomy, chk: _Checker) -> str | None:
    """A reason code of the note: a code of its own dimension, "none", or None. Anything else
    (another dimension's code, an unknown code) becomes None and is counted."""
    if value is None or value == "none":
        return value
    if value in taxonomy.codes(dimension):
        return value
    chk.counts[f"not_enrolled_{side}_reason_unknown"] += 1
    return None


def _not_enrolled(
    raw: Any, key: str, prompt: Prompt, hay: str, taxonomy: Taxonomy, terms: SummaryTerms, chk: _Checker
) -> NotEnrolled | None:
    """The checked note of the section `key`, or None (a drop is counted; a missing note is counted
    as missing, not as an error). Same checks as the story: shape, length, facts."""
    if raw is None:
        if key == prompt.story_key:
            chk.counts["not_enrolled_missing"] += 1
        return None
    if key != prompt.story_key:
        chk.counts["not_enrolled_dropped_not_requested"] += 1
        return None
    errors = schema_validate(raw, NOT_ENROLLED)
    if errors:
        why = "length" if all("longer than" in e for e in errors) else "shape"
        chk.counts[f"not_enrolled_dropped_{why}"] += 1
        return None
    reasoning = _one_paragraph(raw["reasoning"])
    if not reasoning:
        chk.counts["not_enrolled_dropped_shape"] += 1
        return None
    if not facts_ok(reasoning, hay, terms.program_names):
        chk.counts["not_enrolled_dropped_facts"] += 1
        return None
    lead_reason = _reason(raw["lead_reason"], "objections", "lead", taxonomy, chk)
    advisor_reason = _reason(raw["advisor_reason"], ADVISOR_FACTORS, "advisor", taxonomy, chk)
    if (lead_reason is None and raw["lead_reason"] is not None) or (
        advisor_reason is None and raw["advisor_reason"] is not None
    ):
        # no reasoning without its evidence: the reasoning explains the reason that was refused
        chk.counts["not_enrolled_dropped_unknown_reason"] += 1
        return None
    return NotEnrolled(
        side=raw["side"],
        lead_reason=lead_reason,
        advisor_reason=advisor_reason,
        reasoning=reasoning,
        confidence=raw["confidence"],
    )


def _analyse(
    section: dict[str, Any],
    call: CallInput,
    taxonomy: Taxonomy,
    persona_codes: frozenset[str],
    terms: SummaryTerms,
    story: tuple[Any, str, Prompt, str],  # (raw lead_story, this section's key, prompt, story hay)
    note: Any = None,  # the raw not_enrolled of the section
) -> CallAnalysis:
    chk = _Checker(call, Transcript.parse(call.transcript.text))
    lead_story = _lead_story(*story, terms, chk)
    _raw, key, prompt, hay = story
    not_enrolled = _not_enrolled(note, key, prompt, hay, taxonomy, terms, chk)
    items = _items(section, taxonomy, chk)
    factors = _advisor_factors(section, taxonomy, chk)
    confirmed = _confirmed(section, taxonomy, chk)
    promises = _promises(section, chk)
    updates = _updates(section, chk)
    next_step = _next_step(section, chk)
    ctc = {k: _value(section["ctc"][k], chk, "min", "max") for k in ("current", "expected")}
    price = _price(section, chk)
    summary: str | None = section["summary"]
    if summary is not None and not summary_ok(summary, chk.t, terms.program_names):
        chk.counts["summary_dropped"] += 1
        summary = None
    hint = section["persona_hint"]
    if hint is not None and hint != HINT_NONE and hint not in persona_codes:
        chk.counts["persona_hint_dropped"] += 1
        hint = None
    return CallAnalysis(
        call_id=call.call_id,
        call_key=section["call_key"],
        summary=summary,
        role_source=section["role_source"],
        logistics_only=section["logistics_only"],
        persona_hint=hint,
        items=tuple(items),
        confirmed=tuple(confirmed),
        promises=tuple(promises),
        promise_updates=tuple(updates),
        next_step=next_step,
        ctc=ctc,
        price=price,
        checks={k: v for k, v in sorted(chk.counts.items()) if v},
        lead_story=lead_story,
        advisor_factors=tuple(factors),
        not_enrolled=not_enrolled,
    )


def validate_answer(
    answer: str | None,
    prompt: Prompt,
    taxonomy: Taxonomy,
    persona_codes: Iterable[str],
    terms: SummaryTerms,
) -> BatchResult:
    """Validate the model's answer to `prompt`; one result per call of the prompt."""
    codes = frozenset(persona_codes)
    obj = parse_json_answer(answer)

    def reject_all(reason: str) -> BatchResult:
        return BatchResult(
            {c.call_id: CallRejected(c.call_id, k, (reason,)) for k, c in prompt.keys.items()},
            answer_error=reason,
        )

    if not isinstance(obj, dict):
        return reject_all("the answer is not one JSON object")
    if set(obj) != {"calls"} or not isinstance(obj["calls"], list):
        return reject_all("the answer must be an object with only a calls list")

    by_key: dict[str, list[Any]] = {}
    unexpected = 0
    for section in obj["calls"]:
        key = section.get("call_key") if isinstance(section, dict) else None
        if key not in prompt.keys:
            unexpected += 1
            continue
        by_key.setdefault(str(key), []).append(section)

    hay = story_hay(prompt) if prompt.story_key is not None else ""
    results: dict[str, CallAnalysis | CallRejected] = {}
    for key, call in prompt.keys.items():
        sections = by_key.get(key, [])
        if len(sections) != 1:
            why = "no section for this call" if not sections else "more than one section for this call"
            results[call.call_id] = CallRejected(call.call_id, key, (why,))
            continue
        # the story and the note are checked on their own: a bad one never rejects the call
        section = {k: v for k, v in sections[0].items() if k not in (STORY_FIELD, NOT_ENROLLED_FIELD)}
        errors = schema_validate(section, CALL_OUTPUT)
        if errors:
            results[call.call_id] = CallRejected(call.call_id, key, tuple(errors[:20]))
            continue
        story = (sections[0].get(STORY_FIELD), key, prompt, hay)
        note = sections[0].get(NOT_ENROLLED_FIELD)
        results[call.call_id] = _analyse(section, call, taxonomy, codes, terms, story, note)
    return BatchResult(results, unexpected_sections=unexpected)
