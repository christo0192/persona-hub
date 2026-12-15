"""The nightly sweep records only the rows that can matter, and `worker.prune_seen` deletes the seen
rows that can never matter again (migration 20261211001800_prune_seen), against a real Postgres as
role hub_worker with the in-memory transcript source. Every id and time is invented."""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from factories import add_call, add_india_ids, add_lead, call_state, job_rows

import hub_worker.__main__ as cli
from hub_worker.db import transaction
from hub_worker.service import Sources
from hub_worker.sources import InMemoryTranscriptSource, TranscriptRow
from hub_worker.sync import poller
from hub_worker.sync.settings import PollerSettings

WORKER = Path(__file__).resolve().parents[2]
D = timedelta(days=1)
H = timedelta(hours=1)
S = PollerSettings()


def tx(call_id, lead_id, call_at, *, transcript_id="t1", status="completed"):
    return TranscriptRow(call_id, transcript_id, lead_id, status, call_at, call_at)


def db_now(su) -> datetime:
    return su.execute("select now()").fetchone()[0]


def seen(su) -> dict[tuple[str, str], tuple[str, str | None]]:
    rows = su.execute("select call_id, transcript_id, state, reason from private.transcript_seen").fetchall()
    return {(r[0], r[1]): (r[2], r[3]) for r in rows}


def loaded_lead(su, lead_id: str, *, india: bool = True) -> None:
    if india:
        add_india_ids(su, lead_id)
    add_lead(su, lead_id)


# ---------------------------------------------------------------------------
# The sweep's filter
# ---------------------------------------------------------------------------


def test_the_sweep_records_only_rows_that_can_matter_and_counts_the_rest(wconn, su):
    now = db_now(su)
    old = now - 20 * D  # well past the recent-days rule
    loaded_lead(su, "LA")
    add_call(su, "LA-1", "LA", old)
    loaded_lead(su, "LN", india=False)  # a lead row without an India id
    add_call(su, "LN-1", "LN", old)
    add_india_ids(su, "LI")  # an India id whose lead row is not loaded
    src = InMemoryTranscriptSource()
    src.add(tx("LA-1", "LA", old))  # recorded
    src.add(tx("LA-1", "LA", old, transcript_id="t0", status="no_transcript"))  # not completed
    src.add(tx("LA-2", "LA", old))  # the call has no row and is not recent
    src.add(tx("LU-1", "LU", old))  # a lead nobody loaded (another country)
    src.add(tx("LI-1", "LI", old))  # an India lead whose row is not loaded
    src.add(tx("LN-1", "LN", old))  # a lead row without an India id
    src.add(tx("LX-1", None, old))  # no lead id
    src.add(tx("LY-1", "bad id!", old))  # a lead id the table cannot match

    report = poller.poll(wconn, src, sweep=True)

    assert report.detected == 8 and report.new_rows == 1
    assert report.skipped == {"not_completed": 1, "lead_not_loaded": 5, "call_not_loaded": 1}
    assert seen(su) == {("LA-1", "t1"): ("job_created", None)}
    assert job_rows(su)[("LA-1", "t1")]["state"] == "queued"


def test_a_skipped_row_is_recorded_on_a_later_sweep_once_its_lead_and_call_exist(wconn, su):
    now = db_now(su)
    old = now - 30 * D
    src = InMemoryTranscriptSource()
    src.add(tx("LB-1", "LB", old))
    src.add(tx("LC-1", "LC", old))
    loaded_lead(su, "LC")  # LC's lead is loaded, its call row is not yet

    first = poller.poll(wconn, src, sweep=True)
    assert first.skipped == {"lead_not_loaded": 1, "call_not_loaded": 1} and first.new_rows == 0
    assert seen(su) == {}

    # the facts sync loads LB's lead and call and LC's call row; the next night records both
    loaded_lead(su, "LB")
    add_call(su, "LB-1", "LB", old)
    add_call(su, "LC-1", "LC", old)
    second = poller.poll(wconn, src, sweep=True)
    assert second.skipped == {} and second.new_rows == 2 and second.jobs_created == 2
    assert seen(su) == {("LB-1", "t1"): ("job_created", None), ("LC-1", "t1"): ("job_created", None)}


