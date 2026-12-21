"""The poller writes the decisions of open transcript rows a batch at a time (one statement for the
rows, one for the calls closed for their transcript status), with exactly the outcome of writing
them row by row. Against a real Postgres as role hub_worker; every id and time is invented."""

from __future__ import annotations

import math
import threading
import time
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest
from factories import add_call, add_india_ids, add_lead
from psycopg import errors as pg_errors

from hub_worker.db import queue, transaction
from hub_worker.sources import InMemoryTranscriptSource, TranscriptRow
from hub_worker.sync import poller
from hub_worker.sync.poller import PollReport
from hub_worker.sync.settings import PollerSettings

NOW = datetime(2026, 11, 10, 6, 0, tzinfo=UTC)
H = timedelta(hours=1)
D = timedelta(days=1)
S = PollerSettings()

# ---------------------------------------------------------------------------
# The row-by-row writes the batched ones replaced: the reference for the comparison
# ---------------------------------------------------------------------------

_ROW_UPDATE_SEEN = """
update worker.transcript_seen
   set state = %s, reason = %s,
       closed_at = case when %s then coalesce(closed_at, %s) end
 where call_id = %s and transcript_id = %s
"""

_ROW_CALL_NO_TRANSCRIPT = """
update worker.call
   set analysis_state = 'no_transcript', state_changed_at = now()
 where call_id = %s and transcript_id is null and analysis_state in ('logged', 'waiting_transcript')
"""


def row_by_row(conn, now, settings, report, *, keys=None, beat=None) -> None:
    if keys is None:
        rows = [poller.SeenRow(*r) for r in conn.execute(poller._OPEN_ROWS).fetchall()]
    else:
        rows = [
            poller.SeenRow(*r)
            for r in conn.execute(
                poller._OPEN_ROWS_OF, [[k[0] for k in keys], [k[1] for k in keys]]
            ).fetchall()
        ]
    if not rows:
        return
    facts = poller._load_facts(conn, rows, settings)
    for row in rows:
        decision = poller.decide(row, facts, now, settings)
        if decision.state == "job_created":
            call = facts.calls[row.call_id]
            created = queue.enqueue(
                conn,
                call_id=row.call_id,
                transcript_id=row.transcript_id,
                lead_id=row.hubspot_id,
                priority=queue.priority_for(
                    call.started_at, call.duration_ms, now, long_call_ms=settings.qualify_ms
                ),
            )
            report.jobs_created += int(created)
        elif (
            decision.state == "closed"
            and decision.reason
            and decision.reason.startswith("transcript_status_")
        ):
            conn.execute(_ROW_CALL_NO_TRANSCRIPT, [row.call_id])
        if (decision.state, decision.reason) != (row.state, row.reason):
            conn.execute(
                _ROW_UPDATE_SEEN,
                [
                    decision.state,
                    decision.reason,
                    decision.final and decision.state != "job_created",
                    now,
                    row.call_id,
                    row.transcript_id,
                ],
            )
            report.changes[decision.state] += 1
        if not decision.final:
            report.still_open += 1
        if decision.reason == "call_not_loaded":
            if decision.final:
                report.closed_call_not_loaded += 1
            else:
                report.waiting_for_call += 1


# ---------------------------------------------------------------------------
# A mixed invented world: every state and reason `decide` can return
# ---------------------------------------------------------------------------

STALE = NOW - 5 * D  # a closed_at left on an open row


def add_seen(su, call_id, transcript_id, lead_id, *, age, state="pending_lead", reason="new",
             status="completed", processed=None, closed_at=None, retries=0) -> None:  # fmt: skip
    su.execute(
        "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, processing_timestamp,"
        " transcript_status, source_call_at, first_seen_at, state, reason, closed_at, retries)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        [call_id, transcript_id, lead_id, processed or NOW - age, status, NOW - age, NOW - age, state, reason,
         closed_at, retries],
    )  # fmt: skip


