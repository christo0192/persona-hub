"""The review fixes of the chat transcripts: the fill's overall deadline and its timeouts (S1), a
query that ran out of time is counted (S2), the transcript prune runs whatever the switches say
(S3), the quote check's marks and normalisation (S5), and the small ones (the sealed StoredCall,
a picking error, large call numbers, the run record's last resort). Fakes only; invented data."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import threading
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from chat_fixtures import CALL_A, CALL_B, FakeModel, FakeStore, answer, context, masker, ok_result
from fakes.fake_bigquery import FakeBigQuery
from psycopg import errors as pg_errors
from test_chat_tx_runner import CITE_T, claim, make
from tx_fixtures import RAW_A, RAW_B, FakeChatSource, FakeTxStore, stored_call

from hub_worker.chat import passages
from hub_worker.chat.context import render
from hub_worker.chat.runner import RUN_MAX_BYTES, _bounded, jsonb_size_bound
from hub_worker.chat.settings import ChatSettings, load_chat_settings
from hub_worker.chat.tx_fill import TxFiller
from hub_worker.chat.validate import quotes_check, validate
from hub_worker.config import ConfigError
from hub_worker.sources.bq_day import DayAccount
from hub_worker.sources.bq_runner import BigQueryRunner, GoogleBigQueryClient, QueryTimedOut
from hub_worker.workdays import IST

GB = 1_000_000_000


def filler(source: FakeChatSource, timeout_s: float = 120.0, **kw: Any) -> TxFiller:
    args = {"query_max_bytes": 10**9, "fill_max_chars": 400_000, "passage_chars": 1200, **kw}
    return TxFiller(source, masker, require_ner=False, fill_timeout_s=timeout_s, **args)


def one(store: FakeStore) -> dict[str, Any]:
    (got,) = store.finished
    return got


# ------------------------------------------------------------------ S1: the fill's deadline
def test_a_hung_dry_run_ends_at_the_deadline_and_the_question_is_answered() -> None:
    source = FakeChatSource({CALL_A: RAW_A, CALL_B: RAW_B})
    source.hang_probe = threading.Event()  # never set: the dry run does not come back
    tx = FakeTxStore()
    store = FakeStore([claim()])
    started = time.monotonic()
    make(store, FakeModel(ok_result(answer())), tx, filler=filler(source, timeout_s=0.5)).tick()
    assert time.monotonic() - started < 10
    done = one(store)
    assert done["state"] == "done" and done["answer"]["transcripts"]["reason"] == "source"
    (report,) = tx.fill_done_results
    assert report["failed"] is True and report["reason"] == "timeout"  # the lease is given back
    assert done["run"]["checks"]["tx_fill"] == "timeout"
    source.hang_probe.set()


def test_every_bigquery_call_of_a_fill_gets_what_is_left_of_the_deadline() -> None:
    source = FakeChatSource({CALL_A: RAW_A, CALL_B: RAW_B})
    make(
        FakeStore([claim()]), FakeModel(ok_result(CITE_T)), FakeTxStore(), filler=filler(source, 30.0)
    ).tick()
    assert len(source.timeouts) == 2  # one dry run, one query
    assert all(t is not None and 0 < t <= 30.0 for t in source.timeouts)


def test_a_put_refused_for_the_fill_lease_still_answers_the_question() -> None:
    class LeaseGone(FakeTxStore):
        def put(self, *a: Any, **k: Any) -> dict[str, Any] | None:
            return None  # the fill lease ran out; the request's own fence still holds

    tx = LeaseGone()
    store = FakeStore([claim()])
    make(store, FakeModel(ok_result(answer())), tx, filler=filler(FakeChatSource({CALL_A: RAW_A}))).tick()
    done = one(store)
    assert done["state"] == "done" and done["answer"]["transcripts"]["reason"] == "source"
    assert tx.fill_done_results[0]["reason"] == "fill_lost" and tx.fill_done_results[0]["failed"] is True


@pytest.mark.parametrize("where", ["put", "masker"])
def test_an_error_inside_a_fill_releases_the_lease_and_the_next_question_does_not_wait(where: str) -> None:
    class Broken(FakeTxStore):
        def put(self, *a: Any, **k: Any) -> dict[str, Any] | None:
            raise pg_errors.QueryCanceled("statement timeout")

    tx = Broken() if where == "put" else FakeTxStore()
    masks = masker if where == "put" else (lambda: (_ for _ in ()).throw(RuntimeError("masker broke")))
    f = TxFiller(
        FakeChatSource({CALL_A: RAW_A, CALL_B: RAW_B}),
        masks,
        require_ner=False,
        query_max_bytes=10**9,
        fill_max_chars=400_000,
        passage_chars=1200,
    )
    store = FakeStore([claim(1), claim(2)])
    make(store, FakeModel(ok_result(answer())), tx, filler=f).tick()
    assert [x["state"] for x in store.finished] == ["done", "done"]
    assert tx.fill_done_results and tx.fill_done_results[0]["failed"] is True
    assert tx.fill_done_results[0]["reason"] == "source"
    waiting = [d for p, d in store.heartbeats if p == "fetching" and d and d.get("waiting")]
    assert waiting == []  # the follow-up did not wait for an orphaned lease


def test_fill_timeout_setting_and_its_bounds() -> None:
    assert ChatSettings().tx_fill_timeout_s == 120.0
    assert load_chat_settings({"HUB_CHAT_TX_FILL_TIMEOUT_S": "20"}).tx_fill_timeout_s == 20.0
    for bad in ("19", "281"):
        with pytest.raises(ConfigError, match="HUB_CHAT_TX_FILL_TIMEOUT_S"):
            load_chat_settings({"HUB_CHAT_TX_FILL_TIMEOUT_S": bad})
    on = {
        "HUB_CHAT": "on",
        "HUB_CHAT_TX": "on",
        "HUB_CHAT_LEASE_S": "180",
        "HUB_CHAT_TX_FILL_TIMEOUT_S": "175",
    }
    with pytest.raises(ConfigError, match="under HUB_CHAT_LEASE_S"):
        load_chat_settings(on)


# ------------------------------------------------------------------ S2: a timed-out query is counted
class TimingOut(FakeBigQuery):
    def run(self, *a: Any, **k: Any) -> Any:
        raise QueryTimedOut("submitted, no result in time")


def test_a_query_that_timed_out_after_submission_counts_its_dry_run_once() -> None:
    clock = datetime(2026, 12, 9, 6, tzinfo=UTC)
    acct = DayAccount({"facts": 10 * GB, "transcripts": 4 * GB, "chat": 1 * GB}, clock=lambda: clock)
    r = BigQueryRunner(
        TimingOut(dry_bytes=GB // 4), "US", GB, 99 * GB, day_zone=IST, account=acct, kind="chat"
    )
    with pytest.raises(QueryTimedOut):
        r.query("transcript_text", "SELECT 1")
    assert acct.used("chat") == GB // 4 and acct.used("transcripts") == 0
    assert acct.room("chat") == GB - GB // 4  # the hold was turned into use, not left or doubled


class _Job:
    def __init__(self, raises: BaseException) -> None:
        self.raises = raises
        self.cancelled = 0
        self.total_bytes_processed = 5

    def result(self, **kw: Any) -> Any:
        assert kw["timeout"] == 7.0 and kw["job_retry"] is None
        raise self.raises

    def cancel(self, **kw: Any) -> bool:
        self.cancelled += 1
        return True


class _Client:
    def __init__(self, job: _Job) -> None:
        self.job = job
        self.kwargs: list[dict[str, Any]] = []

    def query(self, sql: str, **kw: Any) -> _Job:
        self.kwargs.append(kw)
        return self.job


def test_the_google_client_bounds_every_call_and_cancels_a_query_out_of_time() -> None:
    # the client library is an optional extra: without it there is no Google client to test
    pytest.importorskip("google.cloud.bigquery")
    job = _Job(concurrent.futures.TimeoutError())
    client = _Client(job)
    google = GoogleBigQueryClient(client, timeout_s=60.0)
    with pytest.raises(QueryTimedOut):
        google.run("SELECT 1", [], location="US", maximum_bytes_billed=GB, timeout_s=7.0)
    assert job.cancelled == 1
    assert client.kwargs[0]["timeout"] == 7.0 and client.kwargs[0]["job_retry"] is None
    assert google.dry_run("SELECT 1", [], location="US", timeout_s=3.0) == 5
    assert client.kwargs[1]["timeout"] == 3.0 and client.kwargs[1]["job_retry"] is None
    # any other error after the submission is raised as before (not counted as billed)
    other = _Job(ValueError("bad"))
    with pytest.raises(ValueError):
        GoogleBigQueryClient(_Client(other), 60.0).run(
            "SELECT 1", [], location="US", maximum_bytes_billed=GB, timeout_s=7.0
        )
    assert other.cancelled == 0


# ------------------------------------------------------------------ S3: the prune whatever the switches
@pytest.mark.parametrize(("chat", "tx"), [("off", "off"), ("on", "off"), ("on", "on")])
def test_the_transcript_prune_runs_whatever_the_switches_say(
    monkeypatch: pytest.MonkeyPatch, chat: str, tx: str
) -> None:
    from test_chat_service import BASE, service

    from hub_worker.chat.tx_store import DbTxStore

    s = service(
        {**BASE, "HUB_CHAT": chat, "HUB_CHAT_TX": tx, "HUB_MODEL_WEEKLY_MIN_LEFT_PCT": "33"},
        chat_model=FakeModel(ok_result(answer())),
    )
    from chat_fixtures import FakeConn

    monkeypatch.setattr(s, "connect", lambda: FakeConn())
    monkeypatch.setattr(s, "_prune_retention", lambda: {"access_log": 1})
    monkeypatch.setattr(s.chat_store, "reclaim", lambda conn: {})
    monkeypatch.setattr(s.chat_store, "prune", lambda conn, keep: {})
    calls: list[str] = []
    monkeypatch.setattr(
        DbTxStore, "prune", lambda self, conn, masker: calls.append(masker) or {"chat_tx_expired": 2}
    )
    out = s.prune()
    assert (
        calls == ["m1"] and out["chat_tx_prune"] == "ok" and out["chat_tx_pruned"] == {"chat_tx_expired": 2}
    )

    def absent(self: Any, conn: Any, masker: str) -> dict[str, Any]:
        raise pg_errors.UndefinedFunction("worker.prune_chat_tx")

    monkeypatch.setattr(DbTxStore, "prune", absent)
    out = s.prune()
    assert out["chat_tx_prune"] == "absent" and out["access_log"] == 1

    def broken(self: Any, conn: Any, masker: str) -> dict[str, Any]:
        raise pg_errors.QueryCanceled("timeout")

    monkeypatch.setattr(DbTxStore, "prune", broken)
    out = s.prune()
    assert out["chat_tx_prune"] == "failed" and out["access_log"] == 1


# ------------------------------------------------------------------ S5: the quote check
SENT = ["L I want to join but my wife says no", "approved line: Offer the part payment plan to the family."]


@pytest.mark.parametrize(
    "text",
    [
        "‘I will pay the full fee tomorrow’",
        "«I will pay the full fee»",
        "„I will pay the full fee“",
        '"I will pay\nthe full fee tomorrow"',
        'the 5" screen. He said "I will pay the full fee"',
        "‚I will pay the full fee‘",
    ],
)
def test_quote_bypasses_are_caught(text: str) -> None:
    assert quotes_check([text], SENT)[0] == "ungrounded_quote", text


@pytest.mark.parametrize(
    "text",
    [
        '"I want to join, but my wife says no"',
        '"I want to join — but my wife says no!"',
        "“I WANT to join but my wife says no.”",
        "They said 'I want to join but' that was all",
        "don't worry, it's the lead's choice",
        '"offer the part payment plan"',  # approved text that was sent
        '"Advanced Invented Career Program"',  # a program name
    ],
)
def test_harmless_quotes_pass(text: str) -> None:
    assert quotes_check([text], [*SENT, "Advanced Invented Career Program"])[0] is None, text


def test_an_ellipsis_splits_a_quote_and_short_pieces_are_only_counted() -> None:
    code, counts = quotes_check(['"I will pay … the full fee … by tomorrow"'], SENT)
    assert code is None and counts["loose_quotes"] == 3
    code, _ = quotes_check(['"I want to join … I will pay the full fee"'], SENT)
    assert code == "ungrounded_quote"  # every piece of 4 or more words must be found


def _tx_rendered() -> Any:
    store = FakeTxStore()
    store.stored[CALL_B] = stored_call(CALL_B, RAW_B)
    found = store.transcript(None, 1, "w", {})
    assert found is not None
    block = passages.build(found, "fee?", context(), budget=10_000, per_call=3, whole_max=12_000)
    return render(context(), "fee?", transcripts=block)


@pytest.mark.parametrize(
    "quoted",
    [
        "Send the fee plan",  # a promise of the record
        "wants to move to a new role",  # the story
        "Offer the part payment plan",  # a playbook line
        "Discussed the fee plan; lead asked",  # a call summary
    ],
)
def test_a_quote_of_any_sent_record_text_passes(quoted: str) -> None:
    raw = answer(answer=f'The record says "{quoted}".', citations=[{"ref": "T3.1", "why": "x"}])
    got = validate(raw, _tx_rendered(), items={"agent_message": 1}, masker=masker())
    assert got.ok, (quoted, got.code)


def test_a_program_name_in_quotes_is_not_a_made_up_quote() -> None:
    raw = answer(
        answer='They asked about the "Puzzle Bootcamp For Working People" plan.',
        citations=[{"ref": "T3.1", "why": "x"}],
    )
    got = validate(
        raw,
        _tx_rendered(),
        items={"agent_message": 1},
        masker=masker(),
        program_names=("Puzzle Bootcamp For Working People",),
    )
    # the quote check lets it through; the facts check still asks the record for the name
    assert got.checks["ungrounded_quote"] == 0 and got.code == "ungrounded_fact"


# ------------------------------------------------------------------ NITs
def test_a_stored_call_cannot_be_copied_with_another_body() -> None:
    c = stored_call(CALL_B, RAW_B)
    with pytest.raises(TypeError):
        dataclasses.replace(c, body="L raw unmasked text")


def test_a_picking_error_falls_back_to_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    tx = FakeTxStore(fill=False)
    tx.stored[CALL_B] = stored_call(CALL_B, RAW_B)

    def boom(*a: Any, **k: Any) -> Any:
        raise KeyError("unexpected")

    monkeypatch.setattr(passages, "build", boom)
    store = FakeStore([claim()])
    make(store, FakeModel(ok_result(answer())), tx).tick()
    done = one(store)
    assert done["state"] == "done" and done["run"]["prompt_version"] == "chat-v1"
    assert done["answer"]["transcripts"]["reason"] == "source"


def test_large_call_numbers_make_valid_refs() -> None:
    calls = [
        {
            "call_id": CALL_B,
            "call_no": 1234,
            "started_at": "2026-12-02T04:32:00+00:00",
            "duration_ms": 1,
            "connected": True,
        }
    ]
    tx = FakeTxStore(calls=calls)
    tx.stored[CALL_B] = stored_call(CALL_B, RAW_B)
    found = tx.transcript(None, 1, "w", {})
    assert found is not None
    block = passages.build(found, "fee?", context(), budget=10_000, per_call=3, whole_max=12_000)
    r = render(context(), "what did they say in T1234.1?", transcripts=block)
    assert "T1234.1" in r.refs
    assert "1234" not in r.hay  # a ref typed in the question never grounds a number


def test_the_run_record_always_fits() -> None:
    run = {
        "model": "m" * 400,
        "prompt_version": "v" * 300,
        **{f"extra_{i}": "x" * 50 for i in range(30)},
        "checks": {"group": "ok"},
    }
    assert jsonb_size_bound(_bounded(run)) <= RUN_MAX_BYTES
