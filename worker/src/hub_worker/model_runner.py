"""Runs the model through the `codex exec` command line (design 7.9).

One call: `<codex> exec --json --ephemeral --skip-git-repo-check -s read-only -m <model>
-c model_reasoning_effort="<effort>" -`, with the prompt on stdin (never on the command line),
the same invocation the approved pipeline used. The JSON event stream is read for the last
agent message and the token usage.

Outcomes (`RunStatus`):
  OK           the model answered (the caller still validates the answer)
  LIMITED      a usage limit, rate limit or account lock: the caller pauses the queue
  AUTH         not logged in or the login expired: the caller pauses and alerts (a person must
               run `codex login`)
  UNAVAILABLE  the command could not be started: the caller pauses and alerts
  FAILED       timeouts or failures with no recognisable cause, after the bounded retries
  HELD         the weekly limit floor (model_limit) let no call run: the floor is reached, or no
               valid limit reading could be taken. The CLI was not started; the caller lets the
               work wait without counting an attempt
`RunResult.should_pause` is true for LIMITED, AUTH, UNAVAILABLE and HELD.

The weekly limit floor: when HUB_MODEL_WEEKLY_MIN_LEFT_PCT is set, `_once_in` asks the runner's
`model_limit.LimitGuard` before EVERY start of the CLI for a prompt (the one place every model
call of the worker passes) and starts nothing when it holds. `read_limits()` takes the guard's
readings through the model gate's `limits -m <model>` request.

Limits and login problems are read only from error events, stderr and stray non-JSON output,
never from the model's own text, which quotes transcripts and may say anything. A run that
fails with no message at all on every attempt is treated as a probable limit: the approved run
learned that the CLI exits with code 1 and no message when the usage limit is reached.

Timeouts kill the whole process tree (the CLI starts child processes).

Timing: the event stream is read as it arrives, so each attempt also records the seconds from the
start of the process to its first JSON event, to its first `agent_message` item, and to its end
(`RunResult.first_event_s`, `first_message_s`, `end_s`; None when not seen). Numbers only.

Isolation: the prompt holds transcripts, which are untrusted text, and the CLI is an agent. Its
process gets only the environment variables of `config.CHILD_ENV_BASE` plus the names listed in
HUB_CODEX_ENV_PASS (none of the worker's own settings or secrets can be listed), and it runs in a
fresh empty temporary directory made for that one run and removed afterwards, never in the
repository or the private directory. Running it as a separate OS user is a deployment step
(README).

Health check (design 7.9 with review note N2): a successful real job within the freshness
window counts as a pass and spends nothing; otherwise, when the queue is idle, one tiny fixed
probe runs; when the queue is busy and nothing has succeeded within the window, the check
reports that without probing, so it never competes with real work for the allowance.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from hub_worker.config import CHILD_ENV_BASE, Settings, refused_env_name
from hub_worker.logs import get_logger
from hub_worker.model_limit import LimitGuard, LimitReading, LimitUnreadable, default_guard, parse_answer

log = get_logger(__name__)

HEALTH_PROMPT = 'Reply with exactly this JSON and nothing else: {"ok": true}'

_AUTH = re.compile(
    r"not logged in|log ?in required|please (?:log|sign) ?in|codex login|unauthori[sz]ed|\b401\b"
    r"|authentication|token (?:has )?expired|session expired|refresh token",
    re.IGNORECASE,
)
_LIMIT = re.compile(
    r"rate.?limit|usage limit|limit reached|\b429\b|quota|too many requests|try again later"
    r"|account (?:is )?(?:temporarily )?locked",
    re.IGNORECASE,
)


class RunStatus(StrEnum):
    OK = "ok"
    LIMITED = "limited"
    AUTH = "auth"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"
    HELD = "held"


@dataclass(frozen=True)
class RunResult:
    status: RunStatus
    text: str | None
    usage: Mapping[str, int] = field(default_factory=dict)
    attempts: int = 0
    seconds: float = 0.0
    reason: str = ""  # a short code, never model or transcript text
    # how many items of each type the run's event stream held (agent_message, reasoning, and any
    # tool use such as command_execution); the type names come from the CLI, never from the model
    items: Mapping[str, int] = field(default_factory=dict)
    # the last attempt's timing: seconds from the process start to its first JSON event, to its
    # first agent_message item, and to its end (None: not seen, or no process ran)
    first_event_s: float | None = None
    first_message_s: float | None = None
    end_s: float | None = None

    @property
    def should_pause(self) -> bool:
        return self.status in (RunStatus.LIMITED, RunStatus.AUTH, RunStatus.UNAVAILABLE, RunStatus.HELD)


@dataclass(frozen=True)
class _Attempt:
    status: RunStatus | None  # None = retryable failure
    text: str | None
    usage: Mapping[str, int]
    reason: str
    items: Mapping[str, int] = field(default_factory=dict)
    timing: tuple[float | None, float | None, float | None] = (None, None, None)


@dataclass
class _Marks:
    """When the stream showed its first JSON event and its first agent_message (seconds)."""

    first_event: float | None = None
    first_message: float | None = None
    end: float | None = None

    def see(self, line: str, at: float) -> None:
        if self.first_message is not None:
            return
        text = line.strip()
        if not text.startswith("{"):
            return
        try:
            ev = json.loads(text)
        except ValueError:
            return
        if not isinstance(ev, dict):
            return
        if self.first_event is None:
            self.first_event = round(at, 2)
        kind, item = ev.get("type"), ev.get("item")
        is_item = isinstance(kind, str) and kind.startswith("item.") and isinstance(item, dict)
        if is_item and item.get("type") == "agent_message":
            self.first_message = round(at, 2)

    @property
    def timing(self) -> tuple[float | None, float | None, float | None]:
        return (self.first_event, self.first_message, self.end)


def _exchange(proc: subprocess.Popen[str], prompt: str, timeout_s: float, marks: _Marks) -> tuple[str, str]:
    """Send the prompt and read both streams as they come (threads, so neither pipe can fill
    and block the other), marking the times in `marks`. Raises subprocess.TimeoutExpired when the
    process, or a child still holding its pipes, outlives `timeout_s`."""
    start = time.monotonic()
    out: list[str] = []
    err: list[str] = []

    def read_out() -> None:
        with contextlib.suppress(OSError, ValueError):
            assert proc.stdout is not None
            for line in proc.stdout:
                out.append(line)
                marks.see(line, time.monotonic() - start)

    def read_err() -> None:
        with contextlib.suppress(OSError, ValueError):
            assert proc.stderr is not None
            err.append(proc.stderr.read())

    def write_in() -> None:
        with contextlib.suppress(OSError, ValueError):
            assert proc.stdin is not None
            proc.stdin.write(prompt)
            proc.stdin.close()

    threads = [threading.Thread(target=f, daemon=True) for f in (write_in, read_out, read_err)]
    for t in threads:
        t.start()
    deadline = start + timeout_s
    proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    if any(t.is_alive() for t in threads[1:]):
        raise subprocess.TimeoutExpired(proc.args, timeout_s)
    marks.end = round(time.monotonic() - start, 2)
    return "".join(out), "".join(err)


@dataclass(frozen=True)
class HealthResult:
    # ok | limited | auth | unavailable | unhealthy | no_recent_success | version_mismatch | held
    status: str
    source: str  # recent_job | probe | none
    probed: bool
    detail: str
    version: str | None = None


_ITEM_TYPE = re.compile(r"[a-z][a-z0-9_]{0,39}")


def _item_type(item: Mapping[str, object]) -> str:
    """An item's type as a short code; anything that is not one counts as `unknown`."""
    t = item.get("type")
    return t if isinstance(t, str) and _ITEM_TYPE.fullmatch(t) else "unknown"


