"""Transcript texts for the job runner's batches: one bounded query per fetch, fetch-ahead, and
a small in-process cache, so a backlog costs a handful of queries instead of one per batch.

A batch's texts come, in this order:
1. from the cache (an entry is taken out when used: the batch holds the text from then on);
2. from another slot's query that is already fetching them: the slot waits for it (at most
   `wait_s`) instead of sending the same query again; keys that query asked for and did not
   find are not asked again;
3. from one query of its own. With fetch-ahead on (`calls` > 0, a source that offers
   `fetch_text_ahead`, and not while the runner probes after a pause) that query asks for the
   batch's keys PLUS the keys of the next jobs the queue would hand out
   (`queue.waiting_transcript_keys`: claim order, nothing locked or claimed), up to `calls` of
   them, in one window covering all its keys. The source runs it only when its dry run fits
   under the per-query cap and in what the day's allowance leaves above the poll reserve;
   otherwise (or with fetch-ahead off) the batch-only query runs, with the batch's own window.

The cache is keyed by the exact key (call id, transcript id, lead id): a job later claimed with
another transcript id simply misses. It holds at most `max_chars` characters: when a fetched set
would pass that (counting the batch's own texts, which the batch keeps in any case), the others
are kept in claim order until the next one does not fit. An entry is dropped when its batch is
settled (`drop`), after `ttl_s`, and at stop (`clear`).

`peek` lets the chat's transcript fill copy texts the cache already holds (nothing is taken out).

Texts live in memory only: never on disk, in a log line, in the database or in an error message.
Log lines carry counts and bytes.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from hub_worker.db import queue
from hub_worker.logs import get_logger
from hub_worker.sources.transcripts import TranscriptKey, TranscriptSource, TranscriptText, fetch_window

log = get_logger(__name__)

Triple = tuple[str, str, str]
Pair = tuple[str, str]
Upcoming = Callable[[Any, int], list[TranscriptKey]]


@dataclass(frozen=True)
class AheadSettings:
    calls: int = 400  # HUB_FETCH_AHEAD_CALLS; 0: fetch-ahead off, only the batch-only query
    max_chars: int = 20_000_000  # HUB_FETCH_AHEAD_MAX_CHARS
    ttl_s: float = 10_800.0  # HUB_FETCH_AHEAD_TTL_S
    # how long a slot waits for another slot's query of its keys (the job runner passes half the
    # lease, so a waiting batch never loses its lease); after that it runs its own query
    wait_s: float = 120.0


@dataclass
class FetchCounts:
    """Counts only (no text, no id)."""

    hits: int = 0  # batch keys served from the cache
    queries: int = 0  # batch-only queries
    ahead_queries: int = 0  # fetch-ahead queries that ran
    fallbacks: int = 0  # fetch-ahead queries not run (over the cap or the allowance)
    waits: int = 0  # times a slot waited for another slot's query


def _triple(k: TranscriptKey) -> Triple:
    return (k.call_id, k.transcript_id, k.hubspot_id)


def _pair(k: TranscriptKey) -> Pair:
    return (k.call_id, k.transcript_id)


@dataclass
class _Entry:
    text: TranscriptText
    stored_at: datetime


class _Flight:
    """One query in progress: other slots wait on `done`; `absent` holds the keys it asked for
    and did not find (set before `done`)."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.absent: set[Triple] = set()


