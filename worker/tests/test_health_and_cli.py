from __future__ import annotations

import json
import signal
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import hub_worker.__main__ as cli
from hub_worker.config import ConfigError, load_settings
from hub_worker.db_size import MB, DbSizeSettings, load_db_size_settings, size_level
from hub_worker.health import HealthServer, MonitorLimits, MonitorReading, conditions, evaluate

WORKER = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------ /healthz
def test_evaluate() -> None:
    assert evaluate({"a": 100.0, "b": 50.0}, 160.0, 120.0) == (200, {"status": "ok"})
    assert evaluate({"a": 100.0, "b": 40.0}, 160.0, 120.0) == (503, {"status": "stale", "stale_loops": ["b"]})
    assert evaluate({}, 0.0, 120.0)[0] == 503


def reading(**over: Any) -> MonitorReading:
    base: dict[str, Any] = dict(
        read_at=1000.0, in_window=True, facts_configured=True, facts_age_s=600.0, waiting_jobs=2,
        oldest_wait_s=300.0, model_paused=False, model_paused_until=None, model_health_status="ok",
        model_health_age_s=200.0,
    )  # fmt: skip
    base.update(over)
    return MonitorReading(**base)


LIMITS = MonitorLimits(facts_max_age_s=7200, queue_max_wait_s=1800, reading_max_age_s=300)
BEATS = {"poller": 1000.0, "job_runner": 1000.0}


def test_healthz_reports_the_alert_conditions_as_warnings_with_200() -> None:
    code, body = evaluate(BEATS, 1060.0, 120.0, lambda: reading(), LIMITS)
    assert code == 200 and body["status"] == "ok" and body["warnings"] == [] and body["info"] == []
    assert body["facts_age_s"] == 660 and body["oldest_wait_s"] == 360 and body["waiting_jobs"] == 2
    stale_facts = reading(facts_age_s=7300.0, oldest_wait_s=1900.0, model_health_status="auth")
    code, body = evaluate(BEATS, 1060.0, 120.0, lambda: stale_facts, LIMITS)
    assert code == 200 and body["status"] == "warn"  # a restart would not cure any of these
    assert body["warnings"] == ["facts_stale", "queue_waiting", "model_health_failing"]
    never = reading(facts_age_s=None)
    assert evaluate(BEATS, 1060.0, 120.0, lambda: never, LIMITS)[1]["warnings"] == ["facts_stale"]


def test_caption_warnings_show_once_a_sweep_counted_them() -> None:
    # nothing counted yet: the body is as before
    body = conditions(reading(), 1060.0, LIMITS)
    assert not any(k.startswith("captions") for k in body)
    off = reading(captions_unread=51, captions_mode="off")
    body = conditions(off, 1060.0, LIMITS)
    assert body["warnings"] == ["captions_unread"] and body["captions_unread"] == 51
    assert conditions(reading(captions_unread=50, captions_mode="off"), 1060.0, LIMITS)["warnings"] == []
    limits = MonitorLimits(captions_unread_warn=0)
    assert conditions(reading(captions_unread=1, captions_mode="on"), 1060.0, limits)["warnings"] == [
        "captions_unread"
    ]
    high = reading(captions_unread=0, captions_mode="on", captions_finished_7d=12, captions_refused_7d=4)
    body = conditions(high, 1060.0, LIMITS)
    assert body["warnings"] == ["captions_refused_high"] and body["captions_refused_7d"] == 4
    few = reading(captions_unread=0, captions_mode="on", captions_finished_7d=9, captions_refused_7d=9)
    assert conditions(few, 1060.0, LIMITS)["warnings"] == []  # under 10 finished: no warning
    ok = reading(captions_unread=0, captions_mode="on", captions_finished_7d=20, captions_refused_7d=5)
    assert conditions(ok, 1060.0, LIMITS)["warnings"] == []  # exactly a quarter: no warning


def test_the_caption_mode_is_checked_at_start() -> None:
    from hub_worker.captions.settings import load_caption_settings

    assert load_caption_settings({}).mode == "off"
    assert load_caption_settings({"HUB_CAPTIONS_MODE": "DRY_RUN"}).mode == "dry_run"
    with pytest.raises(ConfigError):
        load_caption_settings({"HUB_CAPTIONS_MODE": "maybe"})
    with pytest.raises(ConfigError):
        load_caption_settings({"HUB_CAPTIONS_MAX_CHARS": "5"})
    assert "mode off" in load_caption_settings({}).describe()


