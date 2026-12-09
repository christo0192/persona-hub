"""The chat loop body (chat.runner) with an in-memory store and a scripted model: every state
path, the claim window, and the heartbeat during a long model run. Invented data only."""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime
from datetime import time as dtime
from typing import Any

import pytest
from chat_fixtures import CALL_B, GROUP, FakeConn, FakeModel, FakeStore, answer, masker, ok_result, prompt
from psycopg import errors as pg_errors

import hub_worker.chat.runner as runner_module
from hub_worker.chat.runner import ChatRunner, _bounded, jsonb_size_bound
from hub_worker.chat.settings import ChatSettings
from hub_worker.chat.status import ChatStatus
from hub_worker.health import evaluate
from hub_worker.model_limit import Hold
from hub_worker.model_runner import RunResult, RunStatus
from hub_worker.scheduler import Loop, LoopContext, Scheduler, WorkWindow
from hub_worker.workdays import IST

WINDOW = WorkWindow(dtime(8, 0), dtime(22, 0))
SETTINGS = ChatSettings(on=True)
QUESTION = "What did we promise this lead? Mail zz@example.com"


def at(h: int, m: int = 0) -> float:
    return datetime(2026, 12, 9, h, m, tzinfo=IST).timestamp()


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Guard:
    def __init__(self, hold: Hold | None = None) -> None:
        self.hold = hold

    def holding(self, now: float | None = None) -> Hold | None:
        return self.hold


def claim(rid: int = 812, question: str = QUESTION) -> dict[str, Any]:
    return {"request_id": rid, "question": question, "question_masked": False}


def make(
    store: FakeStore,
    model: FakeModel,
    *,
    clock: Clock | None = None,
    guard: Guard | None = None,
    settings: ChatSettings = SETTINGS,
    require_ner: bool = False,
    **kw: Any,
) -> ChatRunner:
    clock = clock or Clock(at(12))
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
        require_ner=require_ner,
        program_names=("Puzzle Bootcamp",),
        guard=guard,
        clock=clock,
        **kw,
    )


def test_a_good_answer_is_checked_and_stored(caplog: pytest.LogCaptureFixture) -> None:
    store = FakeStore([claim()], group=GROUP)
    model = FakeModel(ok_result(answer()))
    with caplog.at_level(logging.INFO):
        report = make(store, model).tick()
    assert report.requests == 1 and report.states["done"] == 1
    assert store.questions == ["What did we promise this lead? Mail [EMAIL]"]  # masked before anything else
    assert "zz@example.com" not in model.prompts[0] and "[EMAIL]" in model.prompts[0]
    (done,) = store.finished
    assert done["state"] == "done" and done["fail_reason"] is None
    assert [c["call_id"] for c in done["answer"]["citations"]] == [CALL_B, CALL_B]
    run = done["run"]
    assert run["ran_model"] is True and run["input_tokens"] == 7000 and run["reasoning_tokens"] == 50
    assert run["checks"]["group"] == "ok" and run["prompt_version"] == "chat-v1" and run["context_chars"] > 0
    assert [p for p, _ in store.heartbeats if p] == ["reading", "asking", "checking"]
    detail = next(d for p, d in store.heartbeats if p == "asking")
    assert detail == {"calls": 2, "items": 2, "promises": 1, "group_leads": 46}
    assert ("context", {"turns": 3}) in store.calls and ("group", {"min": 30, "cell": 10}, 8.0) in store.calls
    assert store.statuses[0]["open"] is True and store.statuses[0]["keep_days"] == 30
    # the log line holds the request ref, codes and counts, never the question or the answer
    assert "state=done" in caplog.text and "chat#" in caplog.text
    for secret in ("promise", "fee", "812", "zz@", CALL_B):
        assert secret not in caplog.text.lower()


