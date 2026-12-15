"""The chat loop body with the call transcripts (chat.runner, chat.tx_fill): reading stored passages,
the one fill per lead, the job runner's cache, the heartbeat through a long fill, every way of
degrading, the query cap and the run record's size. Fakes only: no database, no BigQuery, no
model. Invented data only."""

from __future__ import annotations

import itertools
import threading
import time
from datetime import datetime
from datetime import time as dtime
from typing import Any

import pytest
from chat_fixtures import (
    CALL_A,
    CALL_B,
    EXAMPLE_DIR,
    FakeConn,
    FakeModel,
    FakeStore,
    answer,
    masker,
    ok_result,
    prompt,
)
from psycopg import errors as pg_errors
from tx_fixtures import CALL_C, INDEX_CALLS, RAW_A, RAW_B, FakeChatSource, FakeTxStore, stored_call

from hub_worker.chat.prompt import ChatPrompt
from hub_worker.chat.runner import RUN_MAX_BYTES, ChatRunner, _bounded, jsonb_size_bound
from hub_worker.chat.settings import ChatSettings
from hub_worker.chat.status import ChatStatus
from hub_worker.chat.tx_fill import TxFiller
from hub_worker.health import evaluate
from hub_worker.scheduler import WorkWindow
from hub_worker.sources.bq_runner import DayAccountUnavailable, SourceTransientError, TotalBytesCapExceeded
from hub_worker.sources.transcripts import TranscriptText
from hub_worker.workdays import IST

WINDOW = WorkWindow(dtime(8, 0), dtime(22, 0))
SETTINGS = ChatSettings(on=True, tx_on=True)
QUESTION = "What did the lead say about the fee?"
V2 = ChatPrompt.load_v2(EXAMPLE_DIR)
CITE_T = answer(citations=[{"ref": "T3.1", "why": "said on the call"}])


def noon() -> float:
    return datetime(2026, 12, 9, 12, 0, tzinfo=IST).timestamp()


def claim(rid: int = 900, question: str = QUESTION) -> dict[str, Any]:
    return {"request_id": rid, "question": question, "question_masked": False}


def quick_wait(stop: threading.Event, seconds: float) -> bool:
    return stop.wait(min(seconds, 0.01))


def make(
    store: FakeStore,
    model: FakeModel,
    tx: FakeTxStore | None,
    *,
    filler: TxFiller | None = None,
    prompt_v2: ChatPrompt | None = V2,
    settings: ChatSettings = SETTINGS,
    clock: Any = None,
    wait: Any = quick_wait,
) -> ChatRunner:
    clock = clock or noon
    status = ChatStatus(settings, WINDOW, store, clock=clock)
    return ChatRunner(
        FakeConn,
        store,
        model,
        masker,
        prompt(),
        settings,
        status,
        model_name="test-model",
        require_ner=False,
        clock=clock,
        wait=wait,
        tx_store=tx,
        prompt_v2=prompt_v2,
        filler=filler,
    )


def filler_for(
    source: FakeChatSource, *, require_ner: bool = False, texts: Any = None, **kw: Any
) -> TxFiller:
    args = {"query_max_bytes": 700_000_000, "fill_max_chars": 400_000, "passage_chars": 1200, **kw}
    return TxFiller(source, masker, require_ner=require_ner, texts=texts, **args)


def one(store: FakeStore) -> dict[str, Any]:
    (got,) = store.finished
    return got