class TextFetcher:
    """See the module text. Thread-safe: the job runner's slots share one."""

    def __init__(
        self,
        source: TranscriptSource,
        settings: AheadSettings | None = None,
        *,
        clock: Callable[[], datetime],
        upcoming: Upcoming = queue.waiting_transcript_keys,
    ) -> None:
        self._source = source
        self.settings = settings or AheadSettings()
        self._clock = clock
        self._upcoming = upcoming
        self._lock = threading.Lock()
        self._cache: dict[Triple, _Entry] = {}
        self._chars = 0
        self._flying: dict[Triple, _Flight] = {}
        self.counts = FetchCounts()
        self._hits_since = 0  # cache hits since the last fetch-ahead line
        self._falling_back = False  # the last fetch-ahead was not run (logged once per run of them)

    # ------------------------------------------------------------ figures (counts only)
    @property
    def ahead_on(self) -> bool:
        return self.settings.calls > 0 and callable(getattr(self._source, "fetch_text_ahead", None))

    def cached_keys(self) -> list[Triple]:
        with self._lock:
            return list(self._cache)

    def cached_chars(self) -> int:
        with self._lock:
            return self._chars

    # ------------------------------------------------------------ dropping entries
    def _remove_locked(self, key: Triple) -> _Entry | None:
        entry = self._cache.pop(key, None)
        if entry is not None:
            self._chars -= len(entry.text.text)
        return entry

    def _expire_locked(self) -> None:
        limit = self._clock() - timedelta(seconds=self.settings.ttl_s)
        for key in [k for k, e in self._cache.items() if e.stored_at <= limit]:
            self._remove_locked(key)

    def expire(self) -> None:
        """Drop the entries older than the TTL (called before every fetch and every tick)."""
        with self._lock:
            self._expire_locked()

    def drop(self, pairs: Iterable[Pair]) -> None:
        """A batch was settled: drop any entry of its calls (whatever its lead id)."""
        wanted = set(pairs)
        with self._lock:
            for key in [k for k in self._cache if (k[0], k[1]) in wanted]:
                self._remove_locked(key)

    def clear(self) -> None:
        """At stop: drop every entry."""
        with self._lock:
            self._cache.clear()
            self._chars = 0

    def peek(self, keys: Sequence[TranscriptKey]) -> dict[Pair, TranscriptText]:
        """The cached texts of `keys` by call id and transcript id, copied: the cache keeps them
        for their batches (the chat's transcript fill looks here before it queries). Counts
        nothing; an expired entry is not returned."""
        with self._lock:
            self._expire_locked()
            out: dict[Pair, TranscriptText] = {}
            for k in keys:
                entry = self._cache.get(_triple(k))
                if entry is not None:
                    out[_pair(k)] = entry.text
            return out

    # ------------------------------------------------------------ the texts of a batch
    def _take_locked(
        self, need: Sequence[TranscriptKey], out: dict[Pair, TranscriptText]
    ) -> list[TranscriptKey]:
        rest = []
        for k in need:
            entry = self._remove_locked(_triple(k))
            if entry is None:
                rest.append(k)
            else:
                out[_pair(k)] = entry.text
                self.counts.hits += 1
                self._hits_since += 1
        return rest

    def get(
        self, conn: Any, keys: Sequence[TranscriptKey], *, ahead: bool = True
    ) -> dict[Pair, TranscriptText]:
        """The texts of a batch's keys (every key must carry its source call time), by call id
        and transcript id; a key the source does not return is missing from the result. Raises
        what the source raises (the job runner sorts it). `ahead` False: no fetch-ahead."""
        out: dict[Pair, TranscriptText] = {}
        need = list(keys)
        mine: _Flight | None = None
        waited = False
        while mine is None:
            with self._lock:
                self._expire_locked()
                need = self._take_locked(need, out)
                if not need:
                    return out
                flights = (
                    set() if waited else {self._flying[t] for t in map(_triple, need) if t in self._flying}
                )
                if not flights:
                    mine = _Flight()
                    for k in need:
                        self._flying[_triple(k)] = mine
                    break
                self.counts.waits += 1
            # another slot's query is fetching some of these keys: wait for it, not a second query
            for f in flights:
                f.done.wait(self.settings.wait_s)
            waited = True
            absent = set().union(*(f.absent for f in flights if f.done.is_set()))
            need = [k for k in need if _triple(k) not in absent]  # asked for and not found
            if not need:
                return out
        try:
            out.update(self._fetch(conn, need, mine, ahead=ahead))
        finally:
            with self._lock:
                for key in [t for t, f in self._flying.items() if f is mine]:
                    del self._flying[key]
            mine.done.set()
        return out

    def _fetch(
        self, conn: Any, need: list[TranscriptKey], mine: _Flight, *, ahead: bool
    ) -> dict[Pair, TranscriptText]:
        if ahead and self.ahead_on:
            got = self._fetch_ahead(conn, need, mine)
            if got is not None:
                return got
        start, end = fetch_window(need)
        texts = self._source.fetch_text(need, call_window_start=start, call_window_end=end)
        wanted = {_pair(k) for k in need}
        with self._lock:
            self.counts.queries += 1
        mine.absent = {_triple(k) for k in need if _pair(k) not in texts}
        return {p: t for p, t in texts.items() if p in wanted}

    def _fetch_ahead(
        self, conn: Any, need: list[TranscriptKey], mine: _Flight
    ) -> dict[Pair, TranscriptText] | None:
        """One query for the batch's keys and the next waiting ones; None when there are none
        to add or the source would not run it (the caller then runs the batch-only query)."""
        s = self.settings
        with self._lock:
            # read enough rows to find `calls` keys that are neither cached nor being fetched (the
            # batch's own keys are already registered as being fetched, by this query)
            skip = max(0, len(self._cache) + len(self._flying) - len(need))
        upcoming = self._upcoming(conn, s.calls + skip)
        others: list[TranscriptKey] = []
        with self._lock:
            seen = {_triple(k) for k in need}
            for k in upcoming:
                t = _triple(k)
                if t in seen or t in self._cache or t in self._flying or k.source_call_at is None:
                    continue
                seen.add(t)
                others.append(k)
                if len(others) >= s.calls:
                    break
            for k in others:
                self._flying[_triple(k)] = mine
        if not others:
            return None
        asked = need + others
        start, end = fetch_window(asked)
        fetch_ahead = self._source.fetch_text_ahead  # type: ignore[attr-defined]
        result = fetch_ahead(asked, call_window_start=start, call_window_end=end)
        if result is None:
            with self._lock:
                for k in others:
                    if self._flying.get(_triple(k)) is mine:
                        del self._flying[_triple(k)]
                self.counts.fallbacks += 1
                first, self._falling_back = not self._falling_back, True
            if first:
                log.warning(
                    "text fetch ahead: not run for %d keys (window %.1f days): over the per-query cap or "
                    "what the day's transcripts allowance leaves above the poll reserve; batches fetch "
                    "their own texts until one fits", len(asked), (end - start).total_seconds() / 86400,
                )  # fmt: skip
            return None
        texts = result.texts
        own = {_pair(k): texts[_pair(k)] for k in need if _pair(k) in texts}
        own_chars = sum(len(t.text) for t in own.values())
        now = self._clock()
        kept = 0
        with self._lock:
            budget = s.max_chars - self._chars - own_chars
            for k in others:  # claim order: keep the first ones that fit, stop at the first that does not
                t = texts.get(_pair(k))
                if t is None or t.refused is not None:
                    continue  # a refused caption text is not kept: its job reads it again when due
                if len(t.text) > budget:
                    break
                self._cache[_triple(k)] = _Entry(t, now)
                self._chars += len(t.text)
                budget -= len(t.text)
                kept += 1
            mine.absent = {_triple(k) for k in asked if _pair(k) not in texts}
            hits, self._hits_since = self._hits_since, 0
            self.counts.ahead_queries += 1
            self._falling_back = False
            cached = self._chars
        # sizes in MB and with separators: the log filter masks any run of six digits or more
        log.info(
            "text fetch ahead: %d keys asked (%d for the batch), %d texts found, %d kept (%s characters "
            "cached), %.1f MB, window %.1f days; %d cache hits since the last",
            len(asked), len(need), len(texts), kept, f"{cached:,}", result.bytes_counted / 1e6,
            (end - start).total_seconds() / 86400, hits,
        )  # fmt: skip
        return own