@pytest.mark.parametrize(
    ("result", "reason", "ran"),
    [
        (RunResult(RunStatus.HELD, None, {}, 0, 0.0, "held_floor"), "floor", False),
        (RunResult(RunStatus.HELD, None, {}, 0, 0.0, "held_unread"), "unread", False),
        (RunResult(RunStatus.FAILED, None, {}, 1, 120.0, "timeout"), "timeout", True),
        (RunResult(RunStatus.FAILED, None, {}, 1, 3.0, "exit_75"), "model_failed", False),  # gate busy
        (RunResult(RunStatus.FAILED, None, {}, 1, 3.0, "exit_1"), "model_failed", True),
        (RunResult(RunStatus.AUTH, None, {}, 1, 1.0, "not_logged_in"), "model_unavailable", False),
        # an empty final message is a failed answer, never a pause of all model work
        (RunResult(RunStatus.LIMITED, None, {}, 1, 2.0, "silent_failure"), "model_failed", True),
        (RunResult(RunStatus.UNAVAILABLE, None, {}, 1, 0.0, "cli_not_started"), "model_unavailable", False),
        (RunResult(RunStatus.LIMITED, None, {}, 1, 2.0, "usage_limit"), "paused", True),
        (ok_result("not json"), "invalid_output", True),
        (ok_result(answer(), items={"agent_message": 1, "command_execution": 1}), "unsafe_output", True),
    ],
)
def test_chat_runner_state_paths(result: RunResult, reason: str, ran: bool) -> None:
    clock = Clock(at(12))
    store = FakeStore([claim()])
    make(store, FakeModel(result), clock=clock).tick()
    (f,) = store.finished
    assert (f["state"], f["fail_reason"], f["answer"]) == ("failed", reason, None)
    assert f["run"]["ran_model"] is ran
    if reason == "paused":  # the usage-limit pause flag, 30 minutes, set for analysis too
        assert [p.timestamp() for p in store.pauses] == [clock.now + 1800]
    else:
        assert store.pauses == []


def test_masking_refused_withholds_the_question_and_runs_no_model() -> None:
    store = FakeStore([claim()])
    model = FakeModel(ok_result(answer()))
    make(store, model, require_ner=True).tick()  # no name model in the tests: the gate refuses
    assert store.questions == ["[withheld]"] and model.prompts == []
    assert store.finished[0]["fail_reason"] == "masking_refused"
    assert store.finished[0]["run"]["ran_model"] is False


def test_scope_refused_in_the_database_runs_no_model_and_writes_nothing() -> None:
    store = FakeStore([claim()], ctx={"refused": "scope_lost"})
    model = FakeModel(ok_result(answer()))
    report = make(store, model).tick()
    assert report.states == {"refused": 1} and model.prompts == [] and store.finished == []


def test_a_lost_fence_writes_nothing() -> None:
    store = FakeStore([claim()])
    model = FakeModel(ok_result(answer()), on_run=lambda p: setattr(store, "held", False))
    report = make(store, model).tick()
    assert report.states == {"lease_lost": 1} and store.finished == []
    # lost before the context: no model either
    store = FakeStore([claim()])
    store.ctx = None  # worker.chat_context answers null: the fence is gone
    model = FakeModel(ok_result(answer()))
    assert (
        make(store, model).tick().states == {"lease_lost": 1} and model.prompts == [] and store.finished == []
    )


def test_a_slow_or_broken_group_never_fails_the_answer() -> None:
    for exc, code in ((pg_errors.QueryCanceled(), "timeout"), (pg_errors.UndefinedFunction(), "error")):
        store = FakeStore([claim()], group=exc)
        make(store, FakeModel(ok_result(answer()))).tick()
        (f,) = store.finished
        assert f["state"] == "done" and f["run"]["checks"]["group"] == code
        assert f["answer"]["what_worked"] is None


def test_peer_replies_are_masked_before_the_prompt() -> None:
    peers = {
        **GROUP,
        "peer_replies": [
            {
                "theme_code": "OBJ_C01",
                "theme_label": "Fee too high",
                "reply_summary": "Hi Zorvanta, it is fine",
            },
            {"theme_code": "OBJ_C01", "theme_label": "Fee too high", "reply_summary": "Call 9876543210 now"},
        ],
    }
    store = FakeStore([claim()], group=peers)
    model = FakeModel(ok_result(answer()))
    make(store, model).tick()
    sent = model.prompts[0]
    assert "Zorvanta" not in sent and "9876543210" not in sent and "Hi [NAME]" in sent
    assert store.finished[0]["run"]["checks"]["peer_reply_masked"] == 2


@pytest.mark.parametrize(
    ("now", "guard", "paused", "reason"),
    [
        (at(7, 30), None, None, None),  # before the window
        (at(21, 57), None, None, None),  # at the last claim time (HUB_CHAT_LAST_CLAIM_MIN before 22:00)
        (at(12), Guard(Hold("floor", at(23))), None, "floor"),
        (at(12), Guard(Hold("unread", at(12, 5))), None, "unread"),
        (at(12), None, datetime(2026, 12, 9, 12, 30, tzinfo=IST), "paused"),
    ],
)
def test_chat_runner_no_claim_before_stop_and_outside_window(
    now: float, guard: Guard | None, paused: datetime | None, reason: str | None
) -> None:
    store = FakeStore([claim()])
    store.paused = paused
    model = FakeModel(ok_result(answer()))
    report = make(store, model, clock=Clock(now), guard=guard).tick()
    assert report.requests == 0 and model.prompts == []
    assert not [c for c in store.calls if c[0] == "claim"]
    (status,) = store.statuses
    assert status["open"] is False and status["reason"] == reason and status["last_claim_at"] == "21:57"


