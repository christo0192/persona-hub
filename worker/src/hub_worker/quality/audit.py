"""The weekly audit after launch (design 7.8): a nightly housekeeping step, off by default.

Once a week (on the first night of the week, IST, that it can run; later nights of the same
week finish a sample a stop cut short) it picks calls the live job analysed in the last days by
a hash of the call id with the week as seed, in turn across the leads' current personas and
groups, and re-reads each one at high effort through the same code path as production: the
transcript through the `TranscriptSource`, the lead's stored state through
`db.results.load_lead_state`, then `analysis.pipeline.analyse_batch`. The returned rows are
compared with what is stored and thrown away: the re-read never changes a lead and is never
shown in the app.

What is stored, in `private.quality_audit` (through `worker.quality_audit`), one row per re-read
call: the week, call and lead, the stratum, model and effort, the outcome, the persona stored and
after the re-read and whether they agree, objection categories stored / re-read / matched on that
call, promises stored / re-read / matched, quotes checked and passed, tokens. No quote, summary,
story or transcript is stored. Rows are kept 90 days (`worker.prune_retention`).

After each night the step computes the rolling measures over the last `weeks` weeks (persona
agreement, objection recall, promise agreement) and writes them to `sync_state` (housekeeping /
quality_audit) with two flags the monitor turns into `/healthz` warnings, never a failure:
`quality_persona_low` and `quality_objection_recall_low`, once the window holds `min_calls`
re-read calls. The daily quote pass rate has its own warning already (`quote_pass_low`).

Capacity rules: the step runs only outside working hours, never while the model is paused, never
while the job queue has work that is due or running, and starts no new call after its time
budget. A usage limit, lock or login problem pauses the queue exactly as the job runner does
(`codex_paused_until`, queued jobs delayed) and stops the step. The weekly limit floor
(model_limit) stops it too, before it fetches anything when the floor's guard already holds, and
without pausing the queue (`stop`: `model_held`). A fetch the BigQuery day account
refuses (the day's transcript allowance used up, or the account not readable or savable) stops
the step too and says so (`stop`: `bq_day_spent` or `bq_day_unsaved`).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from hub_worker.analysis.pipeline import Deps, PipelineError, analyse_batch
from hub_worker.analysis.rows import WriteSet
from hub_worker.analysis.types import CallToAnalyse, LeadState, Outcome
from hub_worker.db import bookkeeping, queue
from hub_worker.db.connection import transaction
from hub_worker.db.results import load_lead_state
from hub_worker.extraction.transcript import norm
from hub_worker.logs import get_logger
from hub_worker.quality.measures import rate
from hub_worker.quality.sample import rank
from hub_worker.quality.settings import AuditSettings
from hub_worker.quality.shadow import TOKEN_KEYS
from hub_worker.scheduler import WorkWindow
from hub_worker.sources.bq_runner import DayAccountUnavailable, TotalBytesCapExceeded
from hub_worker.sources.transcripts import TranscriptKey, TranscriptSource
from hub_worker.workdays import ist_date

log = get_logger(__name__)

LANE, SOURCE = "housekeeping", "quality_audit"
FETCH_MARGIN = timedelta(days=1)

_NOW = "select now()"
_DONE_THIS_WEEK = "select count(*) from worker.quality_audit where audit_week = %s"
_CANDIDATES = """
select distinct on (a.call_id) a.call_id, a.lead_id, a.version, coalesce(p.persona_code, 'NONE'),
       c.started_at, c.duration_ms, c.call_no, c.transcript_id, s.hubspot_id, s.source_call_at
  from worker.call_analysis a
  join worker.call c on c.call_id = a.call_id and c.lead_id = a.lead_id
  join worker.lead l on l.lead_id = a.lead_id and l.removed_at is null
  join worker.transcript_seen s on s.call_id = c.call_id and s.transcript_id = c.transcript_id
  left join worker.lead_persona p on p.lead_id = a.lead_id
 where a.created_at >= %s and c.analysis_state = 'ready' and s.hubspot_id is not null
   and not exists (select 1 from worker.quality_audit q where q.call_id = a.call_id)
   and not exists (select 1 from worker.erasure_suppression e where e.lead_id = a.lead_id)
 order by a.call_id, a.version desc
