"""Reading what an analysis needs and writing what it produced, through the `worker.*` views as
role `hub_worker`.

- `load_batch_calls` and `load_lead_state` read the inputs of `analysis.pipeline.analyse_batch`.
- `apply_batch` writes one `WriteSet` and the queue action of every job of the batch in ONE
  transaction, in the order documented on `WriteSet` (analysis/rows.py). It first locks the
  batch's job rows and checks they are still held by this batch; when one is not (the lease was
  lost and the job reclaimed), nothing at all is written and `LeaseLost` is raised, so stale
  results can never overwrite newer ones.

Every statement is a constant; values are parameters only.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from hub_worker.analysis.rows import AdvisorFactorRow, LeadItemRow, WriteSet
from hub_worker.analysis.types import CallOutcome, LeadState, Outcome, PriorCall, StoredPromise
from hub_worker.db import queue
from hub_worker.db.connection import DEFAULT_TIMEOUTS, Timeouts, transaction
from hub_worker.db.queue import DEFAULT_MAX_ATTEMPTS, DEFAULT_RETRY_DELAYS_S, Batch, Job
from hub_worker.logs import get_logger, ref

log = get_logger(__name__)


class LeaseLost(RuntimeError):
    """A job of the batch is no longer held by it; nothing was written."""


@dataclass(frozen=True)
class QueuePolicy:
    """How ordinary failures are retried (design 7.9: 1, 4 and 15 minutes, then failed)."""

    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    retry_delays_s: tuple[float, ...] = DEFAULT_RETRY_DELAYS_S


@dataclass(frozen=True)
class CallFacts:
    """The facts row of a claimed call (`worker.call`) and its bookkeeping."""

    call_id: str
    lead_id: str
    started_at: datetime
    duration_ms: int | None
    call_no: int | None
    transcript_id: str | None  # the transcript the call points at now
    analysis_version: int  # the call_analysis version this run writes
    transcript_seen_at: datetime | None


@dataclass(frozen=True)
class LeadFacts:
    lead_id: str
    sale_date: date | None
    laid_off: bool
    removed: bool


@dataclass
class ApplyReport:
    actions: Counter[str] = field(default_factory=Counter)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

_CALLS = """
select c.call_id, c.lead_id, c.started_at, c.duration_ms, c.call_no, c.transcript_id,
       coalesce((select max(a.version) from worker.call_analysis a where a.call_id = c.call_id), 0) + 1
  from worker.call c
 where c.call_id = any(%s)
"""

_SEEN = """
select s.call_id, s.transcript_id, s.first_seen_at
  from worker.transcript_seen s
 where (s.call_id, s.transcript_id) in (select u.c, u.t from unnest(%s::text[], %s::text[]) as u (c, t))
"""

_LEAD = "select lead_id, sale_date, laid_off, removed_at from worker.lead where lead_id = %s"

# The call's current start time wins over the one stored on the item, so a corrected call time
# never gives one call two start times.
_ITEMS = """
select i.item_id, i.lead_id, i.call_id, coalesce(c.started_at, i.call_started_at), i.kind, i.category,
       coalesce(i.quote, ''), i.minute, i.is_primary, i.method, i.provisional, i.what, i.source, i.detail
  from worker.lead_item i
  left join worker.call c on c.call_id = i.call_id
 where i.lead_id = %s
 order by i.item_id
"""

# The lead's advisor factors (prompt v6.2), read the same way as its items.
_FACTORS = """
select f.factor_id, f.lead_id, f.call_id, coalesce(c.started_at, f.call_started_at), f.category, f.what,
       f.quote, f.quote_speaker, f.minute, f.is_primary
  from worker.advisor_factor f
  left join worker.call c on c.call_id = f.call_id
 where f.lead_id = %s
 order by f.factor_id
"""

_OPEN_PROMISES = """
select p.promise_key, p.made_by, p.what, p.made_on, p.due_on, c.started_at
  from worker.promise p
  left join worker.call c on c.call_id = p.call_id
 where p.lead_id = %s and p.state = 'open'
 order by p.promise_key
