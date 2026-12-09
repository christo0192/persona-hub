"""Invented call transcripts and fakes for the chat transcript tests: a transcript store that keeps
everything in memory (shaped like the transcript migration's functions), a chat text source that
counts its queries, and helpers. Nothing here is real data."""

from __future__ import annotations

import copy
import threading
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from chat_fixtures import CALL_A, CALL_B, masker

from hub_worker.chat.transcripts import MASK_VERSION, StoredCall
from hub_worker.masking import MaskedTranscript
from hub_worker.sources.bq_runner import BytesCapExceeded
from hub_worker.sources.transcripts import TranscriptKey, TranscriptText

LEAD_KEY = "990000111222"
CALL_C = "00TCHATCALLCCCC03"

RAW_B = "\n".join(
    [
        "Speaker Sales Rep [0:00:02.000]: Hello, thanks for joining the call today.",
        "Speaker Prospect - 1 [0:00:06.500]: Hi. I have been in manual testing for four years, feel stuck.",
        "Speaker Sales Rep [0:01:10.000]: What is stopping you from applying for new roles now?",
        "Speaker Prospect - 1 [0:01:30.000]: The fee is a lot for me right now, I can pay 45,000 in parts.",
        "Speaker Sales Rep [0:06:00.000]: We can send you the fee plan by tomorrow evening.",
        "Speaker Prospect - 1 [0:06:20.000]: Okay, I will talk to my family and decide by Friday.",
    ]
)
RAW_A = "\n".join(
    [
        "Speaker Sales Rep [0:00:01.000]: Good morning, is this a good time to talk?",
        "Speaker Prospect - 1 [0:00:04.000]: Yes. I want a better role in a product company.",
        "Speaker Sales Rep [0:02:00.000]: Tell me about your current work and your goals.",
        "Speaker Prospect - 1 [0:02:30.000]: I mostly run regression suites and write small scripts.",
    ]
)


def masked(text: str) -> MaskedTranscript:
    return masker().mask(text).masked


def stored_call(call_id: str, raw: str, transcript_id: str = "tr-1", passage_chars: int = 1200) -> StoredCall:
    return StoredCall.from_masked(
        masked(raw),
        call_id=call_id,
        transcript_id=transcript_id,
        require_ner=False,
        passage_chars=passage_chars,
    )


def at(day: int, hour: int = 5) -> str:
    return datetime(2026, 12, day, hour, 0, tzinfo=UTC).isoformat()


# The lead's calls as worker.chat_transcript lists them (oldest first in the database; any order
# is accepted by the worker).
INDEX_CALLS: list[dict[str, Any]] = [
    {
        "call_id": CALL_A,
        "call_no": 2,
        "started_at": "2026-11-25T06:00:00+00:00",
        "duration_ms": 300000,
        "connected": True,
    },
    {
        "call_id": CALL_B,
        "call_no": 3,
        "started_at": "2026-12-02T04:32:00+00:00",
        "duration_ms": 840000,
        "connected": True,
    },
]


