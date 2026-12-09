"""Model runner tests. They run the fake CLI in tests/fakes; nothing reaches a real model."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from hub_worker.config import CHILD_ENV_BASE, Settings
from hub_worker.model_runner import (
    HEALTH_PROMPT,
    CodexRunner,
    RunStatus,
    child_env,
    classify_failure,
    parse_events,
)


@pytest.fixture
def fake_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Path]:
    """Set the fake's mode; returns the log file it writes."""

    def set_mode(mode: str, reply: str | None = None) -> Path:
        log = tmp_path / "calls.jsonl"
        monkeypatch.setenv("FAKE_CODEX_MODE", mode)
        monkeypatch.setenv("FAKE_CODEX_STATE", str(tmp_path / "state"))
        monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
        monkeypatch.setenv("FAKE_CODEX_PIDFILE", str(tmp_path / "pid"))
        if reply is not None:
            monkeypatch.setenv("FAKE_CODEX_REPLY", reply)
        return log

    return set_mode


def calls_made(log: Path) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.strip()]


def runner(settings: Settings, sleeps: list[float] | None = None) -> CodexRunner:
    return CodexRunner(settings, sleep=(sleeps.append if sleeps is not None else (lambda s: None)))


def test_the_default_command_is_never_the_real_cli_in_tests(settings: Settings) -> None:
    assert "no-model-cli-in-tests" in settings.codex_bin


def test_command_line_and_stdin(
    fake_settings: Callable[..., Settings], fake_env: Callable[..., Path]
) -> None:
    log = fake_env("ok", reply='{"calls": []}')
    s = fake_settings(HUB_MODEL="test-model", HUB_MODEL_EFFORT="low")
    r = runner(s).run("SECRET PROMPT TEXT")
    assert r.status is RunStatus.OK and r.text == '{"calls": []}' and r.attempts == 1
    assert r.usage == {
        "input_tokens": 1200,
        "cached_input_tokens": 1000,
        "output_tokens": 30,
        "reasoning_output_tokens": 5,
    }
    (call,) = calls_made(log)
    argv = call["argv"]
    assert argv[:2] == ["exec", "--json"]
    assert argv[argv.index("-m") + 1] == "test-model"
    assert 'model_reasoning_effort="low"' in argv
    assert argv[-1] == "-" and call["stdin_chars"] == len("SECRET PROMPT TEXT")
    assert not any("SECRET" in a for a in argv)
    assert r.should_pause is False


@pytest.mark.parametrize(
    ("mode", "status", "reason"),
    [
        ("limit", RunStatus.LIMITED, "usage_limit"),
        ("limit_stderr", RunStatus.LIMITED, "usage_limit"),
        ("locked", RunStatus.LIMITED, "usage_limit"),
        ("auth", RunStatus.AUTH, "not_logged_in"),
    ],
)
def test_limits_and_login_pause_without_retrying(
    fake_settings: Callable[..., Settings],
    fake_env: Callable[..., Path],
    mode: str,
    status: RunStatus,
    reason: str,
) -> None:
    log = fake_env(mode)
    r = runner(fake_settings(HUB_CODEX_MAX_ATTEMPTS="3")).run("p")
    assert (r.status, r.reason, r.attempts) == (status, reason, 1)
    assert r.should_pause is True and r.text is None
    assert len(calls_made(log)) == 1


def test_silent_failures_are_retried_then_treated_as_a_limit(
    fake_settings: Callable[..., Settings], fake_env: Callable[..., Path]
) -> None:
    log = fake_env("silent")
    sleeps: list[float] = []
    r = runner(fake_settings(HUB_CODEX_MAX_ATTEMPTS="3", HUB_CODEX_BACKOFF_S="5,20"), sleeps).run("p")
    assert (r.status, r.reason, r.attempts) == (RunStatus.LIMITED, "silent_failure", 3)
    assert sleeps == [5.0, 20.0] and len(calls_made(log)) == 3


def test_retry_then_success(fake_settings: Callable[..., Settings], fake_env: Callable[..., Path]) -> None:
    fake_env("crash,ok")
    sleeps: list[float] = []
    r = runner(fake_settings(HUB_CODEX_MAX_ATTEMPTS="2", HUB_CODEX_BACKOFF_S="7"), sleeps).run("p")
    assert (r.status, r.attempts) == (RunStatus.OK, 2) and sleeps == [7.0]