def test_a_paused_model_is_information_and_holds_the_queue_warning() -> None:
    paused = reading(oldest_wait_s=4000.0, model_paused=True, model_paused_until="2026-11-04T10:00:00+00:00",
                     model_health_status="limited")  # fmt: skip
    code, body = evaluate(BEATS, 1060.0, 120.0, lambda: paused, LIMITS)
    assert code == 200 and body["info"] == ["model_paused"]
    assert body["model_paused_until"] == "2026-11-04T10:00:00+00:00"
    assert body["warnings"] == ["model_health_failing"]  # no queue warning while paused


def test_no_facts_source_and_outside_working_hours_raise_no_data_warnings() -> None:
    off = reading(facts_configured=False, facts_age_s=None)
    result = conditions(off, 1000.0, LIMITS)
    assert result["warnings"] == [] and result["facts_age_s"] is None
    night = reading(in_window=False, facts_age_s=40000.0, oldest_wait_s=40000.0)
    assert conditions(night, 1000.0, LIMITS)["warnings"] == []


def test_an_old_or_missing_reading_is_a_warning_not_a_failure() -> None:
    code, body = evaluate(BEATS, 1400.0, 1000.0, lambda: reading(), LIMITS)
    assert code == 200 and body["warnings"] == ["monitor_stale"] and body["monitor_age_s"] == 400
    code, body = evaluate(BEATS, 1060.0, 120.0, lambda: None, LIMITS)
    assert code == 200 and body["warnings"] == ["monitor_stale"]


def test_only_a_stale_loop_fails_healthz_and_the_body_stays_free_of_lead_data() -> None:
    code, body = evaluate({"poller": 1000.0, "monitor": 800.0}, 1060.0, 120.0, lambda: reading(), LIMITS)
    assert code == 503 and body["status"] == "stale" and body["stale_loops"] == ["monitor"]
    allowed = {"status", "stale_loops", "warnings", "info", "facts_age_s", "waiting_jobs", "oldest_wait_s",
               "model_paused_until", "model_health", "model_health_age_s", "monitor_age_s", "quote_pass_rate",
               "quote_calls", "lead_open_users_over", "lead_open_max", "access_check",
               "access_check_differences", "db_size_mb", "db_size_limit_mb", "db_size_pct",
               "db_size_age_s"}  # fmt: skip
    assert set(body) <= allowed
    for value in body.values():
        assert value is None or isinstance(value, (int, float, str, list))


def test_the_nightly_and_quality_alerts_are_warnings_never_failures() -> None:
    limits = MonitorLimits(quote_pass_min=0.97, quote_min_calls=20)
    low_quotes = reading(quote_calls_today=20, quote_pass_rate_today=0.96)
    few_calls = reading(quote_calls_today=19, quote_pass_rate_today=0.5)
    good = reading(quote_calls_today=200, quote_pass_rate_today=0.97)
    burst = reading(lead_open_users_over=1, lead_open_max=250)
    access = reading(access_check_status="failed", access_check_differences=2)
    access_error = reading(access_check_status="error")
    for r, expected in ((low_quotes, ["quote_pass_low"]), (few_calls, []), (good, []),
                        (burst, ["lead_open_burst"]), (access, ["access_check_failed"]),
                        (access_error, ["access_check_failed"]),
                        (reading(access_check_status="ok"), [])):  # fmt: skip
        code, body = evaluate(BEATS, 1060.0, 120.0, lambda r=r: r, limits)
        assert code == 200 and body["warnings"] == expected, (r, body)
    body = evaluate(BEATS, 1060.0, 120.0, lambda: burst, limits)[1]
    assert body["lead_open_users_over"] == 1 and body["lead_open_max"] == 250
    assert evaluate(BEATS, 1060.0, 120.0, lambda: low_quotes, limits)[1]["quote_pass_rate"] == 0.96


SIZE_LIMITS = MonitorLimits(db_size=DbSizeSettings(limit_mb=500, warn_pct=70, crit_pct=85))


@pytest.mark.parametrize(
    ("share", "expected"),
    [
        (None, []),  # never measured: nothing to warn about
        (0.0, []),
        (0.6999, []),
        (0.70, ["db_size_high"]),  # at the warning line
        (0.8499, ["db_size_high"]),
        (0.85, ["db_size_critical"]),  # at the critical line: critical replaces high
        (1.2, ["db_size_critical"]),
    ],
)
def test_the_database_size_warns_at_its_lines_never_fails(share: float | None, expected: list[str]) -> None:
    size = None if share is None else round(share * 500 * MB)
    r = reading(db_size_bytes=size, db_size_age_s=None if size is None else 600.0)
    code, body = evaluate(BEATS, 1060.0, 120.0, lambda: r, SIZE_LIMITS)
    assert code == 200 and body["warnings"] == expected
    assert body["db_size_limit_mb"] == 500
    if size is None:
        assert body["db_size_mb"] is None and body["db_size_pct"] is None and body["db_size_age_s"] is None
    else:
        assert body["db_size_mb"] == round(size / MB, 1) and body["db_size_pct"] == round(100 * share, 1)
        assert body["db_size_age_s"] == 660


