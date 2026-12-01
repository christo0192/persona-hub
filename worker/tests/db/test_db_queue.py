"""The analysis job queue (design 7.9, 7.12) against a real Postgres, as role hub_worker."""

from __future__ import annotations

import threading
import time
from datetime import timedelta

import pytest
from factories import T0, add_call, add_lead, call_state, job_rows, lead_with_calls

from hub_worker.db import queue
from hub_worker.db.queue import (
    PRIORITY_BACKLOG,
    PRIORITY_RECENT,
    PRIORITY_RECENT_LONG,
    claim_batch,
    enqueue,
    priority_for,
)


def _enqueue_lead(wconn, su, lead_id, n, priority=PRIORITY_RECENT, start=T0):
    calls = lead_with_calls(su, lead_id, n, start=start)
    for call_id in calls:
        assert enqueue(wconn, call_id=call_id, transcript_id="t1", lead_id=lead_id, priority=priority)
    return calls


def test_enqueue_is_once_and_marks_the_call(wconn, su):
    _enqueue_lead(wconn, su, "L1", 1)
    assert not enqueue(wconn, call_id="L1-C1", transcript_id="t1", lead_id="L1", priority=PRIORITY_RECENT)
    jobs = job_rows(su)
    assert list(jobs) == [("L1-C1", "t1")]
    assert jobs[("L1-C1", "t1")]["state"] == "queued" and jobs[("L1-C1", "t1")]["lead_id"] == "L1"
    assert call_state(su, "L1-C1") == ("analysing", "t1")


def test_a_newer_transcript_supersedes_the_queued_one(wconn, su):
    _enqueue_lead(wconn, su, "L1", 1)
    assert enqueue(wconn, call_id="L1-C1", transcript_id="t2", lead_id="L1", priority=PRIORITY_RECENT)
    jobs = job_rows(su)
    assert jobs[("L1-C1", "t1")]["state"] == "skipped"
    assert "superseded" in jobs[("L1-C1", "t1")]["last_error"]
    assert jobs[("L1-C1", "t2")]["state"] == "queued"
    assert call_state(su, "L1-C1") == ("analysing", "t2")


def test_enqueue_rejects_an_unknown_priority(wconn, su):
    with pytest.raises(ValueError):
        enqueue(wconn, call_id="x", transcript_id="t", lead_id=None, priority=7)


def test_priority_rule():
    now = T0
    assert priority_for(now - timedelta(hours=1), 400_000, now) == PRIORITY_RECENT_LONG
    assert priority_for(now - timedelta(hours=1), 200_000, now) == PRIORITY_RECENT
    assert priority_for(now - timedelta(hours=30), 400_000, now) == PRIORITY_BACKLOG


def test_claim_takes_the_highest_priority_first_and_holds_a_lease(wconn, su):
    _enqueue_lead(wconn, su, "LOW", 1, priority=PRIORITY_BACKLOG)
    _enqueue_lead(wconn, su, "HIGH", 1, priority=PRIORITY_RECENT_LONG)
    batch = claim_batch(wconn, "w1", lease_s=300)
    assert batch is not None
    assert [(j.call_id, j.lead_id, j.priority) for j in batch.jobs] == [("HIGH-C1", "HIGH", 1)]
    assert batch.jobs[0].call_started_at == T0
    row = job_rows(su)[("HIGH-C1", "t1")]
    assert row["state"] == "running" and row["worker_id"] == "w1" and row["batch_id"] == batch.batch_id
    lease_left = su.execute(
        "select extract(epoch from lease_until - now()) from private.analysis_job where call_id = 'HIGH-C1'"
    ).fetchone()[0]
    assert 290 < float(lease_left) <= 300