"""

# The latest analysis of each earlier call of the lead.
_PRIOR = """
select distinct on (a.call_id) a.call_id, c.started_at, a.card
  from worker.call_analysis a
  join worker.call c on c.call_id = a.call_id
 where a.lead_id = %s
 order by a.call_id, a.version desc
"""

_PERSONA = "select persona_code, placement, changed_at from worker.lead_persona where lead_id = %s"
_CARD = "select card, not_enrolled from worker.lead_insight where lead_id = %s"

# design 7.4: a lead qualifies at its first call over 5 minutes made on or before any sale date
_QUALIFIED_AT = """
select min(c.started_at)
  from worker.call c
  join worker.lead l on l.lead_id = c.lead_id
 where c.lead_id = %s and c.duration_ms > %s
   and (l.sale_date is null or (c.started_at at time zone 'Asia/Kolkata')::date <= l.sale_date)
"""


def load_batch_calls(
    conn: psycopg.Connection, batch: Batch, timeouts: Timeouts = DEFAULT_TIMEOUTS
) -> dict[str, CallFacts]:
    """The facts of every call of the batch that exists in `worker.call`, by call id."""
    call_ids = [j.call_id for j in batch.jobs]
    with transaction(conn, timeouts):
        rows = conn.execute(_CALLS, [call_ids]).fetchall()
        seen = {
            (r[0], r[1]): r[2]
            for r in conn.execute(
                _SEEN, [[j.call_id for j in batch.jobs], [j.transcript_id for j in batch.jobs]]
            ).fetchall()
        }
    by_job = {j.call_id: j.transcript_id for j in batch.jobs}
    return {
        r[0]: CallFacts(
            call_id=r[0],
            lead_id=r[1],
            started_at=r[2],
            duration_ms=None if r[3] is None else int(r[3]),
            call_no=r[4],
            transcript_id=r[5],
            analysis_version=int(r[6]),
            transcript_seen_at=seen.get((r[0], by_job[r[0]])),
        )
        for r in rows
    }


def load_lead_facts(
    conn: psycopg.Connection, lead_id: str, timeouts: Timeouts = DEFAULT_TIMEOUTS
) -> LeadFacts | None:
    with transaction(conn, timeouts):
        row = conn.execute(_LEAD, [lead_id]).fetchone()
    if row is None:
        return None
    return LeadFacts(row[0], row[1], bool(row[2]), row[3] is not None)


def _float(value: Any) -> float | None:
    return None if value is None else float(value)


def load_lead_state(
    conn: psycopg.Connection,
    lead_id: str,
    *,
    qualify_ms: int = 300_000,
    timeouts: Timeouts = DEFAULT_TIMEOUTS,
) -> LeadState:
    """What the database holds about the lead before a run: stored items, open promises with
    their keys, the current persona and anchor, the signals and summaries of earlier analysed
    calls, the previous card, the lead-form laid-off flag, the sale date and when the lead
    qualified; and (prompt v6.2) its advisor factors and the stored note on why it has not
    enrolled. Raises LookupError when the lead is not in the database."""
    with transaction(conn, timeouts):
        lead = conn.execute(_LEAD, [lead_id]).fetchone()
        if lead is None:
            raise LookupError("the lead is not in the database")
        item_rows = conn.execute(_ITEMS, [lead_id]).fetchall()
        factor_rows = conn.execute(_FACTORS, [lead_id]).fetchall()
        promise_rows = conn.execute(_OPEN_PROMISES, [lead_id]).fetchall()
        prior_rows = conn.execute(_PRIOR, [lead_id]).fetchall()
        persona = conn.execute(_PERSONA, [lead_id]).fetchone()
        card = conn.execute(_CARD, [lead_id]).fetchone()
        qualified = conn.execute(_QUALIFIED_AT, [lead_id, qualify_ms]).fetchone()

    items: list[LeadItemRow] = []
    skipped = 0
    for r in item_rows:
        if r[2] is None or r[3] is None:
            skipped += 1  # an item with no call or no call time cannot be placed in call order
            continue
        items.append(
            LeadItemRow(
                item_id=r[0],
                lead_id=r[1],
                call_id=r[2],
                call_started_at=r[3],
                kind=r[4],
                category=r[5],
                quote=r[6],
                minute=_float(r[7]),
                is_primary=bool(r[8]),
                method=r[9],
                provisional=bool(r[10]),
                what=r[11],
                source=r[12],
                detail=dict(r[13] or {}),
            )
        )
    if skipped:
        log.warning(
            "lead state %s: %d stored items without a call time were left out", ref("lead", lead_id), skipped
        )
    factors = tuple(
        AdvisorFactorRow(
            factor_id=r[0],
            lead_id=r[1],
            call_id=r[2],
            call_started_at=r[3],
            category=r[4],
            what=r[5],
            quote=r[6],
            quote_speaker=r[7],
            minute=_float(r[8]),
            is_primary=bool(r[9]),
        )
        for r in factor_rows
    )

    prior: list[PriorCall] = []
    for call_id, started_at, call_card in prior_rows:
        c = call_card or {}
        pays = c.get("pay_quotes") or []
        prior.append(
            PriorCall(
                call_id=call_id,
                started_at=started_at,
                summary=c.get("summary") if isinstance(c.get("summary"), str) else None,
                logistics_only=bool(c.get("logistics_only", False)),
                persona_hint=c.get("persona_hint") if isinstance(c.get("persona_hint"), str) else None,
                pay_quotes=tuple(q for q in pays if isinstance(q, Mapping)),
            )
        )

    persona_code = anchor = changed_at = None
    if persona is not None and persona[0] is not None:
        persona_code, placement, changed_at = persona[0], persona[1] or {}, persona[2]
        a = placement.get("anchor") if isinstance(placement, Mapping) else None
        if isinstance(a, Mapping) and isinstance(a.get("category"), str):
            anchor = a["category"]

    return LeadState(
        lead_id=lead_id,
        items=tuple(items),
        open_promises=tuple(StoredPromise(r[0], r[1], r[2], r[3], r[4], r[5]) for r in promise_rows),
        prior_calls=tuple(prior),
        persona_code=persona_code,
        anchor_category=anchor,
        persona_changed_at=changed_at,
        laid_off=bool(lead[2]),
        qualified_at=None if qualified is None else qualified[0],
        sale_date=lead[1],
        previous_card=None if card is None else card[0],
        advisor_factors=factors,
        previous_not_enrolled=None if card is None else card[1],
    )


# ---------------------------------------------------------------------------
# Writing (the order of WriteSet, analysis/rows.py)
# ---------------------------------------------------------------------------

_HELD = """
select j.call_id, j.transcript_id
  from worker.analysis_job j
 where j.state = 'running' and j.worker_id = %s and j.batch_id = %s
   and (j.call_id, j.transcript_id) in (select u.c, u.t from unnest(%s::text[], %s::text[]) as u (c, t))
   for update