@pytest.mark.parametrize(
    ("age", "recent_days", "recorded"),
    [
        (2 * D, 3, True),  # recent: the call row may still load, so the row waits for it
        (3 * D - H, 3, True),
        (3 * D + H, 3, False),  # older: skipped tonight, recorded the night the call row exists
        (2 * D, 0, False),  # HUB_SWEEP_RECENT_DAYS=0: only rows whose call row exists
        (-2 * D, 3, False),  # a future source time does not count as recent
    ],
)
def test_the_recent_days_rule(wconn, su, age, recent_days, recorded):
    now = db_now(su)
    loaded_lead(su, "LR")
    src = InMemoryTranscriptSource()
    src.add(tx("LR-1", "LR", now - age))
    settings = PollerSettings(sweep_recent=timedelta(days=recent_days))
    report = poller.poll(wconn, src, settings, now=now, sweep=True)
    if recorded:
        assert report.skipped == {} and seen(su) == {("LR-1", "t1"): ("pending_lead", "call_not_loaded")}
        assert report.waiting_for_call == 1
    else:
        assert report.skipped == {"call_not_loaded": 1} and seen(su) == {}


def test_the_five_minute_poll_still_records_everything_it_detects(wconn, su):
    now = db_now(su)
    at = now - 3 * H
    loaded_lead(su, "LA")
    src = InMemoryTranscriptSource()
    src.add(tx("LA-1", "LA", at, status="failed"))
    src.add(tx("LA-2", "LA", at))  # no call row
    src.add(tx("LU-1", "LU", at))  # unknown lead
    report = poller.poll(wconn, src, now=now)
    assert report.skipped == {} and report.new_rows == 3
    assert seen(su) == {
        ("LA-1", "t1"): ("closed", "transcript_status_failed"),
        ("LA-2", "t1"): ("pending_lead", "call_not_loaded"),
        ("LU-1", "t1"): ("pending_lead", "unknown_lead"),
    }


def norm(statement: str) -> str:
    return " ".join(statement.split())