def test_a_batch_holds_up_to_three_calls_of_one_lead(wconn, su, new_wconn):
    _enqueue_lead(wconn, su, "LA", 4)
    _enqueue_lead(wconn, su, "LB", 1, start=T0 + timedelta(days=1))
    first = claim_batch(wconn, "w1", max_calls=3)
    assert first is not None
    assert {j.lead_id for j in first.jobs} == {"LA"} and len(first.jobs) == 3
    # While LA has a running batch, no other worker gets LA's fourth call.
    other = new_wconn()
    second = claim_batch(other, "w2", max_calls=3)
    assert second is not None and [j.lead_id for j in second.jobs] == ["LB"]
    assert claim_batch(other, "w2") is None
    for job in first.jobs:
        assert queue.complete(wconn, first, job)
    third = claim_batch(other, "w2")
    assert third is not None and [j.call_id for j in third.jobs] == ["LA-C4"]


def test_max_calls_one_gives_single_call_batches(wconn, su):
    _enqueue_lead(wconn, su, "LA", 2)
    batch = claim_batch(wconn, "w1", max_calls=1)
    assert batch is not None and len(batch.jobs) == 1
    with pytest.raises(ValueError):
        claim_batch(wconn, "w1", max_calls=4)


def test_pause_flag_stops_claiming_until_it_passes(wconn, su):
    _enqueue_lead(wconn, su, "L1", 2)
    until = su.execute("select now() + interval '30 minutes'").fetchone()[0]
    delayed = queue.pause_claims(wconn, until)
    assert delayed == 2
    assert {r["state"] for r in job_rows(su).values()} == {"delayed"}
    assert queue.paused_until(wconn) == (True, until)
    assert claim_batch(wconn, "w1") is None

    released = queue.resume_claims(wconn)
    assert released == 2
    assert queue.paused_until(wconn) == (False, None)
    assert claim_batch(wconn, "w1") is not None


def test_a_damaged_pause_flag_counts_as_paused(wconn, su):
    _enqueue_lead(wconn, su, "L1", 1)
    su.execute("insert into private.app_flag (name, value) values ('codex_paused_until', '\"soon\"')")
    assert queue.paused_until(wconn) == (True, None)
    assert claim_batch(wconn, "w1") is None


def test_a_passed_pause_does_not_block(wconn, su):
    _enqueue_lead(wconn, su, "L1", 1)
    past = su.execute("select now() - interval '1 minute'").fetchone()[0]
    queue.pause_claims(wconn, past, delay_queued=False)
    assert claim_batch(wconn, "w1") is not None


def test_heartbeat_extends_the_lease(wconn, su):
    _enqueue_lead(wconn, su, "L1", 2)
    batch = claim_batch(wconn, "w1", lease_s=60)
    su.execute("update private.analysis_job set lease_until = now() + interval '5 seconds'")
    assert queue.heartbeat(wconn, batch, lease_s=600) == 2
    left = su.execute(
        "select min(extract(epoch from lease_until - now())) from private.analysis_job"
    ).fetchone()[0]
    assert float(left) > 500


def test_complete_marks_done_and_the_call_ready_once(wconn, su):
    _enqueue_lead(wconn, su, "L1", 1)
    batch = claim_batch(wconn, "w1")
    job = batch.jobs[0]
    assert queue.complete(wconn, batch, job)
    assert job_rows(su)[("L1-C1", "t1")]["state"] == "done"
    assert call_state(su, "L1-C1") == ("ready", "t1")
    assert not queue.complete(wconn, batch, job)


def test_complete_of_a_superseded_transcript_leaves_the_call_alone(wconn, su):
    _enqueue_lead(wconn, su, "L1", 1)
    batch = claim_batch(wconn, "w1")
    # a re-processed transcript arrives while t1 is running
    assert enqueue(wconn, call_id="L1-C1", transcript_id="t2", lead_id="L1", priority=PRIORITY_RECENT)
    assert job_rows(su)[("L1-C1", "t1")]["state"] == "running"  # running jobs are not superseded
    assert queue.complete(wconn, batch, batch.jobs[0])
    assert call_state(su, "L1-C1") == ("analysing", "t2")