"""

# 1. replace the rows of every call read successfully in this run
_DELETE_ITEMS = "delete from worker.lead_item where lead_id = %s and call_id = any(%s)"
_DELETE_EXCHANGES = "delete from worker.objection_exchange where lead_id = %s and call_id = any(%s)"
_DELETE_FACTORS = "delete from worker.advisor_factor where lead_id = %s and call_id = any(%s)"
# promise rows whose key is kept are not deleted: promise_mark cascades from them
_DELETE_PROMISES = """
delete from worker.promise
 where lead_id = %s and call_id = any(%s) and not (promise_key = any(%s))
"""

# 2. call analyses, items and exchanges
_UPSERT_CALL_ANALYSIS = """
insert into worker.call_analysis as t
       (call_id, version, lead_id, card, persona_before, persona_after, model, prompt_version, rules_version,
        transcript_source, timings, checks)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
on conflict (call_id, version) do update
   set lead_id = excluded.lead_id, card = excluded.card, persona_before = excluded.persona_before,
       persona_after = excluded.persona_after, model = excluded.model,
       prompt_version = excluded.prompt_version, rules_version = excluded.rules_version,
       transcript_source = excluded.transcript_source, timings = excluded.timings, checks = excluded.checks
"""

_UPSERT_ITEM = """
insert into worker.lead_item as t
       (item_id, lead_id, call_id, call_started_at, kind, category, quote, minute, is_primary, method,
        provisional, what, source, detail)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
