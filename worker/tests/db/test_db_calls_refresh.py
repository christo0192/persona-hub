"""The calls refresh (sync.calls_refresh) against a real Postgres as role hub_worker, with the
in-memory sources: a fresh transcript waiting for its call row gets it from a calls-only read and
becomes a job in the same tick; what makes it skip (nothing to help, the gap, the allowance), how
failures back off and roll back, how the throttle survives a lost state write, how it shares the
facts lock with the fixed runs, and that it writes what a fixed run would, never more. Every id
and name is invented."""

from __future__ import annotations

import logging
import threading
import time as clock
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import time as dtime
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from hub_worker.config import ConfigError, load_settings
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
from hub_worker.sources.bq_day import DayAccount
from hub_worker.sources.bq_runner import DayAccountUnavailable, PollReserveRefusal
from hub_worker.status_map import StatusMap
from hub_worker.sync import calls_refresh as cr
from hub_worker.sync import facts as facts_sync
from hub_worker.sync import poller
from hub_worker.sync.facts import run_facts_sync
from hub_worker.sync.settings import CallsRefreshSettings, FactsSettings, PollerSettings
from hub_worker.workdays import IST

LEAD, OTHER, NEWCOMER = "700001", "700002", "700009"
ADV = "advisor.one@example.test"
ON = CallsRefreshSettings(gap_min=30)
MIN = timedelta(minutes=1)
GB = 1_000_000_000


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

    def __init__(self, su, wconn, new_wconn, status_map, *, settings=ON, dials=None, run=True,
                 source_cls: type[InMemoryFactsSource] = InMemoryFactsSource) -> None:  # fmt: skip
        self.su, self.wconn, self.status_map = su, wconn, status_map
        self.new_wconn, self.settings = new_wconn, settings
        self.now: datetime = su.execute("select now()").fetchone()[0]
        old = self.now - timedelta(days=3)
        self.facts = source_cls(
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
        self.refresher = self.new_refresher()
        if run:
            self.fixed_run()
            self.age_fixed_runs(timedelta(hours=2))

    def new_refresher(self) -> cr.CallsRefresher:
        """A refresher with nothing in memory, as after a restart."""
        return cr.CallsRefresher(
            self.new_wconn, self.settings, FactsSettings(), PollerSettings(), facts_times=(),
            work_stop=dtime(23, 59),
        )  # fmt: skip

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
    assert asked == [cr.reserve_bytes(ON.run_reserve_bytes, world.now, (), dtime(23, 59))]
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


def make_service(worker_url, example_dir, transcripts, facts, *, facts_allowance: int | None = 100 * GB,
                 **env_extra: str) -> Service:  # fmt: skip
    """The service on the in-memory sources, with a day account of `facts_allowance` (None: none)."""
    env = {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": worker_url,
        **env_extra,
    }
    svc = Service(
        load_settings(env),
        load_db_settings(env),
        Sources(transcripts, facts, bq_day=account(facts_allowance)),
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


def account(facts_allowance: int | None) -> DayAccount | None:
    if facts_allowance is None:
        return None
    return DayAccount({"facts": facts_allowance, "transcripts": 100 * GB}, None, zone=IST)


def test_a_bad_setting_stops_the_start(worker_url, example_dir) -> None:
    def start(**kw: Any) -> Service:
        return make_service(worker_url, example_dir, InMemoryTranscriptSource(), None, **kw)

    with pytest.raises(ConfigError):
        start(HUB_CALLS_REFRESH_MIN="5")
    with pytest.raises(ConfigError):
        start(HUB_CALLS_REFRESH_MIN="30", HUB_FACTS_OVERLAP_D="1")
    five = {"HUB_FACTS_AT": "08:00,11:00,14:00,17:00,20:00"}
    assert start(facts_allowance=50 * GB, HUB_CALLS_REFRESH_MIN="30", **five).calls_refresher is not None
    assert start(facts_allowance=None).calls_refresher is None  # off: as before


@pytest.mark.parametrize("allowance", [25 * GB, None], ids=["reserve_does_not_fit", "no_day_account"])
def test_a_refresh_that_cannot_keep_the_reserve_stays_off_and_the_worker_starts(
    world: World, worker_url, example_dir, caplog, allowance
) -> None:
    """Five fixed times and one more need 6 x 4.5 GB: a 25 GB allowance, or none at all, leaves
    the refresh off for the process with one error line; the worker itself starts."""
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    with caplog.at_level(logging.ERROR):
        svc = make_service(
            worker_url, example_dir, world.transcripts, world.facts, facts_allowance=allowance,
            HUB_CALLS_REFRESH_MIN="30", HUB_FACTS_AT="08:00,11:00,14:00,17:00,20:00",
        )  # fmt: skip
    assert svc.calls_refresher is None
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "HUB_CALLS_REFRESH_MIN" in errors[0] and "HUB_BQ_DAY_MAX_BYTES" in errors[0]
    if allowance is not None:
        assert "4.5 GB" in errors[0] and "27.0 GB" in errors[0] and "25.0 GB" in errors[0]
    svc._refresh_calls(Ctx())
    assert world.facts.calls_between_log == [] and "C-NEW" not in world.calls()
    assert world.state() is None


# ---------------------------------------------------------------------------
# A lost state write, a malformed state row
# ---------------------------------------------------------------------------


def early_in_the_day(w: World) -> datetime:
    """01:00 IST of the database's day, for tests that count reads over hours of one IST day; the
    fixed runs are moved to more than two hours before it."""
    base = datetime.combine(w.now.astimezone(IST).date(), dtime(1), IST)
    w.age_fixed_runs(max(timedelta(0), w.now - base) + MIN)
    return base


def seen_at(w: World, call_id: str, at: datetime) -> None:
    w.su.execute("update private.transcript_seen set first_seen_at = %s where call_id = %s", [at, call_id])


def lose_state_writes(monkeypatch, lost) -> None:
    """State row writes of the refresh for which `lost(detail)` is true fail like a dropped
    connection; every other write goes through."""
    real = cr.bookkeeping.put_state

    def put(conn, lane, source, *, watermark, detail):
        if source == cr.SOURCE and lost(detail):
            raise psycopg.OperationalError("connection to the database lost")
        return real(conn, lane, source, watermark=watermark, detail=detail)

    monkeypatch.setattr(cr.bookkeeping, "put_state", put)


def after_read(detail: dict[str, Any]) -> bool:
    return detail.get("status") != "reading"


def test_without_the_attempt_on_record_there_is_no_read(world: World, monkeypatch) -> None:
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    lose_state_writes(monkeypatch, lambda d: d.get("status") == "reading")
    assert world.tick().outcome == "state_unavailable"
    assert world.facts.calls_between_log == [] and "C-NEW" not in world.calls()
    monkeypatch.undo()
    assert world.tick().outcome == "ok"  # the write works again: the read goes ahead


def test_a_lost_write_after_a_read_keeps_the_gap_and_the_cap(su, wconn, new_wconn, status_map,
                                                             monkeypatch) -> None:  # fmt: skip
    w = World(su, wconn, new_wconn, status_map, settings=CallsRefreshSettings(gap_min=30, day_max_reads=2))
    base = early_in_the_day(w)
    w.transcript("C-DIAL", "T-1")  # an unanswered dial: no read resolves it, the gap doubles
    seen_at(w, "C-DIAL", base)
    lose_state_writes(monkeypatch, after_read)
    assert w.tick(now=base).outcome == "ok"
    assert w.state()[1]["status"] == "reading"  # type: ignore[index]
    # the stored row still has the old gap of 30; the remembered one says 60
    assert w.tick(now=base + 31 * MIN).outcome == "gap"
    # after a restart only the row is left: its attempt keeps the gap
    w.refresher = w.new_refresher()
    assert w.tick(now=base + 29 * MIN).outcome == "gap"
    assert w.tick(now=base + 61 * MIN).outcome == "ok"
    w.transcript("C-DIAL-2", "T-2")
    seen_at(w, "C-DIAL-2", base + 100 * MIN)
    w.refresher = w.new_refresher()
    assert w.tick(now=base + 125 * MIN).outcome == "day_reads_cap"  # 2 reads on record
    assert len(w.facts.calls_between_log) == 2


def test_a_lost_write_after_a_failed_read_keeps_the_backoff(world: World, monkeypatch) -> None:
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    world.facts.fail_on = "calls"
    lose_state_writes(monkeypatch, after_read)
    assert world.tick(now=world.now).outcome == "failed"
    assert world.tick(now=world.now + 30 * MIN).outcome == "failed"  # second in a row: 30 min
    monkeypatch.undo()
    world.facts.fail_on = None
    # the row shows no failure (both writes lost); the remembered backoff runs to +60
    assert world.tick(now=world.now + 45 * MIN).outcome == "backoff"
    assert world.tick(now=world.now + 61 * MIN).outcome == "ok"
    assert len(world.facts.calls_between_log) == 1  # the failed reads never reached the source


def test_steady_state_through_real_ticks(world: World) -> None:
    """A new unanswered dial waits on every poll for three hours: the reads come once per gap,
    and a read that resolves nothing doubles it to 60 minutes."""
    base = early_in_the_day(world)
    reads: list[datetime] = []
    for step in range(19):
        at = base + step * 10 * MIN
        world.transcript(f"C-DIAL-{step}", f"T-{step}")
        seen_at(world, f"C-DIAL-{step}", at)
        if world.tick(now=at).outcome == "ok":
            reads.append(at)
    assert [r - base for r in reads] == [timedelta(hours=h) for h in (0, 1, 2, 3)]
    _, detail = world.state()  # type: ignore[misc]
    assert detail["today"]["reads"] == 4 and detail["gap_now_min"] == 60


@pytest.mark.parametrize("odd", [[1, 2], {"ok_reads": {"a": 1}}, {"ok_reads": 5, "today": "x"}])
def test_a_malformed_state_row_is_read_as_empty_and_rewritten(world: World, odd) -> None:
    world.su.execute(
        "insert into private.sync_state (lane, source, detail) values ('analysis', 'calls_refresh', %s)",
        [Jsonb(odd)],
    )
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    assert world.tick().outcome == "ok"
    _, detail = world.state()  # type: ignore[misc]
    assert detail["status"] == "ok" and len(detail["ok_reads"]) == 1 and detail["today"]["reads"] == 1


# ---------------------------------------------------------------------------
# What the read is restricted to, and what it may write
# ---------------------------------------------------------------------------


def test_after_a_restart_the_read_is_primed_with_stored_leads_not_removed(world: World) -> None:
    world.su.execute("update private.lead set removed_at = now() where lead_id = %s", [OTHER])
    restarted = InMemoryFactsSource(
        people_rows=world.facts.people_rows, lead_rows=world.facts.lead_rows, call_rows=world.facts.call_rows
    )
    world.facts = restarted  # no leads read in this process yet
    world.refresher = world.new_refresher()
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    world.call("C-REM", lead=OTHER)
    assert world.tick().outcome == "ok"
    assert restarted.calls_between_india == [frozenset({LEAD})]
    assert "C-NEW" in world.calls() and "C-REM" not in world.calls()


def test_calls_of_a_removed_lead_are_left_to_the_fixed_runs(world: World) -> None:
    world.su.execute("update private.lead set removed_at = now() where lead_id = %s", [OTHER])
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    world.call("C-REM", lead=OTHER)  # the read still returns it (the lead is in the read set)
    report = world.tick()
    # its new call and its old one, both in the read window, are left alone
    assert report.outcome == "ok" and report.calls_unknown_lead == 2
    assert "C-REM" not in world.calls()
    assert world.state()[1]["last"]["calls_unknown_lead"] == 2  # type: ignore[index]


def test_a_stored_lead_outside_the_read_set_keeps_its_dials(su, wconn, new_wconn, status_map) -> None:
    w = World(su, wconn, new_wconn, status_map, dials=True, run=False)
    w.call("D-OTHER", lead=OTHER, ago=50 * MIN, ms=15_000, connected=False)
    w.fixed_run()
    w.age_fixed_runs(timedelta(hours=2))
    dials = "select dialled_at from private.lead_dial where lead_id = %s"
    before = su.execute(dials, [OTHER]).fetchall()
    assert before  # the fixed run stored the dial, inside the next read's window
    w.facts.india_ids = {LEAD}  # the lead left the view: a later leads read no longer lists it
    w.facts.leads()
    w.transcript("C-NEW", "T-1")
    w.call("C-NEW")
    assert w.tick().outcome == "ok"
    assert w.facts.calls_between_india[-1] == frozenset({LEAD})
    assert su.execute(dials, [OTHER]).fetchall() == before


@dataclass
class CountingSource(InMemoryFactsSource):
    """Reports its queries as the BigQuery source does: each name once, until taken."""

    names: list[str] = field(default_factory=list)

    def people(self):
        self.names.append("people")
        return super().people()

    def calls(self, since):
        self.names.append("calls")
        return super().calls(since)

    def calls_between(self, since, until, **kw):
        self.names.append(kw.get("name", "calls"))
        return super().calls_between(since, until, **kw)

    def query_stats(self) -> dict[str, Any]:
        names, self.names = self.names, []
        per_query = {n: {"queries": names.count(n), "dry_run_bytes": 0, "bytes_billed": 1_000} for n in names}
        return {"queries": len(names), "bytes_billed": 1_000 * len(names), "per_query": per_query}


def test_a_fixed_run_records_only_its_own_queries(su, wconn, new_wconn, status_map) -> None:
    w = World(su, wconn, new_wconn, status_map, source_cls=CountingSource)
    w.transcript("C-NEW", "T-1")
    w.call("C-NEW")
    report = w.tick()
    assert report.outcome == "ok" and report.bytes == 1_000
    w.fixed_run()
    bq = su.execute("select rows -> 'bq' from private.sync_run order by run_id desc limit 1").fetchone()[0]
    assert bq["per_query"] and "calls_refresh" not in bq["per_query"]


def test_the_reserve_per_run_follows_the_bytes_the_fixed_runs_billed(world: World) -> None:
    world.su.execute("""update private.sync_run set rows = rows || '{"bq": {"bytes_billed": 6000000000}}'""")
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    assert world.tick().outcome == "ok"
    ((_, _, _, keep),) = world.facts.calls_between_log
    assert keep == 6 * GB  # no fixed time left in this test's day: one run's reserve


# ---------------------------------------------------------------------------
# The facts lock: a fixed run that waits
# ---------------------------------------------------------------------------


class TimedCtx(Ctx):
    def __init__(self) -> None:
        super().__init__()
        self.times: list[float] = []

    def beat(self) -> None:
        super().beat()
        self.times.append(clock.monotonic())


class StopAfter(Ctx):
    def __init__(self, beats: int) -> None:
        super().__init__()
        self.limit = beats

    def stopping(self) -> bool:
        return self.beats >= self.limit


def test_a_waiting_fixed_run_gives_up_when_the_worker_stops(world: World, worker_url, example_dir) -> None:
    svc = make_service(worker_url, example_dir, world.transcripts, world.facts, HUB_CALLS_REFRESH_MIN="30")
    svc.facts_lock_beat_s = 0.01
    runs = world.runs()
    assert svc._facts_lock.acquire(blocking=False)  # a refresh holds it
    try:
        ctx = StopAfter(3)
        svc.sync_facts(ctx)
    finally:
        svc._facts_lock.release()
    assert ctx.beats == 3 and world.runs() == runs


def test_a_waiting_fixed_run_beats_for_a_bounded_time(world: World, worker_url, example_dir, caplog) -> None:
    svc = make_service(worker_url, example_dir, world.transcripts, world.facts, HUB_CALLS_REFRESH_MIN="30")
    svc.facts_lock_beat_s = 0.01
    svc.facts_lock_beat_max_s = 0.05
    runs = world.runs()
    held = threading.Event()
    released: list[float] = []

    def hung_refresh() -> None:
        with svc._facts_lock:
            held.set()
            clock.sleep(0.8)
            released.append(clock.monotonic())

    holder = threading.Thread(target=hung_refresh)
    holder.start()
    held.wait(5)
    ctx = TimedCtx()
    started = clock.monotonic()
    with caplog.at_level(logging.WARNING):
        svc.sync_facts(ctx)
    holder.join()
    # it beats at first, then not at all for the rest of the wait (the run itself beats again)
    assert any(t < started + 0.1 for t in ctx.times)
    assert not [t for t in ctx.times if started + 0.2 < t < released[0] - 0.05]
    assert "no longer beating" in caplog.text
    assert world.runs() == runs + 1  # the run went ahead once the lock was free


# ---------------------------------------------------------------------------
# The day account unavailable; the remembered detail across the IST day change
# ---------------------------------------------------------------------------


def test_an_unavailable_day_account_is_not_an_attempt(world: World, monkeypatch) -> None:
    world.transcript("C-NEW", "T-1")
    world.call("C-NEW")
    real = world.facts.calls_between

    def unavailable(*args: Any, **kw: Any) -> Any:
        raise DayAccountUnavailable("the day account could not be read")

    monkeypatch.setattr(world.facts, "calls_between", unavailable)
    assert world.tick().outcome == "day_account_unavailable"
    _, detail = world.state()  # type: ignore[misc]
    assert detail["status"] == "skipped" and detail["skip_reason"] == "day_account_unavailable"
    assert detail["today"]["reads"] == 0 and detail["last_attempt_at"] is None
    assert detail["today"]["skips"]["day_account_unavailable"] == 1
    monkeypatch.setattr(world.facts, "calls_between", real)
    assert world.tick().outcome == "ok"  # tried again at the next tick, no gap
    assert "C-NEW" in world.calls()


def test_the_remembered_detail_follows_the_ist_day(su, wconn, new_wconn, status_map) -> None:
    w = World(su, wconn, new_wconn, status_map, settings=CallsRefreshSettings(gap_min=30, day_max_reads=1))
    base = early_in_the_day(w)
    w.transcript("C-NEW", "T-1")
    w.call("C-NEW")
    seen_at(w, "C-NEW", base)
    yesterday = base - timedelta(days=1)
    full = cr.normalise({}, w.settings, cr.ist_day(yesterday))
    full.update(last_attempt_at=yesterday.isoformat(), stopped_until=(base + 60 * MIN).isoformat())
    full["today"]["reads"] = 1
    w.refresher._memory = full  # at its cap and stopped, but yesterday
    assert w.tick(now=base).outcome == "ok"
    # the same, today: the remembered cap holds though the stored row never saw it
    w.refresher = w.new_refresher()
    w.su.execute("delete from private.sync_state where lane = 'analysis' and source = 'calls_refresh'")
    today = cr.normalise({}, w.settings, cr.ist_day(base))
    today["today"]["reads"] = 1
    w.refresher._memory = today
    w.transcript("C-DIAL", "T-2")
    seen_at(w, "C-DIAL", base + 100 * MIN)
    assert w.tick(now=base + 2 * 60 * MIN).outcome == "day_reads_cap"