# ------------------------------------------------------------------ reading what is stored
def test_an_answer_reads_the_stored_story_and_cites_a_passage() -> None:
    tx = FakeTxStore(fill=False)
    tx.stored[CALL_A] = stored_call(CALL_A, RAW_A)
    tx.stored[CALL_B] = stored_call(CALL_B, RAW_B)
    store, model = FakeStore([claim()]), FakeModel(ok_result(CITE_T))
    make(store, model, tx).tick()
    done = one(store)
    assert done["state"] == "done", done
    use = done["answer"]["transcripts"]
    assert use == {
        "used": True,
        "calls": 2,
        "calls_stored": 2,
        "calls_used": 2,
        "passages": use["passages"],
        "missing": {},
        "reason": None,
    }
    cite = done["answer"]["citations"][0]
    assert cite["kind"] == "transcript" and cite["call_no"] == 3 and "minute" in cite
    run = done["run"]
    assert run["prompt_version"] == "chat-v2" and run["tx_calls"] == 2 and run["tx_chars"] > 0
    assert run["tx_fill_s"] == 0.0 and run["checks"]["tx_mode"] == "whole"
    assert ("transcripts", {"tx_calls": 2, "tx_total": 2}) in store.heartbeats
    p = model.prompts[0]
    assert "T3.1" in p and "manual testing" in p and CALL_B not in p
    assert tx.reads == [{"call_nos": [], "max_chars": SETTINGS.tx_search_max_chars}]


def test_a_named_call_is_asked_for_by_its_number() -> None:
    tx = FakeTxStore(fill=False)
    tx.stored[CALL_B] = stored_call(CALL_B, RAW_B)
    store = FakeStore([claim(question="What did they say on call 3?")])
    make(store, FakeModel(ok_result(CITE_T)), tx).tick()
    assert tx.reads[0]["call_nos"] == [3]


# ------------------------------------------------------------------ never fetched twice
def test_filler_one_query_for_two_questions_in_a_row() -> None:
    tx = FakeTxStore()
    source = FakeChatSource({CALL_A: RAW_A, CALL_B: RAW_B})
    store = FakeStore([claim(1), claim(2)])
    make(store, FakeModel(ok_result(CITE_T)), tx, filler=filler_for(source)).tick()
    assert [f["state"] for f in store.finished] == ["done", "done"]
    assert len(source.queries) == 1 and len(source.queries[0]) == 2
    assert set(tx.stored) == {CALL_A, CALL_B} and len(tx.fill_done_results) == 1
    assert tx.fill_done_results[0]["failed"] is False and tx.fill_done_results[0]["misses"] == []
    progress = [p for p, _ in store.heartbeats]
    assert progress.count("fetching") == 1  # only the first question fetched
    first = store.finished[0]
    assert first["answer"]["transcripts"]["used"] and first["run"]["tx_fill_s"] >= 0.0


def test_filler_one_query_for_two_questions_at_once() -> None:
    tx = FakeTxStore()
    asked_twice = threading.Event()

    def hold() -> None:  # the first fill's query waits until the second request has asked
        deadline = time.monotonic() + 5
        while tx.plan_count < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        asked_twice.set()

    source = FakeChatSource({CALL_A: RAW_A, CALL_B: RAW_B}, delay=hold)
    store = FakeStore([claim(1), claim(2)])
    runner = make(
        store,
        FakeModel(ok_result(CITE_T)),
        tx,
        filler=filler_for(source),
        settings=ChatSettings(on=True, tx_on=True, slots=2),
    )
    runner.tick()
    assert asked_twice.is_set()
    assert sorted(f["state"] for f in store.finished) == ["done", "done"]
    assert len(source.queries) == 1
    waiting = [d for p, d in store.heartbeats if p == "fetching" and d and d.get("waiting")]
    assert waiting  # the second request waited for the first one's fill
    assert all(f["answer"]["transcripts"]["used"] for f in store.finished)


def test_filler_peeks_job_runner_cache_first() -> None:
    class Cache:
        def __init__(self) -> None:
            self.asked: list[Any] = []

        def peek(self, keys: Any) -> dict[tuple[str, str], TranscriptText]:
            self.asked.append(list(keys))
            return {
                (k.call_id, k.transcript_id): TranscriptText(k.call_id, k.transcript_id, k.hubspot_id, RAW_B)
                for k in keys
                if k.call_id == CALL_B
            }

    cache = Cache()
    tx = FakeTxStore()
    source = FakeChatSource({CALL_A: RAW_A})
    store = FakeStore([claim()])
    make(store, FakeModel(ok_result(CITE_T)), tx, filler=filler_for(source, texts=cache)).tick()
    assert cache.asked and [k.call_id for k in source.queries[0]] == [CALL_A]
    assert set(tx.stored) == {CALL_A, CALL_B}


