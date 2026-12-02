"""The model gate: how the worker runs the model command line as a different OS user.

Why: the model CLI reads call transcripts, which are untrusted text, and it is an agent. It
must not be able to read the worker's environment (connection strings, the log salt), its key
files or the private content. So the worker (user `hub`) never starts the CLI itself:

  worker (hub) --runs--> hub-model (client, hub) --unix socket--> gate (codexrun) --runs--> codex (codexrun)

- The gate is a small server started by the container entrypoint as user `codexrun`, with an
  environment built from fixed names only (none of the worker's settings or secrets).
- It listens on a unix socket in /run/hub-gate (owner codexrun, group hub, mode 2750): only
  user hub (and root) can reach it, and it also checks the connecting process's uid
  (SO_PEERCRED) and closes any connection that is not from user hub.
- It runs exactly two commands and nothing else: `codex --version`, and
  `codex exec --json --ephemeral --skip-git-repo-check -s read-only -m <model>
  -c model_reasoning_effort="<effort>" -` with the model name and effort checked against fixed
  patterns and the argument list rebuilt by the gate, never passed through. Anything else is
  refused with exit code 64. The prompt travels on stdin, as with a direct run.
- Each run gets a fresh empty working and temporary directory under the gate's own scratch
  folder, removed afterwards, and runs in its own session so the whole process tree can be
  ended. When the client disappears (the worker's timeout kills it, or the worker stops), the
  gate ends the run at once. A run is also ended after HUB_GATE_MAX_SECONDS.
- Nothing of the prompt or the answer is logged: only exit codes, sizes and durations.

The client (`hub-model`, what HUB_CODEX_BIN points at) forwards its arguments and stdin and
replays the gate's stdout, stderr and exit code, so `model_runner.py` works unchanged. Exit codes
of the client itself: 64 refused, 69 gate not reachable, 70 the gate closed the connection
early, 75 the gate is busy.

Wire format (both directions are length-prefixed frames on one stream):
  client -> gate: b"HMG1", u32 length + JSON {"argv": [...]}, u32 length + stdin bytes
  gate -> client: frames of 1 type byte (o = stdout, e = stderr, x = exit) + u32 length + data;
                  the x frame carries the exit code as a signed 32-bit integer and ends the run.

usage: hub_model_gate.py serve | client <codex arguments...>
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence

MAGIC = b"HMG1"
EFFORTS = ("minimal", "low", "medium", "high", "xhigh")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
EFFORT_RE = re.compile(r'model_reasoning_effort="([a-z]+)"')
EXEC_HEAD = ("exec", "--json", "--ephemeral", "--skip-git-repo-check", "-s", "read-only", "-m")
MAX_HEADER = 4096
MAX_PROMPT = 8 * 1024 * 1024
CHUNK = 65536

EXIT_REFUSED = 64
EXIT_UNREACHABLE = 69
EXIT_CLOSED = 70
EXIT_BUSY = 75

# the only variables the CLI's process gets; values come from the gate's own environment, which
# the entrypoint builds from fixed values (`env -i ...`)
CHILD_ENV_NAMES = ("PATH", "HOME", "CODEX_HOME", "LANG", "LC_ALL", "TZ")

DEFAULT_SOCKET = "/run/hub-gate/gate.sock"
DEFAULT_CODEX = "/usr/local/bin/codex"
DEFAULT_SCRATCH = "/tmp/hub-gate"  # noqa: S108 - a private 0700 folder made by the entrypoint


def log(msg: str) -> None:
    print(f"hub-model-gate: {msg}", file=sys.stderr, flush=True)


# --- requests ---------------------------------------------------------------------------------


def parse_request(argv: Sequence[str]) -> list[str] | None:
    """The codex argument list to run for a request, rebuilt from checked parts, or None when
    the request is not one of the two allowed commands."""
    argv = list(argv)
    if argv == ["--version"]:
        return ["--version"]
    if len(argv) != len(EXEC_HEAD) + 4 or tuple(argv[: len(EXEC_HEAD)]) != EXEC_HEAD:
        return None
    model, flag, config, last = argv[len(EXEC_HEAD):]
    if not isinstance(model, str) or not MODEL_RE.fullmatch(model) or flag != "-c" or last != "-":
        return None
    m = EFFORT_RE.fullmatch(config) if isinstance(config, str) else None
    if not m or m.group(1) not in EFFORTS:
        return None
    return [*EXEC_HEAD, model, "-c", f'model_reasoning_effort="{m.group(1)}"', "-"]


def needs_stdin(argv: Sequence[str]) -> bool:
    return list(argv)[:1] == ["exec"]


# --- framing ----------------------------------------------------------------------------------


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        part = sock.recv(min(n - len(buf), CHUNK))
        if not part:
            raise ConnectionError("connection closed")
        buf += part
    return bytes(buf)


def encode_request(argv: Sequence[str], stdin: bytes) -> bytes:
    header = json.dumps({"argv": list(argv)}).encode("utf-8")
    return MAGIC + struct.pack(">I", len(header)) + header + struct.pack(">I", len(stdin)) + stdin


def read_request(sock: socket.socket) -> tuple[list, bytes]:
    if recv_exact(sock, 4) != MAGIC:
        raise ValueError("bad magic")
    (hlen,) = struct.unpack(">I", recv_exact(sock, 4))
    if hlen > MAX_HEADER:
        raise ValueError("header too long")
    header = json.loads(recv_exact(sock, hlen).decode("utf-8"))
    argv = header.get("argv") if isinstance(header, dict) else None
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise ValueError("bad header")
    (slen,) = struct.unpack(">I", recv_exact(sock, 4))
    if slen > MAX_PROMPT:
        raise ValueError("prompt too long")
    return argv, recv_exact(sock, slen) if slen else b""


def frame(kind: bytes, data: bytes) -> bytes:
    return kind + struct.pack(">I", len(data)) + data


def exit_frame(code: int) -> bytes:
    return frame(b"x", struct.pack(">i", code))


# --- server -----------------------------------------------------------------------------------


def _exited(pid: int) -> bool:
    """True once the process has ended, WITHOUT reaping it: until it is reaped its pid (and so
    its process group id) cannot be reused, so the group can be killed safely afterwards."""
    try:
        return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


def peer_uid(conn: socket.socket) -> int | None:
    try:
        creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    except (AttributeError, OSError):
        return None
    return struct.unpack("3i", creds)[1]


class Gate:
    def __init__(self, *, socket_path: str, allow_uid: int, codex: str, scratch: str,
                 max_seconds: float = 900.0, max_runs: int = 6, env: dict[str, str] | None = None) -> None:
        self.socket_path = socket_path
        self.allow_uid = allow_uid
        self.codex = codex
        self.scratch = scratch
        self.max_seconds = max_seconds
        base = os.environ if env is None else env
        self.child_env = {k: base[k] for k in CHILD_ENV_NAMES if base.get(k)}
        self._slots = threading.BoundedSemaphore(max_runs)
        self._live: set[int] = set()
        self._live_lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._stop = threading.Event()

    # lifecycle
    def bind(self) -> None:
        os.makedirs(self.scratch, mode=0o700, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.socket_path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(self.socket_path)
        os.chmod(self.socket_path, 0o660)  # the folder (group hub, 2750) limits who reaches it
        sock.listen(16)
        self._sock = sock

    def serve_forever(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                if self._stop.is_set():
                    return
                raise
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
        with self._live_lock:
            pgids = list(self._live)
        for pgid in pgids:
            with contextlib.suppress(OSError):
                os.killpg(pgid, signal.SIGKILL)

    # one connection
    def _handle(self, conn: socket.socket) -> None:
        with conn:
            uid = peer_uid(conn)
            if uid != self.allow_uid:
                log(f"refused a connection from uid {uid}")
                return
            conn.settimeout(30)
            try:
                argv, stdin = read_request(conn)
            except (ValueError, ConnectionError, OSError, UnicodeDecodeError):
                log("refused a malformed request")
                return
            run = parse_request(argv)
            if run is None:
                log("refused a command that is not allowed")
                self._reply_error(conn, "hub-model: the model gate refused this command\n", EXIT_REFUSED)
                return
            if not self._slots.acquire(blocking=False):
                self._reply_error(conn, "hub-model: the model gate is busy\n", EXIT_BUSY)
                return
            try:
                self._run(conn, run, stdin if needs_stdin(run) else b"")
            finally:
                self._slots.release()

    @staticmethod
    def _reply_error(conn: socket.socket, message: str, code: int) -> None:
        with contextlib.suppress(OSError):
            conn.sendall(frame(b"e", message.encode()) + exit_frame(code))

    def _run(self, conn: socket.socket, args: list[str], stdin: bytes) -> None:
        started = time.monotonic()
        work = tempfile.mkdtemp(prefix="run-", dir=self.scratch)
        env = {**self.child_env, "TMPDIR": work}
        send_lock = threading.Lock()
        client_gone = threading.Event()
        try:
            proc = subprocess.Popen(  # noqa: S603 - fixed binary, argument list rebuilt by parse_request
                [self.codex, *args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=work,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
        except OSError:
            self._reply_error(conn, "hub-model: the model command could not be started\n", 127)
            shutil.rmtree(work, ignore_errors=True)
            return
        with self._live_lock:
            self._live.add(proc.pid)

        def send(data: bytes) -> None:
            if client_gone.is_set():
                return
            try:
                with send_lock:
                    conn.sendall(data)
            except OSError:
                client_gone.set()

        def pump(stream, kind: bytes) -> None:
            fd = stream.fileno()
            while True:
                try:
                    chunk = os.read(fd, CHUNK)
                except OSError:
                    break
                if not chunk:
                    break
                send(frame(kind, chunk))

        def feed() -> None:
            try:
                if stdin:
                    proc.stdin.write(stdin)
                proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

        threads = [threading.Thread(target=pump, args=(proc.stdout, b"o"), daemon=True),
                   threading.Thread(target=pump, args=(proc.stderr, b"e"), daemon=True),
                   threading.Thread(target=feed, daemon=True)]
        for t in threads:
            t.start()
        conn.settimeout(None)
        deadline = started + self.max_seconds
        reason = "exit"
        while not _exited(proc.pid):
            if client_gone.is_set():
                reason = "client gone"
                break
            if time.monotonic() > deadline:
                reason = "time limit"
                break
            try:
                ready, _, _ = select.select([conn], [], [], 0.5)
            except (OSError, ValueError):
                reason = "client gone"
                break
            if ready:
                # the client sends nothing after its request: data or end of stream both mean
                # it is gone (killed by the worker's timeout, or the worker stopped)
                with contextlib.suppress(OSError):
                    conn.recv(1)
                reason = "client gone"
                break
        # end the whole session: the run itself if it is still going, and anything it left behind
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        code = proc.wait()
        for t in threads:
            t.join(timeout=5)
        with self._live_lock:
            self._live.discard(proc.pid)
        shutil.rmtree(work, ignore_errors=True)
        if code < 0:
            code = 128 + (-code)
        if reason == "exit":
            send(exit_frame(code))
        log(f"run {args[0]} ended ({reason}) code={code} prompt_bytes={len(stdin)} "
            f"seconds={time.monotonic() - started:.1f}")


def serve(env: dict[str, str] | None = None) -> int:
    env = dict(os.environ if env is None else env)
    try:
        allow_uid = int(env["HUB_GATE_ALLOW_UID"])
    except (KeyError, ValueError):
        log("HUB_GATE_ALLOW_UID must be the worker user's uid")
        return 2
    if allow_uid == os.getuid():
        log("refusing to serve: the gate must run as a different user than the worker")
        return 2
    gate = Gate(
        socket_path=env.get("HUB_GATE_SOCKET", DEFAULT_SOCKET),
        allow_uid=allow_uid,
        codex=env.get("HUB_GATE_CODEX", DEFAULT_CODEX),
        scratch=env.get("HUB_GATE_SCRATCH", DEFAULT_SCRATCH),
        max_seconds=float(env.get("HUB_GATE_MAX_SECONDS", "900")),
        env=env,
    )

    def stop(signum, frame) -> None:  # noqa: ARG001
        gate.close()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    gate.bind()
    log(f"serving on {gate.socket_path} for uid {allow_uid}")
    gate.serve_forever()
    return 0


# --- client -----------------------------------------------------------------------------------


def client(argv: Sequence[str], *, socket_path: str | None = None, stdin=None, stdout=None, stderr=None) -> int:
    stdin = stdin if stdin is not None else sys.stdin.buffer
    stdout = stdout if stdout is not None else sys.stdout.buffer
    stderr = stderr if stderr is not None else sys.stderr.buffer
    path = socket_path or os.environ.get("HUB_GATE_SOCKET") or DEFAULT_SOCKET
    data = b""
    if needs_stdin(argv):
        data = stdin.read(MAX_PROMPT + 1)
        if len(data) > MAX_PROMPT:
            stderr.write(b"hub-model: the prompt is too long for the model gate\n")
            return EXIT_REFUSED
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(10)
        sock.connect(path)
        sock.sendall(encode_request(argv, data))
        sock.settimeout(None)
        while True:
            kind = sock.recv(1)
            if not kind:
                stderr.write(b"hub-model: the model gate closed the connection\n")
                return EXIT_CLOSED
            (n,) = struct.unpack(">I", recv_exact(sock, 4))
            body = recv_exact(sock, n)
            if kind == b"o":
                stdout.write(body)
                stdout.flush()
            elif kind == b"e":
                stderr.write(body)
                stderr.flush()
            elif kind == b"x" and n == 4:
                return struct.unpack(">i", body)[0]
            else:
                stderr.write(b"hub-model: unexpected answer from the model gate\n")
                return EXIT_CLOSED
    except (FileNotFoundError, ConnectionRefusedError, PermissionError, TimeoutError):
        stderr.write(b"hub-model: the model gate is not reachable\n")
        return EXIT_UNREACHABLE
    except (ConnectionError, OSError):
        stderr.write(b"hub-model: the model gate closed the connection\n")
        return EXIT_CLOSED
    finally:
        sock.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["serve"] and len(args) == 1:
        return serve()
    if args[:1] == ["client"]:
        return client(args[1:])
    print("usage: hub_model_gate.py serve | client <codex arguments...>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
