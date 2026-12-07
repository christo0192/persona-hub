"""The job runner (design 7.9, 7.12) against a real Postgres as role hub_worker, with the in-memory
transcript source and a stub or fake model. Every id and text is invented."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from analysis_world import ORDER, order_free, setup_lead, transcript_source
from factories import call_state, job_rows
from pipeline_fixtures import LEAD, STARTS, TRANSCRIPTS, StubRunner, default_answer, make_deps

from hub_worker.analysis.pipeline import Deps
from hub_worker.db import connect, queue
from hub_worker.job_runner import JobRunner, RunnerSettings
from hub_worker.model_limit import Hold
from hub_worker.model_runner import CodexRunner, RunResult, RunStatus
from hub_worker.sources import InMemoryTranscriptSource, TranscriptRow

LEAD2 = "L200"


def connector(worker_url: str) -> Callable[[], psycopg.Connection]:
    return lambda: connect(worker_url, application_name="hub-worker-test")


def runner_for(worker_url, example_dir, source, model=None, deps: Callable[[], Deps] | None = None, **kw):
    model = model or StubRunner()
    return JobRunner(
        connector(worker_url),
        source,
        deps or (lambda: make_deps(example_dir, model)),
        RunnerSettings(**{"slots": 2, "heartbeat_s": 0.2, **kw}),
        worker_id="w-runner-test",
    )


def blocks(prompt: str) -> int:
    return prompt.count("=== END CALL")


def states(su) -> dict[str, str]:
    return {k[0]: v["state"] for k, v in job_rows(su).items()}


# ---------------------------------------------------------------------------
# The happy path and the two slots
# ---------------------------------------------------------------------------


def test_the_runner_works_the_queue_to_the_end(wconn, su, worker_url, example_dir):
    setup_lead(su)
    model = StubRunner()
    report = runner_for(worker_url, example_dir, transcript_source(), model).tick()
    assert states(su) == dict.fromkeys(ORDER, "done")
    assert all(call_state(su, n) == ("ready", f"t-{n}") for n in ORDER)
    assert report.batches == 2 and report.actions["done"] == 4
    assert sorted(blocks(p) for p in model.prompts) == [1, 3]  # up to 3 calls of the lead per batch
    final = order_free(su)
    assert final["persona"][0][0] == "P93"  # the same persona as any other order (design 7.7)
    assert len(final["lead_item"]) == 6


class Watching(StubRunner):
    """A model that takes a while and, while it runs, checks that no lead has two running batches."""

    def __init__(self, su_url: str, seconds: float = 0.4) -> None:
        super().__init__()
        self.su_url = su_url
        self.seconds = seconds
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.violations: list[Any] = []

    def run(self, prompt: str):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            with psycopg.connect(self.su_url, autocommit=True) as c:
                bad = c.execute(
                    "select lead_id from private.analysis_job where state = 'running'"
                    " group by lead_id having count(distinct batch_id) > 1"
                ).fetchall()
            self.violations.extend(bad)
            time.sleep(self.seconds)
            return super().run(prompt)
        finally:
            with self.lock:
                self.active -= 1


def test_two_slots_run_two_leads_at_once_and_never_one_lead_twice(su, hub_db, worker_url, example_dir):
    setup_lead(su)
    setup_lead(su, lead_id=LEAD2, prefix="x")
    setup_lead(su, lead_id="L300", prefix="y")
    model = Watching(hub_db[0])
    source = transcript_source((LEAD, ""), (LEAD2, "x"), ("L300", "y"))
    report = runner_for(worker_url, example_dir, source, model).tick()
    assert set(states(su).values()) == {"done"} and report.actions["done"] == 12
    assert model.max_active == 2  # both slots worked at the same time
    assert model.violations == []


# ---------------------------------------------------------------------------
# Leases
# ---------------------------------------------------------------------------


def test_the_heartbeat_keeps_the_lease_while_the_model_runs(su, hub_db, worker_url, example_dir):
    setup_lead(su, ["callA"])
    seen: dict[str, Any] = {}

    class Slow(StubRunner):
        def run(self, prompt: str):
            time.sleep(1.6)  # longer than the lease
            with psycopg.connect(hub_db[0], autocommit=True) as c:
                seen["lease_left"] = c.execute(
                    "select extract(epoch from lease_until - now()) from private.analysis_job"
                ).fetchone()[0]
            with connect(worker_url) as w:
                seen["reclaimed"] = queue.reclaim_expired(w)
            return super().run(prompt)

    runner_for(worker_url, example_dir, transcript_source(), Slow(), lease_s=1.0, heartbeat_s=0.2).tick()
    assert float(seen["lease_left"]) > 0  # extended past its first 1 second
    assert seen["reclaimed"].requeued == 0 and seen["reclaimed"].failed == 0
    assert states(su) == {"callA": "done"}


def test_a_lost_lease_writes_nothing(su, hub_db, worker_url, example_dir):
    setup_lead(su, ["callA", "callB"])

    class Reclaimed(StubRunner):
        def run(self, prompt: str):
            with psycopg.connect(hub_db[0], autocommit=True) as c:
                c.execute(
                    "update private.analysis_job set state = 'queued', worker_id = null, batch_id = null,"
                    " lease_until = null, attempts = attempts + 1,"
                    " next_attempt_at = now() + interval '1 hour'"
                )
            time.sleep(0.5)
            return super().run(prompt)

    runner_for(worker_url, example_dir, transcript_source(), Reclaimed(), slots=1).tick()
    assert su.execute("select count(*) from private.lead_item").fetchone()[0] == 0
    assert su.execute("select count(*) from private.lead_persona").fetchone()[0] == 0
    jobs = job_rows(su)
    # the runner wrote nothing: what the reclaimer did stands (the next tick claims them again)
    assert {k[0]: (v["state"], v["attempts"]) for k, v in jobs.items()} == {
        "callA": ("queued", 1),
        "callB": ("queued", 1),
    }
    assert call_state(su, "callA") == ("analysing", "t-callA")


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------


def test_a_rejected_section_is_retried_on_its_own(wconn, su, worker_url, example_dir):
    setup_lead(su, ["callA", "callB"])

    def broken_b(block: str) -> dict[str, Any] | None:
        s = default_answer(block)
        if s is not None and "reference bravo" in block:
            s.pop("summary")  # fails the schema: this section is rejected, the other one stands
        return s

    first = StubRunner(broken_b)
    runner_for(worker_url, example_dir, transcript_source(), first).tick()
    jobs = job_rows(su)
    assert jobs[("callA", "t-callA")]["state"] == "done"
    b = jobs[("callB", "t-callB")]
    assert (b["state"], b["attempts"], b["last_error"]) == ("queued", 1, "answer_rejected")
    assert su.execute("select retry_alone from private.analysis_job where call_id = 'callB'").fetchone()[0]
    assert blocks(first.prompts[0]) == 2

    su.execute("update private.analysis_job set next_attempt_at = now() where call_id = 'callB'")
    second = StubRunner()
    runner_for(worker_url, example_dir, transcript_source(), second).tick()
    assert states(su) == {"callA": "done", "callB": "done"}
    assert [blocks(p) for p in second.prompts] == [1]


def test_settled_without_the_model(wconn, su, worker_url, example_dir):
    setup_lead(su)
    source = InMemoryTranscriptSource()
    texts = {
        "callA": "Speaker Prospect [0:00:01.000]: call me later.",
        "callB": "   ",
        "callD": TRANSCRIPTS["callD"],
    }
    for name, text in texts.items():  # callC's text is not returned by the source
        source.add(TranscriptRow(name, f"t-{name}", LEAD, "completed", STARTS[name], STARTS[name]), text)
    model = StubRunner()
    runner_for(worker_url, example_dir, source, model).tick()
    jobs = job_rows(su)
    assert (jobs[("callA", "t-callA")]["state"], call_state(su, "callA")[0]) == ("skipped", "not_eligible")
    assert (jobs[("callB", "t-callB")]["state"], call_state(su, "callB")[0]) == ("skipped", "no_transcript")
    c = jobs[("callC", "t-callC")]
    # a text the source no longer returns is retried, never taken for "no transcript"
    assert (c["state"], c["attempts"], c["last_error"]) == ("queued", 1, "transcript_text_missing")
    assert call_state(su, "callC")[0] == "analysing"
    assert jobs[("callD", "t-callD")]["state"] == "done"
    assert [blocks(p) for p in model.prompts] == [1]  # only callD went to the model


def test_masking_refused_sends_nothing_and_fails_the_call(wconn, su, worker_url, example_dir):
    setup_lead(su, ["callA"])
    model = StubRunner()
    runner = runner_for(
        worker_url,
        example_dir,
        transcript_source(),
        deps=lambda: make_deps(example_dir, model, require_ner=True),
    )
    runner.tick()
    job = job_rows(su)[("callA", "t-callA")]
    assert (job["state"], job["last_error"]) == ("failed", "masking refused: name_detection_missing")
    assert call_state(su, "callA") == ("failed", "t-callA")
    assert model.prompts == []


def test_an_unreachable_source_delays_without_counting_an_attempt(wconn, su, worker_url, example_dir):
    setup_lead(su, ["callA", "callB"])

    class Down(InMemoryTranscriptSource):
        def fetch_text(self, keys, *, call_window_start, call_window_end=None):
            raise ConnectionError("source unreachable")

    model = StubRunner()
    runner_for(worker_url, example_dir, Down(), model, slots=1).tick()
    for job in job_rows(su).values():
        assert (job["state"], job["attempts"], job["last_error"]) == (
            "delayed",
            0,
            "transcript_source_unavailable",
        )
    wait = su.execute(
        "select min(extract(epoch from next_attempt_at - now())) from private.analysis_job"
    ).fetchone()
    assert 100 < float(wait[0]) <= 120
    assert model.prompts == []


def test_a_fetch_the_bigquery_day_refuses_waits_without_counting_an_attempt(
    wconn, su, worker_url, example_dir
):
    from datetime import timedelta

    from hub_worker.sources.bq_runner import DayAccountUnavailable, TotalBytesCapExceeded

    setup_lead(su, ["callA", "callB"])
    resets = datetime.now(UTC) + timedelta(hours=3)  # the next 00:00 IST, as the account says

    class Spent(InMemoryTranscriptSource):
        def fetch_text(self, keys, *, call_window_start, call_window_end=None):
            raise TotalBytesCapExceeded("transcript_text: spent", resets_at=resets)

    model = StubRunner()
    runner_for(worker_url, example_dir, Spent(), model, slots=1).tick()
    for job in job_rows(su).values():
        assert (job["state"], job["attempts"], job["last_error"]) == ("delayed", 0, "bq_day_spent")
    wait = su.execute(
        "select min(extract(epoch from next_attempt_at - now())) from private.analysis_job"
    ).fetchone()
    assert 3 * 3600 - 120 < float(wait[0]) <= 3 * 3600  # waits for the allowance to reset
    assert model.prompts == []

    su.execute("update private.analysis_job set state = 'queued', next_attempt_at = now()")

    class Unsaved(InMemoryTranscriptSource):
        def fetch_text(self, keys, *, call_window_start, call_window_end=None):
            raise DayAccountUnavailable("cannot be saved")

    runner_for(worker_url, example_dir, Unsaved(), model, slots=1).tick()
    for job in job_rows(su).values():
        assert (job["state"], job["attempts"], job["last_error"]) == ("delayed", 0, "bq_day_unsaved")
    wait = su.execute(
        "select min(extract(epoch from next_attempt_at - now())) from private.analysis_job"
    ).fetchone()
    assert 100 < float(wait[0]) <= 120
    assert model.prompts == []


def test_superseded_and_removed_are_skipped_without_the_model(wconn, su, worker_url, example_dir):
    setup_lead(su, ["callA", "callB"])
    su.execute("update private.call set transcript_id = 't-newer' where call_id = 'callA'")
    setup_lead(su, ["callC"], lead_id=LEAD2, prefix="x")
    su.execute("update private.lead set removed_at = now() where lead_id = %s", [LEAD2])
    model = StubRunner()
    source = transcript_source((LEAD, ""), (LEAD2, "x"))
    runner_for(worker_url, example_dir, source, model).tick()
    jobs = job_rows(su)
    assert (jobs[("callA", "t-callA")]["state"], jobs[("callA", "t-callA")]["last_error"]) == (
        "skipped",
        "superseded_by_newer_transcript",
    )
    assert call_state(su, "callA") == ("analysing", "t-newer")  # the newer transcript's state is untouched
    assert jobs[("callB", "t-callB")]["state"] == "done"
    assert (jobs[("xcallC", "t-xcallC")]["state"], jobs[("xcallC", "t-xcallC")]["last_error"]) == (
        "skipped",
        "lead_removed",
    )
    assert [blocks(p) for p in model.prompts] == [1]


def test_a_job_whose_call_row_is_gone_fails_once_without_the_model(wconn, su, worker_url, example_dir):
    """The poller queues a job only for a stored call, so with unanswered dials not stored a job
    can lose its call only when an administrator removes call rows by hand. The job then ends
    failed with its reason at once: no retry, no model run, the lead's other calls go on."""
    setup_lead(su, ["callA", "callB"])
    su.execute("delete from private.call where call_id = 'callA'")
    model = StubRunner()
    report = runner_for(worker_url, example_dir, transcript_source(), model).tick()
    jobs = job_rows(su)
    a = jobs[("callA", "t-callA")]
    assert (a["state"], a["last_error"]) == ("failed", "call_not_loaded")
    assert jobs[("callB", "t-callB")]["state"] == "done"
    assert report.actions["failed"] == 1
    assert [blocks(p) for p in model.prompts] == [1]  # only callB went to the model
    runner_for(worker_url, example_dir, transcript_source(), model).tick()
    assert job_rows(su)[("callA", "t-callA")]["state"] == "failed"  # never claimed again


