"""The chat's published state: the `sync_state` row lane `analysis`, source `chat`.

The database reads it (`private.chat_status`) to tell the browser whether chat is available: on or
off, the working window and the last claim time, the caps, and why chat is closed (`floor` or
`unread` from the weekly limit floor, `paused` while the usage-limit pause flag is set), plus
`beat_at`: a row older than two minutes reads as "the worker is not answering". So the row is
written whenever it changes and at least every `REFRESH_S` seconds, also from the heartbeat thread
while a long model run is in progress. Codes, times and caps only; nothing about a lead or a user.

With HUB_CHAT_TX=on the row also says whether answers can read the call transcripts: `tx_on`
true when prompt v2 loads and the database has the transcript functions; false otherwise, with
`tx_problem` (`prompt_v2`: the v2 prompt cannot be used; `absent`: the functions are not
installed). With HUB_CHAT_TX off neither key is written.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from hub_worker.chat.settings import ChatSettings
from hub_worker.chat.store import ChatStore
from hub_worker.logs import get_logger
from hub_worker.model_limit import Hold
from hub_worker.scheduler import WorkWindow
from hub_worker.workdays import IST

log = get_logger(__name__)

REFRESH_S = 30.0
OFF = {"on": False}
# off because HUB_CHAT=on found no usable prompt (the database reads any off row as unavailable)
PROMPT_INVALID = "prompt_invalid"


def _iso(ts: float | datetime | None) -> str | None:
    if ts is None:
        return None
    if isinstance(ts, datetime):
        return ts.isoformat()
    return datetime.fromtimestamp(ts, UTC).isoformat()


class ChatStatus:
    def __init__(
        self,
        settings: ChatSettings,
        window: WorkWindow,
        store: ChatStore,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.window = window
        self._store = store
        self._clock = clock
        self._lock = threading.Lock()
        self._last: dict[str, Any] | None = None  # the last published detail, without beat_at
        self._published_at: float | None = None
        self.last_claim = settings.last_claim(window.stop)
        # set by the runner when the database turns out not to have the transcript functions
        self.tx_absent = False

    # ------------------------------------------------------------ what the row says
    def is_claim_time(self, now: float | None = None) -> bool:
        """In the working window and before the last claim time (IST)."""
        at = datetime.fromtimestamp(self._clock() if now is None else now, UTC)
        return self.window.is_open(at) and at.astimezone(IST).time() < self.last_claim

    def compute(
        self, *, hold: Hold | None, paused_until: datetime | None, now: float | None = None
    ) -> dict[str, Any]:
        now = self._clock() if now is None else now
        reason: str | None = None
        until: str | None = None
        if hold is not None:
            reason, until = hold.reason, _iso(hold.until)
        elif paused_until is not None:
            reason, until = "paused", _iso(paused_until) if paused_until.year < 9999 else None
        s = self.settings
        return {
            "on": True,
            "open": reason is None and self.is_claim_time(now),
            "reason": reason,
            "until": until,
            "work_start": self.window.start.strftime("%H:%M"),
            "work_stop": self.window.stop.strftime("%H:%M"),
            "last_claim_at": self.last_claim.strftime("%H:%M"),
            "day_max": s.day_max,
            "user_day_max": s.user_day_max,
            "queue_max": s.queue_max,
            "keep_days": s.keep_days,
            **self._tx(),
        }

    def _tx(self) -> dict[str, Any]:
        s = self.settings
        if not s.tx_on:
            return {}
        if s.tx_problem is not None:
            return {"tx_on": False, "tx_problem": "prompt_v2"}
        if self.tx_absent:
            return {"tx_on": False, "tx_problem": "absent"}
        return {"tx_on": True}

    @property
    def current(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._last) if self._last is not None else None

    # ------------------------------------------------------------ writing it
    def publish(self, conn: Any, detail: dict[str, Any], *, force: bool = False) -> bool:
        """Write `detail` (with a fresh beat_at) when it changed, is `REFRESH_S` old, or `force`."""
        now = self._clock()
        with self._lock:
            due = (
                force
                or self._last != detail
                or self._published_at is None
                or now - self._published_at >= REFRESH_S
            )
            if not due:
                return False
        body = dict(detail) if not detail.get("on") else {**detail, "beat_at": _iso(now)}
        self._store.put_status(conn, body)
        with self._lock:
            changed = self._last != detail
            self._last, self._published_at = dict(detail), now
        if changed and detail.get("on"):
            log.info("chat status: open=%s reason=%s", detail.get("open"), detail.get("reason") or "none")
        return True

    def refresh(self, conn: Any) -> bool:
        """Re-publish the last state when it is `REFRESH_S` old (the heartbeat thread calls this)."""
        last = self.current
        return self.publish(conn, last) if last is not None else False
