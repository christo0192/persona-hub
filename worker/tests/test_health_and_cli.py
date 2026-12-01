from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import hub_worker.__main__ as cli
from hub_worker.config import load_settings
from hub_worker.health import HealthServer, evaluate
from hub_worker.workdays import IST

WORKER = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------ /healthz
def test_evaluate() -> None:
    assert evaluate({"a": 100.0, "b": 50.0}, 160.0, 120.0) == (200, {"status": "ok"})
    assert evaluate({"a": 100.0, "b": 40.0}, 160.0, 120.0) == (503, {"status": "stale", "stale_loops": ["b"]})
    assert evaluate({}, 0.0, 120.0)[0] == 503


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
    }
    env.update(extra)
    return env


@pytest.fixture(autouse=True)
def _keep_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    # the CLI reconfigures the root logger; keep the test runner's handlers in place
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)


def test_check_passes_with_valid_settings(example_dir: Path) -> None:
    assert cli.main(["--check"], _env(example_dir)) == 0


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


def test_name_model_available_passes(example_dir: Path) -> None:
    env = _env(example_dir, HUB_MASK_REQUIRE_NER="true")
    assert cli.main(["--check"], env, spacy_loader=lambda m: (object(), "loaded")) == 0


def test_housekeeping_mode_exits_zero(example_dir: Path) -> None:
    assert cli.main(["--housekeeping"], _env(example_dir)) == 0


def test_outside_working_hours_exits_zero(example_dir: Path) -> None:
    late = datetime(2026, 12, 2, 23, 0, tzinfo=IST).timestamp()
    assert cli.main([], _env(example_dir), clock=lambda: late) == 0


def test_runs_until_the_end_of_working_hours(example_dir: Path) -> None:
    times = iter([datetime(2026, 12, 2, 12, 0, tzinfo=IST).timestamp()] * 20)
    late = datetime(2026, 12, 2, 22, 0, tzinfo=IST).timestamp()
    assert cli.main([], _env(example_dir), clock=lambda: next(times, late)) == 0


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


def test_module_entry_point(example_dir: Path) -> None:
    env = {"PATH": "", "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), **_env(example_dir)}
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


def test_settings_defaults_for_the_process() -> None:
    s = load_settings({})
    assert (s.work_start.hour, s.work_stop.hour) == (8, 22)
    assert s.drain_timeout_s == 75.0 and s.heartbeat_stale_s == 120.0
    assert s.health_host == "127.0.0.1" and s.health_port == 8080
    assert s.min_transcript_chars == 300 and s.analysis_max_attempts == 3
    assert s.item_method == "v6_call_low_luna"
