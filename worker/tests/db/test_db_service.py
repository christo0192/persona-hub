"""The loop bodies of `hub_worker.service` against a real Postgres as role hub_worker: facts sync
(configured, not configured, transient retries), staleness on start, the health record, the lease
reclaimer and the lock watch. Every id and name is invented."""

from __future__ import annotations

from datetime import UTC, datetime

import psycopg
import pytest
from psycopg import errors

from hub_worker.config import load_settings
from hub_worker.db import load_db_settings
from hub_worker.model_runner import HealthResult
from hub_worker.service import Service, Sources
from hub_worker.sources import InMemoryFactsSource, InMemoryTranscriptSource, LeadRow, PersonRow

NOW = datetime(2026, 11, 4, 4, 30, tzinfo=UTC)


class Ctx:
    def __init__(self) -> None:
        self.beats = 0

    def stopping(self) -> bool:
        return False

    def beat(self) -> None:
        self.beats += 1


def make_service(worker_url, example_dir, facts=None, **kw) -> Service:
    env = {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": worker_url,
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


def test_facts_sync_loads_rechecks_and_refreshes_the_roster(su, worker_url, example_dir):
    svc = make_service(worker_url, example_dir, facts_source())
    assert svc.facts_stale()  # no good facts run yet: run at once on start
    before = svc.maskers.get()
    svc.sync_facts(Ctx())
    assert su.execute("select lead_id, laid_off from private.lead").fetchall() == [("100001", True)]
    assert not svc.facts_stale()
    assert svc.maskers.get() is not before  # rebuilt with the people the sync loaded
    su.execute("update private.sync_run set finished_at = now() - interval '61 minutes'")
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