def test_fail_retries_with_backoff_then_fails_for_good(wconn, su):
    _enqueue_lead(wconn, su, "L1", 1)
    for attempt in (1, 2):
        batch = claim_batch(wconn, "w1")
        assert batch is not None
        assert queue.fail(wconn, batch, batch.jobs[0], "model output failed the schema") == "queued"
        row = job_rows(su)[("L1-C1", "t1")]
        assert row["attempts"] == attempt and row["lease_until"] is None
        wait = su.execute(
            "select extract(epoch from next_attempt_at - now()) from private.analysis_job"
        ).fetchone()[0]
        assert float(wait) > (50 if attempt == 1 else 230)
        assert claim_batch(wconn, "w1") is None  # not before the retry time
        su.execute("update private.analysis_job set next_attempt_at = now() - interval '1 second'")
    batch = claim_batch(wconn, "w1")
    assert queue.fail(wconn, batch, batch.jobs[0], "again") == "failed"
    assert job_rows(su)[("L1-C1", "t1")]["attempts"] == 3
    assert call_state(su, "L1-C1") == ("failed", "t1")
    assert claim_batch(wconn, "w1") is None


def test_error_text_is_scrubbed_before_it_is_stored(wconn, su):
    _enqueue_lead(wconn, su, "L1", 1)
    batch = claim_batch(wconn, "w1")
    queue.fail(wconn, batch, batch.jobs[0], "lead 1234567890 wrote to someone@example.test")
    stored = job_rows(su)[("L1-C1", "t1")]["last_error"]
    assert "1234567890" not in stored and "example.test" not in stored


def test_delay_does_not_count_an_attempt(wconn, su):
    _enqueue_lead(wconn, su, "L1", 1)
    batch = claim_batch(wconn, "w1")
    until = su.execute("select now() + interval '10 minutes'").fetchone()[0]
    assert queue.delay(wconn, batch, batch.jobs[0], until, "usage limit")
    row = job_rows(su)[("L1-C1", "t1")]
    assert (row["state"], row["attempts"], row["next_attempt_at"]) == ("delayed", 0, until)
    assert claim_batch(wconn, "w1") is None
    su.execute("update private.analysis_job set next_attempt_at = now() - interval '1 second'")
    assert claim_batch(wconn, "w1") is not None


def test_release_and_skip(wconn, su):
    _enqueue_lead(wconn, su, "L1", 1)
    _enqueue_lead(wconn, su, "L2", 1, start=T0 + timedelta(days=1))
    batch = claim_batch(wconn, "w1")
    assert queue.release(wconn, batch, batch.jobs[0])
    assert job_rows(su)[(batch.jobs[0].call_id, "t1")]["state"] == "queued"
    assert job_rows(su)[(batch.jobs[0].call_id, "t1")]["attempts"] == 0

    batch = claim_batch(wconn, "w1")
    job = batch.jobs[0]
    assert queue.skip(wconn, batch, job, "transcript under the minimum length", call_state="no_transcript")
    assert job_rows(su)[(job.call_id, "t1")]["state"] == "skipped"
    assert call_state(su, job.call_id) == ("no_transcript", "t1")
    with pytest.raises(ValueError):
        queue.skip(wconn, batch, job, "x", call_state="ready")


def test_reclaimer_requeues_then_fails_after_three_attempts(wconn, su):
    _enqueue_lead(wconn, su, "L1", 1)
    for attempt in (1, 2, 3):
        batch = claim_batch(wconn, "w1")
        assert batch is not None
        su.execute("update private.analysis_job set lease_until = now() - interval '1 second'")
        report = queue.reclaim_expired(wconn, max_attempts=3)
        row = job_rows(su)[("L1-C1", "t1")]
        assert row["attempts"] == attempt
        if attempt < 3:
            assert report == queue.ReclaimReport(requeued=1, failed=0)
            assert row["state"] == "queued" and row["worker_id"] is None
        else:
            assert report == queue.ReclaimReport(requeued=0, failed=1)
            assert row["state"] == "failed"
        # the worker that lost its lease can no longer change the job
        assert queue.heartbeat(wconn, batch) == 0
        assert not queue.complete(wconn, batch, batch.jobs[0])
    assert call_state(su, "L1-C1") == ("failed", "t1")