class FakeTxStore:
    """The transcript store's functions in memory. `stored` maps call id to StoredCall; `plans` is
    a script of plan answers (the last one repeats) or None for the rule below: claimed once per
    lead when calls are missing and `fill` is on, then today."""

    def __init__(
        self,
        *,
        use: bool = True,
        fill: bool = True,
        calls: Sequence[Mapping[str, Any]] | None = None,
        plans: list[dict[str, Any] | Exception | None] | None = None,
        transcript_error: Exception | None = None,
        want: bool = True,
    ) -> None:
        self.use = use
        self.fill = fill
        self.calls = [dict(c) for c in (calls if calls is not None else INDEX_CALLS)]
        self.stored: dict[str, StoredCall] = {}
        self.plans = plans
        self.transcript_error = transcript_error
        self.want = want
        self.claimed = False
        self.done = False  # the claimed fill reported its end (its lease released)
        self.fill_done_results: list[dict[str, Any]] = []
        self.put_calls: list[list[StoredCall]] = []
        self.handoff_puts: list[list[StoredCall]] = []
        self.wants: list[list[dict[str, str]]] = []
        self.reads: list[dict[str, Any]] = []
        self.plan_count = 0
        self.lock = threading.Lock()

    # ---------------------------------------------------------------- the plan
    def _missing(self) -> list[dict[str, Any]]:
        out = []
        for c in sorted(self.calls, key=lambda c: c["started_at"], reverse=True):
            if c["call_id"] not in self.stored:
                out.append(
                    {
                        "call_id": c["call_id"],
                        "transcript_id": c.get("transcript_id", "tr-1"),
                        "call_no": c.get("call_no"),
                        "started_at": c["started_at"],
                        "source_call_at": c["started_at"],
                        "approx": False,
                    }
                )
        return out

    def plan(
        self, conn: Any, request_id: int, worker_id: str, opts: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        with self.lock:
            self.plan_count += 1
            if self.plans is not None:
                got = self.plans.pop(0) if len(self.plans) > 1 else self.plans[0]
                if isinstance(got, Exception):
                    raise got
                return copy.deepcopy(got)
            missing = self._missing()
            if not self.use:
                state = "off"
            elif not missing:
                state = "none"
            elif not self.fill:
                state = "off"
            elif self.claimed and not self.done:
                state = "busy"
            elif self.claimed:
                state = "today"
            else:
                state = "claimed"
                self.claimed = True
            out = {
                "conf": {"use": self.use, "fill": self.fill},
                "calls_total": len(self.calls),
                "stored": len(self.stored),
                "missing": missing,
                "skipped": {},
                "fill": state,
            }
            if state == "claimed":
                out.update(fill_token="00000000-0000-0000-0000-000000000001", lead_key=LEAD_KEY)
            return out

    def put(
        self, conn: Any, request_id: int, worker_id: str, fill_token: str, calls: Sequence[StoredCall]
    ) -> dict[str, Any] | None:
        for c in calls:
            if not isinstance(c, StoredCall):
                raise TypeError("StoredCall values only")
        self.put_calls.append(list(calls))
        for c in calls:
            self.stored[c.call_id] = c
        return {"stored": len(calls), "refused": {}, "over_cap": False, "db_full": False, "evicted": 0}

    def fill_done(
        self, conn: Any, request_id: int, worker_id: str, fill_token: str, result: Mapping[str, Any]
    ) -> bool:
        self.fill_done_results.append(dict(result))
        self.done = True
        return True

    # ---------------------------------------------------------------- the read
    def transcript(
        self, conn: Any, request_id: int, worker_id: str, opts: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        self.reads.append(dict(opts))
        if self.transcript_error is not None:
            raise self.transcript_error
        calls = []
        passages = []
        for c in sorted(self.calls, key=lambda c: c["started_at"]):
            s = self.stored.get(c["call_id"]) if self.use else None
            calls.append(
                {
                    **{k: c.get(k) for k in ("call_id", "call_no", "started_at", "duration_ms", "connected")},
                    "stored": s is not None,
                    "parts": len(s.starts) if s else 0,
                    "chars": len(s.body) if s else 0,
                    "missing_reason": None if s else "not_loaded",
                }
            )
            if s is None:
                continue
            bounds = [*s.starts, len(s.body)]
            for i in range(len(s.starts)):
                text = s.body[bounds[i] : bounds[i + 1]].strip("\n")
                rank = 0.1 if "fee" in text.lower() else 0.0
                passages.append(
                    {
                        "call_id": c["call_id"],
                        "call_no": c.get("call_no"),
                        "started_at": c["started_at"],
                        "seq": i + 1,
                        "at_s": s.at_s[i],
                        "text": text,
                        "rank": rank,
                    }
                )
        return {
            "calls": calls,
            "passages": passages,
            "stored_calls": len(self.stored),
            "total_calls": len(calls),
        }

    # ---------------------------------------------------------------- the hand-off
    def handoff_want(self, conn: Any, keys: Sequence[Mapping[str, str]]) -> list[str]:
        self.wants.append([dict(k) for k in keys])
        return [k["call_id"] for k in keys if self.want and k["masker"] == MASK_VERSION]

    def handoff_put(self, conn: Any, calls: Sequence[StoredCall]) -> dict[str, Any]:
        for c in calls:
            if not isinstance(c, StoredCall):
                raise TypeError("StoredCall values only")
        self.handoff_puts.append(list(calls))
        for c in calls:
            self.stored[c.call_id] = c
        return {"stored": len(calls), "refused": {}, "over_cap": False, "db_full": False}


class FakeChatSource:
    """A chat text source: texts by call id, counting dry runs and queries; `dry_bytes` per key
    (so a query of many keys can be over the cap), `fail` raised by the query, `delay` called
    once per query (a slow source on a fake clock)."""

    def __init__(
        self,
        texts: Mapping[str, str],
        *,
        dry_per_key: int = 1000,
        cap: int | None = None,
        fail: Exception | None = None,
        delay: Any = None,
    ) -> None:
        self.texts = dict(texts)
        self.dry_per_key = dry_per_key
        self.cap = cap
        self.fail = fail
        self.delay = delay
        self.probes: list[int] = []
        self.queries: list[list[TranscriptKey]] = []
        self.windows: list[tuple[datetime, datetime | None]] = []
        self.timeouts: list[float | None] = []
        self.hang_probe: threading.Event | None = None

    def probe_text(
        self,
        keys: Sequence[TranscriptKey],
        *,
        call_window_start: datetime,
        call_window_end: datetime,
        timeout_s: float | None = None,
    ) -> int:
        dry = self.dry_per_key * len(keys)
        self.probes.append(len(keys))
        self.timeouts.append(timeout_s)
        if self.hang_probe is not None:
            self.hang_probe.wait(30)  # a dry run that does not come back
        if self.cap is not None and dry > self.cap:
            raise BytesCapExceeded("over the per-query cap")
        return dry

    def fetch_text(
        self,
        keys: Sequence[TranscriptKey],
        *,
        call_window_start: datetime,
        call_window_end: datetime | None = None,
        timeout_s: float | None = None,
    ) -> dict[tuple[str, str], TranscriptText]:
        self.timeouts.append(timeout_s)
        self.queries.append(list(keys))
        self.windows.append((call_window_start, call_window_end))
        if self.delay is not None:
            self.delay()
        if self.fail is not None:
            raise self.fail
        out = {}
        for k in keys:
            if k.call_id in self.texts:
                out[(k.call_id, k.transcript_id)] = TranscriptText(
                    k.call_id, k.transcript_id, k.hubspot_id, self.texts[k.call_id]
                )
        return out


def day_offset(days: int) -> datetime:
    return datetime(2026, 12, 9, tzinfo=UTC) - timedelta(days=days)