def parse_events(
    stdout: str, items: dict[str, int] | None = None
) -> tuple[str | None, dict[str, int], list[str], list[str]]:
    """(last agent message, usage, error messages, non-JSON lines) from the JSONL stream. When
    `items` is given it receives how many items of each type the stream held: an item with an id
    counts once whatever events it had (started, updated, completed), one without an id counts
    per completed event."""
    text: str | None = None
    usage: dict[str, int] = {}
    errors: list[str] = []
    other: list[str] = []
    by_id: dict[str, str] = {}
    anonymous: dict[str, int] = {}
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            other.append(line)
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("type")
        if isinstance(kind, str) and kind.startswith("item.") and isinstance(ev.get("item"), dict):
            it = ev["item"]
            item_id = it.get("id")
            if isinstance(item_id, str) and item_id:
                by_id[item_id] = _item_type(it)
            elif kind == "item.completed":
                t = _item_type(it)
                anonymous[t] = anonymous.get(t, 0) + 1
        if kind == "item.completed":
            item = ev.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text"):
                text = item["text"]
            elif item.get("type") == "error" and item.get("message"):
                errors.append(str(item["message"]))
        elif kind == "turn.completed":
            u = ev.get("usage") or {}
            usage = {
                "input_tokens": int(u.get("input_tokens", 0) or 0),
                "cached_input_tokens": int(u.get("cached_input_tokens", 0) or 0),
                "output_tokens": int(u.get("output_tokens", 0) or 0),
                "reasoning_output_tokens": int(u.get("reasoning_output_tokens", 0) or 0),
            }
        elif kind == "error" and ev.get("message"):
            errors.append(str(ev["message"]))
        elif kind == "turn.failed":
            err = ev.get("error") or {}
            if err.get("message"):
                errors.append(str(err["message"]))
    if items is not None:
        for t in by_id.values():
            items[t] = items.get(t, 0) + 1
        for t, n in anonymous.items():
            items[t] = items.get(t, 0) + n
    return text, usage, errors, other