def test_status_is_republished_when_due_not_on_every_pass() -> None:
    clock = Clock(at(12))
    store = FakeStore()
    runner = make(store, FakeModel(ok_result(answer())), clock=clock)
    runner.tick()
    runner.tick()
    assert len(store.statuses) == 1
    clock.now += 31
    runner.tick()
    assert len(store.statuses) == 2 and store.statuses[1]["beat_at"] != store.statuses[0]["beat_at"]


def test_abort_ends_the_model_and_writes_nothing() -> None:
    store = FakeStore([claim()])
    runner: ChatRunner
    model = FakeModel(
        RunResult(RunStatus.FAILED, None, {}, 1, 1.0, "stopping"), on_run=lambda p: runner.abort()
    )
    runner = make(store, model)
    report = runner.tick()
    assert report.states == {"abandoned": 1} and store.finished == [] and model.terminated == 1


def test_chat_loop_beats_during_a_long_model_run() -> None:
    """The incident class: a loop body that works longer than the /healthz stale limit without
    beating gets the worker killed. A 170-second model run on a fake clock: the chat loop's
    heartbeat is never older than 60 seconds and /healthz stays 200 throughout."""
    ages, codes, store = _long_run()
    assert len(ages) == 170 and max(ages) < 60, max(ages)
    assert set(codes) == {200}
    assert store.finished[0]["state"] == "done"
    lease_extensions = [p for p, _ in store.heartbeats if p is None]
    assert len(lease_extensions) >= 4  # the lease was extended while the model ran


def test_the_long_run_test_catches_a_heartbeat_that_does_not_beat(monkeypatch: pytest.MonkeyPatch) -> None:
    import hub_worker.chat.runner as runner_module

    real_init = runner_module._ChatHeartbeat.__init__

    def no_beat(self: Any, *args: Any, **kw: Any) -> None:
        real_init(self, *args, **kw)
        self._beat = lambda: None

    monkeypatch.setattr(runner_module._ChatHeartbeat, "__init__", no_beat)
    ages, codes, _ = _long_run()
    assert max(ages) >= 120 and 503 in codes


def _long_run() -> tuple[list[float], list[int], FakeStore]:
    clock = Clock(at(12))
    store = FakeStore([claim()])
    ages: list[float] = []
    codes: list[int] = []

    def fake_wait(stop: threading.Event, seconds: float) -> bool:
        deadline = clock.now + seconds
        while clock.now < deadline:
            if stop.wait(0.0005):
                return True
        return stop.is_set()

    def slow_model(_prompt: str) -> None:
        for _ in range(170):
            clock.now += 1.0
            time.sleep(0.002)
            beats = scheduler.heartbeats()
            ages.append(clock.now - beats["chat"])
            codes.append(evaluate(beats, clock.now, 120.0)[0])

    model = FakeModel(ok_result(answer(), seconds=170.0), on_run=slow_model)
    runner = make(store, model, clock=clock, wait=fake_wait)
    scheduler = Scheduler(
        [Loop("chat", lambda ctx: _tick(runner, ctx), every_s=2.0)],
        WINDOW,
        clock=clock,
        spawn=lambda fn, name: threading.Thread(target=fn, daemon=True).start(),
    )
    assert scheduler.step() == ["chat"]
    deadline = time.monotonic() + 20
    while scheduler.stats()["chat"]["running"] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not scheduler.stats()["chat"]["running"]
    return ages, codes, store


def _tick(runner: ChatRunner, ctx: LoopContext) -> None:
    runner.tick(ctx.stopping, ctx.beat)


# ------------------------------------------------------------------ review fixes
def test_grouped_phone_numbers_never_reach_the_store_or_the_model() -> None:
    store = FakeStore([claim(question="He asked us to call 98765 43210, what did we promise?")])
    model = FakeModel(ok_result(answer()))
    make(store, model).tick()
    assert store.questions == ["He asked us to call [PHONE], what did we promise?"]
    assert "98765" not in model.prompts[0] and store.finished[0]["state"] == "done"


def test_a_grouped_phone_left_in_the_record_stops_the_prompt() -> None:
    from chat_fixtures import context

    ctx = context()
    ctx["items"][0]["quote"] = "my other number is 98765 43210"
    store = FakeStore([claim()], ctx=ctx)
    model = FakeModel(ok_result(answer()))
    make(store, model).tick()
    assert model.prompts == [] and store.finished[0]["fail_reason"] == "masking_refused"


