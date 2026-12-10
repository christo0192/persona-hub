"""Keeping a loop's heartbeat fresh while one facts run works.

The scheduler beats an idle loop on every pass, but not a running tick: a body doing long work
must call `ctx.beat()` at least once a minute or the health endpoint (and the watchdog behind it)
takes the loop for dead. A facts run spends most of its time waiting: on BigQuery for a query, and
on the database for a statement, neither of which can call back. So:

- `Beater()` beats now (between stages, between batches);
- `with beater.stage("name"):` beats at the start and the end, and while the block runs a helper
  thread beats every `every_s` seconds. The help is bounded: after `stage_max_s` seconds in one
  stage the thread stops beating (and logs it once), so a wait that never ends still lets the
  watchdog see a stuck loop instead of hiding it for ever.

Without a beat callback (`Beater(None)`, every caller that passes none) nothing beats and no
thread is started, exactly as before.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from hub_worker.logs import get_logger

log = get_logger(__name__)

EVERY_S = 20.0
# a single stage longer than this is no longer helped: the watchdog then sees it
STAGE_MAX_S = 1800.0
POLL_S = 1.0


class Beater:
    def __init__(
        self,
        beat: Callable[[], None] | None,
        *,
        every_s: float = EVERY_S,
        stage_max_s: float = STAGE_MAX_S,
        clock: Callable[[], float] = time.monotonic,
        poll_s: float = POLL_S,
    ) -> None:
        if every_s <= 0 or poll_s <= 0 or stage_max_s <= 0:
            raise ValueError("every_s, poll_s and stage_max_s must be positive")
        self._beat = beat
        self.every_s = every_s
        self.stage_max_s = stage_max_s
        self._clock = clock
        self._poll_s = poll_s
        self._depth = 0
        self._lock = threading.Lock()
        # the latest clock value a stage's helper thread has looked at (tests wait on it)
        self.observed: float | None = None

    @property
    def on(self) -> bool:
        return self._beat is not None

    def __call__(self) -> None:
        if self._beat is None:
            return
        try:
            self._beat()
        except Exception:  # a heartbeat never fails the work it reports on
            log.warning("heartbeat: the beat callback failed")

    def _help(self, name: str, done: threading.Event) -> None:
        started = last = self._clock()
        with self._lock:
            self.observed = started
        while not done.wait(self._poll_s):
            now = self._clock()
            if now - started > self.stage_max_s:
                log.warning(
                    "heartbeat: %s has run for more than %d s; its heartbeat is no longer kept",
                    name,
                    int(self.stage_max_s),
                )
                with self._lock:
                    self.observed = now
                return
            if now - last >= self.every_s:
                self()
                last = now
            with self._lock:
                self.observed = now

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        """Beat at the start and end of the block and, from a helper thread, every `every_s`
        while it runs (at most `stage_max_s`). A stage inside a stage adds no second thread."""
        if self._beat is None or self._depth > 0:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        self()
        done = threading.Event()
        helper = threading.Thread(target=self._help, args=(name, done), name=f"beat-{name}", daemon=True)
        self._depth += 1
        helper.start()
        try:
            yield
        finally:
            done.set()
            helper.join()
            self._depth -= 1
            self()


def as_beater(beat: Callable[[], None] | Beater | None) -> Beater:
    """A `Beater` from a plain beat callback (None: one that never beats)."""
    return beat if isinstance(beat, Beater) else Beater(beat)
