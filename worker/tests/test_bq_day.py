"""The long-running worker's BigQuery day account (sources.bq_day): both allowances counted for
every read, the IST day, persistence across a restart, fail closed, the transcript source on the
guarded runner, each caller when an allowance is spent, the /healthz warnings, `--check` and
`--poll-dry-run`. A fake client and a fake store; no network, no BigQuery library, no database.
Every name and figure is invented."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_bigquery import FakeBigQuery

from hub_worker.health import bq_day_conditions, evaluate
from hub_worker.sources.bigquery import BigQueryTranscriptSource
from hub_worker.sources.bq_day import (
    DayAccount,
    DaySnapshot,
    StoredDay,
    describe,
    parse_detail,
)
from hub_worker.sources.bq_runner import (
    BigQueryRunner,
    DayAccountUnavailable,
    PollReserveRefusal,
    SourceTransientError,
    TotalBytesCapExceeded,
    stats_summary,
)
from hub_worker.sources.settings import BigQuerySettings, load_bigquery_settings, load_day_limits
from hub_worker.sources.transcripts import TranscriptKey
from hub_worker.workdays import IST

GB = 1_000_000_000
# 10:00 IST on 3 March 2026
MORNING = datetime(2026, 3, 3, 4, 30, tzinfo=UTC)


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


class Store:
    """A fake store: what was saved, and switches to make loading or saving fail."""

    def __init__(self, stored: StoredDay | None = None) -> None:
        self.stored = stored
        self.saved: list[dict[str, Any]] = []
        self.fail_load = False
        self.fail_save = False
        self.loads = 0

    def load(self) -> StoredDay | None:
        self.loads += 1
        if self.fail_load:
            raise ConnectionError("database down")
        return self.stored

    def save(self, snapshot: DaySnapshot) -> None:
        if self.fail_save:
            raise ConnectionError("database down")
        detail = snapshot.detail()
        self.saved.append(detail)
        self.stored = parse_detail(detail)


def account(store: Store | None = None, clock: Clock | None = None, facts: int = 10 * GB,
            transcripts: int = 4 * GB) -> DayAccount:  # fmt: skip
    a = DayAccount(
        {"facts": facts, "transcripts": transcripts}, store, zone=IST, clock=clock or Clock(MORNING)
    )
    return a


def runner(fake: FakeBigQuery, acct: DayAccount, kind: str, per_query: int = 2 * GB) -> BigQueryRunner:
    return BigQueryRunner(fake, "US", per_query, 999 * GB, day_zone=IST, account=acct, kind=kind)


# ------------------------------------------------------------------ counting


def test_every_read_counts_against_its_own_allowance_of_one_account() -> None:
    store = Store()
    acct = account(store)
    facts = runner(FakeBigQuery(dry_bytes=3 * GB), acct, "facts", per_query=5 * GB)
    fake_t = FakeBigQuery(dry_bytes=1 * GB)
    transcripts = runner(fake_t, acct, "transcripts")
    facts.query("people", "SELECT 1")
    facts.query("leads", "SELECT 1")
    transcripts.query("transcript_detect", "SELECT 1")
    snap = acct.snapshot()
    assert snap.used == {"facts": 6 * GB, "transcripts": 1 * GB}
    assert facts.day_used_bytes() == 6 * GB and transcripts.day_used_bytes() == 1 * GB
    assert store.saved[-1]["facts"]["used_bytes"] == 6 * GB  # saved after every query that used bytes
    assert len(store.saved) == 3
    assert fake_t.runs()[0].maximum_bytes_billed == 2 * GB  # the per-query cap still applies


def test_one_kind_used_up_leaves_the_other_running() -> None:
    acct = account(facts=5 * GB, transcripts=4 * GB)
    facts = runner(FakeBigQuery(dry_bytes=3 * GB), acct, "facts", per_query=5 * GB)
    transcripts = runner(FakeBigQuery(dry_bytes=1 * GB), acct, "transcripts")
    facts.query("people", "SELECT 1")
    with pytest.raises(TotalBytesCapExceeded) as e:
        facts.query("leads", "SELECT 1")  # 3 used + 3 would pass 5
    assert "HUB_BQ_DAY_MAX_BYTES" in str(e.value) and "2026-03-04" in str(e.value)
    assert e.value.resets_at == datetime(2026, 3, 4, tzinfo=IST)
    transcripts.query("transcript_detect", "SELECT 1")
    snap = acct.snapshot()
    assert snap.spent == {"facts": True, "transcripts": False}
    assert snap.used == {"facts": 3 * GB, "transcripts": 1 * GB}


def test_a_spent_kind_refuses_everything_after_without_a_dry_run() -> None:
    acct = account(transcripts=4 * GB)
    fake = FakeBigQuery(dry_bytes=3 * GB)
    r = runner(fake, acct, "transcripts", per_query=5 * GB)
    r.query("transcript_detect", "SELECT 1")
    with pytest.raises(TotalBytesCapExceeded):
        r.query("transcript_detect", "SELECT 1")  # 3 + 3 would pass 4
    fake.dry_bytes = 1  # even a tiny read is refused now, and no dry run is made
    before = len(fake.calls)
    with pytest.raises(TotalBytesCapExceeded) as e:
        r.query("transcript_text", "SELECT 1")
    assert len(fake.calls) == before
    assert "HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES" in str(e.value)
    assert [s.refused for s in r.take_stats()][-2:] == ["would pass the total cap", "total cap reached"]


def test_a_calls_refresh_never_reads_into_the_facts_runs_reserve(caplog) -> None:
    acct = account(facts=10 * GB)
    fake = FakeBigQuery(dry_bytes=2 * GB)
    r = runner(fake, acct, "facts", per_query=5 * GB)
    r.query("calls_refresh", "SELECT 1", keep=7 * GB)  # 0 + 2 leaves 8 above a reserve of 7
    assert acct.room("facts", keep=7 * GB) == GB
    with caplog.at_level(logging.WARNING), pytest.raises(PollReserveRefusal) as e:
        r.query("calls_refresh", "SELECT 1", keep=7 * GB)  # 2 + 2 would leave 6 of a reserve of 7
    assert "calls refresh" in str(e.value) and "HUB_CALLS_REFRESH_RUN_RESERVE_BYTES" in str(e.value)
    assert "facts runs go on" in caplog.text
    assert acct.snapshot().spent["facts"] is False  # refused, not spent: the fixed runs go on
    r.query("calls", "SELECT 1")  # a fixed run's read, keep 0
    assert acct.used("facts") == 4 * GB
    # calls refreshes stay stopped for the day once refused
    with pytest.raises(PollReserveRefusal):
        r.query("calls_refresh", "SELECT 1", keep=GB)


def test_billed_bytes_count_and_a_failed_run_counts_nothing() -> None:
    acct = account()
    fake = FakeBigQuery(dry_bytes=100, billed=10_485_760)  # BigQuery bills at least 10 MB
    r = runner(fake, acct, "transcripts")
    r.query("transcript_text", "SELECT 1")
    assert acct.used("transcripts") == 10_485_760
    fake.fail_run = ConnectionError("reset")
    with pytest.raises(SourceTransientError):
        r.query("transcript_text", "SELECT 1")
    assert acct.used("transcripts") == 10_485_760
    assert acct._reserved["transcripts"] == 0  # the failed query's hold was dropped


def test_running_queries_hold_their_bytes_so_two_threads_cannot_both_pass() -> None:
    acct = account(transcripts=4 * GB)
    acct.begin("transcripts", "a")
    acct.admit("transcripts", "a", 3 * GB, reserve=True)  # a query of 3 GB is running
    with pytest.raises(TotalBytesCapExceeded) as e:
        acct.admit("transcripts", "b", 2 * GB, reserve=True)  # 0 used + 3 held + 2 > 4
    assert "held by running queries" in str(e.value)
    acct.settle("transcripts", 3 * GB, 3 * GB)
    assert acct.used("transcripts") == 3 * GB and acct._reserved["transcripts"] == 0


def test_the_runner_on_the_account_reports_the_days_figures_and_one_shots_leave_it() -> None:
    acct = account()
    r = runner(FakeBigQuery(dry_bytes=GB), acct, "facts")
    r.query("people", "SELECT 1")
    s = stats_summary(r.take_stats(), r)
    assert s["day_used_bytes"] == GB and s["day_cap_bytes"] == 10 * GB
    r.use_process_cap(20 * GB)  # what --backfill-facts and pull-leads do
    assert r.account is None and r.day_zone is None
    r.query("people", "SELECT 1")
    assert acct.used("facts") == GB  # the one-shot's bytes are its own
    assert stats_summary([], r)["process_used_bytes"] == GB


# ------------------------------------------------------------------ the IST day


def test_the_day_rolls_over_at_midnight_ist_not_utc() -> None:
    clock = Clock(datetime(2026, 3, 3, 18, 29, tzinfo=UTC))  # 23:59 IST
    acct = account(clock=clock, transcripts=4 * GB)
    r = runner(FakeBigQuery(dry_bytes=3 * GB), acct, "transcripts", per_query=5 * GB)
    r.query("transcript_detect", "SELECT 1")
    with pytest.raises(TotalBytesCapExceeded):
        r.query("transcript_detect", "SELECT 1")
    clock.at = datetime(2026, 3, 3, 18, 30, tzinfo=UTC)  # 00:00 IST on 4 March
    snap = acct.snapshot()
    assert snap.day == date(2026, 3, 4) and snap.used["transcripts"] == 0 and not snap.spent["transcripts"]
    r.query("transcript_detect", "SELECT 1")
    clock.at = datetime(2026, 3, 4, 18, 29, tzinfo=UTC)  # still 4 March in IST, a new UTC day before
    assert acct.used("transcripts") == 3 * GB


# ------------------------------------------------------------------ restart


def test_a_restart_the_same_day_continues_the_count() -> None:
    store = Store()
    first = account(store, transcripts=4 * GB)
    first.load()
    r = runner(FakeBigQuery(dry_bytes=3 * GB), first, "transcripts", per_query=5 * GB)
    r.query("transcript_detect", "SELECT 1")
    # the process dies; a new one starts the same day
    second = account(store, Clock(MORNING + timedelta(hours=2)), transcripts=4 * GB)
    assert second.load()
    assert second.used("transcripts") == 3 * GB
    fake = FakeBigQuery(dry_bytes=3 * GB)
    with pytest.raises(TotalBytesCapExceeded):
        runner(fake, second, "transcripts", per_query=5 * GB).query("transcript_detect", "SELECT 1")
    assert fake.runs() == []


def test_a_spent_day_stays_spent_after_a_restart() -> None:
    store = Store(
        StoredDay(date(2026, 3, 3), {"facts": 0, "transcripts": 1}, {"facts": False, "transcripts": True})
    )
    acct = account(store)
    fake = FakeBigQuery()
    with pytest.raises(TotalBytesCapExceeded):
        runner(fake, acct, "transcripts").query("transcript_detect", "SELECT 1")
    assert fake.calls == []


def test_a_restart_on_a_new_day_starts_at_zero() -> None:
    store = Store(StoredDay(date(2026, 3, 2), {"facts": 9 * GB, "transcripts": 4 * GB},
                            {"facts": True, "transcripts": True}))  # fmt: skip
    acct = account(store)
    assert acct.load()
    snap = acct.snapshot()
    assert snap.used == {"facts": 0, "transcripts": 0} and not any(snap.spent.values())
    runner(FakeBigQuery(dry_bytes=GB), acct, "facts").query("people", "SELECT 1")
    assert store.saved[-1]["day"] == "2026-03-03" and store.saved[-1]["facts"]["used_bytes"] == GB


def test_the_first_read_loads_the_day_when_start_did_not() -> None:
    store = Store(StoredDay(date(2026, 3, 3), {"facts": 0, "transcripts": 2 * GB},
                            {"facts": False, "transcripts": False}))  # fmt: skip
    acct = account(store)
    runner(FakeBigQuery(dry_bytes=GB), acct, "transcripts").query("transcript_detect", "SELECT 1")
    assert store.loads == 1 and acct.used("transcripts") == 3 * GB


def test_the_stored_form_and_a_row_that_cannot_be_read() -> None:
    acct = account()
    detail = acct.snapshot().detail()
    assert detail["day"] == "2026-03-03" and detail["zone"] == "IST"
    assert detail["transcripts"] == {"used_bytes": 0, "limit_bytes": 4 * GB, "spent": False}
    assert parse_detail({}) is None
    back = parse_detail(detail)
    assert back is not None and back.day == date(2026, 3, 3)
    for bad in ({"day": "yesterday"}, {"day": "2026-03-03", "facts": {"used_bytes": "many"}},
                {"day": "2026-03-03", "transcripts": {"used_bytes": -1}}):  # fmt: skip
        with pytest.raises(ValueError):
            parse_detail(bad)


# ------------------------------------------------------------------ fail closed


def test_an_unreadable_day_stops_every_read_until_it_can_be_read() -> None:
    store = Store()
    store.fail_load = True
    acct = account(store)
    assert acct.load() is False
    fake = FakeBigQuery()
    with pytest.raises(DayAccountUnavailable):
        runner(fake, acct, "facts").query("people", "SELECT 1")
    assert fake.calls == [] and store.saved == []  # never saved over the stored day
    snap = acct.snapshot()
    assert snap.stopped and bq_day_conditions(snap)[0] == ["bq_day_unsaved"]
    store.fail_load = False
    runner(fake, acct, "facts").query("people", "SELECT 1")
    assert len(fake.runs()) == 1 and not acct.snapshot().stopped


def test_a_failed_save_stops_the_next_read_until_a_save_succeeds() -> None:
    store = Store()
    acct = account(store)
    fake = FakeBigQuery(dry_bytes=GB)
    r = runner(fake, acct, "transcripts")
    store.fail_save = True
    r.query("transcript_detect", "SELECT 1")  # ran and counted in memory; the save failed
    assert acct.snapshot().unsaved and acct.used("transcripts") == GB
    before = len(fake.calls)
    with pytest.raises(DayAccountUnavailable):
        r.query("transcript_detect", "SELECT 1")
    assert len(fake.calls) == before  # nothing reached BigQuery uncounted
    store.fail_save = False
    r.query("transcript_detect", "SELECT 1")  # the retried save succeeds first, then the read runs
    assert store.saved[-1]["transcripts"]["used_bytes"] == 2 * GB and not acct.snapshot().unsaved


# ------------------------------------------------------------------ the transcript source


def bq_settings(**over: Any) -> BigQuerySettings:
    base: dict[str, Any] = dict(
        project="test-project-1",
        transcript_table="test-project-1.some_dataset.some_table",
        credentials_path=None,
        location="US",
        max_bytes_billed=GB,
    )
    base.update(over)
    return BigQuerySettings(**base)


def test_the_transcript_source_reads_through_the_guarded_runner() -> None:
    now = datetime(2026, 3, 3, 5, 0, tzinfo=UTC)

    def respond(sql: str, p: dict[str, Any]) -> list[dict[str, Any]]:
        if "transcript_text" in sql:
            return [
                {"call_id": "c1", "transcript_id": "t1", "hubspot_id": "900001", "transcript_text": "hello"}
            ]
        return [{"call_id": "c1", "transcript_id": "t1", "hubspot_id": "900001", "status": "completed",
                 "processing_timestamp": now, "hubspot_call_datetime": now}]  # fmt: skip

    fake = FakeBigQuery(respond=respond, dry_bytes=1000, billed=10_485_760)
    acct = account()
    r = BigQueryRunner(
        fake, "US", GB, 4 * GB, day_zone=IST, account=acct, kind="transcripts", keep_stats=False
    )
    source = BigQueryTranscriptSource(bq_settings(), runner=r)
    rows = source.detect(call_window_start=now - timedelta(hours=48), processed_after=None)
    assert [(x.call_id, x.source_call_at) for x in rows] == [("c1", now)]
    texts = source.fetch_text(
        [TranscriptKey("c1", "t1", "900001", now)], call_window_start=now - timedelta(days=1)
    )
    assert texts[("c1", "t1")].text == "hello"
    assert [c.kind for c in fake.calls] == ["dry", "run", "dry", "run"]
    assert {c.maximum_bytes_billed for c in fake.runs()} == {GB}
    assert fake.runs()[1].params["hubspot_ids"] == ["900001"]
    assert acct.used("transcripts") == 2 * 10_485_760 and r.stats == []  # counted; no stats kept
    assert fake.tables() == {"test-project-1.some_dataset.some_table"}


def test_the_transcript_source_alone_counts_per_process() -> None:
    fake = FakeBigQuery(dry_bytes=3 * GB)
    source = BigQueryTranscriptSource(bq_settings(max_bytes_billed=5 * GB, max_bytes_total=5 * GB), fake)
    source.detect(call_window_start=MORNING, processed_after=None)
    with pytest.raises(TotalBytesCapExceeded):
        source.detect(call_window_start=MORNING, processed_after=None)
    assert source.runner.account is None and source.runner.day_zone is None


def test_the_settings_and_their_defaults() -> None:
    from hub_worker.config import ConfigError
    from hub_worker.sources.settings import TRANSCRIPT_DAY_MAX_BYTES_DEFAULT

    assert load_day_limits({}) == {"facts": 110 * GB, "transcripts": 40 * GB}
    assert TRANSCRIPT_DAY_MAX_BYTES_DEFAULT == 40 * GB
    assert load_day_limits({"HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES": "15000000000"})["transcripts"] == 15 * GB
    for bad in ("0", "600000000000", "lots"):
        with pytest.raises(ConfigError, match="HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES"):
            load_day_limits({"HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES": bad})
    env = {"HUB_BQ_PROJECT": "test-project-1", "HUB_BQ_TRANSCRIPT_TABLE": "test-project-1.d.t"}
    s = load_bigquery_settings(env)
    assert (s.max_bytes_day, s.max_bytes_total) == (40 * GB, 20 * GB)
    # the default by the code's own numbers: 168 polls a day at a tenth of the 1 GB per-query cap,
    # the same again for text fetches, a few GB for the sweep and audit, well under the uncapped day
    polls = (22 - 8) * 3600 // 300
    assert polls == 168
    assert 2 * polls * 0.1 * GB < TRANSCRIPT_DAY_MAX_BYTES_DEFAULT < polls * GB


def test_the_worker_builds_both_sources_on_one_account(example_dir: Path) -> None:
    import hub_worker.__main__ as cli
    from hub_worker.config import load_settings

    env = {"HUB_PRIVATE_DIR": str(example_dir), "HUB_BQ_PROJECT": "test-project-1",
           "HUB_BQ_TRANSCRIPT_TABLE": "test-project-1.d.t", "HUB_DATABASE_URL": "postgresql://u@127.0.0.1:1/none",
           "HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES": "12000000000"}  # fmt: skip
    sources = cli.default_sources(load_settings(env), env)
    acct = sources.bq_day
    assert acct is not None and acct.limit("transcripts") == 12 * GB and acct.limit("facts") == 110 * GB
    assert sources.transcripts.runner.account is acct and sources.transcripts.runner.kind == "transcripts"
    if sources.facts is not None:  # the example private directory holds sources.json
        assert sources.facts.runner.account is acct and sources.facts.runner.kind == "facts"


# ------------------------------------------------------------------ /healthz


def snap(facts: float, transcripts: float, **over: Any) -> DaySnapshot:
    used = {"facts": int(facts * 100 * GB), "transcripts": int(transcripts * 40 * GB)}
    limits = {"facts": 100 * GB, "transcripts": 40 * GB}
    base: dict[str, Any] = dict(day=date(2026, 3, 3), used=used, limits=limits,
                                spent={k: used[k] >= limits[k] for k in used})  # fmt: skip
    base.update(over)
    return DaySnapshot(**base)


@pytest.mark.parametrize(
    ("s", "expected"),
    [
        (snap(0.0, 0.0), []),
        (snap(0.799, 0.5), []),
        (snap(0.8, 0.1), ["bq_day_high"]),  # at 80% of either allowance
        (snap(0.1, 0.8), ["bq_day_high"]),
        (snap(1.0, 0.1), ["bq_day_spent"]),  # used up: spent, not also high
        (snap(0.5, 0.2, spent={"facts": False, "transcripts": True}), ["bq_day_spent"]),  # a refusal
        (snap(1.0, 0.85), ["bq_day_spent", "bq_day_high"]),
        (snap(0.1, 0.1, unsaved=True), ["bq_day_unsaved"]),
        (snap(0.1, 0.1, loaded=False), ["bq_day_unsaved"]),
    ],
)
def test_healthz_warns_about_the_day_and_never_fails(s: DaySnapshot, expected: list[str]) -> None:
    code, body = evaluate({"poller": 1000.0}, 1060.0, 120.0, None, None, lambda: s)
    assert code == 200 and body["warnings"] == expected
    assert body["status"] == ("warn" if expected else "ok")
    assert body["bq_day"] == "2026-03-03" and body["bq_facts_limit_gb"] == 100.0
    assert body["bq_transcripts_limit_gb"] == 40.0
    assert body["bq_facts_used_gb"] == round(s.used["facts"] / GB, 3)
    assert body["bq_transcripts_used_gb"] == round(s.used["transcripts"] / GB, 3)
    for value in body.values():
        assert value is None or isinstance(value, (int, float, str, list))


def test_the_day_shows_with_the_other_warnings_and_without_a_monitor_reading() -> None:
    code, body = evaluate({"poller": 1000.0}, 1060.0, 120.0, lambda: None, None, lambda: snap(1.0, 0.0))
    assert code == 200 and body["warnings"] == ["monitor_stale", "bq_day_spent"]
    code, body = evaluate({"poller": 800.0}, 1060.0, 120.0, None, None, lambda: snap(0.9, 0.0))
    assert code == 503 and body["warnings"] == ["bq_day_high"]  # a stale loop fails, as before
    assert evaluate({"poller": 1000.0}, 1060.0, 120.0, None, None, lambda: None) == (200, {"status": "ok"})


def test_the_health_server_serves_the_days_figures() -> None:
    import json
    import urllib.request

    from hub_worker.health import HealthServer

    h = HealthServer("127.0.0.1", 0, lambda: {"poller": 1000.0}, clock=lambda: 1060.0, max_age_s=120.0,
                     bq_day=lambda: snap(0.85, 0.0))  # fmt: skip
    h.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{h.port}/healthz", timeout=5) as r:
            code, body = r.status, json.loads(r.read())
    finally:
        h.stop()
    assert code == 200 and body["warnings"] == ["bq_day_high"] and body["bq_facts_used_gb"] == 85.0


# ------------------------------------------------------------------ --check and --poll-dry-run


def test_check_prints_both_allowances_and_todays_bytes() -> None:
    import hub_worker.__main__ as cli
    from hub_worker.service import Sources
    from hub_worker.sources import InMemoryTranscriptSource

    store = Store(StoredDay(date(2026, 3, 3), {"facts": 2_500_000_000, "transcripts": 40_000_000},
                            {"facts": False, "transcripts": False}))  # fmt: skip
    line, ok = cli.describe_bq_day(Sources(InMemoryTranscriptSource(), bq_day=account(store)))
    assert ok and store.saved == []  # read only
    assert line == (
        "BigQuery day 2026-03-03 (IST): facts 2.500 GB of 10.000 GB (HUB_BQ_DAY_MAX_BYTES); "
        "transcripts 0.040 GB of 4.000 GB (HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES)"
    )
    store.fail_load = True
    line, ok = cli.describe_bq_day(Sources(InMemoryTranscriptSource(), bq_day=account(store)))
    assert not ok and "could not be read" in line
    assert cli.describe_bq_day(Sources(InMemoryTranscriptSource())) == (
        "BigQuery day account: not configured",
        True,
    )
    spent = DaySnapshot(
        date(2026, 3, 3),
        {"facts": 1, "transcripts": 4 * GB},
        {"facts": 10 * GB, "transcripts": 4 * GB},
        {"facts": False, "transcripts": True},
        unsaved=True,
    )
    assert "transcripts 4.000 GB of 4.000 GB (HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES) SPENT" in describe(spent)
    assert describe(spent).endswith("reads STOPPED (the day could not be read or saved)")


def test_poll_dry_run_prints_what_one_poll_would_scan_and_reads_nothing() -> None:
    import hub_worker.__main__ as cli

    env = {"HUB_BQ_PROJECT": "test-project-1", "HUB_BQ_TRANSCRIPT_TABLE": "test-project-1.d.t"}
    fake = FakeBigQuery(dry_bytes=lambda sql: 50_000_000)
    source = BigQueryTranscriptSource(load_bigquery_settings(env), fake)
    lines: list[str] = []
    now = datetime(2026, 3, 3, 5, 0, tzinfo=UTC)
    assert cli.poll_dry_run(env, now=now, out=lines.append, source=source) == 0
    assert [c.kind for c in fake.calls] == ["dry", "dry"]  # dry runs only: nothing read or billed
    assert fake.calls[0].params["call_window_start"] == now - timedelta(hours=48)
    assert fake.calls[1].params["call_window_start"] == now - timedelta(days=60)
    assert "one detect poll (48 hours of partitions) would scan 50,000,000 bytes (0.050 GB)" in lines[0]
    assert "168 polls a day (08:00 to 22:00 IST, every 5 minutes) would scan 8,400,000,000 bytes" in lines[2]
    assert "40,000,000,000 (HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES)" in lines[2]
    fake.fail_dry = ConnectionError("down")
    assert cli.poll_dry_run(env, now=now, out=lines.append, source=source) == 1
    assert cli.poll_dry_run({}, out=lines.append) == 2  # a missing setting


# ------------------------------------------------------------------ the callers, without a database


class _Conn:
    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *a: object) -> None:
        return None


def service(example_dir: Path, monkeypatch: pytest.MonkeyPatch, now: list[float]) -> Any:
    from hub_worker.config import load_settings
    from hub_worker.db import load_db_settings
    from hub_worker.service import Service, Sources
    from hub_worker.sources import InMemoryTranscriptSource

    env = {"HUB_PRIVATE_DIR": str(example_dir), "HUB_MASK_REQUIRE_NER": "false",
           "HUB_DATABASE_URL": "postgresql://u@127.0.0.1:1/none"}  # fmt: skip
    svc = Service(load_settings(env), load_db_settings(env), Sources(InMemoryTranscriptSource()), env=env,
                  clock=lambda: now[0])  # fmt: skip
    monkeypatch.setattr(svc, "connect", lambda: _Conn())
    return svc


def test_the_poll_skips_until_the_next_ist_day_without_failing(example_dir, monkeypatch, caplog) -> None:
    import hub_worker.service as svc_mod

    now = [datetime(2026, 3, 3, 10, 0, tzinfo=UTC).timestamp()]  # 15:30 IST
    svc = service(example_dir, monkeypatch, now)
    calls: list[int] = []
    refusal = TotalBytesCapExceeded("spent", resets_at=datetime(2026, 3, 4, tzinfo=IST))

    def spent_poll(*a: Any, **k: Any) -> None:
        calls.append(1)
        raise refusal

    monkeypatch.setattr(svc_mod.poller, "poll", spent_poll)
    with caplog.at_level("WARNING"):
        for _ in range(5):
            svc.poll(None)  # never raises: not a failed tick
            now[0] += 300
    assert calls == [1]  # one refusal, then the polls skip without asking the source
    assert caplog.text.count("polls skip until 2026-03-04T00:00:00+05:30") == 1
    monkeypatch.setattr(svc_mod.poller, "poll", lambda *a, **k: calls.append(2))
    now[0] = datetime(2026, 3, 3, 18, 30, tzinfo=UTC).timestamp()  # 00:00 IST on 4 March
    svc.poll(None)
    assert calls == [1, 2]


def test_the_poll_and_the_sweep_skip_while_the_account_cannot_be_saved(example_dir, monkeypatch) -> None:
    import hub_worker.service as svc_mod

    now = [datetime(2026, 3, 3, 10, 0, tzinfo=UTC).timestamp()]
    svc = service(example_dir, monkeypatch, now)
    calls: list[int] = []

    def unsaved(*a: Any, **k: Any) -> None:
        calls.append(1)
        raise DayAccountUnavailable("cannot be saved")

    monkeypatch.setattr(svc_mod.poller, "poll", unsaved)
    svc.poll(None)
    svc.poll(None)
    assert calls == [1, 1]  # no day-long pause: each poll tries again
    assert svc.sweep() == {"skipped": "bq_day_unsaved"}

    def spent(*a: Any, **k: Any) -> None:
        raise TotalBytesCapExceeded("spent", resets_at=datetime(2026, 3, 4, tzinfo=IST))

    monkeypatch.setattr(svc_mod.poller, "poll", spent)
    assert svc.sweep() == {"skipped": "bq_day_spent"}  # skips and says so; not a failed step