def seed_world(su) -> None:
    # facts
    for lead_id in ("LQ", "LS", "LR", "LP", "LE", "LM", "LA", "LW"):
        add_india_ids(su, lead_id)
    add_india_ids(su, "LN")  # an India id whose lead row is not loaded
    for lead_id in ("LQ", "LS", "LR", "LP", "LE", "LM", "LW"):
        add_lead(su, lead_id)
    add_lead(su, "LA", sale_date=date(2026, 11, 1), status_bucket="other", stage="enrolled")
    su.execute("update private.lead set removed_at = %s where lead_id = 'LR'", [NOW - 2 * D])
    su.execute(
        "insert into private.lead_retired (lead_id, archived_at, content_digest, db_digest, removed,"
        " enrolled, prior_customer, restore_state, restore_asked_at)"
        " values ('LP', %s, %s, %s, false, false, false, 'pending', %s)",
        [NOW - 3 * D, "a" * 64, "b" * 64, NOW - H],
    )
    su.execute("insert into private.erasure_suppression (lead_id, requested_by) values ('LE', 'admin')")
    add_call(su, "LQ-1", "LQ", NOW - 2 * H, 600_000)  # qualifies LQ; a recent long call
    add_call(su, "LQ-2", "LQ", NOW - 3 * D, 600_000)  # an older call: backlog priority
    add_call(su, "LS-1", "LS", NOW - 2 * H, 60_000)  # LS never qualifies
    add_call(su, "LS-2", "LS", NOW - 2 * H, 60_000)  # its transcription failed
    add_call(su, "LS-3", "LS", NOW - 2 * H, 60_000)
    add_call(su, "LS-4", "LS", NOW - 62 * D, 60_000)
    add_call(su, "LR-1", "LR", NOW - 2 * H)
    add_call(su, "LP-1", "LP", NOW - 2 * H)
    add_call(su, "LE-1", "LE", NOW - 2 * H)
    add_call(su, "LA-1", "LA", NOW - 2 * H)  # after the sale
    add_call(su, "LQ-3", "LQ", NOW - 2 * H)  # a call of LQ whose transcript names LM

    fresh, old, very_old = H, 49 * H, 61 * D
    # becomes a job; the same call also has an older transcript (superseded) and a failed one
    add_seen(su, "LQ-1", "t2", "LQ", age=fresh, processed=NOW - 10 * timedelta(minutes=1))
    add_seen(su, "LQ-1", "t1", "LQ", age=fresh, processed=NOW - 50 * timedelta(minutes=1))
    add_seen(su, "LQ-1", "t0", "LQ", age=fresh, status="failed")
    add_seen(su, "LQ-2", "t1", "LQ", age=old, closed_at=STALE)  # a job; a stale closed_at is cleared
    # transcript status: two rows of one call, both close; the call is marked once
    add_seen(su, "LS-2", "t1", "LS", age=fresh, status="failed")
    add_seen(su, "LS-2", "t9", "LS", age=fresh, status="Not Ready!", closed_at=STALE)
    add_seen(su, "NC-1", "t1", "LQ", age=fresh, status="failed")  # no call row to mark
    # lead ids that cannot match
    add_seen(su, "X-1", "t1", None, age=fresh)
    add_seen(su, "X-2", "t1", "bad id!", age=fresh)
    # erasure, removed, restore pending, call of another lead, after the sale
    add_seen(su, "LE-1", "t1", "LE", age=fresh)
    add_seen(su, "LR-1", "t1", "LR", age=fresh)
    add_seen(su, "LP-1", "t1", "LP", age=old)  # never closed while the restore is pending
    add_seen(su, "LP-1", "t0", "LP", age=fresh, state="pending_lead", reason="restore_pending")
    add_seen(su, "LQ-3", "t1", "LM", age=fresh)
    add_seen(su, "LA-1", "t1", "LA", age=fresh)
    # unknown lead: waiting, unchanged, and timed out (one with a stale closed_at kept)
    add_seen(su, "U-1", "t1", "UX", age=fresh)
    add_seen(su, "U-2", "t1", "UY", age=fresh, state="pending_lead", reason="unknown_lead", retries=4)
    add_seen(su, "U-3", "t1", "UZ", age=old)
    add_seen(su, "U-4", "t1", "UZ", age=old, state="pending_lead", reason="unknown_lead", closed_at=STALE)
    # India lead not loaded: waiting and timed out
    add_seen(su, "LN-1", "t1", "LN", age=fresh)
    add_seen(su, "LN-2", "t1", "LN", age=old)
    # call not loaded: waiting (one unchanged, with a stale closed_at) and timed out
    add_seen(su, "LW-1", "t1", "LW", age=fresh)
    add_seen(su, "LW-2", "t1", "LW", age=fresh, state="pending_lead", reason="call_not_loaded",
             closed_at=STALE)  # fmt: skip
    add_seen(su, "LW-3", "t1", "LW", age=old)
    # not qualified: waiting (one unchanged), and closed after 60 days
    add_seen(su, "LS-1", "t1", "LS", age=fresh)
    add_seen(su, "LS-3", "t1", "LS", age=fresh, state="waiting_qualification", reason="lead_not_qualified")
    add_seen(su, "LS-4", "t1", "LS", age=very_old, state="waiting_qualification", reason="lead_not_qualified")


