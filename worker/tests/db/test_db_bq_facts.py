"""The BigQuery facts source through the facts sync against a real Postgres (role hub_worker),
with a fake BigQuery client: the calls watermark and its 2-day overlap, the bytes written to
`sync_run`, the retry rule, the backfill (batches, resume, restart) and the command line. Every
name and id is invented."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_bigquery import FakeBigQuery, HttpError

import hub_worker.__main__ as cli
from hub_worker.config import load_settings
from hub_worker.db import connect, load_db_settings
from hub_worker.db.lock import SingleInstanceLock
from hub_worker.service import Service, Sources
from hub_worker.sources import ActivityRow, CallRow, InMemoryTranscriptSource, LeadRow, PersonRow
from hub_worker.sources.bigquery_facts import BigQueryFactsSource
from hub_worker.sources.bq_runner import BigQueryRunner, SourceQueryError
from hub_worker.sources.facts_config import SOURCES_FILE, FactsSourcesConfig
from hub_worker.status_map import StatusMap
from hub_worker.sync.backfill import PROGRESS, run_backfill
from hub_worker.sync.facts import run_facts_sync
from hub_worker.sync.settings import FactsSettings

NOW = datetime(2026, 11, 4, 4, 30, tzinfo=UTC)
DAY = timedelta(days=1)
GB = 1_000_000_000


def kind_of(sql: str) -> str:
    if "hr.employees" in sql:
        return "people"
    if "in_working_set" in sql:
        return "leads"
    if "dial_log" in sql:
        return "calls"
    return "other"


class World:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        kind = kind_of(sql)
        if kind == "people":
            return [{"email": "advisor.one@example.test", "name": "Advisor One", "is_active": True}]
        if kind == "leads":
            return [
                {"lead_id": "100001", "in_working_set": True, "cycle_created_at": NOW - 20 * DAY,
                 "owner_name": "Advisor One", "lead_status": "chasing"},
                {"lead_id": "100002", "in_working_set": False},
            ]  # fmt: skip
        if kind == "calls":
            since, until = params.get("since"), params.get("until")
            return [
                c for c in self.calls
                if (since is None or c["started_at"] >= since) and (until is None or c["started_at"] < until)
            ]  # fmt: skip
        return []


def call(n: int, started: datetime) -> dict[str, Any]:
    return {
        "call_id": f"00T00000000000{n}", "lead_id": "100001", "started_at": started, "duration_ms": 60_000,
        "connected": True, "connected_3min": False, "pa_email": "advisor.one@example.test",
    }  # fmt: skip


def bq_source(example_dir: Path, world: World, **fake_kw: Any) -> tuple[BigQueryFactsSource, FakeBigQuery]:
    fake = FakeBigQuery(respond=world, dry_bytes=2_000_000, **fake_kw)
    cfg = FactsSourcesConfig.load(example_dir)
    return BigQueryFactsSource(cfg, BigQueryRunner(fake, "US", 5 * GB, 20 * GB), now=lambda: NOW), fake


def test_calls_watermark_overlap_and_bytes_in_sync_run(su, wconn, example_dir):
    world = World()
    world.calls = [call(1, NOW - 3 * DAY), call(2, NOW - DAY)]
    source, fake = bq_source(example_dir, world)
    status_map = StatusMap.load(example_dir)

    run_facts_sync(wconn, source, status_map, FactsSettings(), now=NOW)
    calls_runs = [c for c in fake.runs() if kind_of(c.sql) == "calls"]
    assert calls_runs[-1].params["since"] == datetime(2026, 5, 4, tzinfo=UTC)  # no watermark: the window
    assert "@india" in calls_runs[-1].sql and calls_runs[-1].params["india"] == ["100001", "100002"]
    assert su.execute("select count(*) from private.call").fetchone()[0] == 2
    assert su.execute("select count(*) from private.india_lead_id").fetchone()[0] == 2

    world.calls.append(call(3, NOW - 2 * DAY))  # landed late, inside the overlap
    run_facts_sync(wconn, source, status_map, FactsSettings(), now=NOW)
    calls_runs = [c for c in fake.runs() if kind_of(c.sql) == "calls"]
    assert calls_runs[-1].params["since"] == NOW - DAY - 2 * DAY  # watermark minus 2 days
    assert su.execute("select count(*) from private.call").fetchone()[0] == 3

    rows = su.execute("select rows from private.sync_run where status = 'ok' order by run_id").fetchall()
    bq = rows[-1][0]["bq"]
    assert bq["queries"] == 3 and bq["bytes_billed"] == 3 * 2_000_000  # people, leads, calls; ids from leads
    assert set(bq["per_query"]) == {"people", "leads", "calls"}
    assert "india_ids" not in bq["per_query"]


def test_a_refused_query_fails_the_run_and_keeps_its_bytes(su, wconn, example_dir):
    world = World()
    source, fake = bq_source(example_dir, world)
    fake.dry_bytes = lambda sql: 6 * GB if kind_of(sql) == "calls" else 1_000
    with pytest.raises(SourceQueryError):
        run_facts_sync(wconn, source, StatusMap.load(example_dir), FactsSettings(), now=NOW)
    status, rows, error = su.execute("select status, rows, error from private.sync_run").fetchone()
    assert status == "failed" and "per-query cap" in error
    assert rows["bq"]["refused"] == 1 and su.execute("select count(*) from private.lead").fetchone()[0] == 0


class Ctx:
    def stopping(self) -> bool:
        return False

    def beat(self) -> None:
        pass


def make_service(worker_url, example_dir, facts) -> Service:
    env = {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": worker_url,
    }
    sources = Sources(InMemoryTranscriptSource(), facts)
    return Service(
        load_settings(env), load_db_settings(env), sources, env=env, facts_backoff_s=(0.0, 0.0, 0.0),
        wait=lambda s: None,
    )  # fmt: skip


def test_bigquery_5xx_is_retried_and_a_4xx_is_not(su, worker_url, example_dir):
    world = World()
    source, fake = bq_source(example_dir, world)
    failures = iter([HttpError(503, "backend error"), HttpError(500)])

    real_run = fake.run

    def flaky(sql, params, **kw):
        if kind_of(sql) == "people":
            exc = next(failures, None)
            if exc is not None:
                raise exc
        return real_run(sql, params, **kw)

    fake.run = flaky  # type: ignore[method-assign]
    make_service(worker_url, example_dir, source).sync_facts(Ctx())
    runs = su.execute("select status from private.sync_run order by run_id").fetchall()
    assert runs == [("failed",), ("failed",), ("ok",)]

    su.execute("truncate private.sync_run")
    source2, _ = bq_source(example_dir, World(), fail_run=HttpError(400, "Unrecognized name: lead_status"))
    with pytest.raises(SourceQueryError):
        make_service(worker_url, example_dir, source2).sync_facts(Ctx())
    assert su.execute("select count(*) from private.sync_run").fetchone()[0] == 1


# ------------------------------------------------------------------ backfill


class WindowFake:
    """A window source in memory: calls by start time, activity by landing time."""

    def __init__(self, calls: list[CallRow], activity: list[ActivityRow] | None = None) -> None:
        self.calls_rows, self.activity_rows = calls, activity or []
        self.full_reads = 0
        self.windows: list[tuple[datetime, datetime | None]] = []
        self.fail_at: datetime | None = None

    def people(self) -> list[PersonRow]:
        self.full_reads += 1
        return [PersonRow("advisor.one@example.test", "Advisor One")]

    def leads(self) -> list[LeadRow]:
        return [
            LeadRow(
                "100001", cycle_created_at=NOW - 200 * DAY, owner_name="Advisor One", lead_status="chasing"
            )
        ]

    def india_lead_ids(self) -> set[str]:
        return {"100001"}

    def calls_between(self, since: datetime, until: datetime | None) -> list[CallRow]:
        if self.fail_at is not None and since >= self.fail_at:
            raise HttpError(400, "broken")
        self.windows.append((since, until))
        return [
            c for c in self.calls_rows if c.started_at >= since and (until is None or c.started_at < until)
        ]

    def activity_between(self, since: datetime, until: datetime | None) -> list[ActivityRow]:
        return [
            a
            for a in self.activity_rows
            if a.row_added_at >= since and (until is None or a.row_added_at < until)
        ]

    def lookup_leads(self, lead_ids: Iterable[str]) -> list[LeadRow]:
        return []

    def lookup_calls(self, lead_ids: Iterable[str]) -> list[CallRow]:
        return []

    def query_stats(self) -> dict[str, Any]:
        return {"queries": 1, "bytes_billed": 10, "per_query": {}}


def window_fake() -> WindowFake:
    calls = [CallRow(f"00T0000000000{n:02d}", "100001", NOW - n * 3 * DAY, 60_000) for n in range(1, 14)]
    activity = [ActivityRow("task-1", "100001", NOW - 5 * DAY, "task", NOW - 5 * DAY),
                ActivityRow("task-2", "100001", NOW - 30 * DAY, "task", NOW - 30 * DAY)]  # fmt: skip
    return WindowFake(calls, activity)


def backfill(worker_url, example_dir, source, lines, **kw):
    args = dict(window_start=NOW - 40 * DAY, window_end=NOW, batch_days=10, activity_from=NOW - 10 * DAY)
    args.update(kw)
    return run_backfill(lambda: connect(worker_url), source, StatusMap.load(example_dir), FactsSettings(),
                        out=lines.append, **args)  # fmt: skip


def test_backfill_runs_bounded_batches_and_prints_counts_only(su, worker_url, example_dir):
    src = window_fake()
    lines: list[str] = []
    result = backfill(worker_url, example_dir, src, lines)
    assert result.ok and result.batches_run == 4 and result.finished
    assert src.windows == [(NOW - 40 * DAY, NOW - 30 * DAY), (NOW - 30 * DAY, NOW - 20 * DAY),
                           (NOW - 20 * DAY, NOW - 10 * DAY), (NOW - 10 * DAY, NOW)]  # fmt: skip
    assert src.full_reads == 1  # the full reads are taken once
    assert su.execute("select count(*) from private.call").fetchone()[0] == 13
    # activity only for the last 10 days
    assert su.execute(
        "select source_id from private.activity_event where source = 'salesforce'"
    ).fetchall() == [("task-1",)]
    assert su.execute("select count(*) from private.sync_run where status = 'ok'").fetchone()[0] == 4
    detail = su.execute(
        "select detail from private.sync_state where lane = 'facts' and source = %s", [PROGRESS]
    ).fetchone()[0]
    assert detail["finished"] is True and detail["batches_total"] == 4
    text = "\n".join(lines)
    assert "100001" not in text and "Advisor" not in text and "00T" not in text
    assert "batch 4/4" in text and "calls read" in text

    again: list[str] = []
    assert backfill(worker_url, example_dir, window_fake(), again).batches_run == 0
    assert "already complete" in again[0]
    restarted: list[str] = []
    assert backfill(worker_url, example_dir, window_fake(), restarted, restart=True).batches_run == 4


def test_backfill_resumes_after_a_failed_batch(su, worker_url, example_dir):
    src = window_fake()
    src.fail_at = NOW - 20 * DAY
    lines: list[str] = []
    result = backfill(worker_url, example_dir, src, lines)
    assert not result.ok and result.batches_run == 2 and "rerun to resume" in lines[-1]
    detail = su.execute("select detail from private.sync_state where source = %s", [PROGRESS]).fetchone()[0]
    assert detail["done_until"] == (NOW - 20 * DAY).isoformat() and detail["finished"] is False

    src2 = window_fake()
    later: list[str] = []
    # a resumed backfill keeps its stored window, whatever the new arguments say
    result = backfill(worker_url, example_dir, src2, later, window_start=NOW - 90 * DAY, batch_days=30)
    assert result.ok and result.batches_run == 2
    assert src2.windows == [(NOW - 20 * DAY, NOW - 10 * DAY), (NOW - 10 * DAY, NOW)]
    assert "resuming" in later[0]
    assert su.execute("select count(*) from private.call").fetchone()[0] == 13


def test_backfill_stops_cleanly_when_the_full_reads_fail(su, worker_url, example_dir):
    src = window_fake()

    def broken() -> list[PersonRow]:
        raise SourceQueryError("people: refused")

    src.people = broken  # type: ignore[method-assign]
    lines: list[str] = []
    result = backfill(worker_url, example_dir, src, lines)
    assert not result.ok and result.batches_run == 0 and "nothing was written" in lines[-1]
    assert su.execute("select count(*) from private.sync_run").fetchone()[0] == 0


# ------------------------------------------------------------------ command line


def _env(example_dir: Path, worker_url: str, **extra: str) -> dict[str, str]:
    env = {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_LOG_SALT": "a-test-salt-of-enough-length",
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": worker_url,
        "HUB_BQ_PROJECT": "test-project",
        "HUB_BQ_TRANSCRIPT_TABLE": "test-project.dataset.table",
    }
    env.update(extra)
    return env


@pytest.fixture(autouse=True)
def _keep_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)


def test_check_says_which_sources_are_configured_without_names(su, worker_url, example_dir, tmp_path, capsys):
    assert cli.main(["--check"], _env(example_dir, worker_url)) == 0
    out = capsys.readouterr().out
    assert "facts configured" in out and "activity sources 0" in out
    assert "facts sync at 08:00, 09:00" in out and "facts_stale after 120 minutes" in out
    cfg = json.loads((example_dir / SOURCES_FILE).read_text(encoding="utf-8"))
    for name in cfg["tables"].values():
        assert name not in out
    bare = tmp_path / "private"
    bare.mkdir()
    for f in example_dir.iterdir():
        if f.name != SOURCES_FILE:
            (bare / f.name).write_bytes(f.read_bytes())
    assert cli.main(["--check"], _env(bare, worker_url)) == 0
    assert "facts not configured" in capsys.readouterr().out


def test_backfill_command_refusals(su, worker_url, example_dir, capsys):
    memory = lambda settings, env: Sources(transcripts=InMemoryTranscriptSource())  # noqa: E731
    assert cli.main(["--backfill-facts"], _env(example_dir, worker_url), sources_factory=memory) == 2
    assert "not configured" in capsys.readouterr().err
    fake_sources = lambda settings, env: Sources(InMemoryTranscriptSource(), window_fake())  # noqa: E731
    with SingleInstanceLock(worker_url):
        assert (
            cli.main(["--backfill-facts"], _env(example_dir, worker_url), sources_factory=fake_sources) == 4
        )
    assert su.execute("select count(*) from private.sync_run").fetchone()[0] == 0
    assert cli.main(["--backfill-facts", "--months", "0"], _env(example_dir, worker_url),
                    sources_factory=fake_sources) == 2  # fmt: skip


def test_backfill_command_runs_and_dry_run_runs_nothing(su, worker_url, example_dir, capsys):
    world = World()
    source, fake = bq_source(example_dir, world)
    factory = lambda settings, env: Sources(InMemoryTranscriptSource(), source)  # noqa: E731
    assert (
        cli.main(["--backfill-facts", "--dry-run"], _env(example_dir, worker_url), sources_factory=factory)
        == 0
    )
    out = capsys.readouterr().out
    assert "estimated scan" in out and fake.runs() == []
    assert su.execute("select count(*) from private.sync_run").fetchone()[0] == 0

    world.calls = [call(1, datetime.now(UTC) - 40 * DAY), call(2, datetime.now(UTC) - 3 * DAY)]
    args = ["--backfill-facts", "--months", "2", "--batch-days", "31"]
    code = cli.main(args, _env(example_dir, worker_url), sources_factory=factory)
    assert code == 0
    assert su.execute("select count(*) from private.call").fetchone()[0] == 2
    assert "complete" in capsys.readouterr().out
