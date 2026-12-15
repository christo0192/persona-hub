"""Reading the archive back: the proof and fetch queries pass the read-only guard, carry typed
parameters, read one day partition by a scalar time range, fetch exactly the (lead, digest) a
record points to, split a read refused for size, count against the day account's `archive`
allowance only and leave half of it when proving; and the archive settings and their `--check`
line. A fake BigQuery client; no
network. Every name and value is invented."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from fakes.fake_bigquery import FakeBigQuery

from hub_worker.archive.reader import FETCH_SQL, PROOF_SQL, ArchiveReader, build_archive_reader, by_halves
from hub_worker.config import ConfigError
from hub_worker.retention.settings import ArchiveSettings, archive_check_line, load_archive_settings
from hub_worker.sources.bq_day import ARCHIVE, DayAccount, describe
from hub_worker.sources.bq_runner import (
    BigQueryRunner,
    BytesCapExceeded,
    PollReserveRefusal,
    TotalBytesCapExceeded,
    check_read_only,
)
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


def test_both_queries_are_read_only_and_read_one_day_partition():
    for sql in (PROOF_SQL, FETCH_SQL):
        text = sql.format(table=TABLE)
        assert check_read_only(text) == text
        assert "WHERE archived_at >= @day_start AND archived_at < @day_end" in text
        assert "lead_id IN UNNEST(@ids)" in text and "DATE(" not in text and "@days" not in text
    assert "TO_HEX(SHA256(doc_json)) AS stored_digest" in PROOF_SQL
    assert "doc_json" in FETCH_SQL and "*" not in FETCH_SQL  # the typed columns are never read back
    assert "CONCAT(lead_id, ':', content_digest) IN UNNEST(@keys)" in FETCH_SQL and "QUALIFY" not in FETCH_SQL


def test_the_proof_query_returns_both_digests_per_snapshot_row():
    rows = [
        {"lead_id": "T-AR-0001", "content_digest": "a" * 64, "stored_digest": "a" * 64},
        {"lead_id": "T-AR-0001", "content_digest": "b" * 64, "stored_digest": "c" * 64},
        {"lead_id": "T-AR-0002", "content_digest": "d" * 64, "stored_digest": "d" * 64},
    ]
    fake = FakeBigQuery(respond=lambda sql, p: rows, dry_bytes=12_000_000)
    got = reader(fake).proofs(["T-AR-0002", "T-AR-0001", "T-AR-0001"], D2)
    assert [p.intact for p in got["T-AR-0001"]] == [True, False] and got["T-AR-0002"][0].intact
    dry, run = fake.calls
    assert dry.kind == "dry" and run.kind == "run" and f"`{TABLE}`" in run.sql
    assert run.params == {
        "day_start": datetime(2026, 11, 5, tzinfo=UTC), "day_end": datetime(2026, 11, 6, tzinfo=UTC),
        "ids": ["T-AR-0001", "T-AR-0002"],
    }  # one UTC day as a scalar range; ids sorted, distinct
    assert run.maximum_bytes_billed == 2 * GB


def test_parameters_are_typed_scalars_and_arrays():
    from hub_worker.archive.reader import _params

    start, end, ids, keys = _params(D1, ["T-AR-0001"], ["T-AR-0001:" + "a" * 64])
    assert [(p.name, p.type, p.array) for p in (start, end, ids, keys)] == [
        ("day_start", "TIMESTAMP", False), ("day_end", "TIMESTAMP", False), ("ids", "STRING", True),
        ("keys", "STRING", True),
    ]  # fmt: skip
    assert end.value - start.value == timedelta(days=1) and start.value.tzinfo is UTC


def test_the_fetch_gives_exactly_the_row_each_record_points_to():
    at = datetime(2026, 11, 5, 1, 0, tzinfo=UTC)

    def row(lead: str, digest: str, snap: str) -> dict:
        return {"lead_id": lead, "archived_at": at, "snapshot_id": snap, "schema_version": 1,
                "content_digest": digest, "doc_json": f'{{"lead_id":"{lead}"}}'}  # fmt: skip

    # the warehouse answers the pairs asked for; a later row of another digest is never taken
    fake = FakeBigQuery(respond=lambda sql, p: [row("T-AR-0001", "f" * 64, "e" * 64),
                                                row("T-AR-0001", "f" * 64, "d" * 64),
                                                row("T-AR-0002", "9" * 64, "c" * 64)])  # fmt: skip
    got = reader(fake).fetch({"T-AR-0001": "f" * 64, "T-AR-0002": "a" * 64, "T-AR-0009": "b" * 64}, D2)
    assert set(got) == {"T-AR-0001"} and got["T-AR-0001"].snapshot_id == "d" * 64  # duplicates: one
    assert fake.runs()[0].params["keys"] == ["T-AR-0001:" + "f" * 64, "T-AR-0002:" + "a" * 64,
                                             "T-AR-0009:" + "b" * 64]  # fmt: skip


def test_reads_count_only_against_the_archive_allowance_and_proofs_leave_half_of_it():
    acct = account(archive_limit=100_000_000)
    fake = FakeBigQuery(dry_bytes=30_000_000)
    r = reader(fake, acct)
    r.proofs(["T-AR-0001"], D1)  # 30 of 100 used: 70 left, half is 50
    snap = acct.snapshot()
    assert snap.used[ARCHIVE] == 30_000_000 and snap.used["facts"] == snap.used["transcripts"] == 0
    with pytest.raises(PollReserveRefusal):
        r.proofs(["T-AR-0001"], D1)  # would leave 40, under the half kept for restores
    assert not acct.snapshot().spent[ARCHIVE]  # the restores still have their half
    r.fetch({"T-AR-0001": "a" * 64}, D1)
    r.fetch({"T-AR-0001": "a" * 64}, D1)  # restores may use it: 90 of 100
    with pytest.raises(TotalBytesCapExceeded):
        r.fetch({"T-AR-0001": "a" * 64}, D1)  # would pass the archive allowance
    assert "archive 0.090 GB of 0.100 GB (HUB_BQ_DAY_ARCHIVE_MAX_BYTES) SPENT" in describe(acct.snapshot())


def test_a_read_refused_for_size_is_split_down_to_single_leads():
    asked: list[list[str]] = []

    def read(ids: list[str]) -> dict[str, int]:
        asked.append(ids)
        if len(ids) > 2 or "T-AR-BIG" in ids:
            raise BytesCapExceeded("too big (invented)")
        return {i: 1 for i in ids}

    got, refused = by_halves(read, ["T-AR-0001", "T-AR-0002", "T-AR-BIG", "T-AR-0004", "T-AR-0005"])
    assert set(got) == {"T-AR-0001", "T-AR-0002", "T-AR-0004", "T-AR-0005"} and refused == ["T-AR-BIG"]
    assert asked[0] == ["T-AR-0001", "T-AR-0002", "T-AR-BIG", "T-AR-0004", "T-AR-0005"]
    assert by_halves(read, []) == ({}, [])
    with pytest.raises(RuntimeError):
        by_halves(lambda ids: (_ for _ in ()).throw(RuntimeError("other")), ["T-AR-0001", "T-AR-0002"])


def test_bad_arguments_and_runners_are_refused():
    fake = FakeBigQuery()
    r = reader(fake)
    for ids in ([], [f"T-{i}" for i in range(1001)]):
        with pytest.raises(ValueError):
            r.proofs(ids, D1)
    with pytest.raises(ValueError):
        r.proofs(["T-AR-0001"], datetime(2026, 11, 2, tzinfo=UTC))  # a datetime is not a day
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