class CountingConnection:
    """A worker connection that keeps the text of every statement it runs."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn
        self.statements: list[str] = []

    def execute(self, query, params=None, **kw):
        self.statements.append(norm(str(query)))
        return self._conn.execute(query, params, **kw)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_a_sixty_day_sweep_of_many_rows_makes_few_queries(wconn, su):
    now = db_now(su)
    # 600 loaded India leads with one call row each (1 minute: never qualified, so each recorded
    # row needs one update and no job), and 400 loaded leads whose dials have no call row
    su.execute(
        "insert into private.india_lead_id (lead_id, in_working_set)"
        " select 'LK' || g, true from generate_series(1, 1000) g"
    )
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage)"
        " select 'LK' || g, 'fu', 'followup' from generate_series(1, 1000) g"
    )
    su.execute(
        "insert into private.call (call_id, lead_id, started_at, duration_ms, connected)"
        " select 'CK' || g, 'LK' || g, %s, 60000, true from generate_series(1, 600) g",
        [now - 40 * D],
    )
    src = InMemoryTranscriptSource()
    for i in range(1, 601):
        src.add(tx(f"CK{i}", f"LK{i}", now - 40 * D))  # recorded
    for i in range(601, 1001):
        for k in range(10):
            src.add(tx(f"DK{i}-{k}", f"LK{i}", now - (10 + k) * D))  # no call row: 4,000
    for i in range(1, 7001):
        src.add(tx(f"UK{i}-a", f"UK{i}", now - (i % 59 + 1) * D))  # unknown leads: 14,000
        src.add(tx(f"UK{i}-b", f"UK{i}", now - (i % 59 + 1) * D))
    for i in range(1, 2001):
        src.add(tx(f"CK{i}", f"LK{i}", now - 40 * D, transcript_id="f1", status="failed"))  # 2,000

    counting = CountingConnection(wconn)
    report = poller.poll(counting, src, now=now, sweep=True)  # type: ignore[arg-type]

    assert report.detected == 20_600 and report.new_rows == 600
    assert report.skipped == {"not_completed": 2000, "lead_not_loaded": 14_000, "call_not_loaded": 4000}
    lookups = [s for s in counting.statements if s in (norm(poller._KNOWN_LEADS), norm(poller._KNOWN_CALLS))]
    # 8,000 distinct lead ids and 4,600 call ids in question: two and one statements of 5,000 ids
    assert len(lookups) == math.ceil(8000 / 5000) + math.ceil(4600 / 5000)
    inserts = [s for s in counting.statements if s.startswith("insert into worker.transcript_seen")]
    assert len(inserts) == 1
    updates = [s for s in counting.statements if s.startswith("update worker.transcript_seen")]
    assert len(updates) == 1  # the 600 recorded rows (waiting for qualification) in one statement
    assert len(counting.statements) - len(updates) <= 25
    assert seen(su)[("CK1", "t1")] == ("waiting_qualification", "lead_not_qualified")


# ---------------------------------------------------------------------------
# worker.prune_seen
# ---------------------------------------------------------------------------


def put_seen(
    su,
    call_id: str,
    state: str,
    reason: str | None,
    *,
    call_days: float | None,
    seen_days: float | None = None,
    closed_days: float | None = None,
    transcript_id: str = "t1",
) -> None:
    """A seen row with its times given in days before now (None: null)."""
    su.execute(
        """insert into private.transcript_seen
               (call_id, transcript_id, hubspot_id, first_seen_at, state, reason, closed_at, source_call_at,
                transcript_status)
           values (%s, %s, 'LP', now() - make_interval(secs => %s * 86400), %s, %s,
                   now() - make_interval(secs => %s * 86400), now() - make_interval(secs => %s * 86400),
                   'completed')""",
        [
            call_id,
            transcript_id,
            seen_days if seen_days is not None else (call_days if call_days is not None else 0),
            state,
            reason,
            closed_days,
            call_days,
        ],
    )


def put_job(su, call_id: str, state: str, *, finished_days: float | None = None, transcript_id: str = "t1"):
    su.execute(
        """insert into private.analysis_job (call_id, transcript_id, lead_id, state, lease_until, finished_at)
           values (%s, %s, 'LP', %s, case when %s = 'running' then now() + interval '5 minutes' end,
                   now() - make_interval(secs => %s * 86400))""",
        [call_id, transcript_id, state, state, finished_days],
    )


def prune(wconn, keep_days) -> dict:
    with transaction(wconn):
        return wconn.execute("select worker.prune_seen(%s)", [keep_days]).fetchone()[0]


def test_useless_closed_rows_go_a_day_after_closing(wconn, su):
    for reason in ("not_india_or_unknown", "lead_not_loaded", "call_not_loaded", "transcript_status_failed"):
        put_seen(su, f"U-{reason}", "closed", reason, call_days=3, closed_days=1.5)
        put_seen(su, f"K-{reason}", "closed", reason, call_days=3, closed_days=0.5)  # closed today
    put_seen(su, "K-superseded", "closed", "superseded", call_days=3, closed_days=2)  # not a useless reason
    put_seen(su, "K-never", "closed", "never_qualified", call_days=3, closed_days=2)
    put_seen(su, "K-after-sale", "not_eligible", "after_sale", call_days=3, closed_days=2)

    counts = prune(wconn, 75)

    assert counts == {"useless": 4, "old": 0, "keep_days": 75}
    assert {k[0] for k in seen(su)} == {
        "K-not_india_or_unknown", "K-lead_not_loaded", "K-call_not_loaded", "K-transcript_status_failed",
        "K-superseded", "K-never", "K-after-sale",
    }  # fmt: skip
    assert prune(wconn, 75) == {"useless": 0, "old": 0, "keep_days": 75}  # again: nothing left to do


def test_other_final_rows_go_once_older_than_the_keep_days(wconn, su):
    put_seen(su, "O-closed", "closed", "superseded", call_days=76, closed_days=70)
    put_seen(su, "O-not-eligible", "not_eligible", "after_sale", call_days=76, closed_days=70)
    put_seen(su, "O-job-done", "job_created", None, call_days=76)
    put_job(su, "O-job-done", "done", finished_days=75)
    put_seen(su, "O-job-failed", "job_created", None, call_days=90)
    put_job(su, "O-job-failed", "failed", finished_days=89)
    put_seen(su, "O-no-call-time", "closed", "superseded", call_days=None, seen_days=76, closed_days=70)
    # kept: inside the keep window (the sweep could meet them again)
    put_seen(su, "K-inside", "closed", "superseded", call_days=74, closed_days=70)
    put_seen(su, "K-inside-job", "job_created", None, call_days=74)
    put_job(su, "K-inside-job", "done", finished_days=73)
    put_seen(su, "K-no-call-time", "closed", "superseded", call_days=None, seen_days=74, closed_days=70)
    # kept: open rows are never pruned, however old
    put_seen(su, "K-pending", "pending_lead", "unknown_lead", call_days=200)
    put_seen(su, "K-waiting", "waiting_qualification", "lead_not_qualified", call_days=200)
    # kept: closed in the last day (the Ops page lists the last 24 hours of closures)
    put_seen(su, "K-closed-today", "closed", "never_qualified", call_days=120, closed_days=0.5)
    # kept: a job that can still run (the job runner reads the row's keys), or that finished in the
    # last 61 days (the Ops page's timings and the quality audit read the row)
    for state in ("queued", "delayed", "running"):
        put_seen(su, f"K-job-{state}", "job_created", None, call_days=120)
        put_job(su, f"K-job-{state}", state)
    put_seen(su, "K-job-recent", "job_created", None, call_days=120)
    put_job(su, "K-job-recent", "done", finished_days=60)

    counts = prune(wconn, 75)

    assert counts == {"useless": 0, "old": 5, "keep_days": 75}
    assert {k[0] for k in seen(su)} == {
        "K-inside", "K-inside-job", "K-no-call-time", "K-pending", "K-waiting", "K-closed-today",
        "K-job-queued", "K-job-delayed", "K-job-running", "K-job-recent",
    }  # fmt: skip
    # the jobs themselves are never deleted
    assert len(job_rows(su)) == 7


@pytest.mark.parametrize("bad", ["29", "0", "-1", "501", "100000", "null"])
def test_keep_days_outside_30_to_500_are_refused_and_nothing_is_deleted(wconn, su, bad):
    put_seen(su, "U-1", "closed", "call_not_loaded", call_days=600, closed_days=500)
    with pytest.raises(psycopg.errors.InvalidParameterValue), transaction(wconn):
        wconn.execute(f"select worker.prune_seen({bad}::integer)")
    assert set(seen(su)) == {("U-1", "t1")}


@pytest.mark.parametrize("days", [30, 500])
def test_the_bounds_themselves_are_accepted(wconn, su, days):
    put_seen(su, "O-1", "closed", "superseded", call_days=days + 1, closed_days=days)
    assert prune(wconn, days) == {"useless": 0, "old": 1, "keep_days": days}


def test_a_call_analysed_80_days_ago_is_not_queued_again_after_its_seen_row_is_pruned(wconn, su):
    now = db_now(su)
    for lead_id in ("L80", "L74", "L50"):
        loaded_lead(su, lead_id)
    add_call(su, "C80", "L80", now - 80 * D)
    add_call(su, "C74", "L74", now - 74 * D)
    add_call(su, "C50", "L50", now - 50 * D)
    src = InMemoryTranscriptSource()
    for call_id, lead_id, days in (("C80", "L80", 80), ("C74", "L74", 74), ("C50", "L50", 50)):
        src.add(tx(call_id, lead_id, now - days * D))
    # the three calls were detected and analysed long ago (a sweep window wide enough then)
    poller.poll(wconn, src, PollerSettings(sweep_window=timedelta(days=90)), now=now - 1 * H, sweep=True)
    assert set(job_rows(su)) == {("C80", "t1"), ("C74", "t1"), ("C50", "t1")}
    su.execute(
        "update private.analysis_job set state = 'done', finished_at = now() - make_interval(days => %s)"
        " where call_id = %s",
        [79, "C80"],
    )
    su.execute(
        "update private.analysis_job set state = 'done', finished_at = now() - interval '73 days'"
        " where call_id = 'C74'"
    )
    su.execute(
        "update private.analysis_job set state = 'done', finished_at = now() - interval '49 days'"
        " where call_id = 'C50'"
    )
    su.execute("update private.call set analysis_state = 'ready'")

    # the night's prune with the default sweep window: 60 + 15 days kept
    assert S.seen_keep_days == 75
    assert prune(wconn, S.seen_keep_days) == {"useless": 0, "old": 1, "keep_days": 75}
    assert set(seen(su)) == {("C74", "t1"), ("C50", "t1")}  # rows inside 75 days are never pruned

    # the next sweep (60 days) cannot meet the pruned row: nothing is recorded or queued again
    report = poller.poll(wconn, src, S, now=now, sweep=True)
    assert report.new_rows == 0 and report.jobs_created == 0
    assert set(seen(su)) == {("C74", "t1"), ("C50", "t1")}

    # even if the window is later widened past the pruned row, the row is recorded again but the
    # call is never queued twice: the analysis job is never deleted and its key is unique
    wide = poller.poll(wconn, src, PollerSettings(sweep_window=timedelta(days=90)), now=now, sweep=True)
    assert wide.new_rows == 1 and wide.jobs_created == 0
    jobs = job_rows(su)
    assert len(jobs) == 3 and {j["state"] for j in jobs.values()} == {"done"}
    assert call_state(su, "C80") == ("ready", "t1")


def _env(example_dir: Path, worker_url: str, **extra: str) -> dict[str, str]:
    return {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_LOG_SALT": "a-test-salt-of-enough-length",
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_HEALTH_PORT": "0",
        "HUB_DRAIN_TIMEOUT_S": "1",
        "HUB_DATABASE_URL": worker_url,
        "HUB_BQ_PROJECT": "test-project",
        "HUB_BQ_TRANSCRIPT_TABLE": "test-project.dataset.table",
        "HUB_CODEX_BIN": str(WORKER / "tests" / "no-model-cli-in-tests"),
        **extra,
    }


def test_the_nightly_step_prunes_after_the_sweep_and_records_both_counts(
    su, worker_url, example_dir, monkeypatch
):
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)
    now = db_now(su)
    put_seen(su, "U-1", "closed", "lead_not_loaded", call_days=10, closed_days=2)
    put_seen(su, "O-1", "closed", "superseded", call_days=40, closed_days=30)
    src = InMemoryTranscriptSource()
    src.add(tx("LU-1", "LU", now - 5 * D))  # a lead nobody loaded: skipped

    def sources(settings, env) -> Sources:
        return Sources(transcripts=src)

    env = _env(example_dir, worker_url, HUB_SWEEP_DAYS="10")  # keeps final rows 30 days
    assert cli.main(["--housekeeping"], env, sources_factory=sources) == 0
    steps = su.execute("select rows from private.sync_run").fetchone()[0]["steps"]
    assert steps["late_transcript_sweep"]["skipped"] == {
        "not_completed": 0, "lead_not_loaded": 1, "call_not_loaded": 0,
    }  # fmt: skip
    assert steps["late_transcript_sweep"]["new_rows"] == 0
    pruned = steps["prune_history"]
    assert (pruned["seen_useless"], pruned["seen_old"], pruned["seen_keep_days"]) == (1, 1, 30)
    assert seen(su) == {}


def test_the_keep_days_follow_the_sweep_window():
    assert PollerSettings().seen_keep_days == 75
    assert PollerSettings(sweep_window=timedelta(days=2)).seen_keep_days == 30
    assert PollerSettings(sweep_window=timedelta(days=400)).seen_keep_days == 415