def test_peer_replies_with_figures_or_dates_are_dropped_and_phones_masked() -> None:
    peers = {
        **GROUP,
        "peer_replies": [
            {
                "theme_code": "OBJ_C01",
                "theme_label": "Fee too high",
                "reply_summary": "Offered Rs 8,000 a month",
            },
            {"theme_code": "OBJ_C01", "theme_label": "Fee too high", "reply_summary": "Gave a 20% discount"},
            {
                "theme_code": "OBJ_C01",
                "theme_label": "Fee too high",
                "reply_summary": "Joined the 15 Jan batch",
            },
            {
                "theme_code": "OBJ_C01",
                "theme_label": "Fee too high",
                "reply_summary": "Shared 98765 43210 to talk",
            },
            {
                "theme_code": "OBJ_C01",
                "theme_label": "Fee too high",
                "reply_summary": "Explained part payment",
            },
        ],
    }
    store = FakeStore([claim()], group=peers)
    model = FakeModel(ok_result(answer()))
    make(store, model).tick()
    sent = model.prompts[0]
    for gone in ("8,000", "20%", "15 Jan", "98765"):
        assert gone not in sent, gone
    assert "Explained part payment" in sent and "Shared [PHONE] to talk" in sent
    checks = store.finished[0]["run"]["checks"]
    assert checks["peer_reply_dropped_fact"] == 3


def test_a_crash_after_the_model_still_finishes_and_counts_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise OverflowError("a check broke")

    monkeypatch.setattr(runner_module, "validate", boom)
    store = FakeStore([claim()])
    report = make(store, FakeModel(ok_result(answer()))).tick()
    (f,) = store.finished
    assert report.states == {"failed": 1}
    assert (f["state"], f["fail_reason"]) == ("failed", "invalid_output") and f["run"]["ran_model"] is True


def test_the_run_record_is_sized_by_stored_bytes() -> None:
    run = {
        "model": "a-model-name-of-some-length",
        "prompt_version": "chat-v1",
        "seconds": 118.4,
        "input_tokens": 8500,
        "cached_input_tokens": 4000,
        "output_tokens": 1000,
        "reasoning_tokens": 1000,
        "context_chars": 24000,
        "prompt_chars": 30000,
        "ran_model": True,
        "checks": {
            **{f"dropped_reason_{i}": 100 + i for i in range(12)},
            "loose_numbers": 5,
            "group": "timeout",
            "tool_items": {"command_execution": 1, "web_search": 2},
        },
    }
    assert len(json.dumps(run)) < 900  # the old character limit let this through unchanged
    bounded = _bounded(run)
    assert jsonb_size_bound(bounded) <= runner_module.RUN_MAX_BYTES
    assert bounded["checks"]["group"] == "timeout" and "dropped_reason_0" not in bounded["checks"]
    assert bounded["input_tokens"] == 8500  # the counted figures are never cut


def test_no_heartbeat_runs_after_the_finish_starts() -> None:
    class Store(FakeStore):
        finishing = False
        late_beats = 0

        def heartbeat(
            self,
            conn: Any,
            request_id: int,
            worker_id: str,
            lease_s: int,
            progress: str | None = None,
            detail: dict[str, Any] | None = None,
        ) -> bool:
            if self.finishing and progress is None:
                self.late_beats += 1
            return super().heartbeat(conn, request_id, worker_id, lease_s, progress, detail)

        def finish(self, *a: Any, **k: Any) -> bool:
            self.finishing = True
            time.sleep(0.05)
            ok = super().finish(*a, **k)
            self.held = False  # the row is final: a later beat would find the fence gone
            time.sleep(0.05)
            return ok

    store = Store([claim()])
    fast = lambda stop, seconds: stop.wait(0.001)  # noqa: E731  (beats as often as it can)
    make(store, FakeModel(ok_result(answer())), wait=fast).tick()
    assert store.finished[0]["state"] == "done" and store.late_beats == 0


def test_ran_model_accounting() -> None:
    from hub_worker.chat.runner import ran_model

    assert ran_model(ok_result("x")) is True
    assert ran_model(RunResult(RunStatus.FAILED, None, {}, 1, 120.0, "timeout")) is True
    for status, reason in (
        (RunStatus.HELD, "held_floor"),
        (RunStatus.UNAVAILABLE, "cli_not_started"),
        (RunStatus.AUTH, "not_logged_in"),
        (RunStatus.FAILED, "exit_75"),
    ):
        assert ran_model(RunResult(status, None, {}, 1, 0.0, reason)) is False
