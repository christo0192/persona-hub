"""The calls refresh (sync.calls_refresh) against a real Postgres as role hub_worker, with the
in-memory sources: a fresh transcript waiting for its call row gets it from a calls-only read and
becomes a job in the same tick; what makes it skip (nothing to help, the gap, the allowance), how
failures back off and roll back, how it shares the facts lock with the fixed runs, and that it
writes exactly what a fixed run would. Every id and name is invented."""

from __future__ import annotations

import threading
import time as clock
from datetime import datetime, timedelta
from datetime import time as dtime
from typing import Any

import pytest

from hub_worker.config import load_settings
from hub_worker.db import load_db_settings
from hub_worker.service import Service, Sources
from hub_worker.sources import (
    CallRow,
    InMemoryFactsSource,
    InMemoryTranscriptSource,
    LeadRow,
    PersonRow,
    TranscriptRow,
)
from hub_worker.sources.bq_runner import PollReserveRefusal
from hub_worker.status_map import StatusMap
from hub_worker.sync import calls_refresh as cr
from hub_worker.sync import facts as facts_sync
from hub_worker.sync import poller
from hub_worker.sync.facts import run_facts_sync
from hub_worker.sync.settings import CallsRefreshSettings, FactsSettings, PollerSettings

LEAD, OTHER, NEWCOMER = "700001", "700002", "700009"
ADV = "advisor.one@example.test"
ON = CallsRefreshSettings(gap_min=30)
MIN = timedelta(minutes=1)


class Ctx:
    def __init__(self) -> None:
        self.beats = 0

    def stopping(self) -> bool:
        return False

    def beat(self) -> None:
        self.beats += 1


@pytest.fixture
def status_map(example_dir) -> StatusMap:
    return StatusMap.load(example_dir)


class World:
    """Two loaded leads, each qualified by an old long call; one fixed facts run two hours ago."""

    def __init__(self, su, wconn, new_wconn, status_map, *, settings=ON, dials=None, run=True) -> None:
        self.su, self.wconn, self.status_map = su, wconn, status_map
        self.now: datetime = su.execute("select now()").fetchone()[0]
        old = self.now - timedelta(days=3)
        self.facts = InMemoryFactsSource(
            people_rows=[PersonRow(ADV, "Advisor One")],
            lead_rows=[
                LeadRow(lead, owner_name="Advisor One", lead_status="chasing") for lead in (LEAD, OTHER)
            ],
            call_rows=[
                CallRow("C-OLD-1", LEAD, old, 600_000, True, True, pa_email=ADV),
                CallRow("C-OLD-2", OTHER, old, 600_000, True, True, pa_email=ADV),
            ],
            dials_enabled=dials,
        )
        self.transcripts = InMemoryTranscriptSource()
        self.refresher = cr.CallsRefresher(
            new_wconn, settings, FactsSettings(), PollerSettings(), facts_times=(), work_stop=dtime(23, 59)
        )
        if run:
            self.fixed_run()
            self.age_fixed_runs(timedelta(hours=2))

    def fixed_run(self) -> None:
        run_facts_sync(self.wconn, self.facts, self.status_map, FactsSettings())

    def age_fixed_runs(self, by: timedelta) -> None:
        self.su.execute(
            "update private.sync_run set started_at = started_at - %s, finished_at = finished_at - %s",
            [by, by],
        )

    def call(self, call_id: str, *, lead: str = LEAD, ago: timedelta = 20 * MIN, ms: int = 400_000,
             connected: bool = True) -> None:  # fmt: skip
        self.facts.call_rows.append(
            CallRow(call_id, lead, self.now - ago, ms, connected, ms >= 180_000, pa_email=ADV)
        )

    def transcript(self, call_id: str, tid: str, *, lead: str = LEAD, ago: timedelta = 20 * MIN) -> None:
        at = self.su.execute("select now()").fetchone()[0]
        self.transcripts.add(TranscriptRow(call_id, tid, lead, "completed", at, self.now - ago))
        poller.poll(self.wconn, self.transcripts, PollerSettings())

    def tick(self, **kw: Any) -> cr.RefreshReport:
        return self.refresher.tick(self.facts, **kw)

    def seen(self, call_id: str) -> tuple[str, str | None]:
        row = self.su.execute(
            "select state, reason from private.transcript_seen where call_id = %s", [call_id]
        ).fetchone()
        assert row is not None
        return row[0], row[1]

    def state(self) -> tuple[datetime | None, dict[str, Any]] | None:
        row = self.su.execute(
            "select watermark, detail from private.sync_state"
            " where lane = 'analysis' and source = 'calls_refresh'"
        ).fetchone()
        return None if row is None else (row[0], row[1])

    def calls(self) -> set[str]:
        return {r[0] for r in self.su.execute("select call_id from private.call").fetchall()}

    def calls_watermark(self) -> datetime | None:
        return self.su.execute(
            "select watermark from private.sync_state where lane = 'facts' and source = 'calls'"
        ).fetchone()[0]

    def runs(self) -> int:
        return self.su.execute("select count(*) from private.sync_run").fetchone()[0]

    def jobs(self) -> set[tuple[str, str]]:
        return {
            (r[0], r[1]) for r in self.su.execute("select call_id, transcript_id from private.analysis_job")
        }