def classify_failure(messages: str) -> RunStatus | None:
    """AUTH or LIMITED when the CLI's own messages say so; None otherwise."""
    if _AUTH.search(messages):
        return RunStatus.AUTH
    if _LIMIT.search(messages):
        return RunStatus.LIMITED
    return None


def child_env(parent: Mapping[str, str], extra_names: Iterable[str] = ()) -> dict[str, str]:
    """The environment of the model CLI's process: only the allowed names that are set in the
    parent. Names are compared without case (Windows ignores it). A refused name never passes,
    even if it was listed (load_settings already refuses such a list)."""
    allowed = {n.upper() for n in (*CHILD_ENV_BASE, *extra_names) if not refused_env_name(n)}
    return {k: v for k, v in parent.items() if k.upper() in allowed and not refused_env_name(k)}


@contextlib.contextmanager
def scratch_dir() -> Iterator[str]:
    """A fresh empty directory for one run of the CLI, removed afterwards."""
    path = tempfile.mkdtemp(prefix="hub-model-")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=15,
                check=False,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    with contextlib.suppress(OSError):
        proc.kill()


class CodexRunner:
    def __init__(
        self,
        settings: Settings,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        guard: LimitGuard | None = None,
    ) -> None:
        self.settings = settings
        self._sleep = sleep
        self._clock = clock
        # the weekly limit floor: the shared guard when given, else one of its own while the floor
        # is on (never none then), reading through this runner
        self.guard: LimitGuard | None = guard or default_guard(settings, self.read_limits)
        self.last_success_at: float | None = None  # wall-clock time of the last good real job
        # live model processes, so a stop that cannot wait can end them (design 7.12)
        self._procs: set[subprocess.Popen[str]] = set()
        self._procs_lock = threading.Lock()
        self._aborted = False

    @property
    def aborted(self) -> bool:
        return self._aborted

    def use_guard(self, guard: LimitGuard | None) -> None:
        """Use this (shared) weekly-limit guard; None keeps the runner's own."""
        if guard is not None:
            self.guard = guard

    def terminate_all(self) -> int:
        """End every running model process tree and refuse to start new ones. Used when the
        process must stop before in-flight work finishes; the jobs come back by lease expiry.
        Returns how many processes were ended."""
        with self._procs_lock:
            self._aborted = True
            procs = list(self._procs)
        for proc in procs:
            _kill_tree(proc)
        if procs:
            log.warning("ended %d running model processes at stop", len(procs))
        return len(procs)

    def command(self) -> list[str]:
        s = self.settings
        return [
            *s.codex_command,
            "exec",
            "--json",
            "--ephemeral",
            "--skip-git-repo-check",
            "-s",
            "read-only",
            "-m",
            s.model,
            "-c",
            f'model_reasoning_effort="{s.effort}"',
            "-",
        ]

    def env(self) -> dict[str, str]:
        return child_env(os.environ, self.settings.codex_env_pass)

    def _spawn(self, args: list[str], cwd: str) -> subprocess.Popen[str]:
        kwargs: dict[str, object] = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        return subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.env(),
            cwd=cwd,
            **kwargs,  # type: ignore[call-overload]
        )

    def _once(self, prompt: str) -> _Attempt:
        with scratch_dir() as cwd:
            return self._once_in(prompt, cwd)

    def _once_in(self, prompt: str, cwd: str) -> _Attempt:
        if self._aborted:
            return _Attempt(RunStatus.FAILED, None, {}, "stopping")
        # the weekly limit floor, before every start of the CLI for a prompt (model_limit)
        if self.guard is not None:
            hold = self.guard.admit()
            if hold is not None:
                return _Attempt(RunStatus.HELD, None, {}, f"held_{hold.reason}")
        with self._procs_lock:
            if self._aborted:
                return _Attempt(RunStatus.FAILED, None, {}, "stopping")
            try:
                proc = self._spawn(self.command(), cwd)
            except OSError:
                return _Attempt(RunStatus.UNAVAILABLE, None, {}, "cli_not_started")
            self._procs.add(proc)
        marks = _Marks()
        try:
            try:
                stdout, stderr = _exchange(proc, prompt, self.settings.codex_timeout_s, marks)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
                with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
                    proc.wait(timeout=15)  # the reader threads end at the pipes' end
                return _Attempt(None, None, {}, "timeout", timing=marks.timing)
            except (OSError, ValueError):
                # the process was ended under us (terminate_all) while its pipes were in use
                return _Attempt(RunStatus.FAILED, None, {}, "stopping")
        finally:
            with self._procs_lock:
                self._procs.discard(proc)
        if self._aborted:
            return _Attempt(RunStatus.FAILED, None, {}, "stopping")
        items: dict[str, int] = {}
        text, usage, errors, other = parse_events(stdout or "", items)
        if text:
            return _Attempt(RunStatus.OK, text, usage, "ok", items, marks.timing)
        status = classify_failure("\n".join([*errors, stderr or "", *other]))
        if status is RunStatus.AUTH:
            return _Attempt(status, None, usage, "not_logged_in")
        if status is RunStatus.LIMITED:
            return _Attempt(status, None, usage, "usage_limit")
        if not errors and not (stderr or "").strip() and not other:
            return _Attempt(None, None, usage, "no_message")
        return _Attempt(None, None, usage, f"exit_{proc.returncode}")

    def run(self, prompt: str, *, max_attempts: int | None = None) -> RunResult:
        attempts = max_attempts or self.settings.codex_max_attempts
        backoff = self.settings.codex_backoff_s
        start = self._clock()
        reasons: list[str] = []
        last = _Attempt(None, None, {}, "not_run")
        for i in range(attempts):
            if i:
                self._sleep(backoff[min(i - 1, len(backoff) - 1)])
            last = self._once(prompt)
            reasons.append(last.reason)
            if last.status is not None:
                break
        seconds = round(self._clock() - start, 2)
        n = len(reasons)
        if last.status is not None:
            status, reason = last.status, last.reason
        elif all(r == "no_message" for r in reasons):
            status, reason = RunStatus.LIMITED, "silent_failure"  # the approved run's lesson
        else:
            status, reason = RunStatus.FAILED, last.reason
        log.info(
            "model run status=%s reason=%s attempts=%d seconds=%.1f input_tokens=%d output_tokens=%d",
            status.value,
            reason,
            n,
            seconds,
            last.usage.get("input_tokens", 0),
            last.usage.get("output_tokens", 0),
        )
        first_event, first_message, end = last.timing
        return RunResult(
            status, last.text, last.usage, n, seconds, reason, last.items, first_event, first_message, end
        )

    def read_limits(self) -> LimitReading:
        """One limit reading through the model gate (`<codex> limits -m <model>`): the gate runs a
        tiny no-data call and answers with checked figures only (deploy/worker/hub_model_gate.py).
        Raises LimitUnreadable with a short code when it fails or the answer does not parse."""
        args = [*self.settings.codex_command, "limits", "-m", self.settings.model]
        started = time.monotonic()
        with scratch_dir() as cwd:
            with self._procs_lock:
                if self._aborted:
                    raise LimitUnreadable("stopping")
                try:
                    proc = self._spawn(args, cwd)
                except OSError as e:
                    raise LimitUnreadable("cli_not_started") from e
                self._procs.add(proc)
            try:
                try:
                    stdout, _stderr = proc.communicate(input="", timeout=self.settings.codex_timeout_s)
                except subprocess.TimeoutExpired as e:
                    _kill_tree(proc)
                    with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
                        proc.communicate(timeout=15)
                    raise LimitUnreadable("timeout") from e
                except (OSError, ValueError) as e:
                    raise LimitUnreadable("stopping") from e
            finally:
                with self._procs_lock:
                    self._procs.discard(proc)
        seconds = time.monotonic() - started
        if proc.returncode != 0:
            log.info("model limit reading failed: exit=%d seconds=%.1f", proc.returncode, seconds)
            raise LimitUnreadable(f"exit_{proc.returncode}")
        log.info("model limit reading taken: seconds=%.1f", seconds)
        return parse_answer(stdout or "", time.time())

    def record_job_success(self, at: float | None = None) -> None:
        """Call after a real job's answer passed validation; the health check reuses it."""
        self.last_success_at = time.time() if at is None else at

    def version(self) -> str | None:
        """The CLI's version line, or None. Spends no tokens."""
        try:
            with scratch_dir() as cwd:
                r = subprocess.run(
                    [*self.settings.codex_command, "--version"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                    check=False,
                    env=self.env(),
                    cwd=cwd,
                )
        except (OSError, subprocess.SubprocessError):
            return None
        first = (r.stdout or "").strip().splitlines()
        return first[0].strip() if r.returncode == 0 and first else None

    def health_check(self, *, queue_idle: bool, now: float | None = None) -> HealthResult:
        now = time.time() if now is None else now
        version = None
        if self.settings.codex_version_pin:
            version = self.version()
            if version is None or self.settings.codex_version_pin not in version:
                return HealthResult(
                    "version_mismatch", "none", False, "CLI version is not the pinned one", version
                )
        last = self.last_success_at
        if last is not None and 0 <= now - last <= self.settings.health_fresh_s:
            return HealthResult("ok", "recent_job", False, "a real job succeeded within the window", version)
        hold = self.guard.holding(now) if self.guard is not None else None
        if hold is not None:
            what = "weekly limit floor reached" if hold.reason == "floor" else "no valid limit reading"
            return HealthResult("held", "none", False, f"model calls held: {what}", version)
        if not queue_idle:
            return HealthResult(
                "no_recent_success",
                "none",
                False,
                "queue busy and no job succeeded within the window",
                version,
            )
        r = self.run(HEALTH_PROMPT, max_attempts=1)
        if r.status is not RunStatus.OK:
            status = "unhealthy" if r.status is RunStatus.FAILED else r.status.value
            return HealthResult(status, "probe", True, f"probe {r.reason}", version)
        try:
            ok = json.loads((r.text or "").strip()) == {"ok": True}
        except ValueError:
            ok = False
        if not ok:
            return HealthResult("unhealthy", "probe", True, "probe answer is not the expected JSON", version)
        return HealthResult("ok", "probe", True, "probe answered", version)
