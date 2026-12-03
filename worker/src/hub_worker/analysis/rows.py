"""The rows the analysis writes, with the column names of design 5.1, and the write set that holds them.

Every row type has `columns()`, a plain dict keyed by column name; jsonb columns hold plain JSON
values (dict, list, str, int, float, bool, None), dates and timestamps are `date` / aware
`datetime` objects for the database driver to bind.

Keys are stable so applying the same write set twice leaves the same rows:
  lead_item           item_id = "<call_id>:<kind>:<12 hex>", a hash of the item's list, source,
                      category and normalised quote; the same answer always gives the same ids
  objection_exchange  exchange_id = the item_id of the objection it comes from
  advisor_factor      factor_id = "<call_id>:adv:<12 hex>", a hash of the factor's category,
                      quote speaker and normalised quote (prompt v6.2)
  promise             promise_key = "<call_id>:pr:<10 hex>", a hash of who made it and the
                      normalised quote, so a re-read that finds the same promise keeps its key
                      (and the PA's mark on it)
  call_analysis       (call_id, version), version given by the caller (1 unless re-analysed)
  activity_event      ("persona_hub", "persona_change:<call_id>") for the latest call of the batch
  lead_persona, lead_insight   lead_id (lead_insight.not_enrolled rides on the lead's row)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

ANALYSIS_STATES = (
    "logged",
    "waiting_transcript",
    "analysing",
    "ready",
    "no_transcript",
    "not_eligible",
    "failed",
)
PROMISE_STATES = ("open", "kept_in_call", "superseded")
TRANSCRIPT_SOURCE = "bq_transcript"
EVENT_SOURCE = "persona_hub"
# An activity kind added to the list of design 5.1 (private.activity_event.kind accepts it).
EVENT_KIND_PERSONA_CHANGE = "persona_change"
# lead_item.source: whose words an item rests on. "ai_assessed" (skill gaps only) is the model's
# judgement from the lead's own line, never the lead's words: it is never counted as stated and
# never feeds the persona rule (migration 20261206001200_gap_assessed).
AI_ASSESSED = "ai_assessed"
ITEM_SOURCES = ("stated", "confirmed_summary", "advisor_turn", AI_ASSESSED)


@dataclass(frozen=True)
class CallAnalysisRow:
    call_id: str
    version: int
    lead_id: str
    card: dict[str, Any]
    persona_before: str | None
    persona_after: str | None
    model: str
    prompt_version: str
    rules_version: str
    transcript_source: str
    timings: dict[str, Any]
    checks: dict[str, Any]

    def columns(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "version": self.version,
            "lead_id": self.lead_id,
            "card": self.card,
            "persona_before": self.persona_before,
            "persona_after": self.persona_after,
            "model": self.model,
            "prompt_version": self.prompt_version,
            "rules_version": self.rules_version,
            "transcript_source": self.transcript_source,
            "timings": self.timings,
            "checks": self.checks,
        }


@dataclass(frozen=True)
class LeadItemRow:
    """One item of one call. Also the shape in which earlier items come back in `LeadState`.

    `what`, `source` and `detail` are not in the design's column list (see the build report):
    `source` keeps lead-confirmed advisor summaries apart from the lead's own words, so the
    persona rule can be re-run correctly from stored rows; `what` and `detail` let the lead card
    be rebuilt from stored rows."""

    item_id: str
    lead_id: str
    call_id: str
    call_started_at: datetime
    kind: str  # pain | motivation | gap | outcome | objection | question
    category: str | None  # None for questions and uncoded items
    quote: str
    minute: float | None
    is_primary: bool
    method: str
    provisional: bool = False
    what: str | None = None
    source: str = "stated"  # stated | confirmed_summary | advisor_turn | ai_assessed (gaps only)
    detail: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.call_started_at.tzinfo is None:
            raise ValueError("call_started_at must carry its UTC offset")

    def columns(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "lead_id": self.lead_id,
            "call_id": self.call_id,
            "call_started_at": self.call_started_at,
            "kind": self.kind,
            "category": self.category,
            "quote": self.quote,
            "minute": self.minute,
            "is_primary": self.is_primary,
            "method": self.method,
            "provisional": self.provisional,
            "what": self.what,
            "source": self.source,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class AdvisorFactorRow:
    """Something the advisor said or failed to do on one call that made enrolling less likely
    (prompt v6.2), in its own table `advisor_factor` (migration 20261207001300). Never a lead item:
    it is kept apart from `lead_item` so no reader of what the lead said can count it, and it never
    feeds the persona rule, the lead card, `persona_stat`, `approach_stat` or the objection
    exchanges. Also the shape in which earlier factors come back in `LeadState`."""

    factor_id: str
    lead_id: str
    call_id: str
    call_started_at: datetime
    category: str | None  # an ADV code, None when uncoded
    what: str
    quote: str
    quote_speaker: str  # advisor | lead
    minute: float | None
    is_primary: bool

    def __post_init__(self) -> None:
        if self.call_started_at.tzinfo is None:
            raise ValueError("call_started_at must carry its UTC offset")
        if self.quote_speaker not in ("advisor", "lead"):
            raise ValueError("quote_speaker must be advisor or lead")

    def columns(self) -> dict[str, Any]:
        return {
            "factor_id": self.factor_id,
            "lead_id": self.lead_id,
            "call_id": self.call_id,
            "call_started_at": self.call_started_at,
            "category": self.category,
            "what": self.what,
            "quote": self.quote,
            "quote_speaker": self.quote_speaker,
            "minute": self.minute,
            "is_primary": self.is_primary,
        }


@dataclass(frozen=True)
class PromiseRow:
    lead_id: str
    promise_key: str
    made_by: str  # advisor | lead
    what: str
    quote: str
    call_id: str
    call_no: int | None
    minute: float | None
    made_on: date
    due_on: date | None  # only when stated on the call; the default is computed at read time (5.6)
    due_source: str  # stated | default_2_working_days
    resolved_by_call_id: str | None = None
    state: str = "open"

    def columns(self) -> dict[str, Any]:
        return {
            "lead_id": self.lead_id,
            "promise_key": self.promise_key,
            "made_by": self.made_by,
            "what": self.what,
            "quote": self.quote,
            "call_id": self.call_id,
            "call_no": self.call_no,
            "minute": self.minute,
            "made_on": self.made_on,
            "due_on": self.due_on,
            "due_source": self.due_source,
            "resolved_by_call_id": self.resolved_by_call_id,
            "state": self.state,
        }


@dataclass(frozen=True)
class PromiseResolution:
    """A later call closed an earlier open promise (design 7.6)."""

    lead_id: str
    promise_key: str
    state: str  # kept_in_call | superseded
    resolved_by_call_id: str

    def columns(self) -> dict[str, Any]:
        return {
            "lead_id": self.lead_id,
            "promise_key": self.promise_key,
            "state": self.state,
            "resolved_by_call_id": self.resolved_by_call_id,
        }


@dataclass(frozen=True)
class ObjectionExchangeRow:
    exchange_id: str
    lead_id: str
    call_id: str
    persona_code: str
    objection_theme: str
    lead_quote: str
    advisor_reply_summary: str | None  # prompt v6 gives positions, not a summary: always None
    advisor_turn: str | None  # cut from the masked transcript by code
    outcome: str | None
    approach_code: str | None  # filled once the reply-type list (7.10, G1) exists
    before_sale: bool
    lead_enrolled: bool | None  # left to the nightly recompute; enrolment changes after the call

    def columns(self) -> dict[str, Any]:
        return {
            "exchange_id": self.exchange_id,
            "lead_id": self.lead_id,
            "call_id": self.call_id,
            "persona_code": self.persona_code,
            "objection_theme": self.objection_theme,
            "lead_quote": self.lead_quote,
            "advisor_reply_summary": self.advisor_reply_summary,
            "advisor_turn": self.advisor_turn,
            "outcome": self.outcome,
            "approach_code": self.approach_code,
            "before_sale": self.before_sale,
            "lead_enrolled": self.lead_enrolled,
        }


@dataclass(frozen=True)
class LeadPersonaRow:
    lead_id: str
    persona_code: str
    persona_suggested: str | None
    placement: dict[str, Any]
    qualified_at: datetime | None
    method: str
    rules_version: str
    changed_at: datetime

    def columns(self) -> dict[str, Any]:
        return {
            "lead_id": self.lead_id,
            "persona_code": self.persona_code,
            "persona_suggested": self.persona_suggested,
            "placement": self.placement,
            "qualified_at": self.qualified_at,
            "method": self.method,
            "rules_version": self.rules_version,
            "changed_at": self.changed_at,
        }


@dataclass(frozen=True)
class LeadInsightRow:
    lead_id: str
    card: dict[str, Any]
    placement: dict[str, Any]
    model: str
    prompt_version: str
    taxonomy_version: str
    rules_version: str
    source_calls: tuple[str, ...]
    analysed_through: datetime
    analysed_at: datetime
    # why the lead has not enrolled (prompt v6.2): the note of the newest read that produced one,
    # grounded by code; None when no read has produced one yet (pipeline step 7)
    not_enrolled: dict[str, Any] | None = None

    def columns(self) -> dict[str, Any]:
        return {
            "lead_id": self.lead_id,
            "card": self.card,
            "placement": self.placement,
            "model": self.model,
            "prompt_version": self.prompt_version,
            "taxonomy_version": self.taxonomy_version,
            "rules_version": self.rules_version,
            "source_calls": list(self.source_calls),
            "analysed_through": self.analysed_through,
            "analysed_at": self.analysed_at,
            "not_enrolled": self.not_enrolled,
        }


@dataclass(frozen=True)
class ActivityEventRow:
    source: str
    source_id: str
    lead_id: str
    occurred_at: datetime
    kind: str
    title: str
    detail: dict[str, Any]
    actor_person_id: int | None = None

    def columns(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "source_id": self.source_id,
            "lead_id": self.lead_id,
            "occurred_at": self.occurred_at,
            "kind": self.kind,
            "actor_person_id": self.actor_person_id,
            "title": self.title,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class CallStateRow:
    call_id: str
    analysis_state: str
    state_changed_at: datetime

    def __post_init__(self) -> None:
        if self.analysis_state not in ANALYSIS_STATES:
            raise ValueError(f"unknown analysis state {self.analysis_state!r}")

    def columns(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "analysis_state": self.analysis_state,
            "state_changed_at": self.state_changed_at,
        }


@dataclass(frozen=True)
class WriteSet:
    """Everything one analysis run writes, to be applied in ONE transaction, in this order:

    1. `replace_call_ids` (calls read successfully in this run): delete their `lead_item`,
       `objection_exchange` and `advisor_factor` rows, and their `promise` rows whose key is not in
       `promises` (promise rows whose key is kept must not be deleted: `promise_mark` cascades).
    2. upsert `call_analysis` on (call_id, version), `lead_item` on item_id, `objection_exchange`
       on exchange_id, `advisor_factor` on factor_id.
    3. upsert `promise` on (lead_id, promise_key); on conflict update the content columns only
       (made_by, what, quote, call_id, call_no, minute, made_on, due_on, due_source), never
       `state` or `resolved_by_call_id`.
    4. apply `promise_resolutions`: set state and resolved_by_call_id where the row is still
       `open` (a promise the PA already closed, or another call resolved, stays as it is).
    5. upsert `lead_persona` on lead_id (when present). Upsert `lead_insight` on lead_id (when
       present), after copying the previous row to `lead_insight_history`.
    6. upsert `activity_event` on (source, source_id).
    7. update `call.analysis_state` and `state_changed_at` from `call_states`.
    The job rows (`analysis_job`) are updated by the caller from the outcomes, in the same
    transaction.
    """

    lead_id: str
    replace_call_ids: tuple[str, ...] = ()
    call_analysis: tuple[CallAnalysisRow, ...] = ()
    lead_items: tuple[LeadItemRow, ...] = ()
    promises: tuple[PromiseRow, ...] = ()
    promise_resolutions: tuple[PromiseResolution, ...] = ()
    objection_exchanges: tuple[ObjectionExchangeRow, ...] = ()
    advisor_factors: tuple[AdvisorFactorRow, ...] = ()
    lead_persona: LeadPersonaRow | None = None
    lead_insight: LeadInsightRow | None = None
    activity_events: tuple[ActivityEventRow, ...] = ()
    call_states: tuple[CallStateRow, ...] = ()

    @property
    def empty(self) -> bool:
        return not (self.replace_call_ids or self.call_states)
