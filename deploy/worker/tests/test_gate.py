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


def test_the_two_allowed_commands_pass_and_are_rebuilt():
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