def test_failures_without_a_known_cause(
    fake_settings: Callable[..., Settings], fake_env: Callable[..., Path]
) -> None:
    fake_env("crash")
    r = runner(fake_settings(HUB_CODEX_MAX_ATTEMPTS="2")).run("p")
    assert (r.status, r.reason, r.attempts) == (RunStatus.FAILED, "exit_2", 2) and not r.should_pause
    fake_env("garbage")
    r2 = runner(fake_settings(HUB_CODEX_MAX_ATTEMPTS="1")).run("p")
    assert (r2.status, r2.reason) == (RunStatus.FAILED, "exit_0")


def test_missing_cli_is_unavailable(fake_settings: Callable[..., Settings], tmp_path: Path) -> None:
    s = fake_settings(HUB_CODEX_BIN=str(tmp_path / "missing-cli"), HUB_CODEX_BIN_ARGS="")
    r = runner(s).run("p")
    assert (r.status, r.reason) == (RunStatus.UNAVAILABLE, "cli_not_started") and r.should_pause


def _alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, check=False
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a killed child that is not reaped yet is a zombie; treat it as gone
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            return f.read().split()[2] != "Z"
    except OSError:
        return True


def test_timeout_kills_the_process_tree(
    fake_settings: Callable[..., Settings], fake_env: Callable[..., Path], tmp_path: Path
) -> None:
    fake_env("sleep_tree")
    t0 = time.monotonic()
    r = runner(fake_settings(HUB_CODEX_TIMEOUT_S="3", HUB_CODEX_MAX_ATTEMPTS="1")).run("p")
    assert (r.status, r.reason) == (RunStatus.FAILED, "timeout")
    assert time.monotonic() - t0 < 30
    pid = int((tmp_path / "pid").read_text(encoding="utf-8"))
    deadline = time.monotonic() + 10
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not _alive(pid), "the CLI's child process outlived the timeout"


class TestParsing:
    def test_model_text_never_counts_as_a_limit(self) -> None:
        stdout = "\n".join(
            json.dumps(e)
            for e in [
                {"type": "item.completed", "item": {"type": "reasoning", "text": "quota exceeded? 429"}},
                {"type": "item.completed", "item": {"type": "agent_message", "text": "usage limit 401"}},
            ]
        )
        text, _, errors, other = parse_events(stdout)
        assert text == "usage limit 401" and errors == [] and other == []

    def test_parse_events_counts_item_types(self) -> None:
        stdout = "\n".join(
            json.dumps(e)
            for e in [
                {"type": "item.started", "item": {"id": "i1", "type": "command_execution"}},
                {"type": "item.completed", "item": {"id": "i1", "type": "command_execution"}},
                {"type": "item.started", "item": {"id": "i2", "type": "web_search"}},  # never completed
                {"type": "item.completed", "item": {"type": "reasoning", "text": "x"}},
                {"type": "item.completed", "item": {"type": "reasoning", "text": "y"}},
                {"type": "item.completed", "item": {"type": "Bad Type!", "text": "z"}},
                {"type": "item.completed", "item": {"id": "i3", "type": "agent_message", "text": "{}"}},
            ]
        )
        items: dict[str, int] = {}
        text, _, _, _ = parse_events(stdout, items)
        assert text == "{}"
        assert items == {
            "command_execution": 1, "web_search": 1, "reasoning": 2, "unknown": 1, "agent_message": 1
        }
        assert parse_events(stdout)[0] == "{}"  # without `items` nothing changes for analysis

    def test_a_run_reports_its_item_types(
        self, fake_settings: Callable[..., Settings], fake_env: Callable[..., Path]
    ) -> None:
        fake_env("ok", reply='{"ok": true}')
        r = runner(fake_settings()).run("prompt")
        assert r.status is RunStatus.OK and r.items == {"reasoning": 1, "agent_message": 1}

    def test_error_events_and_stray_lines(self) -> None:
        stdout = "warning: something\n" + json.dumps({"type": "turn.failed", "error": {"message": "boom"}})
        text, usage, errors, other = parse_events(stdout)
        assert text is None and usage == {} and errors == ["boom"] and other == ["warning: something"]

    @pytest.mark.parametrize(
        ("message", "status"),
        [
            ("You've hit your usage limit", RunStatus.LIMITED),
            ("HTTP 429", RunStatus.LIMITED),
            ("Rate limit reached for requests", RunStatus.LIMITED),
            ("please log in again", RunStatus.AUTH),
            ("401 Unauthorized", RunStatus.AUTH),
            ("Your access token has expired", RunStatus.AUTH),
            ("context window exceeded", None),
            ("connection reset", None),
            ("", None),
        ],
    )
    def test_classify(self, message: str, status: RunStatus | None) -> None:
        assert classify_failure(message) is status