@pytest.fixture
def world(su, wconn, new_wconn, status_map) -> World:
    return World(su, wconn, new_wconn, status_map)


# ---------------------------------------------------------------------------
# The read
# ---------------------------------------------------------------------------


def test_a_waiting_transcript_gets_its_call_row_and_a_job_in_one_tick(world: World) -> None:
    world.transcript("C-NEW", "T-1")
    assert world.seen("C-NEW") == ("pending_lead", "call_not_loaded")
    world.call("C-NEW")
    runs, watermark = world.runs(), world.calls_watermark()
    report = world.tick()
    assert report.outcome == "ok"
    got = (report.calls_read, report.calls_inserted, report.resolvable, report.resolved, report.jobs_created)
    assert got == (3, 1, 1, 1, 1)
    assert "C-NEW" in world.calls() and world.seen("C-NEW")[0] == "job_created"
    assert ("C-NEW", "T-1") in world.jobs()
    assert world.runs() == runs  # no sync_run row: the fixed runs' freshness is untouched
    assert world.calls_watermark() == world.now - 20 * MIN > watermark
    # the same query and window as a fixed run: from the calls watermark less the overlap
    ((since, until, name, keep),) = world.facts.calls_between_log
    assert since == watermark - FactsSettings().overlap and until is None and name == "calls_refresh"
    assert keep == ON.run_reserve_bytes  # no fixed run left today here: the reserve of one
    stored = world.state()
    assert stored is not None
    mark, detail = stored
    assert mark == world.now - 20 * MIN
    assert detail["status"] == "ok" and detail["failures_in_row"] == 0 and len(detail["ok_reads"]) == 1
    assert detail["last"]["resolved"] == 1 and detail["today"]["reads"] == 1 and detail["gap_now_min"] == 30
    assert detail["waiting"] == {"call": 1, "resolvable": 1, "lead": 0}


def test_nothing_resolvable_reads_nothing(world: World) -> None:
    assert world.tick().outcome == "nothing_resolvable"  # nothing waits
    world.transcript("C-ANCIENT", "T-1", ago=timedelta(hours=30))  # an old call is not a lag problem
    assert world.seen("C-ANCIENT") == ("pending_lead", "call_not_loaded")
    assert world.tick().outcome == "nothing_resolvable"
    world.transcript("C-X", "T-2", lead=NEWCOMER)  # a lead not stored yet waits for the fixed runs
    report = world.tick()
    assert report.outcome == "nothing_resolvable" and world.facts.calls_between_log == []
    assert world.seen("C-X") == ("pending_lead", "unknown_lead")
    # skips alone are written at once, then at most every 30 minutes, counted in memory meanwhile
    _, detail = world.state()  # type: ignore[misc]
    assert detail["status"] == "skipped" and detail["skip_reason"] == "nothing_resolvable"
    assert detail["today"]["skips"]["nothing_resolvable"] == 1
    assert world.tick(now=world.now + 31 * MIN).outcome == "nothing_resolvable"
    _, detail = world.state()  # type: ignore[misc]
    assert detail["today"]["skips"]["nothing_resolvable"] == 4
    assert detail["waiting"] == {"call": 1, "resolvable": 0, "lead": 1}