on conflict (item_id) do update
   set lead_id = excluded.lead_id, call_id = excluded.call_id, call_started_at = excluded.call_started_at,
       kind = excluded.kind, category = excluded.category, quote = excluded.quote, minute = excluded.minute,
       is_primary = excluded.is_primary, method = excluded.method, provisional = excluded.provisional,
       what = excluded.what, source = excluded.source, detail = excluded.detail
"""

_UPSERT_EXCHANGE = """
insert into worker.objection_exchange as t
       (exchange_id, lead_id, call_id, persona_code, objection_theme, lead_quote, advisor_reply_summary,
        advisor_turn, outcome, approach_code, before_sale, lead_enrolled)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
on conflict (exchange_id) do update
   set lead_id = excluded.lead_id, call_id = excluded.call_id, persona_code = excluded.persona_code,
       objection_theme = excluded.objection_theme, lead_quote = excluded.lead_quote,
       advisor_reply_summary = excluded.advisor_reply_summary, advisor_turn = excluded.advisor_turn,
       outcome = excluded.outcome, approach_code = excluded.approach_code, before_sale = excluded.before_sale,
       lead_enrolled = excluded.lead_enrolled
"""

_UPSERT_FACTOR = """
insert into worker.advisor_factor as t
       (factor_id, lead_id, call_id, call_started_at, category, what, quote, quote_speaker, minute,
        is_primary)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
on conflict (factor_id) do update
   set lead_id = excluded.lead_id, call_id = excluded.call_id, call_started_at = excluded.call_started_at,
       category = excluded.category, what = excluded.what, quote = excluded.quote,
       quote_speaker = excluded.quote_speaker, minute = excluded.minute, is_primary = excluded.is_primary
"""

# 3. promises: content only on conflict, never state or resolved_by_call_id
_UPSERT_PROMISE = """
insert into worker.promise as t
       (lead_id, promise_key, made_by, what, quote, call_id, call_no, minute, made_on, due_on, due_source,
        resolved_by_call_id, state)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
on conflict (lead_id, promise_key) do update
   set made_by = excluded.made_by, what = excluded.what, quote = excluded.quote, call_id = excluded.call_id,
       call_no = excluded.call_no, minute = excluded.minute, made_on = excluded.made_on,
       due_on = excluded.due_on, due_source = excluded.due_source
"""

# 4. resolutions apply only while the promise is still open
_RESOLVE_PROMISE = """
update worker.promise
   set state = %s, resolved_by_call_id = %s
 where lead_id = %s and promise_key = %s and state = 'open'
"""

# 5. persona and lead card (the replaced card is kept in the history first)
_UPSERT_PERSONA = """
insert into worker.lead_persona as t
       (lead_id, persona_code, persona_suggested, placement, qualified_at, method, rules_version, changed_at)
values (%s, %s, %s, %s, %s, %s, %s, %s)
on conflict (lead_id) do update
   set persona_code = excluded.persona_code, persona_suggested = excluded.persona_suggested,
       placement = excluded.placement, qualified_at = excluded.qualified_at, method = excluded.method,
       rules_version = excluded.rules_version, changed_at = excluded.changed_at