"""
_STORED_PROMISES = "select made_by, quote from worker.promise where lead_id = %s and call_id = %s"
_INSERT = """
insert into worker.quality_audit
       (audit_week, call_id, lead_id, analysis_version, stratum, model, effort, outcome, persona_stored,
        persona_reread, persona_agrees, objections_stored, objections_reread, objections_matched,
        promises_stored, promises_reread, promises_matched, quotes_checked, quotes_passed, tokens)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
on conflict (audit_week, call_id) do nothing
"""
_ROLLING = """
select count(*) filter (where outcome = 'ready' and persona_agrees is not null),
       count(*) filter (where outcome = 'ready' and persona_agrees),
       coalesce(sum(objections_stored) filter (where outcome = 'ready'), 0),
       coalesce(sum(objections_matched) filter (where outcome = 'ready'), 0),
       coalesce(sum(promises_stored + promises_reread - promises_matched)
                filter (where outcome = 'ready'), 0),
       coalesce(sum(promises_matched) filter (where outcome = 'ready'), 0),
       count(*)
  from worker.quality_audit
 where audited_at > now() - make_interval(days => %s)
"""


@dataclass(frozen=True)
class AuditCall:
    call_id: str
    lead_id: str
    version: int
    stratum: str
    started_at: datetime
    duration_ms: int | None
    call_no: int | None
    key: TranscriptKey


def week_of(at: datetime) -> date:
    day = ist_date(at)
    return day - timedelta(days=day.weekday())


def pick_calls(candidates: Sequence[AuditCall], n: int, seed: str) -> list[AuditCall]:
    """`n` calls in turn across strata (sorted by code), each stratum in hash order."""
    strata: dict[str, list[AuditCall]] = {}
    for c in candidates:
        strata.setdefault(c.stratum, []).append(c)
    queues = {
        k: sorted(v, key=lambda c: (rank(seed, c.call_id), c.call_id)) for k, v in sorted(strata.items())
    }
    out: list[AuditCall] = []
    i = 0
    while len(out) < n and any(i < len(q) for q in queues.values()):
        for q in queues.values():
            if len(out) >= n:
                break
            if i < len(q):
                out.append(q[i])
        i += 1
    return out


def _objections(items: Sequence[Any], call_id: str) -> set[str]:
    return {
        str(it.category)
        for it in items
        if it.call_id == call_id and it.kind == "objection" and it.source == "stated" and it.category
    }


def match_promises(stored: Sequence[tuple[str, str]], reread: Sequence[tuple[str, str]]) -> int:
    """Promises that agree: same maker and one quote contains the other (spacing and case
    ignored), each used once."""
    left = [(who, norm(q)) for who, q in stored]
    matched = 0
    for who, q in reread:
        nq = norm(q)
        for i, (s_who, s_q) in enumerate(left):
            if s_who == who and nq and s_q and (nq in s_q or s_q in nq):
                matched += 1
                del left[i]
                break
    return matched


def compare(
    state: LeadState, ws: WriteSet, call_id: str, stored_promises: Sequence[tuple[str, str]]
) -> dict[str, Any]:
    stored = _objections(state.items, call_id)
    reread = _objections(ws.lead_items, call_id)
    new_promises = [(p.made_by, p.quote) for p in ws.promises if p.call_id == call_id]
    after = ws.lead_persona.persona_code if ws.lead_persona is not None else None
    checks = next((r.checks for r in ws.call_analysis if r.call_id == call_id), {})
    return {
        "persona_stored": state.persona_code,
        "persona_reread": after,
        "persona_agrees": None
        if state.persona_code is None or after is None
        else state.persona_code == after,
        "objections_stored": len(stored),
        "objections_reread": len(reread),
        "objections_matched": len(stored & reread),
        "promises_stored": len(stored_promises),
        "promises_reread": len(new_promises),
        "promises_matched": match_promises(stored_promises, new_promises),
        "quotes_checked": int(checks.get("quotes_checked", 0) or 0),
        "quotes_passed": int(checks.get("quotes_passed", 0) or 0),
    }


def rolling(conn: psycopg.Connection, settings: AuditSettings) -> dict[str, Any]:
    days = settings.weeks * 7
    with transaction(conn):
        row = conn.execute(_ROLLING, [days]).fetchone()
    assert row is not None
    personas, agree, obj_stored, obj_matched, prom_union, prom_matched, rows = (int(v or 0) for v in row)
    persona = rate(agree, personas)
    recall = rate(obj_matched, obj_stored)
    enough = personas >= settings.min_calls
    return {
        "window_days": days,
        "rows": rows,
        "calls": personas,
        "persona_agreement": persona,
        "objection_recall": recall,
        "objections_stored": obj_stored,
        "promise_agreement": rate(prom_matched, prom_union),
        "persona_low": bool(enough and persona is not None and persona < settings.persona_min),
        "recall_low": bool(enough and recall is not None and recall < settings.recall_min),
        "limits": {
            "persona_min": settings.persona_min,
            "recall_min": settings.recall_min,
            "min_calls": settings.min_calls,
        },
    }


def _save(conn: psycopg.Connection, detail: dict[str, Any], watermark: datetime | None) -> None:
    with transaction(conn):
        bookkeeping.put_state(conn, LANE, SOURCE, watermark=watermark, detail=detail)


def _candidates(conn: psycopg.Connection, since: datetime) -> list[AuditCall]:
    with transaction(conn):
        rows = conn.execute(_CANDIDATES, [since]).fetchall()
    return [
        AuditCall(
            r[0],
            r[1],
            int(r[2]),
            r[3],
            r[4],
            None if r[5] is None else int(r[5]),
            r[6],
            TranscriptKey(r[0], r[7], r[8], r[9]),
        )
        for r in rows
    ]


def _insert(
    conn: psycopg.Connection,
    week: date,
    c: AuditCall,
    deps: Deps,
    effort: str,
    outcome: str,
    cmp: Mapping[str, Any] | None,
    usage: Mapping[str, int],
) -> None:
    v = dict(cmp or {})
    with transaction(conn):
        conn.execute(
            _INSERT,
            [
                week,
                c.call_id,
                c.lead_id,
                c.version,
                c.stratum,
                deps.model,
                effort,
                outcome,
                v.get("persona_stored"),
                v.get("persona_reread"),
                v.get("persona_agrees"),
                v.get("objections_stored"),
                v.get("objections_reread"),
                v.get("objections_matched"),
                v.get("promises_stored"),
                v.get("promises_reread"),
                v.get("promises_matched"),
                v.get("quotes_checked"),
                v.get("quotes_passed"),
                Jsonb({k: int(usage.get(k, 0) or 0) for k in TOKEN_KEYS}),
            ],
        )


def run_weekly_audit(
    connect: Callable[[], psycopg.Connection],
    source: TranscriptSource,
    deps_factory: Callable[[], Deps],
    settings: AuditSettings,
    *,
    window: WorkWindow,
    queue_idle: Callable[[], bool],
    effort: str,
    pause_s: float,
    qualify_ms: int = 300_000,
    monotonic: Callable[[], float] = time.monotonic,
    model_held: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    """One night of the weekly audit. Returns the night's counts (for the housekeeping run row)."""
    began = monotonic()
    with connect() as conn:
        with transaction(conn):
            now = conn.execute(_NOW).fetchone()[0]  # type: ignore[index]
        if not settings.enabled:
            _save(conn, {"enabled": False}, None)
            return {"skipped": "off"}
        week = week_of(now)
        with transaction(conn):
            state = bookkeeping.get_state(conn, LANE, SOURCE)
            done = int(conn.execute(_DONE_THIS_WEEK, [week]).fetchone()[0])  # type: ignore[index]
        base = {"enabled": True, "week": week.isoformat(), "effort": effort, "wanted": settings.calls}
        refused = [0]  # caption calls the caption reader would not hand on: skipped, counted

        def close(stop: str, audited: int, closed: bool = False) -> dict[str, Any]:
            measures = rolling(conn, settings)
            week_closed = closed or (
                state.detail.get("week") == week.isoformat() and bool(state.detail.get("week_closed"))
            )
            detail = {
                **base,
                "stop": stop,
                "audited_tonight": audited,
                "done_this_week": done + audited,
                "week_closed": week_closed,
                **measures,
            }
            _save(conn, detail, now if audited else None)
            log.info(
                "quality audit: %s; %d calls re-read tonight, %d this week; persona agreement %s, "
                "objection recall %s over %d calls",
                stop,
                audited,
                done + audited,
                measures["persona_agreement"],
                measures["objection_recall"],
                measures["calls"],
            )
            return {
                **({"captions_refused": refused[0]} if refused[0] else {}),
                "stop": stop,
                "audited": audited,
                "done_this_week": done + audited,
                "calls_in_window": measures["calls"],
                "persona_low": measures["persona_low"],
                "recall_low": measures["recall_low"],
            }

        if done >= settings.calls or (
            state.detail.get("week") == week.isoformat() and state.detail.get("week_closed")
        ):
            return close("done_this_week", 0)
        if window.is_open(now):
            return close("working_hours", 0)
        paused, _ = queue.paused_until(conn)
        if paused:
            return close("model_paused", 0)
        if not queue_idle():
            return close("queue_busy", 0)
        if model_held():
            return close("model_held", 0)

        candidates = _candidates(conn, now - timedelta(days=settings.lookback_days))
        picks = pick_calls(candidates, settings.calls - done, f"quality_audit|{week.isoformat()}")
        if not picks:
            return close("no_candidates", 0, closed=True)
        deps = deps_factory()
        audited = 0
        for c in picks:
            if monotonic() - began > settings.max_minutes * 60:
                return close("time_budget", audited)
            if window.is_open(datetime.now(now.tzinfo)):
                return close("working_hours", audited)
            if model_held():
                return close("model_held", audited)
            try:
                got = source.fetch_text(
                    [c.key], call_window_start=(c.key.source_call_at or c.started_at) - FETCH_MARGIN
                )
            except TotalBytesCapExceeded:
                log.warning("quality audit: the day's BigQuery transcript allowance is used up; stopping")
                return close("bq_day_spent", audited)
            except DayAccountUnavailable:
                log.warning("quality audit: the BigQuery day account cannot be read or saved; stopping")
                return close("bq_day_unsaved", audited)
            except Exception:
                log.error("quality audit: the transcript source failed; stopping", exc_info=True)
                return close("transcript_source_unavailable", audited)
            found = got.get((c.call_id, c.key.transcript_id))
            if found is not None and found.refused is not None:
                refused[0] += 1
                continue
            if found is None:
                _insert(conn, week, c, deps, effort, "no_transcript", None, {})
                audited += 1
                continue
            lead = load_lead_state(conn, c.lead_id, qualify_ms=qualify_ms)
            call = CallToAnalyse(
                call_id=c.call_id,
                transcript_id=c.key.transcript_id,
                started_at=c.started_at,
                transcript_text=found.text,
                duration_ms=c.duration_ms,
                call_no=c.call_no,
                analysis_version=c.version + 1,
            )
            got.clear()
            try:
                result = analyse_batch([call], lead, deps)
            except PipelineError:
                _insert(conn, week, c, deps, effort, "failed", None, {})
                audited += 1
                continue
            usage = dict(result.model_run.usage) if result.model_run is not None else {}
            if result.pause == "held":
                log.warning("quality audit: model calls held by the weekly limit floor; stopping")
                return close("model_held", audited)
            if result.pause is not None:
                until = now + timedelta(seconds=pause_s)
                queue.pause_claims(conn, until, delay_queued=True)
                log.warning(
                    "quality audit: model capacity paused (%s) until %s", result.pause, until.isoformat()
                )
                return close("paused", audited)
            o = result.outcomes[0]
            cmp = None
            if o.outcome is Outcome.READY:
                with transaction(conn):
                    stored = [(r[0], r[1]) for r in conn.execute(_STORED_PROMISES, [c.lead_id, c.call_id])]
                cmp = compare(lead, result.write_set, c.call_id, stored)
            # the re-read's rows are compared above and dropped here: nothing of them is written
            _insert(conn, week, c, deps, effort, o.outcome.value, cmp, usage)
            audited += 1
        return close(
            "sample_done" if done + audited >= settings.calls else "candidates_used",
            audited,
            closed=done + audited < settings.calls,
        )