def test_each_transcript_triggers_two_reads_at_most_and_unresolved_reads_double_the_gap(world: World) -> None:
    world.transcript("C-DIAL", "T-1")  # an unanswered dial: its call row never comes
    first = world.tick()
    assert first.outcome == "ok" and first.resolved == 0
    assert world.state()[1]["gap_now_min"] == 60  # type: ignore[index]
    assert world.tick().outcome == "gap"
    second = world.tick(now=world.now + 61 * MIN)
    assert second.outcome == "ok" and second.resolved == 0
    # two successful reads started after it was first seen: it no longer triggers one
    assert world.tick(now=world.now + 125 * MIN).outcome == "nothing_resolvable"
    assert len(world.facts.calls_between_log) == 2


def test_a_read_that_resolves_keeps_the_gap_at_the_setting(world: World) -> None:
    world.transcript("C-DIAL", "T-1")
    world.tick()
    assert world.state()[1]["gap_now_min"] == 60  # type: ignore[index]
    world.transcript("C-NEW", "T-2")
    world.call("C-NEW")
    assert world.tick(now=world.now + 45 * MIN).outcome == "gap"
    report = world.tick(now=world.now + 61 * MIN)
    assert report.outcome == "ok" and report.resolved == 1
    assert world.state()[1]["gap_now_min"] == 30  # type: ignore[index]


def test_the_fixed_runs_count_for_the_gap(world: World) -> None:
    world.age_fixed_runs(-timedelta(hours=2) + 10 * MIN)  # the fixed run started 10 minutes ago
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    assert world.tick().outcome == "gap"
    assert world.facts.calls_between_log == []


def test_too_little_allowance_left_skips_without_a_query(world: World) -> None:
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    asked: list[int] = []

    def room(keep: int) -> int:
        asked.append(keep)
        return cr.EXPECTED_BYTES_FIRST - 1

    assert world.tick(room=room).outcome == "allowance_low"
    assert asked == [cr.reserve_bytes(ON, world.now, (), dtime(23, 59))]
    assert world.facts.calls_between_log == [] and world.seen("C-NEW")[1] == "call_not_loaded"


def test_a_refused_read_stops_refreshes_until_the_reset(world: World, worker_url, example_dir,
                                                         monkeypatch) -> None:  # fmt: skip
    svc = make_service(worker_url, example_dir, world.transcripts, world.facts, HUB_CALLS_REFRESH_MIN="30")
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    resets = world.now + timedelta(hours=1)  # the next 00:00 IST, in real life

    def refuse(*a: Any, **kw: Any) -> list[CallRow]:
        raise PollReserveRefusal("calls_refresh: no room above the reserve", resets_at=resets)

    monkeypatch.setattr(world.facts, "calls_between", refuse)
    runs = world.runs()
    svc.poll(Ctx())  # nothing raised out of the poll
    assert "C-NEW" not in world.calls()
    detail = world.state()[1]  # type: ignore[index]
    assert detail["status"] == "refused" and detail["today"]["refused"] == 1
    assert detail["stopped_until"] == resets.isoformat()
    svc.sync_facts(Ctx())  # the fixed run goes on
    assert world.runs() == runs + 1 and "C-NEW" in world.calls()
    monkeypatch.undo()
    world.transcript("C-NEW-2", "T-2")
    world.call("C-NEW-2")
    world.age_fixed_runs(timedelta(hours=2))
    refresher = svc.calls_refresher
    assert refresher is not None
    assert refresher.tick(world.facts, now=world.now + 30 * MIN).outcome == "stopped_for_today"
    assert refresher.tick(world.facts, now=resets + MIN).outcome == "ok"


def test_failed_reads_back_off_and_a_success_resets(world: World) -> None:
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    world.facts.fail_on = "calls"
    assert world.tick(now=world.now).outcome == "failed"
    detail = world.state()[1]  # type: ignore[index]
    assert detail["failures_in_row"] == 1 and detail["error"]
    assert detail["next_allowed_at"] == (world.now + 15 * MIN).isoformat()
    assert world.tick(now=world.now + 14 * MIN).outcome == "backoff"
    assert world.tick(now=world.now + 15 * MIN).outcome == "gap"  # a failed attempt counts for the gap
    assert world.tick(now=world.now + 30 * MIN).outcome == "failed"
    assert world.state()[1]["next_allowed_at"] == (world.now + 60 * MIN).isoformat()  # type: ignore[index]
    world.facts.fail_on = None
    assert world.tick(now=world.now + 60 * MIN).outcome == "ok"
    detail = world.state()[1]  # type: ignore[index]
    assert detail["failures_in_row"] == 0 and detail["next_allowed_at"] is None
    assert detail["today"] == {**detail["today"], "reads": 3, "ok": 1, "failed": 2}
    assert world.seen("C-NEW")[0] == "job_created"