class TestHealthCheck:
    def test_a_recent_real_job_counts_and_spends_nothing(
        self, fake_settings: Callable[..., Settings], fake_env: Callable[..., Path]
    ) -> None:
        log = fake_env("ok")
        r = runner(fake_settings(HUB_HEALTH_FRESH_S="900"))
        r.record_job_success(at=1000.0)
        h = r.health_check(queue_idle=True, now=1000.0 + 899)
        assert (h.status, h.source, h.probed) == ("ok", "recent_job", False)
        assert calls_made(log) == []

    def test_idle_queue_without_a_recent_job_probes(
        self, fake_settings: Callable[..., Settings], fake_env: Callable[..., Path]
    ) -> None:
        log = fake_env("ok")
        r = runner(fake_settings(HUB_HEALTH_FRESH_S="900"))
        r.record_job_success(at=1000.0)
        h = r.health_check(queue_idle=True, now=1000.0 + 901)
        assert (h.status, h.source, h.probed) == ("ok", "probe", True)
        (call,) = calls_made(log)
        assert call["stdin_chars"] == len(HEALTH_PROMPT)

    def test_busy_queue_is_not_probed(
        self, fake_settings: Callable[..., Settings], fake_env: Callable[..., Path]
    ) -> None:
        log = fake_env("ok")
        h = runner(fake_settings()).health_check(queue_idle=False, now=5000.0)
        assert (h.status, h.probed) == ("no_recent_success", False) and calls_made(log) == []

    @pytest.mark.parametrize(
        ("mode", "reply", "status"),
        [
            ("limit", None, "limited"),
            ("auth", None, "auth"),
            ("crash", None, "unhealthy"),
            ("ok", "sure, here you go", "unhealthy"),
            ("ok", '{"ok": false}', "unhealthy"),
        ],
    )
    def test_probe_outcomes(
        self,
        fake_settings: Callable[..., Settings],
        fake_env: Callable[..., Path],
        mode: str,
        reply: str | None,
        status: str,
    ) -> None:
        log = fake_env(mode, reply)
        h = runner(fake_settings(HUB_CODEX_MAX_ATTEMPTS="3")).health_check(queue_idle=True, now=1.0)
        assert (h.status, h.probed) == (status, True)
        assert len(calls_made(log)) == 1  # a probe is one attempt only

    def test_version_pin(self, fake_settings: Callable[..., Settings], fake_env: Callable[..., Path]) -> None:
        fake_env("ok")
        good = runner(fake_settings(HUB_CODEX_VERSION_PIN="9.9.9")).health_check(queue_idle=True, now=1.0)
        assert good.status == "ok" and good.version == "codex-cli 9.9.9"
        bad = runner(fake_settings(HUB_CODEX_VERSION_PIN="1.0.0")).health_check(queue_idle=True, now=1.0)
        assert (bad.status, bad.probed) == ("version_mismatch", False)


def test_fake_cli_runs_with_this_interpreter() -> None:
    assert Path(sys.executable).exists()


# ------------------------------------------------------------------ isolation of the CLI's process
REPO = Path(__file__).resolve().parents[2]
CHILD_ENV = set(CHILD_ENV_BASE)
FAKE_NAMES = {"FAKE_CODEX_MODE", "FAKE_CODEX_STATE", "FAKE_CODEX_LOG", "FAKE_CODEX_REPLY",
              "FAKE_CODEX_PIDFILE"}  # fmt: skip
SECRET_NAMES = ("HUB_DATABASE_URL", "HUB_LOG_SALT", "PGPASSWORD", "GOOGLE_APPLICATION_CREDENTIALS")