def test_a_size_limit_of_zero_switches_the_watch_off() -> None:
    off = MonitorLimits(db_size=DbSizeSettings(limit_mb=0))
    r = reading(db_size_bytes=10_000 * MB, db_size_age_s=60.0)
    code, body = evaluate(BEATS, 1060.0, 120.0, lambda: r, off)
    assert code == 200 and body["warnings"] == []
    assert (body["db_size_mb"], body["db_size_limit_mb"], body["db_size_pct"]) == (None, 0, None)
    assert size_level(10_000 * MB, DbSizeSettings(limit_mb=0)) is None


def test_the_size_settings_and_their_bounds() -> None:
    s = load_db_size_settings({})
    assert (s.limit_mb, s.warn_pct, s.crit_pct, s.on) == (500, 70, 85, True)
    assert load_db_size_settings({"HUB_DB_SIZE_LIMIT_MB": "0"}).on is False
    custom = load_db_size_settings({"HUB_DB_SIZE_LIMIT_MB": "8000", "HUB_DB_SIZE_WARN_PCT": "60",
                                    "HUB_DB_SIZE_CRIT_PCT": "60"})  # fmt: skip
    assert (custom.limit_mb, custom.warn_pct, custom.crit_pct) == (8000, 60, 60)
    for env, needle in (
        ({"HUB_DB_SIZE_WARN_PCT": "90"}, "HUB_DB_SIZE_WARN_PCT"),  # above the critical line
        ({"HUB_DB_SIZE_CRIT_PCT": "101"}, "HUB_DB_SIZE_CRIT_PCT"),
        ({"HUB_DB_SIZE_WARN_PCT": "0"}, "HUB_DB_SIZE_WARN_PCT"),
        ({"HUB_DB_SIZE_LIMIT_MB": "-1"}, "HUB_DB_SIZE_LIMIT_MB"),
        ({"HUB_DB_SIZE_LIMIT_MB": "half"}, "HUB_DB_SIZE_LIMIT_MB"),
    ):
        with pytest.raises(ConfigError, match=needle):
            load_db_size_settings(env)
    assert size_level(int(0.7 * 500 * MB), s) == "high" and size_level(None, s) is None


def test_the_access_log_days_setting_and_its_bounds() -> None:
    assert load_settings({}).access_log_keep_days == 90
    assert load_settings({"HUB_ACCESS_LOG_KEEP_DAYS": "14"}).access_log_keep_days == 14
    assert load_settings({"HUB_ACCESS_LOG_KEEP_DAYS": "365"}).access_log_keep_days == 365
    for bad in ("13", "366", "0", "ninety"):
        with pytest.raises(ConfigError, match="HUB_ACCESS_LOG_KEEP_DAYS"):
            load_settings({"HUB_ACCESS_LOG_KEEP_DAYS": bad})


def test_healthz_serves_the_warnings(beats: dict[str, float]) -> None:
    h = HealthServer("127.0.0.1", 0, lambda: dict(beats), clock=lambda: 1060.0, max_age_s=120.0,
                     reading=lambda: reading(facts_age_s=9000.0), limits=LIMITS)  # fmt: skip
    h.start()
    try:
        code, body, _ = get(h, "/healthz")
    finally:
        h.stop()
    assert code == 200 and body["status"] == "warn" and body["warnings"] == ["facts_stale"]


@pytest.fixture
def beats() -> dict[str, float]:
    return {"poller": 1000.0, "job_runner": 1000.0}


@pytest.fixture
def server(beats: dict[str, float]) -> Iterator[HealthServer]:
    h = HealthServer("127.0.0.1", 0, lambda: dict(beats), clock=lambda: 1060.0, max_age_s=120.0)
    h.start()
    yield h
    h.stop()


def get(h: HealthServer, path: str) -> tuple[int, dict[str, Any], str]:
    url = f"http://127.0.0.1:{h.port}{path}"
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, json.loads(r.read()), r.headers.get("Server", "")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read()), e.headers.get("Server", "")


def test_healthz_ok_then_stale(server: HealthServer, beats: dict[str, float]) -> None:
    code, body, server_header = get(server, "/healthz")
    assert (code, body) == (200, {"status": "ok"})
    assert "Python" not in server_header
    beats["job_runner"] = 900.0  # 160 s old
    assert get(server, "/healthz?x=1")[:2] == (503, {"status": "stale", "stale_loops": ["job_runner"]})