"""

# Only a card that is being replaced by a different analysis goes to the history, so applying the
# same write set twice adds nothing the second time.
_KEEP_HISTORY = """
insert into worker.lead_insight_history (lead_id, analysed_at, card, placement, superseded_at)
select i.lead_id, i.analysed_at, i.card, i.placement, now()
  from worker.lead_insight i
 where i.lead_id = %s and i.analysed_at <> %s
on conflict (lead_id, analysed_at) do nothing
"""

_UPSERT_INSIGHT = """
insert into worker.lead_insight as t
       (lead_id, card, placement, model, prompt_version, taxonomy_version, rules_version, source_calls,
        analysed_through, analysed_at, not_enrolled)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
on conflict (lead_id) do update
   set card = excluded.card, placement = excluded.placement, model = excluded.model,
       prompt_version = excluded.prompt_version, taxonomy_version = excluded.taxonomy_version,
       rules_version = excluded.rules_version, source_calls = excluded.source_calls,
       analysed_through = excluded.analysed_through, analysed_at = excluded.analysed_at,
       not_enrolled = excluded.not_enrolled
"""

# 6. activity
_UPSERT_EVENT = """
insert into worker.activity_event as t
       (source, source_id, lead_id, occurred_at, kind, actor_person_id, title, detail)
values (%s, %s, %s, %s, %s, %s, %s, %s)
on conflict (source, source_id) do update
   set lead_id = excluded.lead_id, occurred_at = excluded.occurred_at, kind = excluded.kind,
       actor_person_id = excluded.actor_person_id, title = excluded.title, detail = excluded.detail
"""

# 7. call state, only while the call still points at the job's transcript
_CALL_STATE = """
update worker.call
   set analysis_state = %s, state_changed_at = %s
 where call_id = %s and transcript_id = %s and analysis_state is distinct from %s
