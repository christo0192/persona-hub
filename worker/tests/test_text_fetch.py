"""Transcript text fetches a backlog can afford: both partition bounds on every text query, one
window per fetch, fetch-ahead into the in-memory text cache (text_fetch), its character cap, TTL
and drops, the fall-back to the batch-only query, the poll reserve of the day account, two slots
sharing one query, and no text in any log record.

A fake BigQuery client, a fake source and a fake clock; no network, no BigQuery library, no
database. Every id, text and figure is invented."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fakes.fake_bigquery import FakeBigQuery, TranscriptTable, TranscriptTableRow

from hub_worker.job_runner import JobRunner, RunnerSettings, load_runner_settings
from hub_worker.sources.bigquery import BigQueryTranscriptSource
from hub_worker.sources.bq_day import DayAccount
from hub_worker.sources.bq_runner import BigQueryRunner, PollReserveRefusal
from hub_worker.sources.settings import BigQuerySettings, load_bigquery_settings
from hub_worker.sources.transcripts import (
    AheadFetch,
    TranscriptKey,
    TranscriptText,
    fetch_window,
    fetch_window_end,
    fetch_window_start,
)
from hub_worker.text_fetch import AheadSettings, TextFetcher
from hub_worker.workdays import IST

MB = 1_000_000
GB = 1_000_000_000
NOW = datetime(2026, 3, 3, 5, 0, tzinfo=UTC)  # 10:30 IST
MARKER = "ZEBRA-QUILL-MARKER"  # invented words that must never reach a log record


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


def key(n: int, at: datetime = NOW, lead: str = "900001") -> TranscriptKey:
    return TranscriptKey(f"c{n}", f"t{n}", lead, at)


def text(k: TranscriptKey, chars: int = 100) -> str:
    base = f"Speaker Prospect: {MARKER} invented words for {k.call_id}. "
    return (base * (chars // len(base) + 1))[:chars]


def triple(k: TranscriptKey) -> tuple[str, str, str]:
    return (k.call_id, k.transcript_id, k.hubspot_id)


# ------------------------------------------------------------------ a fake source


class FakeSource:
    """Answers from a dict of texts within the bounds asked; records every query. `refuse_ahead`
    makes `fetch_text_ahead` return None (not run); `gate` holds it until set."""

    def __init__(self, texts: dict[tuple[str, str, str], str], *, refuse_ahead: bool = False,
                 gate: threading.Event | None = None) -> None:  # fmt: skip
        self.texts = texts
        self.refuse_ahead = refuse_ahead
        self.gate = gate
        self.batch_calls: list[tuple[tuple[TranscriptKey, ...], datetime, datetime | None]] = []
        self.ahead_calls: list[tuple[tuple[TranscriptKey, ...], datetime, datetime]] = []

    def _find(self, keys: Sequence[TranscriptKey], start: datetime, end: datetime | None) -> dict:
        out = {}
        for k in keys:
            t = self.texts.get(triple(k))
            at = k.source_call_at
            if t is None or at is None or at < start or (end is not None and at >= end):
                continue
            out[(k.call_id, k.transcript_id)] = TranscriptText(k.call_id, k.transcript_id, k.hubspot_id, t)
        return out

    def fetch_text(self, keys, *, call_window_start, call_window_end=None):
        self.batch_calls.append((tuple(keys), call_window_start, call_window_end))
        return self._find(keys, call_window_start, call_window_end)

    def fetch_text_ahead(self, keys, *, call_window_start, call_window_end):
        self.ahead_calls.append((tuple(keys), call_window_start, call_window_end))
        if self.gate is not None:
            assert self.gate.wait(10)
        if self.refuse_ahead:
            return None
        return AheadFetch(self._find(keys, call_window_start, call_window_end), 1234, 10 * MB)


class NoAheadSource(FakeSource):
    fetch_text_ahead = None  # type: ignore[assignment]  # a source without fetch-ahead


class Upcoming:
    """The waiting jobs' keys as the queue would hand them out; records each read's limit."""

    def __init__(self, keys: Sequence[TranscriptKey]) -> None:
        self.keys = list(keys)
        self.limits: list[int] = []

    def __call__(self, conn: Any, limit: int) -> list[TranscriptKey]:
        self.limits.append(limit)
        return self.keys[:limit]


def fetcher(source: Any, upcoming: Upcoming, clock: Clock | None = None, **settings: Any) -> TextFetcher:
    return TextFetcher(source, AheadSettings(**settings), clock=clock or Clock(NOW), upcoming=upcoming)


def world(n: int, chars: int = 100) -> tuple[list[TranscriptKey], dict[tuple[str, str, str], str]]:
    keys = [key(i, NOW - timedelta(hours=i)) for i in range(1, n + 1)]
    return keys, {triple(k): text(k, chars) for k in keys}


# ------------------------------------------------------------------ the windows


def test_one_window_covers_keys_weeks_apart_and_unbounded_keys_are_refused() -> None:
    keys = [key(1, NOW - timedelta(days=21)), key(2, NOW - timedelta(days=10)), key(3, NOW)]
    start, end = fetch_window(keys)
    assert (start, end) == (NOW - timedelta(days=22), NOW + timedelta(days=1))
    assert (fetch_window_start(keys), fetch_window_end(keys)) == (start, end)
    with pytest.raises(ValueError):
        fetch_window([key(1), TranscriptKey("c9", "t9", "900001", None)])


# ------------------------------------------------------------------ the BigQuery text query


def bq_settings(**over: Any) -> BigQuerySettings:
    base: dict[str, Any] = dict(
        project="test-project-1",
        transcript_table="test-project-1.some_dataset.some_table",
        credentials_path=None,
        location="US",
        max_bytes_billed=GB,
    )
    base.update(over)
    return BigQuerySettings(**base)


def rows_for(keys: Sequence[TranscriptKey], chars: int = 100) -> list[TranscriptTableRow]:
    return [
        TranscriptTableRow(k.call_id, k.transcript_id, k.hubspot_id, k.source_call_at or NOW, text(k, chars))
        for k in keys
    ]


def test_the_text_query_carries_both_bounds_as_parameters() -> None:
    keys = [key(1, NOW - timedelta(days=21)), key(2, NOW - timedelta(days=10)), key(3, NOW)]
    fake = TranscriptTable(rows_for(keys))
    source = BigQueryTranscriptSource(bq_settings(), fake)
    start, end = fetch_window(keys)
    texts = source.fetch_text(keys, call_window_start=start, call_window_end=end)
    assert sorted(texts) == [("c1", "t1"), ("c2", "t2"), ("c3", "t3")]  # no row of the batch is lost
    run = fake.runs()[0]
    assert "hubspot_call_datetime >= @call_window_start" in run.sql
    assert "hubspot_call_datetime < @call_window_end" in run.sql
    assert (run.params["call_window_start"], run.params["call_window_end"]) == (start, end)
    assert [c.kind for c in fake.calls] == ["dry", "run"]  # dry-run first, with the same parameters
    assert fake.calls[0].params == run.params
    # without an end the source takes it from the keys (latest plus the margin)
    source.fetch_text(keys, call_window_start=start)
    assert fake.runs()[1].params["call_window_end"] == NOW + timedelta(days=1)
    # only keys without their source call time (a quality tool's) keep the lower bound alone
    loose = [TranscriptKey("c1", "t1", "900001", None)]
    source.fetch_text(loose, call_window_start=start)
    assert "call_window_end" not in fake.runs()[2].params and "@call_window_end" not in fake.runs()[2].sql


def test_a_batch_of_three_calls_weeks_apart_is_one_query_with_one_window() -> None:
    keys = [key(1, NOW - timedelta(days=21)), key(2, NOW - timedelta(days=10)), key(3, NOW)]
    fake = TranscriptTable(rows_for(keys))
    f = fetcher(BigQueryTranscriptSource(bq_settings(), fake), Upcoming([]), calls=0)
    got = f.get(None, keys)
    assert sorted(got) == [("c1", "t1"), ("c2", "t2"), ("c3", "t3")]
    assert len(fake.runs()) == 1
    p = fake.runs()[0].params
    window = (NOW - timedelta(days=22), NOW + timedelta(days=1))
    assert (p["call_window_start"], p["call_window_end"]) == window
    assert p["call_ids"] == ["c1", "c2", "c3"]


# ------------------------------------------------------------------ fetch-ahead and the cache


def test_fetch_ahead_asks_for_the_batch_plus_the_next_waiting_jobs_in_claim_order() -> None:
    keys, texts = world(6)
    source = FakeSource(texts)
    up = Upcoming([keys[4], keys[2], keys[3], keys[5]])  # the queue's claim order
    f = fetcher(source, up, calls=3)
    got = f.get(None, keys[:2])
    assert sorted(got) == [("c1", "t1"), ("c2", "t2")]
    assert source.batch_calls == []
    asked, start, end = source.ahead_calls[0]
    # the batch's keys, then the waiting ones in claim order, 3 of them
    assert [k.call_id for k in asked] == ["c1", "c2", "c5", "c3", "c4"]
    assert (start, end) == fetch_window(asked)  # one window covering every key asked
    assert up.limits == [3]
    assert f.cached_keys() == [triple(keys[4]), triple(keys[2]), triple(keys[3])]


def test_hits_serve_later_batches_without_a_query() -> None:
    keys, texts = world(5)
    source = FakeSource(texts)
    f = fetcher(source, Upcoming(keys[2:]))
    f.get(None, keys[:2])
    assert len(source.ahead_calls) == 1
    got = f.get(None, [keys[2], keys[3]])
    assert got[("c3", "t3")].text == texts[triple(keys[2])]
    assert len(source.ahead_calls) == 1 and source.batch_calls == []  # no query
    assert f.counts.hits == 2
    assert f.cached_keys() == [triple(keys[4])]  # a hit is taken out: the batch holds it now
    # a job claimed later with another transcript id simply misses
    other = TranscriptKey("c5", "t5-newer", "900001", keys[4].source_call_at)
    f.get(None, [other])
    assert len(source.ahead_calls) + len(source.batch_calls) == 2


def test_the_character_cap_keeps_the_batchs_own_texts_and_then_others_in_claim_order() -> None:
    keys, texts = world(6, chars=100)
    texts[triple(keys[5])] = "x" * 10  # small, but after one that does not fit
    source = FakeSource(texts)
    f = fetcher(source, Upcoming(keys[2:]), max_chars=450)
    got = f.get(None, keys[:2])
    assert len(got) == 2  # the batch's own texts, always
    # 450 - 200 for the batch: c3 and c4 fit, c5 does not, so nothing after it is kept either
    assert f.cached_keys() == [triple(keys[2]), triple(keys[3])] and f.cached_chars() == 200

    tiny = fetcher(FakeSource(texts), Upcoming(keys[2:]), max_chars=150)
    got = tiny.get(None, keys[:2])
    assert len(got) == 2 and tiny.cached_keys() == []  # over the cap with its own texts: still kept


def test_entries_go_after_the_ttl_when_their_batch_is_settled_and_at_stop() -> None:
    keys, texts = world(6)
    clock = Clock(NOW)
    f = fetcher(FakeSource(texts), Upcoming(keys[2:]), clock, ttl_s=600)
    f.get(None, keys[:2])
    assert len(f.cached_keys()) == 4
    clock.at = NOW + timedelta(seconds=599)
    f.expire()
    assert len(f.cached_keys()) == 4
    clock.at = NOW + timedelta(seconds=600)
    f.expire()
    assert f.cached_keys() == [] and f.cached_chars() == 0

    f = fetcher(FakeSource(texts), Upcoming(keys[2:]), clock)
    f.get(None, keys[:2])
    f.drop([("c3", "t3"), ("c4", "t4")])  # their batch was settled
    assert f.cached_keys() == [triple(keys[4]), triple(keys[5])]
    f.clear()
    assert f.cached_keys() == [] and f.cached_chars() == 0


def test_the_job_runner_drops_every_text_at_stop_and_on_abort() -> None:
    keys, texts = world(4)
    for stop in ("close", "abort"):
        no_db: Any = lambda: None  # noqa: E731  # never called: no batch is claimed here
        runner = JobRunner(no_db, FakeSource(texts), no_db, RunnerSettings())
        runner.texts = fetcher(FakeSource(texts), Upcoming(keys[2:]))
        runner.texts.get(None, keys[:2])
        assert runner.texts.cached_keys()
        getattr(runner, stop)()
        assert runner.texts.cached_keys() == []


def test_fetch_ahead_off_is_the_bounded_batch_only_query() -> None:
    keys, texts = world(5)
    # HUB_FETCH_AHEAD_CALLS=0 with a source that could fetch ahead, and a source that cannot
    for source, calls in ((FakeSource(texts), 0), (NoAheadSource(texts), 400)):
        up = Upcoming(keys[2:])
        f = fetcher(source, up, calls=calls)
        got = f.get(None, keys[:2])
        assert sorted(got) == [("c1", "t1"), ("c2", "t2")]
        assert source.ahead_calls == [] and up.limits == []  # the queue is not even read
        assert source.batch_calls == [(tuple(keys[:2]), *fetch_window(keys[:2]))]
        assert f.cached_keys() == []


def test_a_fetch_ahead_the_source_does_not_run_falls_back_to_the_batch_only_query(
    caplog: pytest.LogCaptureFixture,
) -> None:
    keys, texts = world(5)
    source = FakeSource(texts, refuse_ahead=True)
    f = fetcher(source, Upcoming(keys[2:]))
    with caplog.at_level(logging.INFO, logger="hub_worker.text_fetch"):
        got = f.get(None, keys[:2])
        f.get(None, keys[2:3])
    assert sorted(got) == [("c1", "t1"), ("c2", "t2")]
    assert len(source.ahead_calls) == 2 and [len(c[0]) for c in source.batch_calls] == [2, 1]
    assert source.batch_calls[0][1:] == fetch_window(keys[:2])  # the batch's own window
    assert f.counts.fallbacks == 2 and f.cached_keys() == []
    assert sum("text fetch ahead: not run" in r.getMessage() for r in caplog.records) == 1  # said once


# ------------------------------------------------------------------ the fall-back on the real source


def day_account(clock: Clock, transcripts: int) -> DayAccount:
    return DayAccount({"facts": 10 * GB, "transcripts": transcripts}, None, zone=IST, clock=clock)


def bq_source(fake: FakeBigQuery, acct: DayAccount, clock: Clock, *, cap: int = GB,
              reserve: int = 500 * MB) -> BigQueryTranscriptSource:  # fmt: skip
    runner = BigQueryRunner(fake, "US", cap, acct.limit("transcripts"), day_zone=IST, account=acct,
                            kind="transcripts", keep_stats=False, clock=clock)  # fmt: skip
    return BigQueryTranscriptSource(
        bq_settings(max_bytes_billed=cap, poll_reserve_bytes=reserve), runner=runner
    )


def test_the_big_query_over_the_per_query_cap_falls_back_to_the_batch_only_query() -> None:
    keys, _ = world(6)
    clock = Clock(NOW)
    acct = day_account(clock, 4 * GB)
    fake = TranscriptTable(rows_for(keys), per_call=10 * MB)
    f = fetcher(bq_source(fake, acct, clock, cap=50 * MB), Upcoming(keys[2:]), clock)
    got = f.get(None, keys[:2])  # 6 calls would scan 60 MB, over the 50 MB cap
    assert sorted(got) == [("c1", "t1"), ("c2", "t2")]
    assert [c.params["call_ids"] for c in fake.runs()] == [["c1", "c2"]]  # only the batch-only query ran
    assert [len(c.params["call_ids"]) for c in fake.calls if c.kind == "dry"] == [6, 2]
    assert acct.used("transcripts") == 20 * MB and not acct.snapshot().spent["transcripts"]
    assert f.cached_keys() == []


def test_the_big_query_the_day_cannot_take_falls_back_and_spends_nothing() -> None:
    keys, _ = world(6)
    clock = Clock(NOW)
    acct = day_account(clock, 540 * MB)  # 40 MB above the 500 MB poll reserve
    fake = TranscriptTable(rows_for(keys), per_call=10 * MB)
    f = fetcher(bq_source(fake, acct, clock), Upcoming(keys[2:]), clock)
    f.get(None, keys[:2])  # 60 MB does not fit in the 40 MB above the reserve; the batch's 20 MB does
    assert [c.params["call_ids"] for c in fake.runs()] == [["c1", "c2"]]
    assert acct.used("transcripts") == 20 * MB and not acct.snapshot().spent["transcripts"]

    roomy = day_account(clock, 4 * GB)
    fake2 = TranscriptTable(rows_for(keys), per_call=10 * MB)
    f2 = fetcher(bq_source(fake2, roomy, clock), Upcoming(keys[2:]), clock)
    f2.get(None, keys[:2])
    assert [len(c.params["call_ids"]) for c in fake2.runs()] == [6]  # it fits: one query for all
    assert len(f2.cached_keys()) == 4 and roomy.used("transcripts") == 60 * MB


def test_the_poll_reserve_refuses_a_text_fetch_and_lets_a_poll_through(
    caplog: pytest.LogCaptureFixture,
) -> None:
    keys, _ = world(2)
    clock = Clock(NOW)
    acct = day_account(clock, 600 * MB)
    acct.settle("transcripts", 0, 85 * MB)  # the day so far
    fake = TranscriptTable(rows_for(keys), per_call=10 * MB)
    source = bq_source(fake, acct, clock)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(PollReserveRefusal) as e:  # 85 + 20 MB leaves less than 500 of 600 MB
            source.fetch_text(keys, call_window_start=fetch_window_start(keys))
        assert e.value.resets_at == datetime(2026, 3, 4, tzinfo=IST)
        assert fake.runs() == []
        # the kind is not spent: a detect poll (5 MB) still runs, on the reserve
        source.detect(call_window_start=NOW - timedelta(hours=48), processed_after=None)
        assert len(fake.runs()) == 1 and acct.used("transcripts") == 90 * MB
        assert not acct.snapshot().spent["transcripts"]
        # every later text fetch of the day is refused without a dry run; one log line a day
        dry_before = sum(c.kind == "dry" for c in fake.calls)
        with pytest.raises(PollReserveRefusal):
            source.fetch_text(keys[:1], call_window_start=fetch_window_start(keys))
        assert sum(c.kind == "dry" for c in fake.calls) == dry_before
        assert source.fetch_text_ahead(keys, call_window_start=NOW - timedelta(days=1),
                                       call_window_end=NOW + timedelta(days=1)) is None  # fmt: skip
    lines = [r for r in caplog.records if "poll reserve" in r.getMessage()]
    assert len(lines) == 1 and "HUB_BQ_POLL_RESERVE_BYTES" in lines[0].getMessage()
    # the next IST day text fetches run again
    clock.at = NOW + timedelta(days=1)
    assert len(source.fetch_text(keys, call_window_start=fetch_window_start(keys))) == 2


def test_the_poll_reserve_setting() -> None:
    from hub_worker.config import ConfigError

    env = {"HUB_BQ_PROJECT": "test-project-1", "HUB_BQ_TRANSCRIPT_TABLE": "test-project-1.d.t"}
    assert load_bigquery_settings(env).poll_reserve_bytes == 500 * MB
    assert load_bigquery_settings({**env, "HUB_BQ_POLL_RESERVE_BYTES": "0"}).poll_reserve_bytes == 0
    with pytest.raises(ConfigError, match="HUB_BQ_POLL_RESERVE_BYTES"):
        load_bigquery_settings({**env, "HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES": "400000000"})
    with pytest.raises(ConfigError, match="HUB_BQ_POLL_RESERVE_BYTES"):
        load_bigquery_settings({**env, "HUB_BQ_POLL_RESERVE_BYTES": "-1"})


def test_the_fetch_ahead_settings(settings: Any) -> None:
    from hub_worker.config import ConfigError

    s = load_runner_settings(settings, lease_s=300, qualify_ms=300_000, env={})
    assert (s.ahead_calls, s.ahead_max_chars, s.ahead_ttl_s) == (400, 20_000_000, 10_800.0)
    assert s.ahead.wait_s == 150.0  # half the lease
    off = load_runner_settings(settings, lease_s=300, qualify_ms=300_000, env={"HUB_FETCH_AHEAD_CALLS": "0"})
    assert off.ahead_calls == 0
    for name, bad in (("HUB_FETCH_AHEAD_CALLS", "-1"), ("HUB_FETCH_AHEAD_MAX_CHARS", "10"),
                      ("HUB_FETCH_AHEAD_TTL_S", "1")):  # fmt: skip
        with pytest.raises(ConfigError, match=name):
            load_runner_settings(settings, lease_s=300, qualify_ms=300_000, env={name: bad})


# ------------------------------------------------------------------ two slots, one query


def _wait_for(cond: Any, timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while not cond() and time.monotonic() < end:
        time.sleep(0.01)
    assert cond()


def test_two_slots_send_one_query() -> None:
    keys, texts = world(3)
    del texts[triple(keys[2])]  # c3 is not in the source
    gate = threading.Event()
    source = FakeSource(texts, gate=gate)
    f = fetcher(source, Upcoming(keys[1:]))
    got: dict[str, Any] = {}
    a = threading.Thread(target=lambda: got.setdefault("a", f.get(None, keys[:1])))
    a.start()
    _wait_for(lambda: len(source.ahead_calls) == 1)  # slot A's query (c1, plus c2 and c3 ahead) runs
    b = threading.Thread(target=lambda: got.setdefault("b", f.get(None, keys[1:2])))
    c = threading.Thread(target=lambda: got.setdefault("c", f.get(None, keys[2:3])))
    b.start()
    c.start()
    _wait_for(lambda: f.counts.waits == 2)  # slots B and C wait for it instead of querying
    gate.set()
    for t in (a, b, c):
        t.join(10)
    assert len(source.ahead_calls) == 1 and source.batch_calls == []  # one query in all
    assert list(got["a"]) == [("c1", "t1")] and list(got["b"]) == [("c2", "t2")]
    assert got["c"] == {}  # asked for by that query and not found: not asked again
    assert f.counts.hits == 1


# ------------------------------------------------------------------ no text in the logs


def test_nothing_of_a_text_appears_in_a_log_record(caplog: pytest.LogCaptureFixture) -> None:
    keys, _ = world(6)
    clock = Clock(NOW)
    with caplog.at_level(logging.DEBUG):
        acct = day_account(clock, 4 * GB)
        fake = TranscriptTable(rows_for(keys), per_call=10 * MB)
        f = fetcher(bq_source(fake, acct, clock), Upcoming(keys[2:]), clock)
        f.get(None, keys[:2])  # a fetch-ahead query
        f.get(None, keys[2:4])  # hits
        tight = day_account(clock, 540 * MB)
        f2 = fetcher(bq_source(TranscriptTable(rows_for(keys)), tight, clock), Upcoming(keys[2:]), clock)
        f2.get(None, keys[:2])  # a fall-back
        tight.settle("transcripts", 0, 30 * MB)
        with pytest.raises(PollReserveRefusal):
            f2.get(None, keys[2:3])  # a refusal for the poll reserve
    ahead = [r.getMessage() for r in caplog.records if "text fetch ahead:" in r.getMessage()]
    assert ahead[0].startswith("text fetch ahead: 6 keys asked (2 for the batch), 6 texts found, 4 kept")
    assert "60.0 MB, window 2.2 days" in ahead[0]  # 5 hours apart plus a day on each side
    assert len(caplog.records) >= 3
    for r in caplog.records:
        assert MARKER not in r.getMessage() and "invented words" not in r.getMessage()
        assert MARKER not in repr(r.args) and MARKER not in repr(r.__dict__)


# ------------------------------------------------------------------ caption texts


def test_the_cache_only_ever_holds_converted_caption_text() -> None:
    """The job runner's fetcher reads through the caption reader (hub_worker.captions): the texts it
    caches ahead, and peeks for the chat, are converted, never the raw caption file."""
    from captions_fixtures import conversation, people, roster, vtt

    from hub_worker.captions.ids import caption_id
    from hub_worker.captions.reader import CaptionReader
    from hub_worker.captions.settings import CaptionSettings
    from hub_worker.sources.memory import InMemoryTranscriptSource
    from hub_worker.sources.transcripts import TranscriptRow

    mem = InMemoryTranscriptSource(captions_mode="on")
    keys = []
    for i in range(1, 4):
        at = NOW - timedelta(hours=i)
        row = TranscriptRow(f"c{i}", None, "900001", "completed", at, at)  # type: ignore[arg-type]
        mem.add(row, vtt(conversation()))
        keys.append(TranscriptKey(f"c{i}", caption_id(f"c{i}", at), "900001", at))

    class Ahead:
        def fetch_text(self, ks, **kw):
            return mem.fetch_text(ks, **kw)

        def fetch_text_ahead(self, ks, **kw):
            return AheadFetch(mem.fetch_text(ks, **kw), 10, 10)

    class People:
        def roster(self):
            return roster()

        def calls(self, ids):
            return {i: people() for i in ids}

    reader = CaptionReader(Ahead(), CaptionSettings(mode="on"), People())
    f = fetcher(reader, Upcoming(keys[1:]))
    got = f.get(None, keys[:1])
    assert got[("c1", keys[0].transcript_id)].text.startswith("Speaker Sales Rep - 1")
    cached = f.peek(keys[1:])
    assert len(cached) == 2
    for t in [*got.values(), *cached.values()]:
        assert t.refused is None and "WEBVTT" not in t.text and "-->" not in t.text
        assert "Zorvan" not in t.text and "Mira" not in t.text