def test_no_query_when_the_cache_holds_every_call() -> None:
    class Cache:
        def peek(self, keys: Any) -> dict[tuple[str, str], TranscriptText]:
            return {
                (k.call_id, k.transcript_id): TranscriptText(k.call_id, k.transcript_id, k.hubspot_id, RAW_A)
                for k in keys
            }

    source = FakeChatSource({})
    tx = FakeTxStore()
    store = FakeStore([claim()])
    make(store, FakeModel(ok_result(CITE_T)), tx, filler=filler_for(source, texts=Cache())).tick()
    assert source.queries == [] and source.probes == [] and len(tx.stored) == 2


# ------------------------------------------------------------------ the incident class
class FakeTime:
    """A clock that moves only when told; the heartbeat's waits follow it."""

    def __init__(self) -> None:
        self.now = noon()
        self.cv = threading.Condition()

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        with self.cv:
            self.now += seconds
            self.cv.notify_all()

    def wait(self, stop: threading.Event, seconds: float) -> bool:
        with self.cv:
            target = self.now + seconds
            while self.now < target and not stop.is_set():
                self.cv.wait(0.02)
        return stop.is_set()


def test_chat_loop_beats_during_a_170s_fill() -> None:
    t = FakeTime()
    beats: list[float] = []
    beats_lock = threading.Lock()

    def beat() -> None:
        with beats_lock:
            beats.append(t.now)

    def slow() -> None:  # the query takes 170 seconds of the fake clock, in 5-second steps
        for _ in range(34):
            t.advance(5)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:  # let the heartbeat thread catch up with the clock
                with beats_lock:
                    last = beats[-1] if beats else noon()
                if t.now - last < SETTINGS.heartbeat_s + 5:
                    break
                time.sleep(0.005)

    tx = FakeTxStore()
    source = FakeChatSource({CALL_A: RAW_A, CALL_B: RAW_B}, delay=slow)
    store = FakeStore([claim()])
    runner = make(store, FakeModel(ok_result(CITE_T)), tx, filler=filler_for(source), clock=t, wait=t.wait)
    outcome = runner.process(FakeConn(), claim(), beat)
    assert outcome.state == "done"
    points = [noon(), *beats]
    assert t.now - noon() >= 170
    gaps = [b - a for a, b in itertools.pairwise(points)]
    assert gaps and max(gaps) <= 60, gaps  # the loop's heartbeat is never older than a minute
    code, _ = evaluate({"chat": beats[-1]}, beats[-1] + 1, 120.0)
    assert code == 200


# ------------------------------------------------------------------ degradation
def _plan(fill: str, **over: Any) -> dict[str, Any]:
    p = {
        "conf": {"use": True, "fill": True},
        "calls_total": 2,
        "stored": 1,
        "missing": [],
        "skipped": {},
        "fill": fill,
    }
    p.update(over)
    return p