EVERY_DECISION = {
    ("job_created", None),
    ("closed", "transcript_status_failed"),
    ("closed", "transcript_status_not_ready"),
    ("closed", "invalid_lead_id"),
    ("not_eligible", "erasure_suppressed"),
    ("pending_lead", "unknown_lead"),
    ("closed", "not_india_or_unknown"),
    ("pending_lead", "lead_not_loaded"),
    ("closed", "lead_not_loaded"),
    ("not_eligible", "lead_removed"),
    ("pending_lead", "restore_pending"),
    ("pending_lead", "call_not_loaded"),
    ("closed", "call_not_loaded"),
    ("not_eligible", "call_lead_mismatch"),
    ("closed", "superseded"),
    ("not_eligible", "after_sale"),
    ("waiting_qualification", "lead_not_qualified"),
    ("closed", "never_qualified"),
}


def state_of(su) -> dict:
    """What the writes leave: every seen row (and whether this pass wrote it), every job but its
    creation time, every call's analysis state."""
    seen = {
        (r[0], r[1]): r[2:]
        for r in su.execute(
            "select call_id, transcript_id, state, reason, closed_at, retries, xmin::text"
            " from private.transcript_seen"
        ).fetchall()
    }
    jobs = su.execute(
        "select call_id, transcript_id, lead_id, priority, state, last_error, finished_at is not null"
        " from private.analysis_job order by 1, 2"
    ).fetchall()
    calls = su.execute(
        "select call_id, analysis_state, transcript_id, transcript_source, xmin::text from private.call"
        " order by 1"
    ).fetchall()
    return {"seen": seen, "jobs": jobs, "calls": calls}


def written(before: dict, after: dict) -> dict:
    """The outcome without row versions, plus which rows a pass wrote."""
    calls_before = {c[0]: c[-1] for c in before["calls"]}
    return {
        "seen": {k: v[:-1] for k, v in after["seen"].items()},
        "seen_written": sorted(k for k, v in after["seen"].items() if before["seen"][k][-1] != v[-1]),
        "jobs": after["jobs"],
        "calls": [c[:-1] for c in after["calls"]],
        "calls_written": sorted(c[0] for c in after["calls"] if calls_before[c[0]] != c[-1]),
    }


def counts(report: PollReport) -> tuple:
    return (report.jobs_created, report.still_open, report.waiting_for_call, report.closed_call_not_loaded,
            dict(report.changes))  # fmt: skip