def test_a_failed_write_rolls_back(world: World, monkeypatch) -> None:
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    watermark = world.calls_watermark()
    real = facts_sync.write_calls_only

    def write_then_fail(*a: Any, **kw: Any) -> set[str]:
        real(*a, **kw)
        raise RuntimeError("the database went away")

    monkeypatch.setattr(facts_sync, "write_calls_only", write_then_fail)
    assert world.tick().outcome == "failed"
    assert "C-NEW" not in world.calls() and world.calls_watermark() == watermark
    assert world.seen("C-NEW") == ("pending_lead", "call_not_loaded")
    _, detail = world.state()  # type: ignore[misc]
    assert detail["failures_in_row"] == 1 and detail["ok_reads"] == []


# ---------------------------------------------------------------------------
# Beside the fixed runs
# ---------------------------------------------------------------------------


def test_a_fixed_run_after_a_refresh_rewrites_nothing(world: World) -> None:
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    world.tick()
    rows = "select xmin::text, call_id, call_no from private.call order by call_id"
    before = world.su.execute(rows).fetchall()
    watermark = world.calls_watermark()
    world.fixed_run()
    assert world.su.execute(rows).fetchall() == before
    assert world.calls_watermark() == watermark


def test_call_nos_follow_the_start_times(world: World) -> None:
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    world.call("C-EARLIER", ago=40 * MIN)
    world.tick()
    numbers = dict(world.su.execute("select call_id, call_no from private.call where lead_id = %s", [LEAD]))
    assert numbers == {"C-OLD-1": 1, "C-EARLIER": 2, "C-NEW": 3}


def test_the_calls_watermark_never_moves_back(world: World) -> None:
    world.call("C-LATER", lead=OTHER, ago=5 * MIN)
    world.fixed_run()
    world.age_fixed_runs(timedelta(hours=2))
    high = world.calls_watermark()
    world.facts.call_rows = [c for c in world.facts.call_rows if c.call_id != "C-LATER"]
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    assert world.tick().outcome == "ok"
    assert world.calls_watermark() == high == world.now - 5 * MIN


def test_a_qualifying_call_from_a_refresh_queues_the_waiting_rows(su, wconn, new_wconn, status_map) -> None:
    w = World(su, wconn, new_wconn, status_map, run=False)
    w.facts.call_rows = [
        CallRow("C-OLD-2", OTHER, w.now - timedelta(days=3), 600_000, True, True, pa_email=ADV)
    ]
    w.call("C-SHORT", ago=3 * timedelta(hours=1), ms=60_000)  # kept (connected), too short to qualify
    w.fixed_run()
    w.age_fixed_runs(timedelta(hours=2))
    w.transcript("C-SHORT", "T-0", ago=3 * timedelta(hours=1))
    assert w.seen("C-SHORT") == ("waiting_qualification", "lead_not_qualified")
    w.transcript("C-LONG", "T-1")
    w.call("C-LONG", ms=900_000)
    report = w.tick()
    assert report.resolved == 1 and report.jobs_created == 2
    assert w.jobs() == {("C-SHORT", "T-0"), ("C-LONG", "T-1")}


def test_a_refresh_counts_no_retry(world: World) -> None:
    world.transcript("C-DIAL", "T-1")
    retries = "select retries from private.transcript_seen where call_id = 'C-DIAL'"
    before = world.su.execute(retries).fetchone()[0]
    world.tick()
    assert world.su.execute(retries).fetchone()[0] == before


@pytest.mark.parametrize("refresh_dials", [True, False])
def test_dials_written_as_a_fixed_run_would(su, wconn, new_wconn, status_map, refresh_dials) -> None:
    settings = CallsRefreshSettings(gap_min=30, dials=refresh_dials)
    w = World(su, wconn, new_wconn, status_map, settings=settings, dials=True)
    w.transcript("C-NEW", "T-1")
    w.call("C-NEW")
    w.call("D-1", ago=30 * MIN, ms=15_000, connected=False)  # an unanswered dial: lead_dial only
    dials = "select lead_id, dialled_at, duration_ms from private.lead_dial order by lead_id"
    report = w.tick()
    assert report.outcome == "ok" and report.dials_read == 1
    after_refresh = su.execute(dials).fetchall()
    assert "D-1" not in w.calls()
    w.fixed_run()
    after_fixed = su.execute(dials).fetchall()
    if refresh_dials:
        assert report.dials_written == 1 and after_refresh == after_fixed
    else:
        assert report.dials_written == 0 and after_refresh != after_fixed