@pytest.mark.parametrize(
    ("case", "reason", "v2"),
    [
        ("use_off", "off", False),
        ("prompt_v2_missing", "off", False),
        ("functions_absent", "off", False),
        ("plan_error", "source", False),
        ("read_error", "source", False),
        ("budget", "budget", True),
        ("source_error", "source", True),
        ("day_account", "source", True),
        ("user_cap", "user_cap", True),
        ("db_full", "db_full", True),
        ("busy", "busy", True),
        ("none_stored", "none_stored", True),
    ],
)
def test_degradation_paths(case: str, reason: str, v2: bool) -> None:
    tx = FakeTxStore()
    if case not in ("none_stored", "budget", "source_error", "day_account"):
        tx.stored[CALL_B] = stored_call(CALL_B, RAW_B)
    source = FakeChatSource({CALL_A: RAW_A, CALL_B: RAW_B})
    prompt_v2: ChatPrompt | None = V2
    if case == "use_off":
        tx.use = False
    elif case == "prompt_v2_missing":
        prompt_v2 = None
    elif case == "functions_absent":
        tx.plans = [pg_errors.UndefinedFunction("worker.chat_tx_plan")]
    elif case == "plan_error":
        tx.plans = [pg_errors.QueryCanceled("timeout")]
    elif case == "read_error":
        tx.fill = False
        tx.transcript_error = pg_errors.OperationalError("down")
    elif case == "budget":
        source.fail = TotalBytesCapExceeded("chat allowance spent")
    elif case == "source_error":
        source.fail = SourceTransientError("503")
    elif case == "day_account":
        source.fail = DayAccountUnavailable("unsaved")
    elif case in ("user_cap", "db_full"):
        tx.plans = [_plan(case)]
    elif case == "busy":
        tx.plans = [_plan("busy")]
    elif case == "none_stored":
        tx.fill = False
    store = FakeStore([claim()])
    model = FakeModel(ok_result(answer()))
    runner = make(
        store,
        model,
        tx,
        filler=filler_for(source),
        prompt_v2=prompt_v2,
        settings=ChatSettings(on=True, tx_on=True, tx_wait_s=6.0),
    )
    runner.tick()
    done = one(store)
    assert done["state"] == "done", (case, done)  # the answer always goes ahead
    use = done["answer"]["transcripts"]
    assert use["reason"] == reason, (case, use)
    assert done["run"]["prompt_version"] == ("chat-v2" if v2 else "chat-v1")
    assert ("<data-" in model.prompts[0]) and (("Speakers:" in model.prompts[0]) == v2)
    assert set(done["run"]) >= {"tx_calls", "tx_chars", "tx_fill_s"}
    if case in ("budget", "source_error", "day_account"):
        assert tx.fill_done_results[0]["failed"] is True and tx.fill_done_results[0]["reason"] == reason
    if case == "functions_absent":
        assert (
            runner.status.tx_absent and runner.status.compute(hold=None, paused_until=None)["tx_on"] is False
        )
        store.claims.append(claim(901))
        tx.plan_count = 0
        runner.tick()
        assert tx.plan_count == 0  # off until restart: no more plans
    if case == "busy":
        assert tx.plan_count >= 3  # asked again while waiting


def test_masking_refused_calls_are_left_out_and_recorded() -> None:
    tx = FakeTxStore()
    source = FakeChatSource({CALL_A: RAW_A, CALL_B: RAW_B})
    store = FakeStore([claim()])
    # name detection required but not available here: the gate refuses every text
    make(store, FakeModel(ok_result(answer())), tx, filler=filler_for(source, require_ner=True)).tick()
    done = one(store)
    assert done["state"] == "done" and tx.stored == {}
    misses = tx.fill_done_results[0]["misses"]
    assert sorted(m["reason"] for m in misses) == ["masking_refused", "masking_refused"]
    assert done["answer"]["transcripts"]["reason"] == "none_stored"


def test_a_caption_text_the_reader_refused_is_left_out_as_masking_refused() -> None:
    class Refusing(FakeChatSource):
        """The caption reader's answer for a caption call it would not hand on: no text, a code."""

        def fetch_text(self, keys, **kw):
            got = super().fetch_text(keys, **kw)
            for pair, t in list(got.items()):
                if pair[0] == CALL_A:
                    got[pair] = TranscriptText(t.call_id, t.transcript_id, t.hubspot_id, "",
                                               refused="captions_lead_ambiguous")  # fmt: skip
            return got

    tx = FakeTxStore()
    store = FakeStore([claim()])
    source = Refusing({CALL_A: RAW_A, CALL_B: RAW_B})
    make(store, FakeModel(ok_result(answer())), tx, filler=filler_for(source)).tick()
    misses = tx.fill_done_results[0]["misses"]
    assert [(m["call_id"], m["reason"]) for m in misses] == [(CALL_A, "masking_refused")]
    assert CALL_B in tx.stored and CALL_A not in tx.stored


def test_without_transcripts_chat_is_exactly_as_before() -> None:
    store, model = FakeStore([claim()]), FakeModel(ok_result(answer()))
    make(store, model, None, prompt_v2=None, settings=ChatSettings(on=True)).tick()
    done = one(store)
    assert "transcripts" not in done["answer"]
    assert not {"tx_calls", "tx_chars", "tx_fill_s", "t_first_event_s"} & set(done["run"])
    assert "tx_mode" not in done["run"]["checks"]


