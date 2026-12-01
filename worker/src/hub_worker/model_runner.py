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
`RunResult.should_pause` is true for the first three non-OK outcomes.

Limits and login problems are read only from error events, stderr and stray non-JSON output,
never from the model's own text, which quotes transcripts and may say anything. A run that
fails with no message at all on every attempt is treated as a probable limit: the approved run
learned that the CLI exits with code 1 and no message when the usage limit is reached.

Timeouts kill the whole process tree (the CLI starts child processes).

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


@dataclass(frozen=True)
class RunResult:
    status: RunStatus
    text: str | None
    usage: Mapping[str, int] = field(default_factory=dict)
    attempts: int = 0
    seconds: float = 0.0
    reason: str = ""  # a short code, never model or transcript text

    @property
    def should_pause(self) -> bool:
        return self.status in (RunStatus.LIMITED, RunStatus.AUTH, RunStatus.UNAVAILABLE)


@dataclass(frozen=True)
class _Attempt:
    status: RunStatus | None  # None = retryable failure
    text: str | None
    usage: Mapping[str, int]
    reason: str


@dataclass(frozen=True)
class HealthResult:
    status: str  # ok | limited | auth | unavailable | unhealthy | no_recent_success | version_mismatch
    source: str  # recent_job | probe | none
    probed: bool
    detail: str
    version: str | None = None


def parse_events(stdout: str) -> tuple[str | None, dict[str, int], list[str], list[str]]:
    """(last agent message, usage, error messages, non-JSON lines) from the JSONL stream."""
    text: str | None = None
    usage: dict[str, int] = {}
    errors: list[str] = []
    other: list[str] = []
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
    ) -> None:
        self.settings = settings
        self._sleep = sleep
        self._clock = clock
        self.last_success_at: float | None = None  # wall-clock time of the last good real job
        # live model processes, so a stop that cannot wait can end them (design 7.12)
        self._procs: set[subprocess.Popen[str]] = set()
        self._procs_lock = threading.Lock()
        self._aborted = False

    @property
    def aborted(self) -> bool:
        return self._aborted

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
        with self._procs_lock:
            if self._aborted:
                return _Attempt(RunStatus.FAILED, None, {}, "stopping")
            try:
                proc = self._spawn(self.command(), cwd)
            except OSError:
                return _Attempt(RunStatus.UNAVAILABLE, None, {}, "cli_not_started")
            self._procs.add(proc)
        try:
            try:
                stdout, stderr = proc.communicate(input=prompt, timeout=self.settings.codex_timeout_s)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
                with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
                    proc.communicate(timeout=15)
                return _Attempt(None, None, {}, "timeout")
            except (OSError, ValueError):
                # the process was ended under us (terminate_all) while its pipes were in use
                return _Attempt(RunStatus.FAILED, None, {}, "stopping")
        finally:
            with self._procs_lock:
                self._procs.discard(proc)
        if self._aborted:
            return _Attempt(RunStatus.FAILED, None, {}, "stopping")
        text, usage, errors, other = parse_events(stdout or "")
        if text:
            return _Attempt(RunStatus.OK, text, usage, "ok")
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
        return RunResult(status, last.text, last.usage, n, seconds, reason)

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