def run_passes(su, wconn, evaluate, *, keys=None) -> list:
    """Three passes over the same world: the first decides it, the second (an hour on) mostly finds
    nothing changed, the third (sixty-one days on) closes what is left."""
    su.execute(
        "truncate private.analysis_job, private.transcript_seen, private.india_lead_id, private.call,"
        " private.lead, private.lead_retired, private.erasure_suppression restart identity cascade"
    )
    seed_world(su)
    out = []
    for at in (NOW, NOW + H, NOW + 61 * D):
        before = state_of(su)
        report = PollReport()
        with transaction(wconn):
            evaluate(wconn, at, S, report, keys=keys)
        out.append((written(before, state_of(su)), counts(report)))
    return out


@pytest.mark.parametrize("write_batch", [2000, 1, 4])
@pytest.mark.parametrize("subset", [False, True])
def test_batched_writes_match_row_by_row(su, wconn, monkeypatch, write_batch, subset):
    keys = None
    if subset:  # recheck_open / recheck_leads hand over keys, some no longer open or unknown
        keys = [("LQ-1", "t2"), ("LQ-1", "t0"), ("LS-2", "t1"), ("LS-2", "t9"), ("U-2", "t1"), ("U-3", "t1"),
                ("LW-2", "t1"), ("LS-1", "t3"), ("LP-1", "t1"), ("NONE", "t1")]  # fmt: skip
    expected = run_passes(su, wconn, row_by_row, keys=keys)
    monkeypatch.setattr(poller, "_WRITE_BATCH", write_batch)
    got = run_passes(su, wconn, poller._evaluate_open, keys=keys)
    assert got == expected
    first = expected[0][0]
    if not subset:
        # the world covers every decision, a stale closed_at both kept and cleared, a call marked
        # once for two rows, and passes that write some rows and leave others alone
        assert {v[:2] for v in first["seen"].values()} == EVERY_DECISION
        assert first["seen"][("U-4", "t1")][2] == STALE
        assert first["seen"][("LQ-2", "t1")][2] is None
        assert "LS-2" in first["calls_written"]
        assert ("U-2", "t1") not in first["seen_written"]
        assert first["seen"][("U-2", "t1")][3] == 4  # an old count stays as it was
    assert expected[0][1][0] >= 1  # jobs were created
    second = expected[1][0]
    assert second["seen_written"] == [] and expected[1][1][1] >= 1  # nothing written, rows still open


def test_rows_that_all_become_jobs_are_written_with_null_reasons(su, wconn):
    add_india_ids(su, "LQ")
    add_lead(su, "LQ")
    for i in range(3):
        add_call(su, f"LQ-{i}", "LQ", NOW - 2 * H)
        add_seen(su, f"LQ-{i}", "t1", "LQ", age=H)
    report = poller.recheck_open(wconn, now=NOW)
    assert report.jobs_created == 3 and report.changes == {"job_created": 3}
    rows = su.execute("select state, reason, closed_at, retries from private.transcript_seen").fetchall()
    assert rows == [("job_created", None, None, 0)] * 3


# ---------------------------------------------------------------------------
# An open row is written only when its decision changed, by the poll and by every re-check
# ---------------------------------------------------------------------------


def versions(su) -> dict:
    """Every seen row with its place and version: any write of a row, even of the same values,
    changes both."""
    return {
        (r[0], r[1]): r[2:]
        for r in su.execute(
            "select call_id, transcript_id, ctid::text, xmin::text, t::text from private.transcript_seen t"
        ).fetchall()
    }


