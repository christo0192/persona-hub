"""The `chat` loop body: claims chat requests and answers them (one or two slots).

Per tick, each slot repeats until nothing is claimable, the process stops or the runner is aborted:
publish the status row; stop when chat is not open (outside the window, at or after the last claim
time, the weekly limit floor holds, the usage-limit pause flag is set); claim one request; process
it inside a heartbeat thread; beat.

Processing one request:
1. mask the question with the full masker and gate it (`check_sendable`); refused: the stored
   question becomes "[withheld]" and the request fails `masking_refused`, no model;
2. the context from `worker.chat_context` (a refusal there already finished the request), then the
   group from `worker.chat_group` under its own short timeout (a timeout or error: no group block);
   peer reply summaries are masked; the prompt is rendered and scanned for structured personal
   data (any: `masking_refused`);
3. the model, under the shared weekly limit floor: HELD fails with the hold's reason (`floor`,
   `unread`), LIMITED sets the usage-limit pause flag and fails `paused`, AUTH and UNAVAILABLE fail
   `model_unavailable`, FAILED fails `timeout` or `model_failed`;
4. the answer checks (chat.validate): pass, the request is done with the answer; fail, it fails
   with the check's code. A failed check is never retried (it would cost again).

Heartbeats: a thread on its own connection extends the lease every HUB_CHAT_HEARTBEAT_S seconds
AND beats the loop's heartbeat each time (a model run can outlast the /healthz stale limit), and
re-publishes the status row when it is due. A lost lease (the reclaimer failed it, or another
worker took over) ends the request without writing. `abort()` ends the model process; the request
is then left to lease expiry.

Logs: one line per request with `ref("chat", request_id)`, the state, the reason code, seconds,
tokens and sizes. Never the question, the answer, a lead id or a user id.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import psycopg
from psycopg import errors as pg_errors

from hub_worker.chat.context import Rendered, render
from hub_worker.chat.phone import grouped_phones, mask_grouped_phones
from hub_worker.chat.prompt import ChatPrompt
from hub_worker.chat.settings import ChatSettings
from hub_worker.chat.status import ChatStatus
from hub_worker.chat.store import ChatStore
from hub_worker.chat.validate import fact_like, validate
from hub_worker.db import queue
from hub_worker.logs import get_logger, ref
from hub_worker.masking import Masker, MaskingGateError, check_sendable, leak_scan
from hub_worker.model_limit import Hold
from hub_worker.model_runner import RunResult, RunStatus

log = get_logger(__name__)

WITHHELD = "[withheld]"
QUESTION_MAX = 600
RUN_MAX_BYTES = 800  # bound of the stored run record (jsonb), under the database's 1024-byte limit


class ChatModel(Protocol):
    def run(self, prompt: str, *, max_attempts: int | None = None) -> RunResult: ...
    def terminate_all(self) -> int: ...


class Holding(Protocol):
    def holding(self, now: float | None = None) -> Hold | None: ...


Wait = Callable[[threading.Event, float], bool]


def _event_wait(stop: threading.Event, seconds: float) -> bool:
    return stop.wait(seconds)


class _ChatHeartbeat:
    """Extends the request's lease every `every_s` seconds on its own connection, beats the loop's
    heartbeat each time, and lets the status row be re-published."""

    def __init__(
        self,
        connect: Callable[[], Any],
        store: ChatStore,
        request_id: int,
        worker_id: str,
        lease_s: int,
        every_s: float,
        beat: Callable[[], None],
        on_beat: Callable[[Any], object] | None = None,
        wait: Wait = _event_wait,
    ) -> None:
        self._connect = connect
        self._store = store
        self._request_id = request_id
        self._worker_id = worker_id
        self._lease_s = lease_s
        self._every_s = every_s
        self._beat = beat
        self._on_beat = on_beat
        self._wait = wait
        self._stop = threading.Event()
        self.lost = threading.Event()
        self.extended = 0
        self._thread = threading.Thread(target=self._run, name="chat-heartbeat", daemon=True)

    def __enter__(self) -> _ChatHeartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def stop(self) -> None:
        """No further beat: called before the request's finish is written (a beat after it would
        find the fence gone and report a lost lease for a request that ended cleanly), and on
        leaving the block. Waits for a beat in flight."""
        self._stop.set()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=30)

    def _run(self) -> None:
        conn: Any = None
        try:
            while not self._wait(self._stop, self._every_s) and not self._stop.is_set():
                # the loop's heartbeat first: it must not depend on the database answering
                self._beat()
                try:
                    if conn is None or getattr(conn, "closed", False):
                        conn = self._connect()
                    held = self._store.heartbeat(conn, self._request_id, self._worker_id, self._lease_s)
                    self.extended += 1
                    if not held:
                        self.lost.set()
                        log.warning("%s lost its lease while it ran; nothing will be written",
                                    ref("chat", self._request_id))  # fmt: skip
                    if self._on_beat is not None:
                        self._on_beat(conn)
                except Exception:
                    log.error("chat heartbeat failed; trying again at the next beat", exc_info=True)
                    if conn is not None:
                        conn.close()
                    conn = None
        finally:
            if conn is not None:
                conn.close()


@dataclass
class ChatTickReport:
    requests: int = 0
    states: Counter[str] = field(default_factory=Counter)


@dataclass
class _Outcome:
    state: str  # done | failed | refused | lease_lost | abandoned
    reason: str | None = None


class ChatRunner:
    def __init__(
        self,
        connect: Callable[[], Any],
        store: ChatStore,
        model: ChatModel,
        masker: Callable[[], Masker],
        prompt: ChatPrompt,
        settings: ChatSettings,
        status: ChatStatus,
        *,
        model_name: str,
        require_ner: bool = True,
        program_names: Iterable[str] = (),
        guard: Holding | None = None,
        worker_id: str | None = None,
        pause_s: float = 1800.0,
        clock: Callable[[], float] = time.time,
        wait: Wait = _event_wait,
    ) -> None:
        self._connect = connect
        self._store = store
        self._model = model
        self._masker = masker
        self.prompt = prompt
        self.settings = settings
        self.status = status
        self._model_name = model_name
        self._require_ner = require_ner
        self._program_names = tuple(program_names)
        self._guard = guard
        self.worker_id = worker_id or queue.make_worker_id()
        self._pause_s = pause_s
        self._clock = clock
        self._wait = wait
        self._aborted = threading.Event()
        self._lock = threading.Lock()

    # ------------------------------------------------------------ control
    @property
    def aborted(self) -> bool:
        return self._aborted.is_set()

    def abort(self) -> None:
        """The process must stop now: end the model process and write nothing more."""
        self._aborted.set()
        self._model.terminate_all()

    def held(self) -> Hold | None:
        return self._guard.holding() if self._guard is not None else None

    def _open(self, conn: Any) -> bool:
        """Publish the status row (when due) and say whether a claim may be made now."""
        hold = self.held()
        paused = None if hold is not None else self._store.paused_until(conn)
        detail = self.status.compute(hold=hold, paused_until=paused, now=self._clock())
        self.status.publish(conn, detail)
        return bool(detail["open"])

    # ------------------------------------------------------------ the loop body
    def tick(
        self, stopping: Callable[[], bool] = lambda: False, beat: Callable[[], None] = lambda: None
    ) -> ChatTickReport:
        report = ChatTickReport()
        threads = [
            threading.Thread(
                target=self._slot, args=(i, stopping, beat, report), name=f"chat-slot-{i}", daemon=True
            )
            for i in range(self.settings.slots)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return report

    def _slot(
        self, slot: int, stopping: Callable[[], bool], beat: Callable[[], None], report: ChatTickReport
    ) -> None:
        conn: Any = None
        try:
            conn = self._connect()
            while not stopping() and not self.aborted:
                if not self._open(conn):
                    return
                claim = self._store.claim(
                    conn, self.worker_id, self.settings.lease_s, self.settings.queue_max_s
                )
                if claim is None:
                    return
                outcome = self.process(conn, claim, beat)
                with self._lock:
                    report.requests += 1
                    report.states[outcome.state] += 1
                beat()
        except Exception:
            log.error(
                "chat slot %d stopped on an error; its request is left to the reclaimer", slot, exc_info=True
            )
        finally:
            if conn is not None:
                conn.close()

    # ------------------------------------------------------------ one request
    def process(self, conn: Any, claim: dict[str, Any], beat: Callable[[], None] = lambda: None) -> _Outcome:
        rid = int(claim["request_id"])
        run: dict[str, Any] = {
            "model": self._model_name, "prompt_version": self.prompt.version, "seconds": 0.0,
            "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
            "context_chars": 0, "prompt_chars": 0, "ran_model": False, "checks": {},
        }  # fmt: skip
        checks: Counter[str] = Counter()
        extra: dict[str, Any] = {}
        started = self._clock()
        with _ChatHeartbeat(
            self._connect, self._store, rid, self.worker_id, self.settings.lease_s, self.settings.heartbeat_s,
            beat, self.status.refresh, self._wait,
        ) as hb:  # fmt: skip
            try:
                outcome = self._process(conn, rid, str(claim.get("question") or ""), hb, run, checks, extra)
            except Exception:
                log.error(
                    "%s failed in the runner; it is left to the reclaimer", ref("chat", rid), exc_info=True
                )
                outcome = _Outcome("abandoned", "runner_error")
        log.info(
            "chat %s state=%s reason=%s seconds=%.1f model_seconds=%.1f input_tokens=%d output_tokens=%d "
            "context_chars=%d",
            ref("chat", rid), outcome.state, outcome.reason or "none", self._clock() - started,
            run["seconds"], run["input_tokens"], run["output_tokens"], run["context_chars"],
        )  # fmt: skip
        return outcome

    def _finish(
        self, conn: Any, rid: int, hb: _ChatHeartbeat, state: str, answer: dict[str, Any] | None,
        reason: str | None, run: dict[str, Any], checks: Counter[str], extra: dict[str, Any],
    ) -> _Outcome:  # fmt: skip
        if self.aborted:
            return _Outcome("abandoned", "stopping")
        hb.stop()
        if hb.lost.is_set():
            return _Outcome("lease_lost", reason)
        run["checks"] = _compact_checks(checks, extra)
        if not self._store.finish(conn, rid, self.worker_id, state, answer, reason, _bounded(run)):
            log.warning("%s: the fence was lost before the finish; nothing was written", ref("chat", rid))
            return _Outcome("lease_lost", reason)
        return _Outcome(state, reason)

    def _progress(self, conn: Any, rid: int, hb: _ChatHeartbeat, progress: str,
                  detail: dict[str, Any] | None = None) -> bool:  # fmt: skip
        held = self._store.heartbeat(conn, rid, self.worker_id, self.settings.lease_s, progress, detail)
        if not held:
            hb.lost.set()
        return held

    def _process(
        self, conn: Any, rid: int, question: str, hb: _ChatHeartbeat, run: dict[str, Any],
        checks: Counter[str], extra: dict[str, Any],
    ) -> _Outcome:  # fmt: skip
        def finish(state: str, answer: dict[str, Any] | None = None, reason: str | None = None) -> _Outcome:
            return self._finish(conn, rid, hb, state, answer, reason, run, checks, extra)

        # 1. the question, masked by the full masker before anything else
        masker = self._masker()
        try:
            grouped, _ = mask_grouped_phones(question)  # typed in groups: not caught by the masker
            masked = check_sendable(masker.mask(grouped).masked, self._require_ner)
        except MaskingGateError:
            self._store.set_question(conn, rid, self.worker_id, WITHHELD)
            return finish("failed", reason="masking_refused")
        q = masked.text.strip()[:QUESTION_MAX] or WITHHELD
        if not self._store.set_question(conn, rid, self.worker_id, q):
            hb.lost.set()
            return _Outcome("lease_lost", None)

        # 2. the context (the database re-checks the asker's access), then the optional group
        if not self._progress(conn, rid, hb, "reading"):
            return _Outcome("lease_lost", None)
        context = self._store.context(conn, rid, self.worker_id, self.settings.context_opts())
        if context is None:  # the fence was lost (the reclaimer failed it, or another worker has it)
            hb.lost.set()
            return _Outcome("lease_lost", None)
        if "refused" in context:
            return _Outcome("refused", str(context.get("refused") or "refused")[:40])
        group = self._group(conn, rid, self.settings.group_opts(), masker, checks, extra)
        if group is not None and "refused" in group:
            return _Outcome("refused", str(group.get("refused") or "refused")[:40])
        rendered = render(context, q, group=group, max_chars=self.settings.context_max_chars)
        checks.update({f"dropped_{k}": v for k, v in rendered.dropped.items()})
        if rendered.over_budget:
            checks["over_budget"] += 1
        prompt = self.prompt.fill(rendered.parts)
        run["context_chars"], run["prompt_chars"] = rendered.context_chars, len(prompt)
        if leak_scan(prompt) or grouped_phones(prompt):
            checks["prompt_leak"] += 1
            return finish("failed", reason="masking_refused")

        # 3. the model
        if not self._progress(conn, rid, hb, "asking", rendered.detail):
            return _Outcome("lease_lost", None)
        result = self._model.run(prompt, max_attempts=self.settings.max_attempts)
        self._record_run(run, result)
        if self.aborted or (result.status is RunStatus.FAILED and result.reason == "stopping"):
            return _Outcome("abandoned", "stopping")
        # From here on the run may have cost the allowance: every path ends through the finish,
        # so the run is counted against the caps, even when the checks themselves break.
        try:
            failed = self._model_failure(conn, result)
            if failed is not None:
                return finish("failed", reason=failed)

            # 4. the checks
            if not self._progress(conn, rid, hb, "checking"):
                return _Outcome("lease_lost", None)
            return self._check(rendered, result, masker, checks, extra, finish)
        except Exception:
            log.error("%s: the answer could not be checked or stored; it fails as invalid_output",
                      ref("chat", rid), exc_info=True)  # fmt: skip
            checks["runner_error"] += 1
            return finish("failed", reason="invalid_output")

    def _group(self, conn: Any, rid: int, opts: dict[str, Any], masker: Masker, checks: Counter[str],
               extra: dict[str, Any]) -> dict[str, Any] | None:  # fmt: skip
        try:
            group = self._store.group(conn, rid, self.worker_id, opts, self.settings.group_timeout_s)
        except pg_errors.QueryCanceled:
            extra["group"] = "timeout"
            return None
        except (psycopg.Error, OSError, ValueError, TypeError):
            extra["group"] = "error"
            return None
        if group is None:
            extra["group"] = "none"
            return None
        if "refused" in group:
            return group
        extra["group"] = "ok"
        replies = group.get("peer_replies")
        if isinstance(replies, list):
            kept = []
            for r in replies:
                if not isinstance(r, dict):
                    continue
                summary = str(r.get("reply_summary") or "")
                if fact_like(summary):
                    # another lead's amounts, percentages and dates never reach the prompt
                    checks["peer_reply_dropped_fact"] += 1
                    continue
                grouped, _ = mask_grouped_phones(summary)
                m = masker.mask(grouped).masked
                if m.leaks or grouped_phones(m.text) or not m.text.strip():
                    checks["peer_reply_dropped"] += 1
                    continue
                if m.text != r.get("reply_summary"):
                    checks["peer_reply_masked"] += 1
                kept.append({**r, "reply_summary": m.text})
            group = {**group, "peer_replies": kept}
        return group

    @staticmethod
    def _record_run(run: dict[str, Any], result: RunResult) -> None:
        u = result.usage
        run["seconds"] = round(float(result.seconds), 1)
        run["input_tokens"] = int(u.get("input_tokens", 0) or 0)
        run["cached_input_tokens"] = int(u.get("cached_input_tokens", 0) or 0)
        run["output_tokens"] = int(u.get("output_tokens", 0) or 0)
        run["reasoning_tokens"] = int(u.get("reasoning_output_tokens", 0) or 0)
        run["ran_model"] = ran_model(result)

    def _model_failure(self, conn: Any, result: RunResult) -> str | None:
        """The fail reason for a model run that gave no answer; None when it answered."""
        status = result.status
        if status is RunStatus.OK:
            return None
        if status is RunStatus.HELD:
            return "unread" if result.reason == "held_unread" else "floor"
        if status is RunStatus.LIMITED and result.reason != "usage_limit":
            # no explicit limit message (e.g. an empty final message, which the question can
            # provoke): a failed answer, never a pause of all model work
            return "model_failed"
        if status is RunStatus.LIMITED:
            until = datetime.fromtimestamp(self._clock(), UTC) + timedelta(seconds=self._pause_s)
            try:
                self._store.pause(conn, until)
                log.warning("chat: the model service asked to slow down; model calls paused until %s",
                            until.isoformat())  # fmt: skip
            except Exception:
                log.error("chat: could not set the usage-limit pause", exc_info=True)
            return "paused"
        if status in (RunStatus.AUTH, RunStatus.UNAVAILABLE):
            log.warning("chat: the model is not available (%s)", status.value)
            return "model_unavailable"
        return "timeout" if result.reason == "timeout" else "model_failed"

    def _check(
        self, rendered: Rendered, result: RunResult, masker: Masker, checks: Counter[str],
        extra: dict[str, Any], finish: Callable[..., _Outcome],
    ) -> _Outcome:  # fmt: skip
        checked = validate(
            result.text, rendered, items=result.items, masker=masker, program_names=self._program_names,
            tool_items=self.settings.tool_items, model=self._model_name, prompt_version=self.prompt.version,
            now=datetime.fromtimestamp(self._clock(), UTC),
        )  # fmt: skip
        checks.update(checked.checks)
        if checked.tool_items:
            extra["tool_items"] = dict(sorted(checked.tool_items.items())[:5])
        if not checked.ok:
            return finish("failed", reason=checked.code)
        return finish("done", answer=checked.answer)


def _compact_checks(checks: Counter[str], extra: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {k: int(v) for k, v in sorted(checks.items()) if v}
    out.update(extra)
    return out


def jsonb_size_bound(value: Any) -> int:
    """An upper bound of the bytes Postgres stores for `value` as jsonb (pg_column_size): every
    container, key and value carries headers and alignment beyond its JSON text, and numbers are
    stored as numeric. Generous on purpose."""
    if isinstance(value, dict):
        return 16 + sum(12 + len(str(k).encode()) + jsonb_size_bound(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return 16 + sum(12 + jsonb_size_bound(v) for v in value)
    if isinstance(value, str):
        return 8 + len(value.encode())
    if isinstance(value, bool) or value is None:
        return 4
    return 24  # a number


def _bounded(run: dict[str, Any]) -> dict[str, Any]:
    """The run record cut to fit the database's limit with a margin (by stored size, not JSON
    text): the optional check counts go first, then the tool item types, then all checks."""
    if jsonb_size_bound(run) <= RUN_MAX_BYTES:
        return run
    checks = dict(run.get("checks") or {})
    for keep in (("group", "tool_items", "tool_used"), ("group",)):
        run = {**run, "checks": {k: v for k, v in checks.items() if k in keep}}
        if jsonb_size_bound(run) <= RUN_MAX_BYTES:
            return run
    return {**run, "checks": {"cut": 1}}


def ran_model(result: RunResult) -> bool:
    """Whether the run may have used the model (and so counts against the caps). Not: the floor
    held it, the CLI could not start, the login was refused, or the model gate was busy (exit 75)
    before anything ran. Every other failure counts, the cautious side."""
    if result.status in (RunStatus.HELD, RunStatus.UNAVAILABLE, RunStatus.AUTH):
        return False
    return not (result.status is RunStatus.FAILED and result.reason == "exit_75")