# ------------------------------------------------------------------ the query cap
def test_query_cap_drops_oldest_calls_until_dry_run_fits() -> None:
    calls = [
        *INDEX_CALLS,
        {
            "call_id": CALL_C,
            "call_no": 4,
            "started_at": "2026-12-05T05:00:00+00:00",
            "duration_ms": 600000,
            "connected": True,
        },
        {
            "call_id": "00TCHATCALLDDDD04",
            "call_no": 1,
            "started_at": "2026-11-20T05:00:00+00:00",
            "duration_ms": 60000,
            "connected": True,
        },
    ]
    tx = FakeTxStore(calls=calls)
    source = FakeChatSource({CALL_A: RAW_A, CALL_B: RAW_B, CALL_C: RAW_B}, dry_per_key=1000, cap=1500)
    store = FakeStore([claim()])
    make(store, FakeModel(ok_result(answer())), tx, filler=filler_for(source)).tick()
    assert source.probes == [4, 2, 1]  # each dry run keeps the newer half
    assert [k.call_id for k in source.queries[0]] == [CALL_C]  # the newest call only
    over = sorted(m["call_id"] for m in tx.fill_done_results[0]["misses"] if m["reason"] == "over_query_cap")
    assert over == sorted([CALL_A, CALL_B, "00TCHATCALLDDDD04"])
    assert one(store)["state"] == "done"


def test_fill_chars_cap_keeps_the_newest_calls() -> None:
    tx = FakeTxStore()
    source = FakeChatSource({CALL_A: RAW_A, CALL_B: RAW_B})
    store = FakeStore([claim()])
    make(
        store, FakeModel(ok_result(answer())), tx, filler=filler_for(source, fill_max_chars=len(RAW_B) + 5)
    ).tick()
    assert set(tx.stored) == {CALL_B}
    assert [m["reason"] for m in tx.fill_done_results[0]["misses"]] == ["over_fill_cap"]


# ------------------------------------------------------------------ the run record
def test_run_record_with_tx_fields_fits_chat_finish() -> None:
    run = {
        "model": "m" * 40,
        "prompt_version": "v" * 32,
        "seconds": 239.9,
        "input_tokens": 999_999_999,
        "cached_input_tokens": 999_999_999,
        "output_tokens": 999_999,
        "reasoning_tokens": 999_999,
        "context_chars": 40_000,
        "prompt_chars": 60_000,
        "ran_model": True,
        "t_first_event_s": 99.9,
        "t_first_message_s": 239.9,
        "tx_calls": 100,
        "tx_chars": 24_000,
        "tx_fill_s": 300.0,
        "checks": {
            **{f"check_{i}": 99 for i in range(40)},
            "group": "timeout",
            "tx_mode": "passages",
            "tx": "budget",
            "tool_items": {f"type_{i}": 9 for i in range(5)},
        },
    }
    bounded = _bounded(run)
    assert jsonb_size_bound(bounded) <= RUN_MAX_BYTES < 1024  # every field at its maximum still fits
    # with real names the three transcript figures and the mode are kept
    real = _bounded({**run, "model": "model-name-1", "prompt_version": "chat-v2"})
    assert jsonb_size_bound(real) <= RUN_MAX_BYTES
    assert real["tx_calls"] == 100 and real["tx_fill_s"] == 300.0 and "tx_mode" in real["checks"]


def test_timing_figures_are_kept_in_the_run_record() -> None:
    from hub_worker.model_runner import RunResult, RunStatus

    result = ok_result(answer())
    timed = RunResult(RunStatus.OK, result.text, result.usage, 1, 50.0, "ok", result.items, 3.2, 47.5, 49.9)
    store = FakeStore([claim()])
    make(store, FakeModel(timed), None, prompt_v2=None, settings=ChatSettings(on=True)).tick()
    run = one(store)["run"]
    assert (run["t_first_event_s"], run["t_first_message_s"], run["seconds"]) == (3.2, 47.5, 50.0)