def _forbidden(names: list[str]) -> list[str]:
    return [n for n in names if n.upper().startswith(("HUB_", "PG", "GOOGLE_"))]


@pytest.fixture
def parent_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker's own settings and secrets, set in the parent as they would be in production."""
    for name in SECRET_NAMES:
        monkeypatch.setenv(name, "invented-value-that-must-not-leak")
    monkeypatch.setenv("SOME_UNRELATED_VARIABLE", "x")


def test_the_cli_gets_only_allowed_variables_and_an_empty_directory(
    fake_settings: Callable[..., Settings], fake_env: Callable[..., Path], parent_secrets: None
) -> None:
    fake_env("env")
    r = runner(fake_settings()).run("p")
    assert r.status is RunStatus.OK
    report = json.loads(r.text or "")
    names = report["env"]
    assert _forbidden(names) == []
    assert "SOME_UNRELATED_VARIABLE" not in names
    assert {n.upper() for n in names} >= {"PATH", "FAKE_CODEX_MODE"}
    assert all(n.upper() in {*CHILD_ENV, *FAKE_NAMES} for n in names), names
    cwd = Path(report["cwd"])
    assert report["cwd_entries"] == []  # a fresh, empty directory
    assert not cwd.resolve().is_relative_to(REPO)  # never the repository (or the private folder in it)
    assert cwd.name.startswith("hub-model-")
    assert not cwd.exists()  # removed after the run


def test_each_run_gets_its_own_directory(
    fake_settings: Callable[..., Settings], fake_env: Callable[..., Path]
) -> None:
    fake_env("env")
    r = runner(fake_settings())
    first, second = (json.loads(r.run("p").text or "")["cwd"] for _ in range(2))
    assert first != second


def test_the_version_call_is_isolated_too(
    fake_settings: Callable[..., Settings], fake_env: Callable[..., Path], parent_secrets: None
) -> None:
    fake_env("env")
    line = runner(fake_settings()).version()
    assert line is not None
    report = json.loads(line.split(" ", 2)[2])
    assert _forbidden(report["env"]) == [] and "SOME_UNRELATED_VARIABLE" not in report["env"]
    assert not Path(report["cwd"]).exists() and not Path(report["cwd"]).resolve().is_relative_to(REPO)


def test_child_env_never_passes_a_refused_name() -> None:
    parent = {"PATH": "p", "HUB_X": "s", "PGHOST": "s", "GOOGLE_X": "s", "MY_PASSWORD": "s", "Path": "q",
              "CODEX_HOME": "h", "OTHER": "o"}  # fmt: skip
    got = child_env(parent, ["HUB_X", "PGHOST", "MY_PASSWORD", "OTHER"])
    assert got == {"PATH": "p", "Path": "q", "CODEX_HOME": "h", "OTHER": "o"}


@pytest.mark.parametrize(
    "names",
    ["HUB_DATABASE_URL", "hub_log_salt", "PGPASSWORD", "GOOGLE_APPLICATION_CREDENTIALS", "MY_SECRET",
     "DB_PASSWORD", "SUPABASE_KEY", "OK_NAME,HUB_X", "bad name", "1ABC"],
)  # fmt: skip
def test_a_pass_list_with_our_settings_or_secrets_is_refused(names: str) -> None:
    from hub_worker.config import ConfigError, load_settings

    with pytest.raises(ConfigError, match="HUB_CODEX_ENV_PASS"):
        load_settings({"HUB_CODEX_ENV_PASS": names})


def test_an_ordinary_pass_list_is_accepted() -> None:
    from hub_worker.config import load_settings

    assert load_settings({"HUB_CODEX_ENV_PASS": "HTTPS_PROXY, SSL_CERT_FILE"}).codex_env_pass == (
        "HTTPS_PROXY",
        "SSL_CERT_FILE",
    )
    assert load_settings({}).codex_env_pass == ()



def test_a_run_records_when_its_first_event_and_first_message_came(
    fake_settings: Callable[..., Settings], fake_env: Callable[..., Path]
) -> None:
    fake_env("ok", reply='{"calls": []}')
    r = runner(fake_settings()).run("PROMPT")
    assert r.status is RunStatus.OK
    assert r.first_event_s is not None and r.first_message_s is not None and r.end_s is not None
    assert 0 <= r.first_event_s <= r.first_message_s <= r.end_s