PASSES = {
    "poll": lambda conn, at, leads: poller.poll(conn, InMemoryTranscriptSource(), now=at),
    "sweep": lambda conn, at, leads: poller.poll(conn, InMemoryTranscriptSource(), now=at, sweep=True),
    "recheck_open": lambda conn, at, leads: poller.recheck_open(conn, now=at),
    "recheck_open_batches": lambda conn, at, leads: poller.recheck_open(conn, now=at, batch_size=2),
    "recheck_open_one_transaction": lambda conn, at, leads: poller.recheck_open(conn, now=at, batch_size=0),
    "recheck_leads": lambda conn, at, leads: poller.recheck_leads(conn, lead_ids=leads, now=at),
}


@pytest.mark.parametrize("name", PASSES)
def test_a_pass_over_unchanged_rows_writes_no_row_and_still_counts_them(su, wconn, name):
    seed_world(su)
    poller.recheck_open(wconn, now=NOW)
    open_rows = su.execute(
        "select hubspot_id, reason from private.transcript_seen"
        " where state in ('pending_lead', 'waiting_qualification')"
    ).fetchall()
    reasons = [r[1] for r in open_rows]
    assert {"unknown_lead", "lead_not_loaded", "call_not_loaded", "restore_pending",
            "lead_not_qualified"} == set(reasons)  # fmt: skip
    before = versions(su)
    counting = CountingConnection(wconn)
    for n in (1, 2, 3):
        report = PASSES[name](counting, NOW + n * H, sorted({r[0] for r in open_rows}))
        # the report counts decisions, not writes: every open row is still counted
        assert counts(report) == (0, len(open_rows), reasons.count("call_not_loaded"), 0, {})
    assert versions(su) == before
    assert not any(s.startswith("update worker.transcript_seen") for s in counting.statements)


@pytest.mark.parametrize("name", PASSES)
def test_only_the_rows_whose_decision_changed_are_written(su, wconn, name):
    for lead_id in ("LJ", "LW"):
        add_india_ids(su, lead_id)
    add_lead(su, "LJ")
    add_call(su, "J-1", "LJ", NOW - 2 * H, 60_000)
    unknown = {"state": "pending_lead", "reason": "unknown_lead", "retries": 4}
    add_seen(su, "J-1", "t1", "LJ", age=H, state="waiting_qualification", reason="lead_not_qualified",
             closed_at=STALE)  # fmt: skip
    add_seen(su, "W-1", "t1", "LW", age=H, state="pending_lead", reason="lead_not_loaded", closed_at=STALE)
    add_seen(su, "X-1", "t1", "UX", age=47 * H, **unknown)
    add_seen(su, "X-2", "t1", "UX", age=47 * H, closed_at=STALE, **unknown)
    add_seen(su, "Y-1", "t1", "UY", age=H, **unknown)
    # a long call qualifies LJ (a job), LW's lead arrives without its call (another reason), the two
    # rows of UX time out (closed), and UY is still unknown
    add_call(su, "J-2", "LJ", NOW - H, 600_000)
    add_lead(su, "LW")
    before = versions(su)
    at = NOW + 2 * H
    report = PASSES[name](wconn, at, ["LJ", "LW", "UX", "UY"])
    assert counts(report) == (1, 2, 1, 0, {"job_created": 1, "pending_lead": 1, "closed": 2})
    after = versions(su)
    assert {k[0] for k in after if after[k] != before[k]} == {"J-1", "W-1", "X-1", "X-2"}
    rows = {
        r[0]: r[1:]
        for r in su.execute(
            "select call_id, state, reason, closed_at, retries from private.transcript_seen"
        ).fetchall()
    }
    assert rows == {
        "J-1": ("job_created", None, None, 0),  # any decision but a closing one clears closed_at
        "W-1": ("pending_lead", "call_not_loaded", None, 0),
        "X-1": ("closed", "not_india_or_unknown", at, 4),
        "X-2": ("closed", "not_india_or_unknown", STALE, 4),  # kept when set
        "Y-1": ("pending_lead", "unknown_lead", None, 4),
    }


# ---------------------------------------------------------------------------
# Statements per batch do not grow with its rows
# ---------------------------------------------------------------------------


