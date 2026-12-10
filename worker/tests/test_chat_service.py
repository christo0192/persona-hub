"""The service with the chat off (the default: behaviour as before) and on. No database: the
connection and the store's writes are replaced by fakes."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import psycopg
import pytest
from chat_fixtures import FakeConn, FakeModel, answer, ok_result
from psycopg import errors as pg_errors

from hub_worker.chat.runner import ChatRunner
from hub_worker.config import load_settings
from hub_worker.db import load_db_settings
from hub_worker.scheduler import LOOP_NAMES, LoopContext
from hub_worker.service import Service, Sources
from hub_worker.sources.memory import InMemoryTranscriptSource

EXAMPLE = Path(__file__).resolve().parents[1] / "private.example"
BASE = {
    "HUB_PRIVATE_DIR": str(EXAMPLE),
    "HUB_MASK_REQUIRE_NER": "false",
    "HUB_DATABASE_URL": "postgresql://hub_worker@127.0.0.1:1/none",
}


def service(env: dict[str, str], **kw: Any) -> Service:
    settings = load_settings(env)
    return Service(
        settings, load_db_settings(env), Sources(transcripts=InMemoryTranscriptSource()), env=env, **kw
    )


class Ctx(LoopContext):
    def __init__(self) -> None:
        self.beats = 0

    def stopping(self) -> bool:
        return False

    def beat(self) -> None:
        self.beats += 1


def test_chat_off_keeps_the_worker_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    s = service(BASE)
    assert s.chat_runner is None and s.chat_settings.on is False
    loops = s.loops()
    assert [lp.name for lp in loops] == list(LOOP_NAMES) and LOOP_NAMES[-1] == "chat"
    written: list[dict[str, Any]] = []
    monkeypatch.setattr(s, "connect", lambda: FakeConn())
    monkeypatch.setattr(s.chat_store, "put_status", lambda conn, detail: written.append(detail))
    reclaimed: list[bool] = []
    monkeypatch.setattr(s.chat_store, "reclaim", lambda conn: reclaimed.append(True) or {})
    for _ in range(3):
        s.run_chat(Ctx())
    assert written == [{"on": False}]  # once, and nothing else
    assert reclaimed == [True]  # open chat rows of an earlier process are closed once, at start
    # the reclaimer and the monitor do nothing for chat while it is off
    assert s._chat_reading(True) == {}
    monkeypatch.setattr("hub_worker.service.queue.reclaim_expired", lambda conn, max_attempts: None)
    s.reclaim(Ctx())  # type: ignore[arg-type]
    assert reclaimed == [True]  # the minute reclaimer does nothing for chat while it is off
    s.abort()  # the job runner only


def test_chat_on_builds_its_runner_and_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    model = FakeModel(ok_result(answer()))
    s = service(
        {**BASE, "HUB_CHAT": "on", "HUB_MODEL_WEEKLY_MIN_LEFT_PCT": "33", "HUB_CHAT_EVERY_S": "3"},
        chat_model=model,
    )
    assert isinstance(s.chat_runner, ChatRunner)
    assert s.chat_runner.prompt.version == "chat-v1"
    by = {lp.name: lp for lp in s.loops()}
    assert by["chat"].every_s == 3.0 and by["chat"].in_window is True
    assert by["lease_reclaimer"].in_window is False
    s.abort()
    assert model.terminated == 1 and s.chat_runner.aborted


def test_chat_off_reclaim_at_start_never_breaks_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    s = service(BASE)
    monkeypatch.setattr(s, "connect", lambda: FakeConn())
    monkeypatch.setattr(s.chat_store, "put_status", lambda conn, detail: None)

    def absent(conn: Any) -> dict[str, Any]:
        raise pg_errors.UndefinedFunction()

    monkeypatch.setattr(s.chat_store, "reclaim", absent)
    s.run_chat(Ctx())  # before the chat migration: no exception


@pytest.mark.parametrize("chat", ["off", "on"])
def test_a_failing_chat_step_never_fails_or_skips_the_nightly_prune(
    monkeypatch: pytest.MonkeyPatch, chat: str
) -> None:
    env = {**BASE, "HUB_CHAT": chat, "HUB_MODEL_WEEKLY_MIN_LEFT_PCT": "33"}
    s = service(env, chat_model=FakeModel(ok_result(answer())))
    order: list[str] = []
    monkeypatch.setattr(s, "connect", lambda: FakeConn())
    monkeypatch.setattr(s, "_prune_retention", lambda: order.append("retention") or {"access_log": 3})

    def broken(conn: Any) -> dict[str, Any]:
        order.append("chat_reclaim")
        raise psycopg.OperationalError("the pooler went away")

    monkeypatch.setattr(s.chat_store, "reclaim", broken)
    monkeypatch.setattr(s.chat_store, "prune", lambda conn, keep: order.append("chat_prune") or
                        {"chat_request": 2, "chat_user_day": 0, "chat_usage": 0})  # fmt: skip
    out = s.prune()
    assert order == ["retention", "chat_reclaim", "chat_prune"]  # the chat steps run last, each alone
    assert out["access_log"] == 3 and out["chat_reclaim"] == "failed" and out["chat_prune"] == "ok"
    assert out["chat_request"] == 2 and out["chat_keep_days"] == 30


@pytest.mark.parametrize("chat", ["off", "on"])
def test_the_call_list_prune_runs_last_on_its_own_whatever_the_chat_says(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, chat: str
) -> None:
    s = service({**BASE, "HUB_CHAT": chat, "HUB_MODEL_WEEKLY_MIN_LEFT_PCT": "33"},
                chat_model=FakeModel(ok_result(answer())))  # fmt: skip
    order: list[str] = []
    monkeypatch.setattr(s, "connect", lambda: FakeConn())
    monkeypatch.setattr(s, "_prune_retention", lambda: order.append("retention") or {"access_log": 3})
    monkeypatch.setattr(s.chat_store, "reclaim", lambda conn: order.append("chat_reclaim") or {})
    monkeypatch.setattr(s.chat_store, "prune", lambda conn, keep: order.append("chat_prune") or {})
    monkeypatch.setattr("hub_worker.service.DbTxStore.prune",
                        lambda self, conn, masker: order.append("tx") or {})  # fmt: skip
    monkeypatch.setattr(s, "prune_call_list",
                        lambda conn: order.append("call_list") or {"call_list_done": 4})  # fmt: skip
    out = s.prune()
    assert order == ["retention", "chat_reclaim", "chat_prune", "tx", "call_list"]
    assert out["call_list_prune"] == "ok" and out["call_list_done"] == 4 and out["access_log"] == 3

    def absent(conn: Any) -> dict[str, Any]:
        raise pg_errors.UndefinedFunction("worker.prune_call_list")

    monkeypatch.setattr(s, "prune_call_list", absent)
    with caplog.at_level(logging.INFO):
        out = s.prune()
    assert out["call_list_prune"] == "absent" and out["call_list_done"] == 0 and out["access_log"] == 3
    assert "call list prune: skipped, worker.prune_call_list is not installed" in caplog.text
    assert "call list prune: skipped, the chat functions" not in caplog.text

    def broken(conn: Any) -> dict[str, Any]:
        raise psycopg.OperationalError("the pooler went away")

    monkeypatch.setattr(s, "prune_call_list", broken)
    out = s.prune()
    assert out["call_list_prune"] == "failed" and out["access_log"] == 3 and out["chat_prune"] == "ok"


def test_chat_on_without_a_usable_prompt_runs_everything_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import shutil

    shutil.copytree(EXAMPLE, tmp_path / "p")
    (tmp_path / "p" / "chat_prompt_v1.txt").unlink()
    env = {
        **BASE,
        "HUB_PRIVATE_DIR": str(tmp_path / "p"),
        "HUB_CHAT": "on",
        "HUB_MODEL_WEEKLY_MIN_LEFT_PCT": "33",
    }
    with caplog.at_level(logging.ERROR):
        s = service(env)
    assert s.chat_runner is None and "chat stays off" in caplog.text
    assert [lp.name for lp in s.loops()] == list(LOOP_NAMES)
    written: list[dict[str, Any]] = []
    monkeypatch.setattr(s, "connect", lambda: FakeConn())
    monkeypatch.setattr(s.chat_store, "put_status", lambda conn, detail: written.append(detail))
    monkeypatch.setattr(s.chat_store, "reclaim", lambda conn: {})
    s.run_chat(Ctx())
    assert written == [{"on": False, "reason": "prompt_invalid"}]
    assert s._chat_reading(True) == {"chat_prompt_invalid": True}


def test_the_context_call_has_its_three_second_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    import hub_worker.chat.store as store_module

    seen: list[Any] = []
    monkeypatch.setattr(
        store_module, "_one", lambda conn, sql, params, timeouts=None: seen.append(timeouts) or {}
    )
    store_module.DbChatStore().context(FakeConn(), 1, "w", {"turns": 3})  # type: ignore[arg-type]
    assert seen[0] is not None and seen[0].statement_ms == 3000
