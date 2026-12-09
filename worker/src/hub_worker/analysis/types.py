"""Inputs and outcomes of the per-call analysis pipeline."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from hub_worker.analysis.rows import AdvisorFactorRow, LeadItemRow, WriteSet
from hub_worker.masking import MaskedTranscript

# Source ids are used inside row keys; refuse anything that could break a key or a log line.
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_TRANSCRIPT_ID = 128


def check_id(kind: str, value: object) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f"{kind} must be 1 to 64 of A-Z, a-z, 0-9, _ and -")
    return value


def _aware(name: str, value: datetime | None) -> None:
    if value is not None and (value.tzinfo is None or value.tzinfo.utcoffset(value) is None):
        raise ValueError(f"{name} must carry its UTC offset")


@dataclass(frozen=True)
class CallToAnalyse:
    """One call of the batch. `transcript_text` is the raw source text: it is never stored,
    returned or logged, and it is left out of the repr so it cannot reach a log by accident."""

    call_id: str
    transcript_id: str
    started_at: datetime
    transcript_text: str | None = field(default=None, repr=False)
    duration_ms: int | None = None
    call_no: int | None = None  # the call's rank among the lead's stored calls (private.call)
    attempts: int = 0  # analysis_job.attempts before this run
    analysis_version: int = 1  # call_analysis.version to write
    transcript_seen_at: datetime | None = None

    def __post_init__(self) -> None:
        check_id("call_id", self.call_id)
        if not isinstance(self.transcript_id, str) or not 1 <= len(self.transcript_id) <= MAX_TRANSCRIPT_ID:
            raise ValueError("transcript_id must be 1 to 128 characters")
        _aware("started_at", self.started_at)
        _aware("transcript_seen_at", self.transcript_seen_at)
        if self.attempts < 0 or self.analysis_version < 1:
            raise ValueError("attempts must be 0 or more and analysis_version 1 or more")
        if self.duration_ms is not None and self.duration_ms < 0:
            raise ValueError("duration_ms must not be negative")


@dataclass(frozen=True)
class StoredPromise:
    """An open promise from an earlier call (a `promise` row with state open)."""

    promise_key: str
    made_by: str
    what: str
    made_on: date
    due_on: date | None
    # start of the call it was made on; when unknown, only promises made on an earlier day are
    # offered to a call
    call_started_at: datetime | None = None

    def __post_init__(self) -> None:
        _aware("call_started_at", self.call_started_at)


@dataclass(frozen=True)
class PriorCall:
    """An earlier analysed call of the lead, from its `call_analysis` card."""

    call_id: str
    started_at: datetime
    summary: str | None = None
    logistics_only: bool = False
    persona_hint: str | None = None
    pay_quotes: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        check_id("call_id", self.call_id)
        _aware("started_at", self.started_at)


@dataclass(frozen=True)
class LeadState:
    """What the database holds about the lead before this run (all text in it is masked)."""

    lead_id: str
    items: tuple[LeadItemRow, ...] = ()
    open_promises: tuple[StoredPromise, ...] = ()
    prior_calls: tuple[PriorCall, ...] = ()
    persona_code: str | None = None
    anchor_category: str | None = None
    persona_changed_at: datetime | None = None
    laid_off: bool = False  # lead-form flag
    qualified_at: datetime | None = None  # first call over 5 minutes (facts)
    sale_date: date | None = None
    previous_card: Mapping[str, Any] | None = None
    # prompt v6.2: the lead's stored advisor factors (never items of the lead) and the stored
    # note on why the lead has not enrolled (lead_insight.not_enrolled)
    advisor_factors: tuple[AdvisorFactorRow, ...] = ()
    previous_not_enrolled: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        check_id("lead_id", self.lead_id)
        _aware("persona_changed_at", self.persona_changed_at)
        _aware("qualified_at", self.qualified_at)
        if self.persona_code is not None and self.persona_changed_at is None:
            raise ValueError("a stored persona comes with its changed_at")
        for it in self.items:
            if it.lead_id != self.lead_id:
                raise ValueError("an item of another lead was passed in the lead state")
        for f in self.advisor_factors:
            if f.lead_id != self.lead_id:
                raise ValueError("an advisor factor of another lead was passed in the lead state")


class Outcome(StrEnum):
    READY = "ready"  # analysed; its rows are in the write set
    NO_TRANSCRIPT = "no_transcript"  # no text at all
    NOT_ELIGIBLE = "not_eligible"  # too short after masking, or after the sale date
    MASKING_REFUSED = "masking_refused"  # the masking gate would not let the text out
    PAUSE = "pause"  # usage limit, account locked, not logged in, CLI missing: pause the queue
    RETRY = "retry"  # model failure or rejected answer: retry later
    FAILED = "failed"  # cannot be analysed now (attempts used up, or a fault in the inputs)
    # closed without analysis and without touching the call (set by the job runner, never by the
    # pipeline): the call now points at a newer transcript, or the lead was removed
    SKIPPED = "skipped"


# Outcome -> new call.analysis_state; None leaves the call as it is (still "analysing")
CALL_STATE = {
    Outcome.READY: "ready",
    Outcome.NO_TRANSCRIPT: "no_transcript",
    Outcome.NOT_ELIGIBLE: "not_eligible",
    Outcome.MASKING_REFUSED: "failed",
    Outcome.FAILED: "failed",
    Outcome.PAUSE: None,
    Outcome.RETRY: None,
    Outcome.SKIPPED: None,
}
# Outcome -> suggested analysis_job.state for the caller
JOB_STATE = {
    Outcome.READY: "done",
    Outcome.NO_TRANSCRIPT: "skipped",
    Outcome.NOT_ELIGIBLE: "skipped",
    Outcome.MASKING_REFUSED: "failed",
    Outcome.FAILED: "failed",
    Outcome.PAUSE: "delayed",
    Outcome.RETRY: "delayed",
    Outcome.SKIPPED: "skipped",
}


@dataclass(frozen=True)
class CallOutcome:
    call_id: str
    transcript_id: str
    outcome: Outcome
    reason: str  # a short code, never text from the call
    retry_alone: bool = False  # a rejected section of a batch is retried on its own

    @property
    def analysis_state(self) -> str | None:
        return CALL_STATE[self.outcome]

    @property
    def job_state(self) -> str:
        return JOB_STATE[self.outcome]


@dataclass(frozen=True)
class RunSummary:
    status: str
    reason: str
    attempts: int
    seconds: float
    usage: Mapping[str, int]


@dataclass(frozen=True)
class PipelineResult:
    lead_id: str
    outcomes: tuple[CallOutcome, ...]  # one per input call, in input order
    write_set: WriteSet
    pause: str | None = None  # limited | auth | unavailable, when the queue must pause
    model_run: RunSummary | None = None
    persona_changed: bool = False
    # call id -> the masked text of each call that passed the masking gate, for the chat's
    # transcript store (chat.handoff). In memory only: never stored with the results, logged or
    # compared, and left out of the repr.
    masked: Mapping[str, MaskedTranscript] = field(default_factory=dict, repr=False, compare=False)

    def outcome_of(self, call_id: str) -> CallOutcome:
        for o in self.outcomes:
            if o.call_id == call_id:
                return o
        raise KeyError("no outcome for that call")