def test_reclaimer_leaves_live_leases_alone(wconn, su):
    _enqueue_lead(wconn, su, "L1", 1)
    claim_batch(wconn, "w1", lease_s=300)
    assert queue.reclaim_expired(wconn) == queue.ReclaimReport(0, 0)
    assert job_rows(su)[("L1-C1", "t1")]["state"] == "running"


def test_a_job_whose_worker_died_is_reclaimed_and_finished_by_another(su, new_wconn):
    dying = new_wconn()
    _enqueue_lead(dying, su, "L1", 1)
    lost = claim_batch(dying, "dead-worker", lease_s=1)
    assert lost is not None
    dying.close()  # the process is gone; its lease runs out
    time.sleep(1.5)

    survivor = new_wconn()
    assert queue.reclaim_expired(survivor) == queue.ReclaimReport(requeued=1, failed=0)
    batch = claim_batch(survivor, "live-worker")
    assert batch is not None and batch.jobs[0].call_id == "L1-C1" and batch.jobs[0].attempts == 1
    assert not queue.complete(survivor, lost, lost.jobs[0])  # the dead worker's batch is fenced out
    assert queue.complete(survivor, batch, batch.jobs[0])
    assert call_state(su, "L1-C1") == ("ready", "t1")


def _run_workers(new_wconn, n_workers, max_calls):
    claimed: list[tuple[str, tuple[str, str]]] = []
    active_leads: set[str] = set()
    overlaps: list[str] = []
    guard = threading.Lock()
    errors: list[BaseException] = []

    def work(name: str) -> None:
        try:
            conn = new_wconn()
            idle = 0
            while idle < 3:
                batch = claim_batch(conn, name, max_calls=max_calls)
                if batch is None:
                    idle += 1
                    time.sleep(0.05)
                    continue
                idle = 0
                lead = batch.jobs[0].lead_id
                with guard:
                    if lead is not None and lead in active_leads:
                        overlaps.append(lead)
                    if lead is not None:
                        active_leads.add(lead)
                    claimed.extend((name, (j.call_id, j.transcript_id)) for j in batch.jobs)
                time.sleep(0.01)
                with guard:
                    active_leads.discard(lead)  # before the commit that frees the lead
                for job in batch.jobs:
                    assert queue.complete(conn, batch, job)
        except BaseException as exc:  # surfaced in the main thread
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(f"w{i}",)) for i in range(n_workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert not errors, errors
    return claimed, overlaps


@pytest.mark.parametrize("max_calls", [1, 3])
def test_two_workers_never_claim_a_job_twice(wconn, su, new_wconn, max_calls):
    expected = set()
    for n in range(12):
        lead = f"CL{n}"
        calls = lead_with_calls(su, lead, 1 + n % 4, start=T0 + timedelta(days=n))
        for call_id in calls:
            assert enqueue(wconn, call_id=call_id, transcript_id="t1", lead_id=lead, priority=1 + n % 3)
            expected.add((call_id, "t1"))
    # jobs without a lead id take the single-job path
    for n in range(6):
        add_lead(su, f"NL{n}")
        add_call(su, f"NL{n}-C1", f"NL{n}", T0 + timedelta(days=30 + n))
        assert enqueue(wconn, call_id=f"NL{n}-C1", transcript_id="t1", lead_id=None, priority=2)
        expected.add((f"NL{n}-C1", "t1"))

    claimed, overlaps = _run_workers(new_wconn, 2, max_calls)
    keys = [k for _, k in claimed]
    assert len(keys) == len(set(keys)), "a job was claimed twice"
    assert set(keys) == expected
    assert overlaps == [], "two batches of one lead ran at the same time"
    assert {r["state"] for r in job_rows(su).values()} == {"done"}
    assert len({w for w, _ in claimed}) == 2  # both workers did work