def norm(statement: str) -> str:
    return " ".join(str(statement).split())


class CountingConnection:
    """A worker connection that keeps the text of every statement it runs."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn
        self.statements: list[str] = []

    def execute(self, query, params=None, **kw):
        self.statements.append(norm(query))
        return self._conn.execute(query, params, **kw)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def seed_open(su, n: int) -> None:
    """`n` open rows that never become jobs: unknown leads (waiting), a fifth of
    them closed for their transcript status (each with a call row to mark)."""
    add_india_ids(su, "LC")
    add_lead(su, "LC")
    su.execute(
        "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, transcript_status,"
        " first_seen_at, state, reason)"
        " select 'C' || g, 't1', 'U' || g, case when g %% 5 = 0 then 'failed' else 'completed' end, %s,"
        " 'pending_lead', 'new' from generate_series(1, %s) g",
        [NOW - H, n],
    )
    su.execute(
        "insert into private.call (call_id, lead_id, started_at, duration_ms, connected)"
        " select 'C' || g, 'LC', %s, 60000, true from generate_series(5, %s, 5) g",
        [NOW - 2 * H, n],
    )


def statements_of_one_recheck(su, wconn, n: int) -> tuple[int, int, int]:
    su.execute("truncate private.transcript_seen, private.call, private.lead, private.india_lead_id cascade")
    seed_open(su, n)
    counting = CountingConnection(wconn)
    report = poller.recheck_open(counting, now=NOW, batch_size=0)  # type: ignore[arg-type]
    assert report.still_open == n - n // 5 and report.changes == {
        "pending_lead": n - n // 5,
        "closed": n // 5,
    }
    seen_updates = sum(s.startswith("update worker.transcript_seen") for s in counting.statements)
    call_updates = sum(s.startswith("update worker.call") for s in counting.statements)
    assert (
        su.execute("select count(*) from private.call where analysis_state = 'no_transcript'").fetchone()[0]
        == n // 5
    )
    assert su.execute("select sum(retries) from private.transcript_seen").fetchone()[0] == 0
    return len(counting.statements), seen_updates, call_updates


def test_the_statements_of_a_batch_do_not_grow_with_its_open_rows(su, wconn):
    small = statements_of_one_recheck(su, wconn, 20)
    large = statements_of_one_recheck(su, wconn, 1000)
    # row by row, 1,000 rows took 1,000 row updates and 200 call updates
    assert small == large
    assert small[1:] == (1, 1)


def test_a_batch_beyond_the_write_batch_beats_once_per_written_batch(su, wconn, monkeypatch):
    monkeypatch.setattr(poller, "_WRITE_BATCH", 100)
    seed_open(su, 450)
    counting = CountingConnection(wconn)
    beats: list[int] = []
    report = poller.recheck_open(counting, now=NOW, batch_size=0, beat=lambda: beats.append(1))  # type: ignore[arg-type]
    assert report.still_open == 360
    batches = math.ceil(450 / 100)
    assert sum(s.startswith("update worker.transcript_seen") for s in counting.statements) == batches
    assert sum(s.startswith("update worker.call") for s in counting.statements) == batches
    assert len(beats) >= batches


def test_recheck_leads_passes_the_heartbeat_to_each_written_batch(su, wconn, monkeypatch):
    monkeypatch.setattr(poller, "_WRITE_BATCH", 10)
    add_india_ids(su, "LS")
    add_lead(su, "LS")
    for i in range(35):
        add_call(su, f"LS-{i}", "LS", NOW - 2 * H, 60_000)
        add_seen(su, f"LS-{i}", "t1", "LS", age=H)
    beats: list[int] = []
    report = poller.recheck_leads(wconn, lead_ids=["LS"], now=NOW, beat=lambda: beats.append(1), batch_size=0)
    assert report.changes == {"waiting_qualification": 35}
    # one beat before the single transaction, then one per written batch of 10
    assert len(beats) == 1 + math.ceil(35 / 10)


# ---------------------------------------------------------------------------
# Lock conflicts: a re-check batch is tried once more, then skipped
# ---------------------------------------------------------------------------

RESET = (
    "truncate private.analysis_job, private.transcript_seen, private.india_lead_id, private.call,"
    " private.lead, private.lead_retired, private.erasure_suppression restart identity cascade"
)


def plain(state: dict) -> dict:
    """`state_of` without row versions."""
    return {
        "seen": {k: v[:-1] for k, v in state["seen"].items()},
        "jobs": state["jobs"],
        "calls": [c[:-1] for c in state["calls"]],
    }


def test_a_batch_retried_after_a_conflict_counts_as_a_clean_run(su, wconn, monkeypatch):
    pauses: list[int] = []
    monkeypatch.setattr(poller, "_pause", lambda: pauses.append(1))
    seed_world(su)
    clean = poller.recheck_open(wconn, now=NOW, batch_size=4)
    expected = (counts(clean), plain(state_of(su)))

    su.execute(RESET)
    seed_world(su)
    real = poller._evaluate_open
    failed: set[tuple] = set()

    def conflicting(conn, now, settings, report, **kw):
        real(conn, now, settings, report, **kw)  # jobs, rows and counts written, then the conflict
        batch = tuple(kw["keys"])
        if batch not in failed:
            failed.add(batch)
            raise pg_errors.DeadlockDetected("deadlock detected")

    monkeypatch.setattr(poller, "_evaluate_open", conflicting)
    retried = poller.recheck_open(wconn, now=NOW, batch_size=4)
    assert (counts(retried), plain(state_of(su))) == expected
    assert retried.batches_skipped == 0 and len(pauses) == len(failed) >= 5
    assert expected[0][0] >= 1  # jobs were created, and are counted once


def seed_unknown(su, n: int) -> None:
    for i in range(1, n + 1):
        add_seen(su, f"U-{i:02d}", "t1", f"UX{i}", age=H - i * timedelta(minutes=1))


def test_a_batch_that_conflicts_twice_is_skipped_and_counted(su, wconn, monkeypatch, caplog):
    monkeypatch.setattr(poller, "_pause", lambda: None)
    seed_unknown(su, 10)  # batches of 4: U-01..04, U-05..08, U-09..10
    real = poller._evaluate_open
    tries: list[int] = []

    def conflicting(conn, now, settings, report, **kw):
        real(conn, now, settings, report, **kw)
        if ("U-05", "t1") in kw["keys"]:
            tries.append(1)
            raise pg_errors.LockNotAvailable("lock timeout")

    monkeypatch.setattr(poller, "_evaluate_open", conflicting)
    with caplog.at_level("WARNING"):
        report = poller.recheck_open(wconn, now=NOW, batch_size=4)
    assert len(tries) == 2
    assert (report.batches_skipped, report.rows_skipped) == (1, 4)
    assert (report.still_open, dict(report.changes)) == (6, {"pending_lead": 6})
    rows = {
        r[0]: r[1:]
        for r in su.execute("select call_id, state, reason, retries from private.transcript_seen").fetchall()
    }
    for i in range(1, 11):
        skipped = 5 <= i <= 8
        expected = ("pending_lead", "new", 0) if skipped else ("pending_lead", "unknown_lead", 0)
        assert rows[f"U-{i:02d}"] == expected, i
    assert "a batch of 4 rows met a lock conflict twice" in caplog.text
    assert "U-0" not in caplog.text  # no ids in the log


def test_an_error_that_is_not_a_conflict_still_propagates(su, wconn, monkeypatch):
    pauses: list[int] = []
    monkeypatch.setattr(poller, "_pause", lambda: pauses.append(1))
    seed_unknown(su, 3)

    def broken(conn, now, settings, report, **kw):
        raise pg_errors.UndefinedColumn("renamed column")

    monkeypatch.setattr(poller, "_evaluate_open", broken)
    with pytest.raises(pg_errors.UndefinedColumn):
        poller.recheck_open(wconn, now=NOW)
    with pytest.raises(pg_errors.UndefinedColumn):
        poller.recheck_leads(wconn, lead_ids=["UX1"], now=NOW)
    assert pauses == []


def test_a_deadlock_between_the_poll_and_the_recheck_ends_with_both_done(su, wconn, new_wconn, monkeypatch):
    """The re-check holds C's new job and waits for row B, which the poll updated in its first
    written batch; the poll then waits for C's job. The server stops the re-check (it waited
    first); the poll finishes, and the re-check's batch, tried again, decides what is left."""
    monkeypatch.setattr(poller, "_WRITE_BATCH", 2)
    add_india_ids(su, "LQ")
    add_lead(su, "LQ")
    add_call(su, "C-1", "LQ", NOW - 2 * H)
    add_seen(su, "B-1", "t1", "UB", age=H)
    add_seen(su, "C-1", "t1", "LQ", age=H)
    src = InMemoryTranscriptSource()
    # recorded by the poll and seen first (the poll's time is earlier): the poll writes A and B,
    # then C; the re-check writes B and C together
    src.add(TranscriptRow("A-1", "t1", "UA", "completed", NOW - 2 * H, NOW - 2 * H))

    recheck_has_job, poll_has_row, poll_done = threading.Event(), threading.Event(), threading.Event()
    real_enqueue = queue.enqueue

    def enqueue(conn, **kw):
        created = real_enqueue(conn, **kw)
        if conn is wconn and not recheck_has_job.is_set():
            recheck_has_job.set()
            assert poll_has_row.wait(10)
        return created

    monkeypatch.setattr(queue, "enqueue", enqueue)

    class PollConnection:
        def __init__(self, conn: psycopg.Connection) -> None:
            self._conn = conn

        def execute(self, query, params=None, **kw):
            cur = self._conn.execute(query, params, **kw)
            if query == poller._UPDATE_SEEN and not poll_has_row.is_set():
                poll_has_row.set()
                assert recheck_has_job.wait(10)
                time.sleep(0.5)  # the re-check starts waiting first
            return cur

        def __getattr__(self, name):
            return getattr(self._conn, name)

    out: dict = {}

    def run_poll() -> None:
        try:
            out["poll"] = poller.poll(PollConnection(new_wconn()), src, now=NOW - 2 * H)  # type: ignore[arg-type]
        except BaseException as exc:
            out["error"] = exc
        finally:
            poll_done.set()

    pauses: list[int] = []

    def pause() -> None:
        pauses.append(1)
        assert poll_done.wait(30)

    monkeypatch.setattr(poller, "_pause", pause)
    thread = threading.Thread(target=run_poll)
    thread.start()
    report = poller.recheck_open(wconn, now=NOW, batch_size=10)
    thread.join(30)

    assert "error" not in out, out.get("error")
    assert pauses == [1]  # the re-check's batch met the deadlock once and was tried again
    assert out["poll"].jobs_created == 1 and out["poll"].new_rows == 1
    assert (report.jobs_created, report.still_open, report.batches_skipped, dict(report.changes)) == (
        0,
        1,
        0,
        {},
    )
    rows = {
        (r[0], r[1]): r[2:]
        for r in su.execute(
            "select call_id, transcript_id, state, reason, retries from private.transcript_seen"
        ).fetchall()
    }
    assert rows == {
        ("A-1", "t1"): ("pending_lead", "unknown_lead", 0),
        ("B-1", "t1"): ("pending_lead", "unknown_lead", 0),
        ("C-1", "t1"): ("job_created", None, 0),
    }
    jobs = su.execute("select call_id, transcript_id, state from private.analysis_job").fetchall()
    assert jobs == [("C-1", "t1", "queued")]