def test_other_paths_are_not_found(server: HealthServer) -> None:
    assert get(server, "/")[0] == 404
    assert get(server, "/healthz/../admin")[0] == 404


# ------------------------------------------------------------------ the command line
def _env(example_dir: Path, **extra: str) -> dict[str, str]:
    env = {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_LOG_SALT": "a-test-salt-of-enough-length",
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_HEALTH_PORT": "0",
        "HUB_DRAIN_TIMEOUT_S": "1",
        "HUB_DATABASE_URL": "postgresql://hub_worker@127.0.0.1:1/none",
        "HUB_BQ_PROJECT": "test-project",
        "HUB_BQ_TRANSCRIPT_TABLE": "test-project.dataset.table",
    }
    env.update(extra)
    return env


@pytest.fixture(autouse=True)
def _keep_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    # the CLI reconfigures the root logger; keep the test runner's handlers in place
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)


@pytest.mark.parametrize(
    ("env", "needle"),
    [
        ({"HUB_LOG_SALT": ""}, "HUB_LOG_SALT"),
        ({"HUB_LOG_SALT": "short"}, "HUB_LOG_SALT"),
        ({"HUB_WORK_START": "8am"}, "HUB_WORK_START"),
        ({"HUB_WORK_START": "22:00", "HUB_WORK_STOP": "08:00"}, "HUB_WORK_STOP"),
        ({"HUB_HEALTH_PORT": "70000"}, "HUB_HEALTH_PORT"),
        ({"HUB_MASK_REQUIRE_NER": "true"}, "name detection"),
    ],
)
def test_refuses_to_start_on_missing_or_bad_settings(
    example_dir: Path, capsys: pytest.CaptureFixture[str], env: dict[str, str], needle: str
) -> None:
    code = cli.main([], _env(example_dir, **env), spacy_loader=lambda m: (None, "spacy not installed"))
    assert code == 2
    err = capsys.readouterr().err
    assert "refusing to start" in err and needle in err


def test_refuses_to_start_without_private_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--check"], _env(tmp_path)) == 2
    err = capsys.readouterr().err
    for name in (
        "status_map.json",
        "persona_rules.json",
        "taxonomy.json",
        "summary_terms.json",
        "mask_words.json",
    ):
        assert name in err
    partial = tmp_path / "partial"
    partial.mkdir()
    for f in (WORKER / "private.example").iterdir():
        if f.name != "prompt_v6.txt":
            (partial / f.name).write_bytes(f.read_bytes())
    assert cli.main(["--check"], _env(partial)) == 2
    assert "prompt_v6.txt" in capsys.readouterr().err


def test_signal_handlers_request_a_stop() -> None:
    calls: list[int] = []
    before = signal.getsignal(signal.SIGTERM)
    restore = cli.install_signal_handlers(lambda: calls.append(1))
    try:
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)  # type: ignore[operator]
        assert calls == [1]
    finally:
        restore()
    assert signal.getsignal(signal.SIGTERM) == before


def test_settings_defaults_for_the_process() -> None:
    s = load_settings({})
    assert (s.work_start.hour, s.work_stop.hour) == (8, 22)
    assert s.drain_timeout_s == 75.0 and s.heartbeat_stale_s == 120.0
    assert s.health_host == "127.0.0.1" and s.health_port == 8080
    assert s.health_facts_max_age_s == 7200.0 and s.health_queue_max_wait_s == 1800.0
    assert s.min_transcript_chars == 300 and s.analysis_max_attempts == 3
    assert s.item_method == "v6_call_low_luna"


@pytest.mark.parametrize(
    ("missing", "needle"),
    [("HUB_DATABASE_URL", "HUB_DATABASE_URL"), ("HUB_BQ_PROJECT", "HUB_BQ_PROJECT"),
     ("HUB_BQ_TRANSCRIPT_TABLE", "HUB_BQ_TRANSCRIPT_TABLE")],
)  # fmt: skip
def test_refuses_to_start_without_database_or_source_settings(
    example_dir: Path, capsys: pytest.CaptureFixture[str], missing: str, needle: str
) -> None:
    env = _env(example_dir)
    del env[missing]
    for mode in (["--check"], [], ["--housekeeping"]):
        assert cli.main(mode, env) == 2
        err = capsys.readouterr().err
        assert "refusing to start" in err and needle in err


def test_check_reports_an_unreachable_database(example_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # port 1 on localhost: nothing listens there
    assert cli.main(["--check"], _env(example_dir, HUB_DB_CONNECT_TIMEOUT_S="2")) == 3
    err = capsys.readouterr().err
    assert "cannot be reached" in err and "127.0.0.1" not in err and "hub_worker@" not in err
