"""Reading the archive back: the proof and fetch queries pass the read-only guard, carry typed
parameters, always name the day partitions, count against the day account's `archive`
allowance only; and the archive settings and their `--check` line. A fake BigQuery client; no
network. Every name and value is invented."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from fakes.fake_bigquery import FakeBigQuery

from hub_worker.archive.reader import FETCH_SQL, PROOF_SQL, ArchiveReader, build_archive_reader
from hub_worker.config import ConfigError
from hub_worker.retention.settings import ArchiveSettings, archive_check_line, load_archive_settings
from hub_worker.sources.bq_day import ARCHIVE, DayAccount, describe
from hub_worker.sources.bq_runner import BigQueryRunner, TotalBytesCapExceeded, check_read_only
from hub_worker.workdays import IST

TABLE = "p-proj1.arch.snap_v1"
GB = 1_000_000_000
D1, D2 = date(2026, 11, 2), date(2026, 11, 5)


def account(archive_limit: int = 5 * GB) -> DayAccount:
    clock = lambda: datetime(2026, 11, 10, 6, 0, tzinfo=UTC)  # noqa: E731
    return DayAccount({"facts": 10 * GB, "transcripts": 10 * GB, ARCHIVE: archive_limit}, None, clock=clock)


def reader(fake: FakeBigQuery, acct: DayAccount | None = None, per_query: int = 2 * GB) -> ArchiveReader:
    acct = acct or account()
    runner = BigQueryRunner(
        fake, "US", per_query, acct.limit(ARCHIVE), day_zone=IST, account=acct, kind=ARCHIVE
    )
    return ArchiveReader(runner, TABLE)


def test_both_queries_are_read_only_and_always_name_the_day_partitions():
    for sql in (PROOF_SQL, FETCH_SQL):
        text = sql.format(table=TABLE)
        assert check_read_only(text) == text
        assert "WHERE DATE(archived_at) IN UNNEST(@days)" in text and "lead_id IN UNNEST(@ids)" in text
    assert "TO_HEX(SHA256(doc_json)) AS stored_digest" in PROOF_SQL
    assert "doc_json" in FETCH_SQL and "*" not in FETCH_SQL  # the typed columns are never read back


def test_the_proof_query_returns_both_digests_per_snapshot_row():
    rows = [
        {"lead_id": "T-AR-0001", "content_digest": "a" * 64, "stored_digest": "a" * 64},
        {"lead_id": "T-AR-0001", "content_digest": "b" * 64, "stored_digest": "c" * 64},
        {"lead_id": "T-AR-0002", "content_digest": "d" * 64, "stored_digest": "d" * 64},
    ]
    fake = FakeBigQuery(respond=lambda sql, p: rows, dry_bytes=12_000_000)
    got = reader(fake).proofs(["T-AR-0002", "T-AR-0001", "T-AR-0001"], [D2, D1])
    assert [p.intact for p in got["T-AR-0001"]] == [True, False] and got["T-AR-0002"][0].intact
    dry, run = fake.calls
    assert dry.kind == "dry" and run.kind == "run" and f"`{TABLE}`" in run.sql
    assert run.params == {"days": [D1, D2], "ids": ["T-AR-0001", "T-AR-0002"]}  # sorted, distinct
    assert run.maximum_bytes_billed == 2 * GB


def test_parameters_are_typed_arrays():
    fake = FakeBigQuery()
    r = reader(fake)
    r.fetch(["T-AR-0001"], [D1])
    # the runner hands the client Param objects; the fake keeps their values, the runner's guard the types
    from hub_worker.archive.reader import _params

    days, ids = _params(["T-AR-0001"], [D1])
    assert (days.type, days.array, ids.type, ids.array) == ("DATE", True, "STRING", True)


def test_the_fetch_query_gives_the_latest_row_of_each_lead():
    at = datetime(2026, 11, 5, 1, 0, tzinfo=UTC)
    fake = FakeBigQuery(respond=lambda sql, p: [{
        "lead_id": "T-AR-0001", "archived_at": at, "snapshot_id": "e" * 64, "schema_version": 1,
        "content_digest": "f" * 64, "doc_json": '{"lead_id":"T-AR-0001"}',
    }])  # fmt: skip
    got = reader(fake).fetch(["T-AR-0001", "T-AR-0009"], [D2])
    assert set(got) == {"T-AR-0001"} and got["T-AR-0001"].doc_json == '{"lead_id":"T-AR-0001"}'
    assert "QUALIFY ROW_NUMBER()" in fake.runs()[0].sql


def test_reads_count_only_against_the_archive_allowance():
    acct = account(archive_limit=30_000_000)
    fake = FakeBigQuery(dry_bytes=20_000_000)
    r = reader(fake, acct)
    r.proofs(["T-AR-0001"], [D1])
    snap = acct.snapshot()
    assert snap.used[ARCHIVE] == 20_000_000 and snap.used["facts"] == snap.used["transcripts"] == 0
    with pytest.raises(TotalBytesCapExceeded):
        r.proofs(["T-AR-0001"], [D1])  # would pass the archive allowance
    assert "archive 0.020 GB of 0.030 GB (HUB_BQ_DAY_ARCHIVE_MAX_BYTES) SPENT" in describe(acct.snapshot())


def test_bad_arguments_and_runners_are_refused():
    fake = FakeBigQuery()
    r = reader(fake)
    for ids, days in (([], [D1]), (["T-AR-0001"], []), ([f"T-{i}" for i in range(1001)], [D1])):
        with pytest.raises(ValueError):
            r.proofs(ids, days)
    with pytest.raises(ValueError):
        r.proofs(["T-AR-0001"], [datetime(2026, 11, 2, tzinfo=UTC)])  # a datetime is not a day
    assert fake.calls == []
    with pytest.raises(ValueError, match="archive allowance"):
        ArchiveReader(BigQueryRunner(fake, "US", GB, GB), TABLE)  # a facts runner
    with pytest.raises(ConfigError):
        ArchiveReader(reader(fake).runner, "not a table")


def test_build_archive_reader_needs_the_archive_allowance():
    env = {"HUB_BQ_PROJECT": "p-proj1"}
    r = build_archive_reader(TABLE, 2 * GB, env, account())
    assert (
        r.runner.kind == ARCHIVE and r.runner.max_bytes_per_query == 2 * GB and r.runner.cap_bytes() == 5 * GB
    )
    plain = DayAccount({"facts": GB, "transcripts": GB}, None)
    with pytest.raises(ConfigError):
        build_archive_reader(TABLE, GB, env, plain)


# ------------------------------------------------------------------ settings
def test_archive_settings_defaults_bounds_and_check_line(tmp_path):
    s = load_archive_settings({})
    assert s == ArchiveSettings()
    assert (s.mode, s.batch, s.night_max, s.sweep_days, s.minutes) == ("off", 200, 5000, 7, 20)
    assert (s.day_max_bytes, s.query_max_bytes) == (5 * GB, 2 * GB)
    key = tmp_path / "key.json"
    key.write_text("{}", encoding="utf-8")
    on = load_archive_settings({"HUB_ARCHIVE_MODE": "ON", "HUB_BQ_ARCHIVE_CREDENTIALS": str(key),
                                "HUB_ARCHIVE_BATCH": "100", "HUB_ARCHIVE_NIGHT_MAX": "0",
                                "HUB_ARCHIVE_SWEEP_DAYS": "1", "HUB_ARCHIVE_MINUTES": "120"})  # fmt: skip
    assert on.on and on.credentials_path == key and on.batch == 100 and on.night_max == 0
    assert (on.sweep_days, on.minutes) == (1, 120)
    for bad in (
        {"HUB_ARCHIVE_MODE": "maybe"},
        {"HUB_ARCHIVE_BATCH": "99"},
        {"HUB_ARCHIVE_NIGHT_MAX": "20001"},
        {"HUB_ARCHIVE_SWEEP_DAYS": "0"},
        {"HUB_ARCHIVE_SWEEP_DAYS": "32"},
        {"HUB_ARCHIVE_MINUTES": "121"},
        {"HUB_BQ_ARCHIVE_CREDENTIALS": str(tmp_path / "missing.json")},
        {"HUB_BQ_DAY_ARCHIVE_MAX_BYTES": "99999999"},
        {"HUB_BQ_ARCHIVE_QUERY_MAX_BYTES": "3000000000", "HUB_BQ_DAY_ARCHIVE_MAX_BYTES": "2000000000"},
    ):
        with pytest.raises(ConfigError):
            load_archive_settings(bad, check_all=True)
        if "HUB_ARCHIVE_MODE" not in bad:  # off: nothing else is read, so nothing can stop the worker
            assert load_archive_settings(bad) == ArchiveSettings()
            with pytest.raises(ConfigError):
                load_archive_settings({**bad, "HUB_ARCHIVE_MODE": "dry_run"})
    assert archive_check_line(on, True).startswith("archive: configured (mode on, batch 100")
    off_line = archive_check_line(s, True)
    assert off_line.startswith("archive: not configured (no HUB_BQ_ARCHIVE_CREDENTIALS; mode off")
    assert "no archive object in sources.json" in archive_check_line(on, False)
