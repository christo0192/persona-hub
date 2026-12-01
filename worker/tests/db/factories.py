"""Invented rows for the database tests, written with the superuser connection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import psycopg

T0 = datetime(2026, 11, 2, 6, 0, tzinfo=UTC)  # a Monday, 11:30 IST


def add_lead(
    su: psycopg.Connection,
    lead_id: str,
    *,
    sale_date=None,
    status_bucket: str = "fu",
    stage: str = "followup",
) -> None:
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage, sale_date, enrolled)"
        " values (%s, %s, %s, %s, %s)",
        [lead_id, status_bucket, stage, sale_date, sale_date is not None],
    )


def add_call(
    su: psycopg.Connection,
    call_id: str,
    lead_id: str,
    started_at: datetime,
    duration_ms: int = 600_000,
) -> None:
    su.execute(
        "insert into private.call (call_id, lead_id, started_at, duration_ms, connected)"
        " values (%s, %s, %s, %s, %s)",
        [call_id, lead_id, started_at, duration_ms, duration_ms > 30_000],
    )


def add_india_ids(su: psycopg.Connection, *lead_ids: str) -> None:
    for lead_id in lead_ids:
        su.execute(
            "insert into private.india_lead_id (lead_id, in_working_set) values (%s, true)"
            " on conflict do nothing",
            [lead_id],
        )


def lead_with_calls(
    su: psycopg.Connection,
    lead_id: str,
    n_calls: int,
    *,
    start: datetime = T0,
    duration_ms: int = 600_000,
) -> list[str]:
    add_lead(su, lead_id)
    calls = []
    for i in range(n_calls):
        call_id = f"{lead_id}-C{i + 1}"
        add_call(su, call_id, lead_id, start + timedelta(hours=i), duration_ms)
        calls.append(call_id)
    return calls


def job_rows(su: psycopg.Connection) -> dict[tuple[str, str], dict]:
    cur = su.execute(
        "select call_id, transcript_id, lead_id, priority, state, worker_id, lease_until, attempts,"
        " next_attempt_at, last_error, batch_id from private.analysis_job"
    )
    names = [d.name for d in cur.description]
    return {(r[0], r[1]): dict(zip(names, r, strict=True)) for r in cur.fetchall()}


def call_state(su: psycopg.Connection, call_id: str) -> tuple[str, str | None]:
    row = su.execute(
        "select analysis_state, transcript_id from private.call where call_id = %s", [call_id]
    ).fetchone()
    assert row is not None
    return row[0], row[1]