# ---------------------------------------------------------------------------
# In the service
# ---------------------------------------------------------------------------


def make_service(worker_url, example_dir, transcripts, facts, **env_extra: str) -> Service:
    env = {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": worker_url,
        **env_extra,
    }
    svc = Service(
        load_settings(env),
        load_db_settings(env),
        Sources(transcripts, facts),
        env=env,
        facts_backoff_s=(0.0, 0.0, 0.0),
        wait=lambda s: None,
    )
    if svc.calls_refresher is not None:
        svc.calls_refresher.facts_times = ()  # independent of when the tests run
    return svc


def test_off_by_default_the_poll_is_as_before(world: World, worker_url, example_dir) -> None:
    svc = make_service(worker_url, example_dir, world.transcripts, world.facts)
    assert svc.calls_refresher is None
    world.transcripts.add(TranscriptRow("C-NEW", "T-1", LEAD, "completed", world.now, world.now - 20 * MIN))
    world.call("C-NEW")
    svc.poll(Ctx())
    assert world.seen("C-NEW") == ("pending_lead", "call_not_loaded")
    assert world.facts.calls_between_log == [] and world.state() is None


def test_one_poll_tick_detects_reads_and_queues(world: World, worker_url, example_dir) -> None:
    svc = make_service(worker_url, example_dir, world.transcripts, world.facts, HUB_CALLS_REFRESH_MIN="30")
    world.transcripts.add(TranscriptRow("C-NEW", "T-1", LEAD, "completed", world.now, world.now - 20 * MIN))
    world.call("C-NEW")
    svc.poll(Ctx())
    assert world.seen("C-NEW")[0] == "job_created" and ("C-NEW", "T-1") in world.jobs()


def test_a_refresh_skips_while_a_fixed_run_holds_the_lock(world: World, worker_url, example_dir) -> None:
    svc = make_service(worker_url, example_dir, world.transcripts, world.facts, HUB_CALLS_REFRESH_MIN="30")
    world.transcripts.add(TranscriptRow("C-NEW", "T-1", LEAD, "completed", world.now, world.now - 20 * MIN))
    world.call("C-NEW")
    assert svc._facts_lock.acquire(blocking=False)
    try:
        svc.poll(Ctx())
    finally:
        svc._facts_lock.release()
    assert world.facts.calls_between_log == [] and world.seen("C-NEW")[1] == "call_not_loaded"
    assert svc.calls_refresher is not None and svc.calls_refresher._pending["fixed_run_running"] == 1


def test_a_fixed_run_waits_for_a_refresh_and_beats_meanwhile(world: World, worker_url, example_dir) -> None:
    svc = make_service(worker_url, example_dir, world.transcripts, world.facts, HUB_CALLS_REFRESH_MIN="30")
    svc.facts_lock_beat_s = 0.05
    runs = world.runs()
    held = threading.Event()

    def refresh_in_flight() -> None:
        with svc._facts_lock:
            held.set()
            clock.sleep(0.4)

    holder = threading.Thread(target=refresh_in_flight)
    holder.start()
    held.wait(5)
    ctx = Ctx()
    svc.sync_facts(ctx)
    holder.join()
    assert ctx.beats >= 2 and world.runs() == runs + 1
    assert svc._facts_lock.acquire(blocking=False)  # released after the run
    svc._facts_lock.release()


def test_a_bad_setting_stops_the_start(worker_url, example_dir) -> None:
    from hub_worker.config import ConfigError

    with pytest.raises(ConfigError):
        make_service(worker_url, example_dir, InMemoryTranscriptSource(), None, HUB_CALLS_REFRESH_MIN="5")
    with pytest.raises(ConfigError):
        make_service(worker_url, example_dir, InMemoryTranscriptSource(), None,
                     HUB_CALLS_REFRESH_MIN="30", HUB_FACTS_OVERLAP_D="1")  # fmt: skip