def test_a_pipeline_fault_is_retried(wconn, su, worker_url, example_dir):
    setup_lead(su, ["callA"])

    class Exploding:
        def mask(self, text: str):
            raise ValueError("boom")

    runner = runner_for(
        worker_url,
        example_dir,
        transcript_source(),
        deps=lambda: make_deps(example_dir, StubRunner(), masker=Exploding()),
    )
    runner.tick()
    job = job_rows(su)[("callA", "t-callA")]
    assert (job["state"], job["attempts"], job["last_error"]) == ("queued", 1, "pipeline_error")


# ---------------------------------------------------------------------------
# Capacity pause (design 7.9)
# ---------------------------------------------------------------------------


def test_a_usage_limit_pauses_and_then_one_call_probes(wconn, su, worker_url, example_dir):
    setup_lead(su)
    current: dict[str, StubRunner] = {"model": StubRunner(status=RunStatus.LIMITED, reason="usage_limit")}
    runner = runner_for(
        worker_url, example_dir, transcript_source(), deps=lambda: make_deps(example_dir, current["model"])
    )
    runner.tick()
    jobs = job_rows(su)
    assert {v["state"] for v in jobs.values()} == {"delayed"}
    assert {v["attempts"] for v in jobs.values()} == {0}  # a pause is not an attempt
    paused, until = queue.paused_until(wconn)
    assert paused and until is not None
    left = (until - datetime.now(UTC)).total_seconds()
    assert 1700 < left <= 1800  # 30 minutes
    assert runner.probing
    assert runner.tick().batches == 0  # nothing is claimed while paused

    # the pause runs out (here: an operator resumes); the next model run still hits the limit
    queue.resume_claims(wconn)
    limited_again = StubRunner(status=RunStatus.LIMITED, reason="usage_limit")
    current["model"] = limited_again
    runner.tick()
    assert [blocks(p) for p in limited_again.prompts] == [1]  # the probe is one call
    _, until = queue.paused_until(wconn)
    assert 3500 < (until - datetime.now(UTC)).total_seconds() <= 3600  # doubled

    # capacity is back: the probe gets through, then the queue drains in normal batches
    queue.resume_claims(wconn)
    ok = StubRunner()
    current["model"] = ok
    runner.tick()
    assert blocks(ok.prompts[0]) == 1 and sum(blocks(p) for p in ok.prompts) == 4
    assert not runner.probing
    assert states(su) == dict.fromkeys(ORDER, "done")  # nothing was lost
    assert all(call_state(su, n)[0] == "ready" for n in ORDER)


