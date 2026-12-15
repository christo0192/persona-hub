"""The first question about a lead fetches the calls the transcript store lacks (a "fill").

The database decides whether a request may fill (`worker.chat_tx_plan` returns `claimed` with a
fill token, the lead's source key and the missing calls, newest first): at most one fill per lead
per IST day, whatever happens. The filler then, for those calls only:
1. copies any text the job runner's fetch-ahead cache already holds (`TextFetcher.peek`);
2. runs ONE BigQuery query for the rest through the chat source, which counts only against the
   day account's `chat` allowance. Before it, dry runs (free) fit the query under
   `HUB_CHAT_TX_QUERY_MAX_BYTES`: while one is over, the older half of the calls is dropped
   (`over_query_cap`), at most 4 dry runs. The query itself is dry-run again by the runner;
3. masks each text, newest call first, with the full masker and the masking gate
   (`StoredCall.from_masked`); a refused call is left out (`masking_refused`), and so is a
   caption text the caption reader refused (hub_worker.captions: the source is the reader). At most
   `HUB_CHAT_TX_FILL_MAX_CHARS` raw characters are masked: older calls past it stay missing
   (`over_fill_cap`). Each raw text is dropped as soon as it is masked;
4. stores the calls through `worker.chat_tx_put`, at most 10 per call (each its own transaction);
5. reports through `worker.chat_tx_fill_done` (the calls not stored and why, bytes, seconds),
   which releases the lease.

One overall deadline (`HUB_CHAT_TX_FILL_TIMEOUT_S`, under the fill lease and the request lease)
bounds the whole fill. Every BigQuery call in it (the dry runs, the query, the wait for its result
and the reading of the rows) gets what is left of it as its timeout, and runs in its own thread
that the filler stops waiting for at the deadline (the runner still counts a query that was
submitted: `bq_runner.QueryTimedOut`). The deadline is checked between the steps as well. At the
deadline the fill stops and reports `timeout`.

A refusal, an error or the deadline never fails the question, and the fill lease is always given
back at once through `worker.chat_tx_fill_done` (with `failed` and a reason code): `budget` (the
chat allowance is spent), `source` (an unreadable day account, any error of the source, the
store or the masker), `timeout`, `fill_lost` (the store no longer takes this fill's calls). The
question is then answered from what is stored. Nothing is retried inside the request. Only on
`abort` (the process stops) the filler writes nothing more and leaves the lease to expire.

The lead's source key (`lead_key`) is used only to build the BigQuery keys: it is never logged,
stored or sent anywhere else. Log lines carry counts, bytes and seconds only.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from hub_worker.chat.transcripts import MaskingRefused, StoredCall
from hub_worker.chat.tx_store import PUT_MAX_CALLS, TxStore
from hub_worker.logs import get_logger, ref
from hub_worker.masking import Masker
from hub_worker.sources.bq_runner import BytesCapExceeded, TotalBytesCapExceeded
from hub_worker.sources.transcripts import TranscriptKey, TranscriptText, fetch_window

log = get_logger(__name__)

DRY_RUNS_MAX = 4
MISSES_MAX = 100
FILL_TIMEOUT_S_DEFAULT = 120.0
# reasons that give the lease back as a failed fill (the database then waits before the next one)
FAILED = frozenset(("budget", "source", "timeout", "fill_lost"))

Pair = tuple[str, str]


class ChatTextSource(Protocol):
    def probe_text(
        self, keys: Sequence[TranscriptKey], *, call_window_start: datetime, call_window_end: datetime,
        timeout_s: float | None = None,
    ) -> int: ...  # fmt: skip

    def fetch_text(
        self, keys: Sequence[TranscriptKey], *, call_window_start: datetime,
        call_window_end: datetime | None = None, timeout_s: float | None = None,
    ) -> dict[Pair, TranscriptText]: ...  # fmt: skip


class Peeking(Protocol):
    def peek(self, keys: Sequence[TranscriptKey]) -> dict[Pair, TranscriptText]: ...


class _Deadline(Exception):
    """The fill's overall time is up."""


class _Stopping(Exception):
    """The process is stopping: write nothing more."""


@dataclass
class FillReport:
    """What one fill did: counts, bytes and seconds only."""

    reason: str | None = None  # None | budget | source | timeout | fill_lost | stopping
    missing: int = 0
    from_cache: int = 0
    fetched: int = 0
    stored: int = 0
    queries: int = 0
    dry_runs: int = 0
    bq_bytes: int = 0
    seconds: float = 0.0
    db_full: bool = False
    over_cap: bool = False
    left_out: Counter[str] = field(default_factory=Counter)  # miss reason -> calls


def _time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _miss(k: TranscriptKey, reason: str) -> dict[str, str]:
    return {"call_id": k.call_id, "transcript_id": k.transcript_id, "reason": reason}


