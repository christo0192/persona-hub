"""The weekly limit floor's state kept in `sync_state` (lane analysis, source model_limit) against a
real Postgres as role hub_worker: saved by the guard, read back by a restarted process (a stop
holds without a new reading), shown by `--check` (which writes nothing). Every figure is invented."""

from __future__ import annotations

import time

import pytest

import hub_worker.__main__ as cli
from hub_worker.config import load_settings
from hub_worker.db import connect, load_db_settings
from hub_worker.model_limit import Hold, LimitGuard, LimitReading, LimitWindow, SyncStateGuardStore

WEEK = 10080


@pytest.fixture(autouse=True)
def _keep_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)


def store_for(url: str, **kw) -> SyncStateGuardStore:
    return SyncStateGuardStore(lambda: connect(url, application_name="hub-worker-test"), **kw)


def reader(used: float, resets: int, calls: list[int]):
    def read() -> LimitReading:
        calls.append(1)
        return LimitReading((LimitWindow(used, WEEK, resets),), "plus", time.time())

    return read


def test_the_guard_saves_its_state_and_a_restart_keeps_the_stop(su, worker_url):
    resets = int(time.time()) + 2 * 86400
    calls: list[int] = []
    first = LimitGuard(33, reader=reader(80.0, resets, calls), store=store_for(worker_url))
    assert first.load()
    assert first.admit() == Hold("floor", resets + 60)
    wm, detail = su.execute(
        "select watermark, detail from private.sync_state where lane = 'analysis' and source = 'model_limit'"
    ).fetchone()
    assert wm is None
    assert detail["floor_pct"] == 33 and detail["used_pct"] == 80 and detail["left_pct"] == 20
    assert detail["stopped"] is True and detail["window_minutes"] == WEEK and detail["plan_type"] == "plus"

    second = LimitGuard(33, reader=reader(5.0, resets, calls), store=store_for(worker_url))
    assert second.load()
    assert second.admit() == Hold("floor", resets + 60)
    assert len(calls) == 1  # the restarted process took no reading


def test_check_prints_the_floor_and_the_saved_reading_and_writes_nothing(su, worker_url, capsys):
    resets = int(time.time()) + 86400
    LimitGuard(33, reader=reader(50.0, resets, []), store=store_for(worker_url)).admit()
    before = su.execute("select updated_at from private.sync_state where source = 'model_limit'").fetchone()
    settings = load_settings({"HUB_MODEL_WEEKLY_MIN_LEFT_PCT": "33"})
    line = cli.describe_model_limit(settings, load_db_settings({"HUB_DATABASE_URL": worker_url}))
    assert line.startswith("model weekly limit floor: 33% left") and "50.0% left (50.0% used)" in line
    after = su.execute("select updated_at from private.sync_state where source = 'model_limit'").fetchone()
    assert before == after


def test_a_read_only_store_never_writes(su, worker_url):
    store = store_for(worker_url, read_only=True)
    g = LimitGuard(33, reader=reader(10.0, int(time.time()) + 86400, []), store=store)
    assert g.admit() is None
    rows = su.execute("select count(*) from private.sync_state where source = 'model_limit'").fetchone()
    assert rows[0] == 0
