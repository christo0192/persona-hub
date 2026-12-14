"""`python -m hub_worker` against a real Postgres: --check, housekeeping, the lock, start-up.
No model CLI is reachable (the test settings point at a missing path) and no BigQuery is used: the
transcript source is in memory."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

import hub_worker.__main__ as cli
from hub_worker.db.lock import SingleInstanceLock
from hub_worker.service import Sources
from hub_worker.sources import InMemoryTranscriptSource
from hub_worker.workdays import IST

WORKER = Path(__file__).resolve().parents[2]
NOON = datetime(2026, 12, 2, 12, 0, tzinfo=IST).timestamp()


def _env(example_dir: Path, worker_url: str, **extra: str) -> dict[str, str]:
    env = {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_LOG_SALT": "a-test-salt-of-enough-length",
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_HEALTH_PORT": "0",
        "HUB_DRAIN_TIMEOUT_S": "1",
        "HUB_DATABASE_URL": worker_url,
        "HUB_BQ_PROJECT": "test-project",
        "HUB_BQ_TRANSCRIPT_TABLE": "test-project.dataset.table",
        "HUB_CODEX_BIN": str(WORKER / "tests" / "no-model-cli-in-tests"),
    }
    env.update(extra)
    return env


def memory_sources(settings, env) -> Sources:
    return Sources(transcripts=InMemoryTranscriptSource())


@pytest.fixture(autouse=True)
def _keep_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)


def test_check_passes_and_runs_nothing(su, worker_url, example_dir):
    assert cli.main(["--check"], _env(example_dir, worker_url)) == 0
    assert su.execute("select count(*) from private.sync_run").fetchone()[0] == 0


def test_check_with_the_name_model_available(su, worker_url, example_dir):
    env = _env(example_dir, worker_url, HUB_MASK_REQUIRE_NER="true")
    assert cli.main(["--check"], env, spacy_loader=lambda m: (object(), "loaded")) == 0


def test_check_reports_a_wrong_connection_string_without_secrets(su, worker_url, example_dir, capsys):
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    params = conninfo_to_dict(worker_url)
    params["dbname"] = "no_such_hub_database"
    assert cli.main(["--check"], _env(example_dir, make_conninfo(**params))) == 3
    err = capsys.readouterr().err
    assert "cannot be reached" in err
    assert str(params.get("password")) not in err and "no_such_hub_database" not in err


def test_module_entry_point(su, worker_url, example_dir):
    env = {"PATH": "", "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), **_env(example_dir, worker_url)}
    r = subprocess.run(
        [sys.executable, "-m", "hub_worker", "--check"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=WORKER,
    )
    assert r.returncode == 0, r.stderr
    bad = subprocess.run(
        [sys.executable, "-m", "hub_worker", "--check"],
        env={**env, "HUB_LOG_SALT": ""},
        capture_output=True,
        text=True,
        timeout=60,
        cwd=WORKER,
    )
    assert bad.returncode == 2 and "HUB_LOG_SALT" in bad.stderr


def test_outside_working_hours_exits_zero_and_closes_interrupted_runs(su, worker_url, example_dir):
    su.execute(
        "insert into private.sync_run (lane, status) values ('facts', 'running'), ('analysis', 'running')"
    )
    late = datetime(2026, 12, 2, 23, 0, tzinfo=IST).timestamp()
    code = cli.main([], _env(example_dir, worker_url), clock=lambda: late, sources_factory=memory_sources)
    assert code == 0
    rows = su.execute("select status, error from private.sync_run order by run_id").fetchall()
    assert rows == [("failed", "interrupted: process ended")] * 2


def test_runs_the_loops_until_the_end_of_working_hours(su, worker_url, example_dir):
    times = iter([datetime(2026, 12, 2, 12, 0, tzinfo=IST).timestamp()] * 20)
    late = datetime(2026, 12, 2, 22, 0, tzinfo=IST).timestamp()
    code = cli.main(
        [], _env(example_dir, worker_url), clock=lambda: next(times, late), sources_factory=memory_sources
    )
    assert code == 0
    # the health check ran: no model is reachable here, and that is what it recorded
    detail = su.execute(
        "select detail from private.sync_state where lane = 'analysis' and source = 'codex_health'"
    ).fetchone()
    assert detail is not None and detail[0]["status"] == "unavailable" and detail[0]["probed"] is True


def test_a_second_process_exits_while_the_lock_is_held(su, worker_url, example_dir):
    with SingleInstanceLock(worker_url):
        code = cli.main(
            [], _env(example_dir, worker_url), clock=lambda: NOON,
            sources_factory=memory_sources,
        )  # fmt: skip
    assert code == 0
    assert su.execute("select count(*) from private.sync_state").fetchone()[0] == 0  # nothing ran


def test_housekeeping_sweeps_prunes_and_records_its_run(su, worker_url, example_dir):
    su.execute("delete from private.rate_counter")
    su.execute(
        "insert into private.rate_counter (user_id, action, minute, n)"
        " values ('00000000-0000-0000-0000-00000000000b', 'list',"
        " date_trunc('minute', now() - interval '3 days'), 1)"
    )
    assert cli.main(["--housekeeping"], _env(example_dir, worker_url), sources_factory=memory_sources) == 0
    assert su.execute("select count(*) from private.rate_counter").fetchone()[0] == 0
    run = su.execute("select lane, status, rows from private.sync_run").fetchall()
    assert [(lane, status) for lane, status, _ in run] == [("housekeeping", "ok")]
    rows = run[0][2]
    assert rows["failed_steps"] == []
    # every step's counts are on the night's run row
    assert set(rows["steps"]) == {
        "late_transcript_sweep", "reconciliation", "approach_stat", "persona_stat", "access_check",
        "quality_audit", "prune_history", "archive_mirror", "retire_leads", "export_app_tables",
    }  # fmt: skip
    assert rows["steps"]["archive_mirror"] == {"mode": "off"}  # the archive is off by default
    assert rows["steps"]["retire_leads"] == {"mode": "off"}  # retention is off by default
    assert rows["steps"]["prune_history"]["rate_counter"] == 1
    assert rows["steps"]["approach_stat"] == {"skipped": "no approach codes yet"}
    assert rows["steps"]["export_app_tables"] == {"skipped": "not configured"}
    assert rows["steps"]["access_check"]["differences"] == 0
    assert rows["steps"]["quality_audit"] == {"skipped": "off"}  # off by default: it spends model capacity
    assert rows["steps"]["prune_history"]["access_log_keep_days"] == 90
    assert rows["steps"]["reconciliation"] == {
        "jobs_created": 0, "still_open": 0, "waiting_for_call": 0, "closed_call_not_loaded": 0,
    }  # fmt: skip


def test_housekeeping_keeps_the_access_log_for_the_days_set(su, worker_url, example_dir):
    su.execute("delete from private.access_log")
    for days in (40, 20):
        su.execute(
            "insert into private.access_log (user_id, action, at)"
            " values (null, 'list', now() - make_interval(days => %s))",
            [days],
        )
    env = {**_env(example_dir, worker_url), "HUB_ACCESS_LOG_KEEP_DAYS": "30"}
    assert cli.main(["--housekeeping"], env, sources_factory=memory_sources) == 0
    rows = su.execute("select rows from private.sync_run").fetchone()[0]
    assert rows["steps"]["prune_history"]["access_log"] == 1
    assert rows["steps"]["prune_history"]["access_log_keep_days"] == 30
    assert su.execute("select count(*) from private.access_log").fetchone()[0] == 1
    su.execute("delete from private.access_log")
    # a value outside 14 to 365 stops the worker at start, before anything runs
    bad = {**_env(example_dir, worker_url), "HUB_ACCESS_LOG_KEEP_DAYS": "7"}
    assert cli.main(["--housekeeping"], bad, sources_factory=memory_sources) == 2