class TxFiller:
    def __init__(
        self,
        source: ChatTextSource,
        masker: Callable[[], Masker],
        *,
        require_ner: bool,
        query_max_bytes: int,
        fill_max_chars: int,
        passage_chars: int,
        fill_timeout_s: float = FILL_TIMEOUT_S_DEFAULT,
        texts: Peeking | None = None,
        stop: threading.Event | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._source = source
        self._masker = masker
        self._require_ner = require_ner
        self._query_max = query_max_bytes
        self._fill_max_chars = fill_max_chars
        self._passage_chars = passage_chars
        self._fill_timeout_s = fill_timeout_s
        self._texts = texts
        self._stop = stop or threading.Event()
        self._clock = clock

    # ------------------------------------------------------------ time
    def _left(self, deadline: float) -> float:
        if self._stop.is_set():
            raise _Stopping
        left = deadline - self._clock()
        if left <= 0:
            raise _Deadline
        return left

    def _bq(self, deadline: float, call: Callable[..., Any], *args: Any, **kw: Any) -> Any:
        """One BigQuery call with what is left of the deadline as its timeout, in its own thread:
        whatever the library does, the filler stops waiting at the deadline."""
        left = self._left(deadline)
        box: dict[str, Any] = {}

        def run() -> None:
            try:
                box["value"] = call(*args, timeout_s=left, **kw)
            except BaseException as exc:  # handed to the waiting thread
                box["error"] = exc

        t = threading.Thread(target=run, name="chat-fill-bq", daemon=True)
        t.start()
        t.join(left)
        if t.is_alive():
            raise _Deadline
        if "error" in box:
            raise box["error"]
        return box["value"]

    # ------------------------------------------------------------ the keys
    @staticmethod
    def _keys(plan: Mapping[str, Any], misses: list[dict[str, str]]) -> list[tuple[TranscriptKey, str]]:
        """(key, start time) of each missing call, newest first. A call with no time to bound a
        query by cannot be fetched (`not_found`)."""
        lead_key = plan.get("lead_key")
        if not isinstance(lead_key, str) or not lead_key:
            return []
        out = []
        for m in plan.get("missing") or []:
            if not isinstance(m, Mapping):
                continue
            cid, tid = m.get("call_id"), m.get("transcript_id")
            if not isinstance(cid, str) or not isinstance(tid, str) or not cid or not tid:
                continue
            at = _time(m.get("source_call_at")) or _time(m.get("started_at"))
            if at is None:
                misses.append({"call_id": cid, "transcript_id": tid, "reason": "not_found"})
                continue
            out.append((TranscriptKey(cid, tid, lead_key, at), str(m.get("started_at") or at.isoformat())))
        out.sort(key=lambda x: x[1], reverse=True)
        return out

    def _fit(self, keys: list[TranscriptKey], report: FillReport, deadline: float) -> list[TranscriptKey]:
        """The newest keys whose one query fits the per-query cap (dry runs only)."""
        cur = list(keys)
        while cur and report.dry_runs < DRY_RUNS_MAX:
            start, end = fetch_window(cur)
            report.dry_runs += 1
            try:
                dry: int | None = self._bq(
                    deadline, self._source.probe_text, cur, call_window_start=start, call_window_end=end
                )
            except BytesCapExceeded:
                dry = None
            if dry is not None and dry <= self._query_max:
                return cur
            if len(cur) == 1:
                break
            cur = cur[: max(1, len(cur) // 2)]
        return []

    def _used(self) -> int | None:
        runner = getattr(self._source, "runner", None)
        used = getattr(runner, "day_used_bytes", None)
        try:
            return int(used()) if callable(used) else None
        except Exception:
            return None

    # ------------------------------------------------------------ one fill
    def fill(
        self, conn: Any, store: TxStore, request_id: int, worker_id: str, plan: Mapping[str, Any],
        stop: threading.Event | None = None,
    ) -> FillReport:  # fmt: skip
        """One fill for a request that claimed it (see the module text). `stop`: the runner's
        abort event (else the filler's own). Never raises."""
        if stop is not None:
            self._stop = stop
        started = self._clock()
        deadline = started + self._fill_timeout_s
        report = FillReport()
        token = str(plan.get("fill_token") or "")
        misses: list[dict[str, str]] = []
        texts: dict[Pair, TranscriptText] = {}
        try:
            self._steps(conn, store, request_id, worker_id, plan, token, deadline, report, misses, texts)
        except _Stopping:
            report.reason = "stopping"
        except _Deadline:
            report.reason = "timeout"
        except Exception as exc:  # the store, the masker, anything: give the lease back at once
            report.reason = "source"
            log.warning("chat fill %s: failed (%s)", ref("chat", request_id), type(exc).__name__)
        finally:
            texts.clear()
        report.seconds = round(self._clock() - started, 1)
        for m in misses:
            report.left_out[m["reason"]] += 1
        if report.reason != "stopping":  # stopping: write nothing more, the lease expires
            result = {
                "failed": report.reason in FAILED,
                "reason": report.reason,
                "bq_bytes": report.bq_bytes,
                "seconds": report.seconds,
                "queries": report.queries,
                "stored": report.stored,
                "misses": misses[:MISSES_MAX],
            }
            try:
                store.fill_done(conn, request_id, worker_id, token, result)
            except Exception as exc:
                log.warning("chat fill %s: the fill could not be reported (%s); its lease expires",
                            ref("chat", request_id), type(exc).__name__)  # fmt: skip
        log.info(
            "chat fill %s: %d missing, %d from the cache, %d fetched in %d queries (%d dry runs, %.1f MB), "
            "%d stored, %d left out, %.1f s, reason=%s",
            ref("chat", request_id), report.missing, report.from_cache, report.fetched, report.queries,
            report.dry_runs, report.bq_bytes / 1e6, report.stored, sum(report.left_out.values()),
            report.seconds, report.reason or "none",
        )  # fmt: skip
        return report

    def _steps(
        self, conn: Any, store: TxStore, request_id: int, worker_id: str, plan: Mapping[str, Any], token: str,
        deadline: float, report: FillReport, misses: list[dict[str, str]], texts: dict[Pair, TranscriptText],
    ) -> None:  # fmt: skip
        keys = [k for k, _ in self._keys(plan, misses)]
        report.missing = len(keys) + len(misses)
        # 1. what the job runner's cache already holds
        if self._texts is not None and keys:
            texts.update(self._texts.peek(keys))
            report.from_cache = len(texts)
        rest = [k for k in keys if (k.call_id, k.transcript_id) not in texts]
        # 2. one query for the rest, fitted under the per-query cap by dry runs
        if rest:
            before = self._used()
            try:
                fit = self._fit(rest, report, deadline)
                asked = {(k.call_id, k.transcript_id) for k in fit}
                misses.extend(
                    _miss(k, "over_query_cap") for k in rest if (k.call_id, k.transcript_id) not in asked
                )
                if fit:
                    start, end = fetch_window(fit)
                    report.queries += 1
                    got = self._bq(deadline, self._source.fetch_text, fit, call_window_start=start,
                                   call_window_end=end)  # fmt: skip
                    for k in fit:
                        t = got.get((k.call_id, k.transcript_id))
                        if t is None:
                            misses.append(_miss(k, "not_found"))
                        else:
                            texts[(k.call_id, k.transcript_id)] = t
                            report.fetched += 1
                    got.clear()
            except TotalBytesCapExceeded:
                report.reason = "budget"
            except (_Deadline, _Stopping):
                raise
            except Exception as exc:  # the source, the day account: answer from what is stored
                report.reason = "source"
                log.warning("chat fill %s: the transcript source failed (%s)", ref("chat", request_id),
                            type(exc).__name__)  # fmt: skip
            finally:
                after = self._used()
                if before is not None and after is not None:
                    report.bq_bytes = max(0, after - before)
        # 3. mask, newest first, within the character cap; raw text is dropped at once
        calls: list[StoredCall] = []
        raw_chars = 0
        over = False
        for k in keys:
            t = texts.pop((k.call_id, k.transcript_id), None)
            if t is None:
                continue
            if t.refused is not None:
                # a caption text the caption reader would not hand on: nothing to mask or store
                misses.append(_miss(k, "masking_refused"))
                continue
            self._left(deadline)
            size = len(t.text)
            if over or raw_chars + size > self._fill_max_chars:
                over = True
                misses.append(_miss(k, "over_fill_cap"))
                del t
                continue
            raw_chars += size
            try:
                masked = self._masker().mask(t.text).masked
                call = StoredCall.from_masked(
                    masked,
                    call_id=k.call_id,
                    transcript_id=k.transcript_id,
                    require_ner=self._require_ner,
                    passage_chars=self._passage_chars,
                )
                calls.append(call)
            except MaskingRefused:
                misses.append(_miss(k, "masking_refused"))
            finally:
                del t
        texts.clear()
        # 4. store, at most 10 calls per put
        for i in range(0, len(calls), PUT_MAX_CALLS):
            self._left(deadline)
            got_put = store.put(conn, request_id, worker_id, token, calls[i : i + PUT_MAX_CALLS])
            if got_put is None:
                # the request's fence or this fill's lease is gone; which one, the runner's next
                # heartbeat says (a lost request ends there, else the question is answered)
                report.reason = "fill_lost"
                break
            report.stored += int(got_put.get("stored") or 0)
            report.db_full = report.db_full or bool(got_put.get("db_full"))
            report.over_cap = report.over_cap or bool(got_put.get("over_cap"))
            refused = got_put.get("refused")
            if isinstance(refused, Mapping):
                for code, n in refused.items():
                    if isinstance(n, int) and not isinstance(n, bool):
                        report.left_out[str(code)[:30]] += n
        calls.clear()
