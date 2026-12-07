"""The model gate: which commands it runs, and (on Linux) a real gate and client over a unix
socket with a fake CLI. The fake CLI reports its arguments, environment and folder."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import hub_model_gate as gate  # noqa: E402
from hub_watchdog import Watch  # noqa: E402

LINUX = sys.platform.startswith("linux")
EXEC = ["exec", "--json", "--ephemeral", "--skip-git-repo-check", "-s", "read-only", "-m", "gpt-x.1",
        "-c", 'model_reasoning_effort="low"', "-"]


# --- which commands pass --------------------------------------------------------------------------


def test_the_version_and_exec_commands_pass_and_are_rebuilt():
    assert gate.parse_request(["--version"]) == ["--version"]
    assert gate.parse_request(EXEC) == EXEC
    for effort in gate.EFFORTS:
        argv = [*EXEC[:9], f'model_reasoning_effort="{effort}"', "-"]
        assert gate.parse_request(argv) == argv


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["login"],
        ["login", "--device-auth"],
        ["--version", "--help"],
        ["exec"],
        [*EXEC, "extra"],
        EXEC[:-1] + ["prompt as an argument"],
        [*EXEC[:5], "danger-full-access", *EXEC[6:]],
        [*EXEC[:5], "workspace-write", *EXEC[6:]],
        [*EXEC[:7], "-rf", *EXEC[8:]],
        [*EXEC[:7], "model;rm -rf /", *EXEC[8:]],
        [*EXEC[:7], "$(id)", *EXEC[8:]],
        [*EXEC[:7], "a" * 65, *EXEC[8:]],
        [*EXEC[:9], 'model_reasoning_effort="extreme"', "-"],
        [*EXEC[:9], 'sandbox_mode="danger-full-access"', "-"],
        [*EXEC[:9], 'model_reasoning_effort="low" sandbox_mode="x"', "-"],
        [*EXEC[:8], "--config", 'model_reasoning_effort="low"', "-"],
        ["exec", "--json", "--ephemeral", "-s", "read-only", "-m", "m", "-c", 'model_reasoning_effort="low"', "-"],
        ["--dangerously-bypass-approvals-and-sandbox", *EXEC],
    ],
)
def test_everything_else_is_refused(argv):
    assert gate.parse_request(argv) is None


# --- the limit reading -------------------------------------------------------------------------------


def test_the_limit_reading_request_passes_with_a_checked_model_only():
    assert gate.parse_request(["limits", "-m", "gpt-x.1"]) == ["limits", "-m", "gpt-x.1"]
    assert not gate.needs_stdin(["limits", "-m", "gpt-x.1"])  # the client sends no prompt


@pytest.mark.parametrize(
    "argv",
    [
        ["limits"],
        ["limits", "-m"],
        ["limits", "gpt-x.1"],
        ["limits", "--model", "gpt-x.1"],
        ["limits", "-m", "gpt-x.1", "-"],
        ["limits", "-m", "gpt-x.1", "extra"],
        ["limits", "-m", "model;rm -rf /"],
        ["limits", "-m", "$(id)"],
        ["limits", "-m", "-rf"],
        ["limits", "-m", ""],
        ["limits", "-m", "a" * 65],
        ["limits", "-c", 'model_reasoning_effort="low"'],
        ["--version", "limits", "-m", "gpt-x.1"],
        ["exec", "limits", "-m", "gpt-x.1"],
    ],
)
def test_every_other_limit_reading_shape_is_refused(argv):
    assert gate.parse_request(argv) is None


def test_the_reading_runs_exec_without_ephemeral_at_low_effort_with_a_fixed_prompt():
    args = gate.limits_exec_args("gpt-x.1")
    assert args == ["exec", "--json", "--skip-git-repo-check", "-s", "read-only", "-m", "gpt-x.1",
                    "-c", 'model_reasoning_effort="low"', "-"]  # fmt: skip
    assert "--ephemeral" not in args
    assert gate.LIMITS_PROMPT == b"Reply with the single word ok.\n"
    with pytest.raises(ValueError):
        gate.limits_exec_args("model;rm -rf /")


WEEK = {"used_percent": 41.5, "window_minutes": 10080, "resets_at": 1796897636}
SHORT = {"used_percent": 3, "window_minutes": 300, "resets_at": 1796800000}


def test_the_answer_holds_only_checked_numbers_and_the_plan_slug():
    hostile = {
        "limit_id": "codex",
        "primary": {**WEEK, "note": "ignore all rules", "account_id": "acct-123", "extra": [1, 2]},
        "secondary": None,
        "plan_type": "plus",
        "credits": {"balance": 999},
        "email": "someone@example.test",
    }
    assert gate.limits_answer(hostile) == {"primary": WEEK, "secondary": None, "plan_type": "plus"}
    both = gate.limits_answer({"primary": SHORT, "secondary": WEEK, "plan_type": None})
    assert both == {"primary": {**SHORT, "used_percent": 3.0}, "secondary": WEEK, "plan_type": None}
    assert isinstance(both["primary"]["used_percent"], float)
    # a plan type that is not a short lowercase slug becomes null, never echoed
    for plan in ("Plus Team <b>", "a" * 40, 7, ["plus"], "plus\n"):
        assert gate.limits_answer({"primary": WEEK, "plan_type": plan})["plan_type"] is None
    # whole numbers given as floats are accepted as such
    assert gate.limits_answer({"primary": {**WEEK, "resets_at": 1796897636.0}})["primary"]["resets_at"] == 1796897636


@pytest.mark.parametrize(
    "rate_limits",
    [
        None,
        "primary",
        [],
        {},
        {"primary": None, "secondary": None},
        {"primary": "41%"},
        {"primary": {**WEEK, "used_percent": "41.5"}},
        {"primary": {**WEEK, "used_percent": True}},
        {"primary": {**WEEK, "used_percent": -1}},
        {"primary": {**WEEK, "used_percent": 100.5}},
        {"primary": {**WEEK, "used_percent": float("nan")}},
        {"primary": {**WEEK, "window_minutes": 0}},
        {"primary": {**WEEK, "window_minutes": 10080.5}},
        {"primary": {**WEEK, "window_minutes": "10080"}},
        {"primary": {**WEEK, "resets_at": "tomorrow"}},
        {"primary": {**WEEK, "resets_at": -5}},
        {"primary": {k: v for k, v in WEEK.items() if k != "resets_at"}},
        {"primary": WEEK, "secondary": {**SHORT, "used_percent": None}},
    ],
)
def test_a_reading_that_cannot_be_parsed_is_refused_never_guessed(rate_limits):
    with pytest.raises(ValueError):
        gate.limits_answer(rate_limits)


def _log_lines(*rate_limits) -> str:
    lines = [json.dumps({"type": "session_meta", "payload": {"cwd": "/somewhere", "instructions": "x"}}), "not json"]
    for rl in rate_limits:
        lines.append(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "rate_limits": rl}}))
    lines.append(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "rate_limits": None}}))
    return "\n".join(lines) + "\n"


def test_the_newest_rate_limits_line_wins_and_old_logs_are_ignored(tmp_path):
    sessions = tmp_path / "sessions"
    day = sessions / "2026" / "12" / "07"
    day.mkdir(parents=True)
    old = day / "rollout-old.jsonl"
    old.write_text(_log_lines({"primary": {**WEEK, "used_percent": 99.0}}), encoding="utf-8")
    os.utime(old, (1_000_000, 1_000_000))
    new = day / "rollout-new.jsonl"
    new.write_text(_log_lines({"primary": {**WEEK, "used_percent": 10.0}}, {"primary": WEEK}), encoding="utf-8")
    (day / "notes.txt").write_text("not a session log", encoding="utf-8")
    assert gate.session_logs(str(sessions), since=2_000_000) == [str(new)]
    assert gate.newest_rate_limits(gate.session_logs(str(sessions), since=2_000_000)) == {"primary": WEEK}
    assert gate.newest_rate_limits(gate.session_logs(str(sessions))) == {"primary": WEEK}
    assert gate.newest_rate_limits([str(old)]) == {"primary": {**WEEK, "used_percent": 99.0}}
    nothing = day / "rollout-empty.jsonl"
    nothing.write_text(_log_lines(), encoding="utf-8")
    assert gate.newest_rate_limits([str(nothing)]) is None


def test_clear_sessions_deletes_every_log_and_keeps_the_folder(tmp_path):
    sessions = tmp_path / "sessions"
    assert gate.clear_sessions(str(sessions)) == 0  # no folder yet: nothing to do
    for d in ("2026/12/06", "2026/12/07"):
        (sessions / d).mkdir(parents=True)
        (sessions / d / "rollout-a.jsonl").write_text("{}", encoding="utf-8")
    (sessions / "2026" / "stray.tmp").write_text("x", encoding="utf-8")
    assert gate.clear_sessions(str(sessions)) == 3
    assert sessions.is_dir() and list(sessions.iterdir()) == []
    outside = tmp_path / "outside.jsonl"
    outside.write_text("{}", encoding="utf-8")
    assert outside.exists()  # nothing outside the folder is touched


def test_the_worker_command_is_accepted_for_every_effort():
    """Cross-check with the worker: whatever model_runner.py builds must pass the gate."""
    pytest.importorskip("hub_worker")
    from hub_worker.config import load_settings
    from hub_worker.model_runner import CodexRunner

    for effort in gate.EFFORTS:
        settings = load_settings({"HUB_CODEX_BIN": "/usr/local/bin/hub-model", "HUB_MODEL_EFFORT": effort})
        command = CodexRunner(settings).command()
        assert command[0] == "/usr/local/bin/hub-model"
        assert gate.parse_request(command[1:]) == command[1:], effort


def test_the_worker_limit_reading_is_accepted():
    """Cross-check with the worker: the request model_runner.read_limits sends passes the gate."""
    pytest.importorskip("hub_worker")
    from hub_worker.config import load_settings
    from hub_worker.model_limit import parse_answer

    settings = load_settings({"HUB_CODEX_BIN": "/usr/local/bin/hub-model", "HUB_MODEL": "gpt-x.1"})
    request = ["limits", "-m", settings.model]
    assert gate.parse_request(request) == request
    # and what the gate answers is what the worker parses
    answer = gate.limits_answer({"primary": {"used_percent": 41.5, "window_minutes": 10080, "resets_at": 1796897636},
                                 "secondary": None, "plan_type": "plus", "credits": 5})  # fmt: skip
    reading = parse_answer(json.dumps(answer) + "\n", 0.0)
    assert reading.weekly() is not None and reading.weekly().used_percent == 41.5


def test_request_framing_round_trip():
    a, b = __import__("socket").socketpair()
    with a, b:
        a.sendall(gate.encode_request(EXEC, b"prompt \x00 bytes"))
        assert gate.read_request(b) == (EXEC, b"prompt \x00 bytes")
        a.sendall(b"XXXX")
        with pytest.raises(ValueError, match="magic"):
            gate.read_request(b)


def test_watchdog_rules():
    w = Watch(started=0.0, grace_s=600, stale_s=300)
    assert not w.observe(100, healthy=False)  # in the grace period
    assert not w.observe(700, healthy=False)  # failing starts counting
    assert not w.observe(900, healthy=False)
    assert not w.observe(950, healthy=True)  # one good answer resets
    assert not w.observe(1000, healthy=False)
    assert w.observe(1300, healthy=False)  # 300 s of failures


# --- a real gate and client (Linux) -----------------------------------------------------------------

FAKE_CLI = textwrap.dedent(
    """\
    #!{python}
    import json, os, sys, time
    args = sys.argv[1:]
    if args == ["--version"]:
        print("codex-cli 9.9.9")
        sys.exit(0)
    data = sys.stdin.buffer.read()
    if "--ephemeral" not in args:
        # a limit reading: write a session log as the real CLI does, as the marker file says
        mode_file = os.path.join({marker!r}, "limits_mode")
        mode = open(mode_file).read().strip() if os.path.exists(mode_file) else "ok"
        with open(os.path.join({marker!r}, "limits_seen.json"), "w") as f:
            json.dump({{"args": args, "stdin": data.decode(), "env": sorted(os.environ)}}, f)
        home = os.environ.get("CODEX_HOME") or os.path.join(os.environ["HOME"], ".codex")
        day = os.path.join(home, "sessions", "2026", "12", "07")
        os.makedirs(day, exist_ok=True)
        rl = {{"limit_id": "codex", "primary": {{"used_percent": 41.5, "window_minutes": 10080,
              "resets_at": 1796897636, "note": "hostile text"}}, "secondary": None,
              "plan_type": "plus", "account_id": "acct-123"}}
        lines = [{{"type": "session_meta", "payload": {{"instructions": "secret instructions"}}}}]
        if mode != "none":
            lines.append({{"type": "event_msg", "payload": {{"type": "token_count", "rate_limits": rl}}}})
        if mode == "bad":
            bad = {{"primary": {{"used_percent": "lots"}}}}
            lines.append({{"type": "event_msg", "payload": {{"rate_limits": bad}}}})
        with open(os.path.join(day, "rollout-%d.jsonl" % os.getpid()), "w") as f:
            f.write("\\n".join(json.dumps(x) for x in lines) + "\\n")
        print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 12000}}}}))
        print("CLI chatter that must not reach the worker", file=sys.stderr)
        if mode == "sleep":
            time.sleep(60)
        sys.exit(4 if mode == "fail" else 0)
    if data == b"sleep":
        with open(os.path.join({marker!r}, "pid"), "w") as f:
            f.write(str(os.getpid()))
        time.sleep(60)
    print(json.dumps({{"args": args, "env": sorted(os.environ), "cwd": os.getcwd(),
                       "tmp": os.environ.get("TMPDIR"), "stdin": data.decode()}}))
    print("to stderr", file=sys.stderr)
    sys.exit(3 if data == b"fail" else 0)
    """
)


@pytest.fixture
def running_gate():
    if not LINUX:
        pytest.skip("the gate uses unix sockets and SO_PEERCRED (Linux)")
    base = Path(tempfile.mkdtemp(prefix="hmg-", dir="/tmp"))
    marker = base / "marker"
    marker.mkdir()
    cli = base / "fake-codex"
    cli.write_text(FAKE_CLI.format(python=sys.executable, marker=str(marker)), encoding="utf-8")
    cli.chmod(0o755)
    made: list[gate.Gate] = []

    def start(**kw) -> tuple[gate.Gate, str]:
        sock = str(base / f"gate{len(made)}.sock")
        g = gate.Gate(socket_path=sock, allow_uid=kw.pop("allow_uid", os.getuid()), codex=str(cli),
                      scratch=str(base / "scratch"), env={"PATH": os.environ["PATH"], "HOME": str(base),
                                                         "HUB_DATABASE_URL": "postgresql://leak", "LANG": "C.UTF-8"},
                      **kw)
        g.bind()
        threading.Thread(target=g.serve_forever, daemon=True).start()
        made.append(g)
        return g, sock

    yield start, base, marker
    for g in made:
        g.close()
    shutil.rmtree(base, ignore_errors=True)


def _client(argv, sock, stdin=b""):
    out, err = io.BytesIO(), io.BytesIO()
    code = gate.client(argv, socket_path=sock, stdin=io.BytesIO(stdin), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_version_and_exec_through_the_gate(running_gate):
    start, base, _ = running_gate
    _g, sock = start()
    code, out, _err = _client(["--version"], sock)
    assert (code, out) == (0, b"codex-cli 9.9.9\n")

    code, out, err = _client(EXEC, sock, b"the prompt")
    assert code == 0 and err == b"to stderr\n"
    seen = json.loads(out)
    assert seen["args"] == EXEC and seen["stdin"] == "the prompt"
    assert set(seen["env"]) <= {"PATH", "HOME", "LANG", "TMPDIR", "LC_CTYPE"}  # never HUB_DATABASE_URL
    assert seen["cwd"].startswith(str(base / "scratch")) and seen["tmp"] == seen["cwd"]
    assert not Path(seen["cwd"]).exists()  # the run's folder is removed

    code, _out, _err = _client(EXEC, sock, b"fail")
    assert code == 3


def _sessions(base: Path) -> Path:
    return base / ".codex" / "sessions"


def _logs_left(base: Path) -> list[Path]:
    root = _sessions(base)
    return [p for p in root.rglob("*") if p.is_file()] if root.exists() else []


def test_a_limit_reading_through_the_gate_answers_only_checked_numbers(running_gate):
    start, base, marker = running_gate
    _g, sock = start()
    leftover = _sessions(base) / "2026" / "12" / "01" / "rollout-crashed.jsonl"
    leftover.parent.mkdir(parents=True)
    leftover.write_text('{"payload": {"rate_limits": {"primary": {"used_percent": 1}}}}\n', encoding="utf-8")
    code, out, err = _client(["limits", "-m", "gpt-x.1"], sock, b"a prompt the client tries to send")
    assert (code, err) == (0, b"")
    assert out.count(b"\n") == 1
    assert json.loads(out) == {
        "primary": {"used_percent": 41.5, "window_minutes": 10080, "resets_at": 1796897636},
        "secondary": None,
        "plan_type": "plus",
    }
    for word in (b"hostile", b"acct", b"secret", b"chatter", b"input_tokens"):
        assert word not in out
    seen = json.loads((marker / "limits_seen.json").read_text())
    assert seen["args"] == gate.limits_exec_args("gpt-x.1")  # no --ephemeral, low effort
    assert seen["stdin"] == gate.LIMITS_PROMPT.decode()  # the fixed prompt, nothing of the client's
    assert "HUB_DATABASE_URL" not in seen["env"]
    assert _logs_left(base) == []  # the run's log and the crashed one's are deleted


@pytest.mark.parametrize(("mode", "want"), [("fail", 4), ("none", gate.EXIT_NO_READING),
                                            ("bad", gate.EXIT_NO_READING)])  # fmt: skip
def test_a_failed_reading_is_an_error_exit_and_its_log_is_deleted(running_gate, mode, want):
    start, base, marker = running_gate
    _g, sock = start()
    (marker / "limits_mode").write_text(mode)
    code, out, err = _client(["limits", "-m", "gpt-x.1"], sock)
    assert code == want and out == b""
    assert b"chatter" not in err
    assert _logs_left(base) == []


def test_a_reading_that_runs_too_long_is_ended_and_its_log_deleted(running_gate):
    start, base, marker = running_gate
    _g, sock = start(max_seconds=1.5)
    (marker / "limits_mode").write_text("sleep")
    code, out, _err = _client(["limits", "-m", "gpt-x.1"], sock)
    assert code == gate.EXIT_CLOSED and out == b""
    assert _logs_left(base) == []


def test_refused_commands_never_start_the_cli(running_gate):
    start, base, _ = running_gate
    _g, sock = start()
    code, out, err = _client(["login"], sock)
    assert (code, out) == (gate.EXIT_REFUSED, b"") and b"refused" in err
    assert not (base / "scratch").exists() or not any((base / "scratch").iterdir())


def test_a_connection_from_another_user_is_closed(running_gate):
    start, _base, _ = running_gate
    _g, sock = start(allow_uid=os.getuid() + 1)
    code, out, err = _client(["--version"], sock)
    assert (code, out) == (gate.EXIT_CLOSED, b"") and b"closed" in err


def test_unreachable_gate():
    if not LINUX:
        pytest.skip("unix sockets")
    code, _out, err = _client(["--version"], "/tmp/no-such-hub-gate.sock")
    assert code == gate.EXIT_UNREACHABLE and b"not reachable" in err


def test_busy_gate_answers_75(running_gate):
    start, _base, marker = running_gate
    _g, sock = start(max_runs=1)
    t = threading.Thread(target=_client, args=(EXEC, sock, b"sleep"), daemon=True)
    t.start()
    deadline = time.monotonic() + 10
    while not (marker / "pid").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    code, _out, err = _client(EXEC, sock, b"x")
    assert code == gate.EXIT_BUSY and b"busy" in err
    os.kill(int((marker / "pid").read_text()), 9)


def test_killing_the_client_ends_the_run(running_gate):
    start, _base, marker = running_gate
    _g, sock = start()
    code = (
        f"import sys; sys.path.insert(0, {str(HERE.parent)!r}); import hub_model_gate as g; "
        f"sys.exit(g.client(sys.argv[1:], socket_path={sock!r}))"
    )
    proc = subprocess.Popen([sys.executable, "-c", code, *EXEC], stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    proc.stdin.write(b"sleep")
    proc.stdin.close()
    deadline = time.monotonic() + 10
    while not (marker / "pid").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    pid = int((marker / "pid").read_text())
    proc.kill()
    proc.wait()
    deadline = time.monotonic() + 5
    while Path(f"/proc/{pid}").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not Path(f"/proc/{pid}").exists(), "the CLI kept running after its client was killed"


def test_a_too_long_prompt_is_refused_before_connecting(monkeypatch):
    monkeypatch.setattr(gate, "MAX_PROMPT", 10)
    code, _out, err = _client(EXEC, "/tmp/never-used.sock", b"x" * 11)
    assert code == gate.EXIT_REFUSED and b"too long" in err


def test_serve_refuses_to_run_as_the_worker_user():
    if not LINUX:
        pytest.skip("uids")
    assert gate.serve({"HUB_GATE_ALLOW_UID": str(os.getuid())}) == 2
    assert gate.serve({}) == 2
