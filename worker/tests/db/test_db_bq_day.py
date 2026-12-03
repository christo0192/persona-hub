"""The BigQuery day account kept in `sync_state` (lane facts, source bq_day) against a real
Postgres as role hub_worker: saved after every query that used bytes, read back by a restarted
process the same day, ignored on a new day, shown by `--check` (which writes nothing), and fail
closed when the database is gone. A fake BigQuery client; every figure is invented."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fakes.fake_bigquery import FakeBigQuery
from psycopg.types.json import Jsonb

import hub_worker.__main__ as cli
from hub_worker.db import connect
from hub_worker.sources.bq_day import DayAccount, SyncStateStore
from hub_worker.sources.bq_runner import BigQueryRunner, DayAccountUnavailable, TotalBytesCapExceeded
from hub_worker.workdays import IST

GB = 1_000_000_000
LIMITS = {"facts": 10 * GB, "transcripts": 4 * GB}


@pytest.fixture(autouse=True)
def _keep_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)


def store_for(url: str) -> SyncStateStore:
    return SyncStateStore(lambda: connect(url, application_name="hub-worker-test"))


def at_ist_noon() -> datetime:
    today = datetime.now(IST).date()
    return datetime(today.year, today.month, today.day, 12, 0, tzinfo=IST)


def runner(fake: FakeBigQuery, acct: DayAccount, kind: str) -> BigQueryRunner:
    return BigQueryRunner(fake, "US", 5 * GB, 99 * GB, day_zone=IST, account=acct, kind=kind)


def test_the_day_is_saved_and_a_restart_continues_it(su, worker_url):
    noon = at_ist_noon()
    first = DayAccount(LIMITS, store_for(worker_url), clock=lambda: noon)
    assert first.load()
    runner(FakeBigQuery(dry_bytes=3 * GB), first, "transcripts").query("transcript_detect", "SELECT 1")
    wm, detail = su.execute(
        "select watermark, detail from private.sync_state where lane = 'facts' and source = 'bq_day'"
    ).fetchone()
    assert wm is None and detail["day"] == noon.date().isoformat()
    assert detail["transcripts"] == {"used_bytes": 3 * GB, "limit_bytes": 4 * GB, "spent": False}

    second = DayAccount(LIMITS, store_for(worker_url), clock=lambda: noon + timedelta(hours=1))
    assert second.load() and second.used("transcripts") == 3 * GB
    fake = FakeBigQuery(dry_bytes=3 * GB)
    with pytest.raises(TotalBytesCapExceeded):
        runner(fake, second, "transcripts").query("transcript_detect", "SELECT 1")
    assert fake.runs() == []
    spent = su.execute("select detail from private.sync_state where source = 'bq_day'").fetchone()[0]
    assert spent["transcripts"]["spent"] is True  # the refusal is saved too

    tomorrow = DayAccount(LIMITS, store_for(worker_url), clock=lambda: noon + timedelta(days=1))
    assert tomorrow.load() and tomorrow.used("transcripts") == 0
    runner(FakeBigQuery(dry_bytes=GB), tomorrow, "transcripts").query("transcript_detect", "SELECT 1")


def test_an_unreachable_database_stops_every_read(su, worker_url):
    acct = DayAccount(LIMITS, store_for("postgresql://hub_worker@127.0.0.1:1/none?connect_timeout=2"))
    assert acct.load() is False
    fake = FakeBigQuery()
    with pytest.raises(DayAccountUnavailable):
        runner(fake, acct, "facts").query("people", "SELECT 1")
    assert fake.calls == []


def test_check_prints_the_day_and_writes_nothing(su, worker_url, example_dir: Path, capsys):
    detail = {
        "day": datetime.now(UTC).astimezone(IST).date().isoformat(),
        "zone": "IST",
        "facts": {"used_bytes": 2_500_000_000, "limit_bytes": 1, "spent": False},
        "transcripts": {"used_bytes": 40_000_000, "limit_bytes": 1, "spent": False},
    }
    su.execute(
        "insert into private.sync_state (lane, source, detail) values ('facts', 'bq_day', %s)",
        [Jsonb(detail)],
    )
    before = su.execute("select updated_at from private.sync_state where source = 'bq_day'").fetchone()[0]
    env = {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_LOG_SALT": "a-test-salt-of-enough-length",
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": worker_url,
        "HUB_BQ_PROJECT": "test-project",
        "HUB_BQ_TRANSCRIPT_TABLE": "test-project.dataset.table",
    }
    assert cli.main(["--check"], env) == 0
    out = capsys.readouterr().out
    assert "facts 2.500 GB of 110.000 GB (HUB_BQ_DAY_MAX_BYTES)" in out
    assert "transcripts 0.040 GB of 40.000 GB (HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES)" in out
    after = su.execute("select updated_at from private.sync_state where source = 'bq_day'").fetchone()[0]
    assert after == before