class _FloorGuard:
    """The weekly limit floor's guard as the job runner sees it (`holding`)."""

    def __init__(self) -> None:
        self.hold: Hold | None = None

    def holding(self, now: float | None = None) -> Hold | None:
        return self.hold


class _HeldModel(StubRunner):
    """A model runner whose guard finds the floor reached at this call: no CLI is started."""

    def __init__(self, guard: _FloorGuard, until: float) -> None:
        super().__init__(status=RunStatus.HELD, reason="held_floor")
        self.guard = guard
        self.until = until

    def run(self, prompt: str) -> RunResult:
        self.guard.hold = Hold("floor", self.until)
        return super().run(prompt)


def test_the_weekly_limit_floor_delays_the_batch_without_an_attempt_or_a_queue_pause(
    wconn, su, worker_url, example_dir
):
    setup_lead(su)
    floor = _FloorGuard()
    until = time.time() + 3 * 86400
    model = _HeldModel(floor, until)
    runner = JobRunner(
        connector(worker_url),
        transcript_source(),
        lambda: make_deps(example_dir, model),
        RunnerSettings(slots=2, heartbeat_s=0.2),
        worker_id="w-runner-test",
        guard=floor,
    )
    report = runner.tick()
    # the slot that met the floor claims no more; the other may have claimed before it was found
    assert 1 <= report.batches <= 2 and len(model.prompts) == report.batches
    jobs = job_rows(su)
    held = [v for v in jobs.values() if v["state"] == "delayed"]
    assert held and {v["attempts"] for v in jobs.values()} == {0}  # waiting is not an attempt
    assert {v["last_error"] for v in held} == {"model_held"}
    for v in held:  # they wait for the floor's end, not for a usage-limit pause
        assert abs(v["next_attempt_at"].timestamp() - until) < 1
    assert {v["state"] for v in jobs.values()} <= {"delayed", "queued"}
    assert queue.paused_until(wconn) == (False, None)  # "Resume queue" has nothing to override
    assert not runner.probing
    assert runner.tick().batches == 0 and len(model.prompts) == report.batches  # nothing claimed now


