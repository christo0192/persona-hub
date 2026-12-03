"""An invented lead with four calls (the pipeline fixtures' callA to callD) in the database, ready
for analysis: lead, calls, transcript_seen rows and queued jobs. Shared by the result and job
runner tests. Every id and text is invented."""

from __future__ import annotations

from datetime import date
from typing import Any

import psycopg
from pipeline_fixtures import LEAD, STARTS, TRANSCRIPTS

from hub_worker.db.queue import Batch, Job
from hub_worker.sources import InMemoryTranscriptSource, TranscriptRow

ORDER = ("callA", "callB", "callC", "callD")
WORKER = "w-test"


def setup_lead(
    su: psycopg.Connection,
    names=ORDER,
    *,
    lead_id: str = LEAD,
    prefix: str = "",
    laid_off: bool = False,
    sale_date: date | None = None,
    jobs: bool = True,
) -> list[str]:
    """The lead, its calls `prefix + name` (in start order, call_no 1..n), their seen transcripts
    `t-<call id>`, and (by default) a queued job per call. Returns the call ids."""
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage, laid_off, sale_date, enrolled, lead_status)"
        " values (%s, 'fu', 'followup', %s, %s, %s, 'chasing')",
        [lead_id, laid_off, sale_date, sale_date is not None],
    )
    call_ids = []
    for n, name in enumerate(sorted(names, key=lambda x: STARTS[x]), start=1):
        call_id = prefix + name
        call_ids.append(call_id)
        su.execute(
            "insert into private.call (call_id, lead_id, started_at, duration_ms, connected, call_no,"
            " transcript_id, transcript_source, analysis_state)"
            " values (%s, %s, %s, 600000, true, %s, %s, 'bq_transcript', 'analysing')",
            [call_id, lead_id, STARTS[name], n, f"t-{call_id}"],
        )
        su.execute(
            "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, state, source_call_at)"
            " values (%s, %s, %s, 'job_created', %s)",
            [call_id, f"t-{call_id}", lead_id, STARTS[name]],
        )
        if jobs:
            su.execute(
                "insert into private.analysis_job (call_id, transcript_id, lead_id, state)"
                " values (%s, %s, %s, 'queued')",
                [call_id, f"t-{call_id}", lead_id],
            )
    return call_ids


def transcript_source(
    *leads: tuple[str, str], texts: dict[str, str] | None = None
) -> InMemoryTranscriptSource:
    """A transcript source holding the four calls of each (lead_id, prefix)."""
    source = InMemoryTranscriptSource()
    for lead_id, prefix in leads or ((LEAD, ""),):
        for name in ORDER:
            call_id = prefix + name
            text = (texts or {}).get(call_id, TRANSCRIPTS[name])
            source.add(
                TranscriptRow(call_id, f"t-{call_id}", lead_id, "completed", STARTS[name], STARTS[name]), text
            )
    return source


def hold(su: psycopg.Connection, names, batch_id: str) -> Batch:
    """Mark the jobs of `names` running for this batch, as claim_batch would."""
    su.execute(
        "update private.analysis_job set state = 'running', worker_id = %s, batch_id = %s,"
        " lease_until = now() + interval '5 minutes' where call_id = any(%s)",
        [WORKER, batch_id, list(names)],
    )
    rows = {
        r[0]: r
        for r in su.execute(
            "select call_id, transcript_id, lead_id, priority, attempts from private.analysis_job"
            " where call_id = any(%s) and batch_id = %s",
            [list(names), batch_id],
        ).fetchall()
    }
    return Batch(batch_id, WORKER, tuple(Job(*rows[n], STARTS.get(n)) for n in names))


def rows(su: psycopg.Connection, sql: str, lead_id: str = LEAD) -> list[tuple[Any, ...]]:
    return su.execute(sql, [lead_id]).fetchall()


def lead_tables(su: psycopg.Connection, lead_id: str = LEAD) -> dict[str, list[tuple[Any, ...]]]:
    """Every row about the lead, all columns."""
    return {
        "lead_item": rows(su, "select * from private.lead_item where lead_id = %s order by item_id", lead_id),
        "promise": rows(su, "select * from private.promise where lead_id = %s order by promise_key", lead_id),
        "promise_mark": rows(
            su, "select * from private.promise_mark where lead_id = %s order by promise_key", lead_id
        ),
        "exchange": rows(
            su, "select * from private.objection_exchange where lead_id = %s order by exchange_id", lead_id
        ),
        "call_analysis": rows(
            su, "select * from private.call_analysis where lead_id = %s order by call_id, version", lead_id
        ),
        "persona": rows(su, "select * from private.lead_persona where lead_id = %s", lead_id),
        "insight": rows(
            su, "select lead_id, card, placement, model, prompt_version, taxonomy_version, rules_version,"
            " source_calls, analysed_through, analysed_at, not_enrolled from private.lead_insight"
            " where lead_id = %s", lead_id
        ),
        "advisor_factor": rows(
            su, "select * from private.advisor_factor where lead_id = %s order by factor_id", lead_id
        ),
        "history": rows(
            su, "select lead_id, analysed_at, card, placement from private.lead_insight_history"
            " where lead_id = %s order by analysed_at", lead_id
        ),
        "events": rows(
            su, "select * from private.activity_event where lead_id = %s order by source, source_id", lead_id
        ),
        "calls": rows(
            su, "select call_id, analysis_state, state_changed_at, transcript_id from private.call"
            " where lead_id = %s order by call_id", lead_id
        ),
    }  # fmt: skip


def order_free(su: psycopg.Connection, lead_id: str = LEAD) -> dict[str, Any]:
    """The rows that must not depend on the order or grouping in which calls were analysed.

    Left out on purpose, because they record the run itself: promise states (a later call can
    only close a promise it was shown, so closing depends on which calls were read first), the
    per-call analysis rows (persona before and after, timings, the context the call was given),
    the persona-change events, and the persona code copied onto each objection exchange (the
    persona at the time of that call)."""
    return {
        "lead_item": rows(su, "select * from private.lead_item where lead_id = %s order by item_id", lead_id),
        "persona": rows(
            su, "select persona_code, persona_suggested, placement, qualified_at, method, rules_version"
            " from private.lead_persona where lead_id = %s", lead_id
        ),
        "insight": rows(
            su, "select card, placement, source_calls, analysed_through from private.lead_insight"
            " where lead_id = %s", lead_id
        ),
        "promise": rows(
            su, "select lead_id, promise_key, made_by, what, quote, call_id, call_no, minute, made_on,"
            " due_on, due_source from private.promise where lead_id = %s order by promise_key", lead_id
        ),
        "exchange": rows(
            su, "select exchange_id, lead_id, call_id, objection_theme, lead_quote,"
            " advisor_reply_summary, advisor_turn, outcome, approach_code, before_sale, lead_enrolled"
            " from private.objection_exchange where lead_id = %s order by exchange_id", lead_id
        ),
        "calls": rows(
            su, "select call_id, analysis_state from private.call"
            " where lead_id = %s order by call_id", lead_id
        ),
        "jobs": rows(
            su, "select call_id, state, attempts from private.analysis_job"
            " where lead_id = %s order by call_id", lead_id,
        ),
    }  # fmt: skip


def reset(su: psycopg.Connection) -> None:
    su.execute("truncate private.lead restart identity cascade")
    su.execute("truncate private.analysis_job, private.transcript_seen")
    su.execute("delete from private.app_flag where name = 'codex_paused_until'")
