"""The loop bodies of `hub_worker.service` against a real Postgres as role hub_worker: facts sync
(configured, not configured, transient retries), staleness on start, the health record, the lease
reclaimer, the lock watch and the monitor reading behind /healthz. Every id and name is invented."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from psycopg import errors

from hub_worker.config import load_settings
from hub_worker.db import load_db_settings
from hub_worker.model_runner import HealthResult
from hub_worker.service import Service, Sources
from hub_worker.sources import InMemoryFactsSource, InMemoryTranscriptSource, LeadRow, PersonRow

NOW = datetime(2026, 11, 4, 4, 30, tzinfo=UTC)
REPO = Path(__file__).resolve().parents[3]
MIGRATION = "20261209001600_freshness_follows_schedule.sql"


class Ctx:
    def __init__(self) -> None:
        self.beats = 0

    def stopping(self) -> bool:
        return False

    def beat(self) -> None:
        self.beats += 1


def make_service(worker_url, example_dir, facts=None, env_extra=None, **kw) -> Service:
    env = {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": worker_url,
        **(env_extra or {}),
    }
    return Service(
        load_settings(env),
        load_db_settings(env),
        Sources(InMemoryTranscriptSource(), facts),
        env=env,
        facts_backoff_s=(0.0, 0.0, 0.0),
        wait=lambda s: None,
        **kw,
    )


def facts_source() -> InMemoryFactsSource:
    return InMemoryFactsSource(
        people_rows=[PersonRow("advisor.one@example.test", "Advisor One", pa_name="Adv One")],
        lead_rows=[LeadRow("100001", owner_name="Advisor One", lead_status="chasing", laid_off=True)],
    )


# a window holding (almost) the whole day, so the start-up rule does not depend on when tests run
ALL_DAY = {"HUB_WORK_START": "00:00", "HUB_WORK_STOP": "23:59"}


def test_facts_sync_loads_rechecks_and_refreshes_the_roster(su, worker_url, example_dir):
    svc = make_service(worker_url, example_dir, facts_source(), env_extra=ALL_DAY)
    assert svc.facts_stale()  # no good facts run yet: run at once on start
    before = svc.maskers.get()
    svc.sync_facts(Ctx())
    assert su.execute("select lead_id, laid_off from private.lead").fetchall() == [("100001", True)]
    assert not svc.facts_stale()  # no facts time passed since the run
    assert svc.maskers.get() is not before  # rebuilt with the people the sync loaded
    # hourly times: any 61 minutes hold a full hour, so a slot was missed
    su.execute("update private.sync_run set finished_at = now() - interval '61 minutes'")
    assert svc.facts_stale()


def test_facts_stale_on_start_follows_the_configured_times(su, worker_url, example_dir):
    svc = make_service(worker_url, example_dir, facts_source(),
                       env_extra={**ALL_DAY, "HUB_FACTS_AT": "03:00,15:00"})  # fmt: skip
    assert svc.facts_stale()  # no good facts run yet
    svc.sync_facts(Ctx())
    assert not svc.facts_stale()  # a restart shortly after a run does not run again
    # 13 hours back always hold one of two times 12 hours apart: a slot was missed
    su.execute("update private.sync_run set finished_at = now() - interval '13 hours'")
    assert svc.facts_stale()


def test_facts_sync_not_configured_stays_idle_and_healthy(su, worker_url, example_dir, caplog):
    svc = make_service(worker_url, example_dir, None)
    assert svc.facts_stale() is False
    with caplog.at_level("WARNING"):
        svc.sync_facts(Ctx())
        svc.sync_facts(Ctx())
    assert caplog.text.count("not configured") == 1
    assert su.execute("select count(*) from private.sync_run").fetchone()[0] == 0


def test_facts_sync_retries_transient_failures(su, worker_url, example_dir, monkeypatch):
    svc = make_service(worker_url, example_dir, facts_source())
    calls = {"n": 0}
    real = svc.sources.facts.people  # type: ignore[union-attr]

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise psycopg.OperationalError("connection lost")
        return real()

    monkeypatch.setattr(svc.sources.facts, "people", flaky)
    svc.sync_facts(Ctx())
    assert calls["n"] == 3
    runs = su.execute("select status from private.sync_run order by run_id").fetchall()
    assert runs == [("failed",), ("failed",), ("ok",)]


@pytest.mark.parametrize("error", [errors.DeadlockDetected("conflict"), psycopg.OperationalError("lost")])
def test_a_failing_recheck_does_not_run_the_facts_again(
    su, worker_url, example_dir, monkeypatch, caplog, error
):
    from hub_worker.sync import poller

    svc = make_service(worker_url, example_dir, facts_source())
    reads = {"n": 0}
    real = svc.sources.facts.people  # type: ignore[union-attr]

    def counted():
        reads["n"] += 1
        return real()

    def failing(*args, **kwargs):
        raise error

    monkeypatch.setattr(svc.sources.facts, "people", counted)
    monkeypatch.setattr(poller, "recheck_open", failing)
    invalidated = {"n": 0}
    real_invalidate = svc.maskers.invalidate

    def invalidate():
        invalidated["n"] += 1
        real_invalidate()

    monkeypatch.setattr(svc.maskers, "invalidate", invalidate)
    with caplog.at_level("ERROR"):
        svc.sync_facts(Ctx())
    assert reads["n"] == 1  # one facts run, read once
    assert su.execute("select status from private.sync_run").fetchall() == [("ok",)]
    assert "could not be re-checked" in caplog.text
    assert invalidated["n"] == 1
    assert svc._facts_lock.acquire(blocking=False)  # released
    svc._facts_lock.release()


def test_facts_sync_does_not_retry_a_query_error(su, worker_url, example_dir, monkeypatch):
    svc = make_service(worker_url, example_dir, facts_source())
    calls = {"n": 0}

    def broken():
        calls["n"] += 1
        raise errors.UndefinedColumn("renamed column")

    monkeypatch.setattr(svc.sources.facts, "people", broken)
    with pytest.raises(errors.UndefinedColumn):
        svc.sync_facts(Ctx())
    assert calls["n"] == 1


def test_health_result_is_recorded(su, worker_url, example_dir):
    svc = make_service(worker_url, example_dir)

    class Model:
        def __init__(self, status):
            self.status = status
            self.idle = None

        def health_check(self, *, queue_idle):
            self.idle = queue_idle
            return HealthResult(self.status, "probe", True, "probe answered", "codex-cli 9.9.9")

    svc.model = Model("ok")  # type: ignore[assignment]
    svc.check_model(Ctx())
    assert svc.model.idle is True  # type: ignore[attr-defined]
    wm, detail = su.execute(
        "select watermark, detail from private.sync_state where lane = 'analysis' and source = 'codex_health'"
    ).fetchone()
    assert wm is not None and detail["status"] == "ok" and detail["version"] == "codex-cli 9.9.9"
    svc.model = Model("limited")  # type: ignore[assignment]
    svc.check_model(Ctx())
    wm2, detail2 = su.execute(
        "select watermark, detail from private.sync_state where lane = 'analysis' and source = 'codex_health'"
    ).fetchone()
    assert wm2 == wm and detail2["status"] == "limited"  # the watermark keeps the last good check


def test_queue_idle_and_the_reclaimer(su, worker_url, example_dir):
    svc = make_service(worker_url, example_dir)
    su.execute("insert into private.lead (lead_id, status_bucket, stage) values ('L1', 'fu', 'followup')")
    su.execute(
        "insert into private.call (call_id, lead_id, started_at, duration_ms)"
        " values ('C1', 'L1', now(), 400000)"
    )
    su.execute(
        "insert into private.analysis_job"
        " (call_id, transcript_id, lead_id, state, worker_id, batch_id, lease_until)"
        " values ('C1', 't1', 'L1', 'running', 'w-gone', 'b1', now() - interval '1 minute')"
    )
    assert not svc.queue_idle()
    svc.reclaim(Ctx())
    state, attempts = su.execute("select state, attempts from private.analysis_job").fetchone()
    assert (state, attempts) == ("queued", 1)
    su.execute("update private.analysis_job set state = 'done'")
    assert svc.queue_idle()


def test_a_lost_lock_stops_the_process(su, worker_url, example_dir):
    svc = make_service(worker_url, example_dir)
    stopped = []
    svc.lock_alive = lambda: False
    svc.on_lock_lost = lambda: stopped.append(True)
    svc.reclaim(Ctx())
    assert stopped == [True]


def test_the_monitor_reads_what_healthz_reports(su, worker_url, example_dir):
    from datetime import timedelta

    from psycopg.types.json import Jsonb

    from hub_worker.health import evaluate
    from hub_worker.workdays import IST

    # a working window that holds the test's time (except the last minute of an IST day)
    env = _monitor_env(worker_url, example_dir)
    sources = Sources(InMemoryTranscriptSource(), facts_source())
    svc = Service(load_settings(env), load_db_settings(env), sources, env=env, clock=lambda: 5000.0)
    su.execute("insert into private.lead (lead_id, status_bucket, stage) values ('L1', 'fu', 'followup')")
    su.execute(
        "insert into private.call (call_id, lead_id, started_at, duration_ms)"
        " values ('C1', 'L1', now(), 400000)"
    )
    su.execute(
        "insert into private.analysis_job (call_id, transcript_id, lead_id, state, created_at)"
        " values ('C1', 't1', 'L1', 'queued', now() - interval '40 minutes')"
    )
    su.execute(
        "insert into private.sync_run (lane, started_at, finished_at, status, rows)"
        " values ('facts', now() - interval '3 hours 5 minutes', now() - interval '3 hours', 'ok', '{}')"
    )
    su.execute(
        "insert into private.sync_state (lane, source, watermark, detail)"
        " values ('analysis', 'codex_health', null, '{\"status\": \"auth\"}')"
    )
    reading = svc.read_monitor()
    assert svc.monitor is reading and reading.read_at == 5000.0
    assert reading.in_window and reading.facts_configured and reading.waiting_jobs == 1
    now = datetime.now(UTC)
    day_start = datetime.combine(now.astimezone(IST).date(), svc.settings.work_start, IST)
    since_start = (now - day_start).total_seconds()
    assert reading.facts_age_s == pytest.approx(min(3 * 3600, since_start), abs=120)
    assert reading.oldest_wait_s == pytest.approx(min(40 * 60, since_start), abs=120)
    assert reading.model_health_status == "auth" and reading.model_paused is False
    assert reading.model_health_age_s is not None and reading.model_health_age_s < 120

    code, body = evaluate({"poller": 5000.0}, 5000.0, 120.0, lambda: svc.monitor, svc.monitor_limits)
    assert code == 200 and "model_health_failing" in body["warnings"]
    assert ("facts_stale" in body["warnings"]) == (since_start > 7200)
    assert ("queue_waiting" in body["warnings"]) == (since_start > 1800)

    su.execute(
        "insert into private.app_flag (name, value) values ('codex_paused_until', %s)",
        [Jsonb((now + timedelta(hours=1)).isoformat())],
    )
    paused = svc.read_monitor()
    assert paused.model_paused and paused.model_paused_until is not None
    code, body = evaluate({"poller": 5000.0}, 5000.0, 120.0, lambda: svc.monitor, svc.monitor_limits)
    assert code == 200 and body["info"] == ["model_paused"] and "queue_waiting" not in body["warnings"]


@pytest.mark.parametrize(
    ("limit_mb", "warning"),
    [("10000000", None), ("1", "db_size_critical"), ("0", None)],
)
def test_the_size_a_facts_run_measured_reaches_healthz(su, worker_url, example_dir, limit_mb, warning):
    from hub_worker.health import evaluate

    env = {**_monitor_env(worker_url, example_dir), "HUB_DB_SIZE_LIMIT_MB": limit_mb}
    sources = Sources(InMemoryTranscriptSource(), facts_source())
    svc = Service(load_settings(env), load_db_settings(env), sources, env=env, clock=lambda: 5000.0,
                  facts_backoff_s=(0.0,), wait=lambda s: None)  # fmt: skip
    before = svc.read_monitor()
    assert before.db_size_bytes is None  # never measured: no warning, no figures
    code, body = evaluate({"poller": 5000.0}, 5000.0, 120.0, lambda: svc.monitor, svc.monitor_limits)
    assert not {"db_size_high", "db_size_critical"} & set(body["warnings"]) and body["db_size_mb"] is None

    svc.sync_facts(Ctx())
    reading = svc.read_monitor()
    code, body = evaluate({"poller": 5000.0}, 5000.0, 120.0, lambda: svc.monitor, svc.monitor_limits)
    assert code == 200  # never a 503
    sizes = {w for w in body["warnings"] if w.startswith("db_size")}
    assert sizes == ({warning} if warning else set())
    assert body["db_size_limit_mb"] == int(limit_mb)
    if limit_mb == "0":  # the watch is off: nothing measured, nothing shown
        assert reading.db_size_bytes is None and body["db_size_mb"] is None and body["db_size_pct"] is None
    else:
        assert reading.db_size_bytes and body["db_size_mb"] > 0 and body["db_size_pct"] is not None
        assert reading.db_size_age_s is not None and reading.db_size_age_s < 120


FIVE_TIMES = ["08:00", "11:00", "14:00", "17:00", "20:00"]
_SCHEDULE_ROW = (
    "select watermark, detail, updated_at from private.sync_state"
    " where lane = 'facts' and source = 'schedule'"
)


def _schedule_service(worker_url, example_dir, **extra: str) -> Service:
    env = {**_monitor_env(worker_url, example_dir), "HUB_WORK_START": "08:00", "HUB_WORK_STOP": "22:00"}
    env.update(extra)
    sources = Sources(InMemoryTranscriptSource(), None)
    return Service(load_settings(env), load_db_settings(env), sources, env=env)


def test_the_monitor_records_the_facts_schedule_for_the_app(su, worker_url, example_dir):
    """At start-up (the monitor's first tick) the worker, as hub_worker, writes its facts_stale
    limit and facts times where api.data_freshness reads them; later ticks write only when the
    stored copy differs."""
    from hub_worker.service import SCHEDULE_LANE, SCHEDULE_SOURCE

    svc = _schedule_service(worker_url, example_dir, HUB_FACTS_AT=",".join(FIVE_TIMES))
    assert su.execute(_SCHEDULE_ROW).fetchone() is None
    svc.read_monitor()
    watermark, detail, _ = su.execute(_SCHEDULE_ROW).fetchone()
    # five times 3 hours apart: the longest gap (3 hours) plus one hour, as /healthz uses
    assert watermark is None and detail == {"facts_max_age_s": 14400, "times": FIVE_TIMES}
    assert svc.monitor_limits.facts_max_age_s == 14400

    # the same schedule: the next tick writes nothing
    su.execute(
        "update private.sync_state set updated_at = now() - interval '1 hour' where source = 'schedule'"
    )
    _, _, before = su.execute(_SCHEDULE_ROW).fetchone()
    svc.read_monitor()
    assert su.execute(_SCHEDULE_ROW).fetchone()[2] == before

    # a stored copy that differs (edited or removed by hand) is written again at the next tick
    su.execute("update private.sync_state set detail = '\"junk\"' where source = 'schedule'")
    svc.read_monitor()
    assert su.execute(_SCHEDULE_ROW).fetchone()[1] == {"facts_max_age_s": 14400, "times": FIVE_TIMES}
    su.execute("delete from private.sync_state where source = 'schedule'")
    svc.read_monitor()
    assert su.execute(_SCHEDULE_ROW).fetchone()[1]["facts_max_age_s"] == 14400

    # a restart with another schedule replaces it: hourly, and an override of the limit
    hourly = _schedule_service(worker_url, example_dir)
    hourly.read_monitor()
    times = [f"{h:02d}:00" for h in range(8, 22)]
    assert su.execute(_SCHEDULE_ROW).fetchone()[1] == {"facts_max_age_s": 7200, "times": times}
    custom = _schedule_service(worker_url, example_dir, HUB_HEALTH_FACTS_MAX_AGE_S="9000")
    assert custom.record_facts_schedule() is True and custom.record_facts_schedule() is False
    assert su.execute(_SCHEDULE_ROW).fetchone()[1] == {"facts_max_age_s": 9000, "times": times}

    # the names the database function reads are the ones written here
    migration = (REPO / "supabase" / "migrations" / MIGRATION).read_text(encoding="utf-8")
    assert f"s.lane = '{SCHEDULE_LANE}' and s.source = '{SCHEDULE_SOURCE}'" in migration
    assert "s.detail -> 'facts_max_age_s'" in migration


def _monitor_env(worker_url, example_dir) -> dict[str, str]:
    return {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": worker_url,
        "HUB_WORK_START": "00:00",
        "HUB_WORK_STOP": "23:59",
    }