# ---------------------------------------------------------------------------
# Stop: the drain time is over
# ---------------------------------------------------------------------------


def _alive(pid: int) -> bool:
    import os
    import subprocess

    if os.name == "nt":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, check=False
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            return f.read().split()[2] != "Z"
    except OSError:
        return True


def test_abort_ends_the_model_processes_and_leaves_the_jobs_to_lease_expiry(
    wconn, su, worker_url, example_dir, fake_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    setup_lead(su, ["callA"])
    pidfile = tmp_path / "pid"
    monkeypatch.setenv("FAKE_CODEX_MODE", "sleep_tree")
    monkeypatch.setenv("FAKE_CODEX_PIDFILE", str(pidfile))
    model = CodexRunner(fake_settings(HUB_CODEX_TIMEOUT_S="120", HUB_CODEX_MAX_ATTEMPTS="1"))
    runner = JobRunner(
        connector(worker_url),
        transcript_source(),
        lambda: make_deps(example_dir, model),
        RunnerSettings(slots=1, heartbeat_s=0.2),
        worker_id="w-abort-test",
        model=model,
    )
    done = threading.Event()
    threading.Thread(target=lambda: (runner.tick(), done.set()), daemon=True).start()
    deadline = time.monotonic() + 30
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert pidfile.exists(), "the fake model never started"
    pid = int(pidfile.read_text(encoding="utf-8"))
    runner.abort()
    assert done.wait(30), "the slot did not end after abort"
    deadline = time.monotonic() + 10
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not _alive(pid), "a model child process outlived the abort"
    job = job_rows(su)[("callA", "t-callA")]
    assert (job["state"], job["attempts"]) == ("running", 0)  # left for lease expiry
    assert su.execute("select count(*) from private.lead_item").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Bounded text fetches and fetch-ahead (text_fetch, queue.waiting_transcript_keys)
# ---------------------------------------------------------------------------


def table_source(*leads: tuple[str, str], account: Any = None, per_call: int = 10_000_000):
    """The BigQuery transcript source on a fake client over the four invented calls of each
    (lead_id, prefix); with `account`, counting against that day account."""
    from fakes.fake_bigquery import TranscriptTable, TranscriptTableRow

    from hub_worker.sources.bigquery import BigQueryTranscriptSource
    from hub_worker.sources.bq_runner import BigQueryRunner
    from hub_worker.sources.settings import BigQuerySettings
    from hub_worker.workdays import IST

    rows = [
        TranscriptTableRow(prefix + name, f"t-{prefix}{name}", lead_id, STARTS[name], TRANSCRIPTS[name])
        for lead_id, prefix in leads
        for name in ORDER
    ]
    fake = TranscriptTable(rows, per_call=per_call)
    settings = BigQuerySettings(
        project="test-project-1",
        transcript_table="test-project-1.some_dataset.some_table",
        credentials_path=None,
        location="US",
        max_bytes_billed=1_000_000_000,
    )
    if account is None:
        return BigQueryTranscriptSource(settings, fake), fake
    runner = BigQueryRunner(fake, "US", 1_000_000_000, account.limit("transcripts"), day_zone=IST,
                            account=account, kind="transcripts", keep_stats=False)  # fmt: skip
    return BigQueryTranscriptSource(settings, runner=runner), fake


def test_fetch_ahead_reads_the_next_waiting_jobs_in_claim_order_and_claims_nothing(wconn, su):
    from hub_worker.db.connection import transaction

    setup_lead(su)
    setup_lead(su, lead_id=LEAD2, prefix="x")
    su.execute("update private.analysis_job set priority = 3")
    su.execute("update private.analysis_job set priority = 1 where call_id = 'xcallC'")
    su.execute(
        "update private.analysis_job set state = 'running', worker_id = 'w-other', batch_id = 'b-other',"
        " lease_until = now() + interval '5 minutes' where call_id = 'callA'"
    )
    su.execute(
        "update private.analysis_job set state = 'delayed', next_attempt_at = now() + interval '3 hours'"
        " where call_id = 'callB'"
    )  # due later: not handed out now
    su.execute(
        "update private.analysis_job set state = 'delayed', next_attempt_at = now() - interval '1 minute'"
        " where call_id = 'xcallD'"
    )  # delayed but due
    before = job_rows(su)
    with transaction(wconn):
        keys = queue.waiting_transcript_keys(wconn, 10)
        su.execute("select 1 from private.analysis_job for update nowait")  # nothing is locked
    assert [k.call_id for k in keys] == ["xcallC", "xcallD", "callC", "callD", "xcallA", "xcallB"]
    assert keys[0].transcript_id == "t-xcallC" and keys[0].hubspot_id == LEAD2
    assert keys[0].source_call_at == STARTS["callC"]
    assert job_rows(su) == before  # nothing claimed or changed
    assert [k.call_id for k in queue.waiting_transcript_keys(wconn, 2)] == ["xcallC", "xcallD"]
    # the queue hands out the same job first
    batch = queue.claim_batch(wconn, "w-runner-test")
    assert batch is not None and batch.jobs[0].call_id == "xcallC"


def test_one_fetch_ahead_query_serves_the_following_batches(wconn, su, worker_url, example_dir):
    from datetime import timedelta

    setup_lead(su)
    setup_lead(su, lead_id=LEAD2, prefix="x")
    source, fake = table_source((LEAD, ""), (LEAD2, "x"))
    model = StubRunner()
    runner = runner_for(worker_url, example_dir, source, model, slots=1)
    report = runner.tick()
    assert set(states(su).values()) == {"done"} and report.actions["done"] == 8
    runs = fake.text_runs()
    assert len(runs) == 1  # one query for the first batch and every batch after it
    p = runs[0].params
    assert sorted(p["call_ids"]) == sorted([*ORDER, *("x" + n for n in ORDER)])
    assert (p["call_window_start"], p["call_window_end"]) == (
        STARTS["callA"] - timedelta(days=1),
        STARTS["callD"] + timedelta(days=1),
    )
    assert report.text_cache_hits == 5 and runner.texts.counts.ahead_queries == 1
    assert runner.texts.cached_keys() == []  # every entry went with its settled batch
    assert sum(blocks(pr) for pr in model.prompts) == 8


def test_fetch_ahead_off_runs_one_bounded_query_per_batch(wconn, su, worker_url, example_dir):
    from datetime import timedelta

    setup_lead(su)
    setup_lead(su, lead_id=LEAD2, prefix="x")
    source, fake = table_source((LEAD, ""), (LEAD2, "x"))
    runner = runner_for(worker_url, example_dir, source, StubRunner(), slots=1, ahead_calls=0)
    report = runner.tick()
    assert set(states(su).values()) == {"done"} and report.text_cache_hits == 0
    runs = fake.text_runs()
    assert len(runs) == 4  # one per batch, each bounded on both sides
    assert all("hubspot_call_datetime < @call_window_end" in r.sql for r in runs)
    first = runs[0].params
    assert first["call_ids"] == ["callA", "callB", "callC"]
    assert (first["call_window_start"], first["call_window_end"]) == (
        STARTS["callA"] - timedelta(days=1),
        STARTS["callC"] + timedelta(days=1),
    )


def test_a_fetch_the_poll_reserve_refuses_waits_without_an_attempt(wconn, su, worker_url, example_dir):
    from datetime import timedelta

    from hub_worker.sources.bq_day import DayAccount
    from hub_worker.workdays import IST

    setup_lead(su)
    account = DayAccount({"facts": 10_000_000_000, "transcripts": 600_000_000}, None, zone=IST)
    account.settle("transcripts", 0, 95_000_000)  # 5 MB above the 500 MB poll reserve are left
    source, fake = table_source((LEAD, ""), account=account)
    model = StubRunner()
    runner_for(worker_url, example_dir, source, model, slots=1).tick()
    midnight = datetime.combine(datetime.now(IST).date() + timedelta(days=1), datetime.min.time(), IST)
    for job in job_rows(su).values():
        assert (job["state"], job["attempts"], job["last_error"]) == ("delayed", 0, "bq_poll_reserve")
        assert abs((job["next_attempt_at"] - midnight).total_seconds()) < 2  # until the reset
    assert fake.text_runs() == [] and model.prompts == []
    assert not account.snapshot().spent["transcripts"]
    # the detect poll still runs, on the reserve
    source.detect(call_window_start=STARTS["callA"], processed_after=None)
    assert account.used("transcripts") == 100_000_000