"""


def _json(value: Any) -> Jsonb:
    return Jsonb(value)


def _write(conn: psycopg.Connection, ws: WriteSet, transcripts: Mapping[str, str]) -> None:
    lead = ws.lead_id
    for row in (
        *ws.lead_items,
        *ws.promises,
        *ws.promise_resolutions,
        *ws.objection_exchanges,
        *ws.advisor_factors,
        *ws.call_analysis,
        *ws.activity_events,
    ):
        if row.lead_id != lead:
            raise ValueError("a write set row belongs to another lead")

    # 1
    if ws.replace_call_ids:
        ids = list(ws.replace_call_ids)
        keep = [p.promise_key for p in ws.promises]
        conn.execute(_DELETE_ITEMS, [lead, ids])
        conn.execute(_DELETE_EXCHANGES, [lead, ids])
        conn.execute(_DELETE_FACTORS, [lead, ids])
        conn.execute(_DELETE_PROMISES, [lead, ids, keep])
    # 2
    with conn.cursor() as cur:
        cur.executemany(
            _UPSERT_CALL_ANALYSIS,
            [
                (r.call_id, r.version, r.lead_id, _json(r.card), r.persona_before, r.persona_after, r.model,
                 r.prompt_version, r.rules_version, r.transcript_source, _json(r.timings), _json(r.checks))
                for r in ws.call_analysis
            ],
        )  # fmt: skip
        cur.executemany(
            _UPSERT_ITEM,
            [
                (r.item_id, r.lead_id, r.call_id, r.call_started_at, r.kind, r.category, r.quote, r.minute,
                 r.is_primary, r.method, r.provisional, r.what, r.source, _json(r.detail))
                for r in ws.lead_items
            ],
        )  # fmt: skip
        cur.executemany(
            _UPSERT_EXCHANGE,
            [
                (r.exchange_id, r.lead_id, r.call_id, r.persona_code, r.objection_theme, r.lead_quote,
                 r.advisor_reply_summary, r.advisor_turn, r.outcome, r.approach_code, r.before_sale,
                 r.lead_enrolled)
                for r in ws.objection_exchanges
            ],
        )  # fmt: skip
        cur.executemany(
            _UPSERT_FACTOR,
            [
                (r.factor_id, r.lead_id, r.call_id, r.call_started_at, r.category, r.what, r.quote,
                 r.quote_speaker, r.minute, r.is_primary)
                for r in ws.advisor_factors
            ],
        )  # fmt: skip
        # 3
        cur.executemany(
            _UPSERT_PROMISE,
            [
                (r.lead_id, r.promise_key, r.made_by, r.what, r.quote, r.call_id, r.call_no, r.minute,
                 r.made_on, r.due_on, r.due_source, r.resolved_by_call_id, r.state)
                for r in ws.promises
            ],
        )  # fmt: skip
        # 4
        cur.executemany(
            _RESOLVE_PROMISE,
            [(r.state, r.resolved_by_call_id, r.lead_id, r.promise_key) for r in ws.promise_resolutions],
        )
    # 5
    if ws.lead_persona is not None:
        p = ws.lead_persona
        if p.lead_id != lead:
            raise ValueError("a write set row belongs to another lead")
        conn.execute(
            _UPSERT_PERSONA,
            [p.lead_id, p.persona_code, p.persona_suggested, _json(p.placement), p.qualified_at, p.method,
             p.rules_version, p.changed_at],
        )  # fmt: skip
    if ws.lead_insight is not None:
        i = ws.lead_insight
        if i.lead_id != lead:
            raise ValueError("a write set row belongs to another lead")
        conn.execute(_KEEP_HISTORY, [i.lead_id, i.analysed_at])
        conn.execute(
            _UPSERT_INSIGHT,
            [i.lead_id, _json(i.card), _json(i.placement), i.model, i.prompt_version, i.taxonomy_version,
             i.rules_version, list(i.source_calls), i.analysed_through, i.analysed_at,
             None if i.not_enrolled is None else _json(i.not_enrolled)],
        )  # fmt: skip
    # 6
    with conn.cursor() as cur:
        cur.executemany(
            _UPSERT_EVENT,
            [
                (e.source, e.source_id, e.lead_id, e.occurred_at, e.kind, e.actor_person_id, e.title,
                 _json(e.detail))
                for e in ws.activity_events
            ],
        )  # fmt: skip
    # 7
    for st in ws.call_states:
        transcript = transcripts.get(st.call_id)
        if transcript is None:
            continue  # not a call of this batch: never touched
        conn.execute(
            _CALL_STATE, [st.analysis_state, st.state_changed_at, st.call_id, transcript, st.analysis_state]
        )


def _queue_action(
    conn: psycopg.Connection,
    batch: Batch,
    job: Job,
    outcome: CallOutcome,
    policy: QueuePolicy,
    pause_until: datetime | None,
) -> str:
    o = outcome.outcome
    if o is Outcome.READY:
        queue.complete(conn, batch, job)
        return "done"
    if o is Outcome.NO_TRANSCRIPT:
        queue.skip(conn, batch, job, outcome.reason, call_state="no_transcript")
        return "no_transcript"
    if o is Outcome.NOT_ELIGIBLE:
        queue.skip(conn, batch, job, outcome.reason, call_state="not_eligible")
        return "not_eligible"
    if o is Outcome.MASKING_REFUSED:
        # nothing was sent to the model; the call is failed with the reason, for a person to look at
        queue.fail(conn, batch, job, f"masking refused: {outcome.reason}", max_attempts=1)
        return "masking_refused"
    if o is Outcome.FAILED:
        queue.fail(conn, batch, job, outcome.reason, max_attempts=1)
        return "failed"
    if o is Outcome.RETRY:
        state = queue.fail(
            conn,
            batch,
            job,
            outcome.reason,
            max_attempts=policy.max_attempts,
            retry_delays_s=policy.retry_delays_s,
            retry_alone=outcome.retry_alone,
        )
        return "retry" if state == "queued" else "failed"
    if o is Outcome.PAUSE:
        assert pause_until is not None
        queue.delay(conn, batch, job, pause_until, outcome.reason)
        return "paused"
    if o is Outcome.SKIPPED:
        queue.skip(conn, batch, job, outcome.reason)
        return "skipped"
    raise ValueError(f"unknown outcome {o!r}")


def apply_batch(
    conn: psycopg.Connection,
    batch: Batch,
    write_set: WriteSet,
    outcomes: Sequence[CallOutcome],
    *,
    policy: QueuePolicy | None = None,
    pause_until: datetime | None = None,
    pause_queue: bool = True,
    timeouts: Timeouts = DEFAULT_TIMEOUTS,
) -> ApplyReport:
    """Write `write_set` and turn each job's outcome into its queue action, in ONE transaction.

    Every job of the batch needs exactly one outcome. A PAUSE outcome needs `pause_until`: the job
    is delayed until then and claiming stops until then (the queued jobs are delayed too); with
    `pause_queue` False only the batch's paused jobs are delayed (the weekly limit floor). Raises
    LeaseLost, having written nothing, when a job of the batch is no longer held by it."""
    policy = policy or QueuePolicy()
    by_call: dict[str, CallOutcome] = {}
    for o in outcomes:
        if o.call_id in by_call:
            raise ValueError("two outcomes for one call")
        by_call[o.call_id] = o
    jobs = {j.call_id: j for j in batch.jobs}
    if set(by_call) != set(jobs):
        raise ValueError("every job of the batch needs exactly one outcome")
    for o in outcomes:
        if o.transcript_id != jobs[o.call_id].transcript_id:
            raise ValueError("an outcome names another transcript than its job")
    paused = any(o.outcome is Outcome.PAUSE for o in outcomes)
    if paused and (pause_until is None or pause_until.tzinfo is None):
        raise ValueError("a pause needs pause_until with its UTC offset")
    transcripts = {j.call_id: j.transcript_id for j in batch.jobs}
    report = ApplyReport()

    with transaction(conn, timeouts):
        held = conn.execute(
            _HELD,
            [
                batch.worker_id,
                batch.batch_id,
                [j.call_id for j in batch.jobs],
                [j.transcript_id for j in batch.jobs],
            ],
        ).fetchall()
        if len(held) != len(batch.jobs):
            raise LeaseLost("a job of the batch is no longer held; nothing was written")
        _write(conn, write_set, transcripts)
        if pause_queue and pause_until is not None and any(o.outcome is Outcome.PAUSE for o in outcomes):
            queue.pause_claims(conn, pause_until, delay_queued=True)
            report.actions["queue_paused"] += 1
        for job in batch.jobs:
            report.actions[_queue_action(conn, batch, job, by_call[job.call_id], policy, pause_until)] += 1
    return report


def release_batch(conn: psycopg.Connection, batch: Batch) -> int:
    """Hand every job the batch still holds back to the queue without counting an attempt."""
    n = 0
    for job in batch.jobs:
        n += int(queue.release(conn, batch, job))
    return n


def fail_batch(conn: psycopg.Connection, batch: Batch, reason: str, policy: QueuePolicy) -> int:
    """Count a failed attempt for every job the batch still holds (queued again with the backoff,
    or failed once attempts are used up), in one transaction."""
    n = 0
    with transaction(conn):
        for job in batch.jobs:
            state = queue.fail(
                conn,
                batch,
                job,
                reason,
                max_attempts=policy.max_attempts,
                retry_delays_s=policy.retry_delays_s,
            )
            n += state is not None
    return n


def delay_batch(
    conn: psycopg.Connection, batch: Batch, jobs: Sequence[Job], until: datetime, reason: str
) -> int:
    """Delay the given jobs of the batch without counting an attempt (e.g. the transcript source
    could not be reached), in one transaction."""
    n = 0
    with transaction(conn):
        for job in jobs:
            n += int(queue.delay(conn, batch, job, until, reason))
    return n
