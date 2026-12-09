"""The call transcripts' settings, prompt v2 and its fallback, the status row, /healthz, `--check`,
chat's own BigQuery allowance, the analysis hand-off and the text cache's peek. Invented data only;
no database, no BigQuery, no model."""

from __future__ import annotations

import shutil
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any

import pytest
from chat_fixtures import CALL_A, CALL_B, FakeStore
from fakes.fake_bigquery import FakeBigQuery
from psycopg import errors as pg_errors
from tx_fixtures import RAW_A, RAW_B, FakeTxStore, masked

import hub_worker.__main__ as cli
from hub_worker.analysis.rows import WriteSet
from hub_worker.analysis.types import CallOutcome, Outcome, PipelineResult
from hub_worker.chat.handoff import TxHandoff
from hub_worker.chat.prompt import PLACEHOLDERS_V2, SCHEMA, SCHEMA_V2, ChatPrompt
from hub_worker.chat.settings import ChatSettings, load_chat_settings
from hub_worker.chat.status import ChatStatus
from hub_worker.chat.transcripts import MASK_VERSION
from hub_worker.config import ConfigError, load_settings
from hub_worker.health import MonitorReading, evaluate
from hub_worker.private_content import CHAT_PROMPT_V2, PrivateContentError
from hub_worker.scheduler import WorkWindow
from hub_worker.sources.bq_day import DayAccount, DaySnapshot, describe, parse_detail
from hub_worker.sources.bq_runner import BigQueryRunner, TotalBytesCapExceeded
from hub_worker.sources.settings import CHAT_DAY_MAX_BYTES_DEFAULT, chat_day_max_bytes, load_day_limits
from hub_worker.sources.transcripts import TranscriptKey, TranscriptText
from hub_worker.text_fetch import TextFetcher
from hub_worker.workdays import IST

WORKER = Path(__file__).resolve().parents[1]
EXAMPLE = WORKER / "private.example"
ON = {"HUB_CHAT": "on", "HUB_MODEL_WEEKLY_MIN_LEFT_PCT": "33", "HUB_PRIVATE_DIR": str(EXAMPLE)}
TX_ON = {**ON, "HUB_CHAT_TX": "on"}
GB = 1_000_000_000


# ------------------------------------------------------------------ settings
def test_chat_tx_settings_defaults() -> None:
    c = ChatSettings()
    assert c.tx_on is False and c.tx_usable is False
    got = (
        c.tx_max_chars,
        c.tx_whole_max_chars,
        c.tx_record_give,
        c.tx_per_call,
        c.tx_passage_chars,
        c.tx_search_max_chars,
        c.tx_fill_max_calls,
        c.tx_fill_max_chars,
        c.tx_fetch_timeout_s,
        c.tx_query_max_bytes,
        c.tx_wait_s,
        c.group_timeout_s,
    )
    assert got == (10_000, 12_000, 3_000, 3, 1_200, 60_000, 40, 400_000, 60.0, 700_000_000, 90.0, 8.0)
    on = load_settings(TX_ON).chat
    assert on is not None and on.tx_usable and on.slots == 1  # one chat slot (no change of HUB_CHAT_SLOTS)
    assert on.tx_plan_opts(MASK_VERSION) == {"fill_max_calls": 40, "masker": MASK_VERSION}


@pytest.mark.parametrize(
    ("env", "needle"),
    [
        ({"HUB_CHAT_TX": "maybe"}, "HUB_CHAT_TX"),
        ({"HUB_CHAT_TX_MAX_CHARS": "1999"}, "HUB_CHAT_TX_MAX_CHARS"),
        ({"HUB_CHAT_TX_MAX_CHARS": "24001"}, "HUB_CHAT_TX_MAX_CHARS"),
        ({"HUB_CHAT_TX_WHOLE_MAX_CHARS": "40001"}, "HUB_CHAT_TX_WHOLE_MAX_CHARS"),
        ({"HUB_CHAT_TX_RECORD_GIVE": "8001"}, "HUB_CHAT_TX_RECORD_GIVE"),
        ({"HUB_CHAT_TX_PER_CALL": "0"}, "HUB_CHAT_TX_PER_CALL"),
        ({"HUB_CHAT_TX_PASSAGE_CHARS": "599"}, "HUB_CHAT_TX_PASSAGE_CHARS"),
        ({"HUB_CHAT_TX_SEARCH_MAX_CHARS": "9999"}, "HUB_CHAT_TX_SEARCH_MAX_CHARS"),
        ({"HUB_CHAT_TX_FILL_MAX_CALLS": "101"}, "HUB_CHAT_TX_FILL_MAX_CALLS"),
        ({"HUB_CHAT_TX_FILL_MAX_CHARS": "49999"}, "HUB_CHAT_TX_FILL_MAX_CHARS"),
        ({"HUB_CHAT_TX_FETCH_TIMEOUT_S": "121"}, "HUB_CHAT_TX_FETCH_TIMEOUT_S"),
        ({"HUB_CHAT_TX_QUERY_MAX_BYTES": "9999999"}, "HUB_CHAT_TX_QUERY_MAX_BYTES"),
        ({"HUB_CHAT_TX_WAIT_S": "151"}, "HUB_CHAT_TX_WAIT_S"),
        ({"HUB_CHAT_GROUP_TIMEOUT_S": "16"}, "HUB_CHAT_GROUP_TIMEOUT_S"),
        ({"HUB_CHAT_GROUP_TIMEOUT_S": "0.5"}, "HUB_CHAT_GROUP_TIMEOUT_S"),
    ],
)
def test_chat_tx_settings_bounds(env: dict[str, str], needle: str) -> None:
    with pytest.raises(ConfigError, match=needle):
        load_chat_settings(env)  # checked even while chat is off


def test_chat_day_allowance_setting() -> None:
    assert chat_day_max_bytes({}) == CHAT_DAY_MAX_BYTES_DEFAULT == 1_500_000_000
    assert chat_day_max_bytes({"HUB_BQ_CHAT_DAY_MAX_BYTES": "0"}) == 0  # no fills
    with pytest.raises(ConfigError, match="HUB_BQ_CHAT_DAY_MAX_BYTES"):
        chat_day_max_bytes({"HUB_BQ_CHAT_DAY_MAX_BYTES": "20000000001"})
    assert set(load_day_limits({})) == {"facts", "transcripts"}  # the two allowances as before


# ------------------------------------------------------------------ prompt v2 and its fallback
def test_prompt_v2_loader_and_v1_fallback(tmp_path: Path) -> None:
    v2 = ChatPrompt.load_v2(EXAMPLE)
    assert v2.version == "chat-v2" and v2.transcripts and v2.placeholders == PLACEHOLDERS_V2
    assert v2.schema == SCHEMA_V2 and ChatPrompt.load(EXAMPLE).schema == SCHEMA  # v1 unchanged
    filled = v2.fill({p: f"<{p}>" for p in PLACEHOLDERS_V2 if p != "SCHEMA"})
    assert filled.index("<PLAYBOOK>") < filled.index("<TRANSCRIPTS>") < filled.index("<TURNS>")
    text = (EXAMPLE / CHAT_PROMPT_V2).read_text(encoding="utf-8")
    with pytest.raises(PrivateContentError, match="TRANSCRIPTS"):
        ChatPrompt.parse(text.replace("{{TRANSCRIPTS}}", ""), PLACEHOLDERS_V2, CHAT_PROMPT_V2)
    moved = text.replace("{{TRANSCRIPTS}}\n", "").replace("{{QUESTION}}", "{{QUESTION}}\n{{TRANSCRIPTS}}")
    with pytest.raises(PrivateContentError, match="after"):
        ChatPrompt.parse(moved, PLACEHOLDERS_V2, CHAT_PROMPT_V2)
    # v2 missing: never a refusal to start; chat stays usable on v1 and says why
    shutil.copytree(EXAMPLE, tmp_path / "p")
    (tmp_path / "p" / CHAT_PROMPT_V2).unlink()
    c = load_settings({**TX_ON, "HUB_PRIVATE_DIR": str(tmp_path / "p")}).chat
    assert c is not None and c.usable and not c.tx_usable and c.tx_problem and CHAT_PROMPT_V2 in c.tx_problem
    # HUB_CHAT_TX off: no v2 needed
    off = load_settings({**ON, "HUB_PRIVATE_DIR": str(tmp_path / "p")}).chat
    assert off is not None and off.tx_problem is None


def test_status_row_says_whether_transcripts_are_on() -> None:
    window = WorkWindow(dtime(8, 0), dtime(22, 0))
    off = ChatStatus(ChatSettings(on=True), window, FakeStore()).compute(hold=None, paused_until=None)
    assert "tx_on" not in off and "tx_problem" not in off  # HUB_CHAT_TX off: as before
    on = ChatStatus(ChatSettings(on=True, tx_on=True), window, FakeStore())
    assert on.compute(hold=None, paused_until=None)["tx_on"] is True
    on.tx_absent = True
    absent = on.compute(hold=None, paused_until=None)
    assert (absent["tx_on"], absent["tx_problem"]) == (False, "absent")
    bad = ChatStatus(ChatSettings(on=True, tx_on=True, tx_problem="x"), window, FakeStore())
    got = bad.compute(hold=None, paused_until=None)
    assert got["tx_on"] is False and got["tx_problem"] == "prompt_v2"


# ------------------------------------------------------------------ /healthz and --check
def _reading(**over: Any) -> MonitorReading:
    base: dict[str, Any] = dict(
        read_at=1000.0,
        in_window=True,
        facts_configured=True,
        facts_age_s=600.0,
        waiting_jobs=0,
        oldest_wait_s=None,
        model_paused=False,
        model_paused_until=None,
        model_health_status="ok",
        model_health_age_s=60.0,
    )
    base.update(over)
    return MonitorReading(**base)


def test_healthz_prompt_v2_invalid_and_chat_bq_spent() -> None:
    beats = {"chat": 1000.0}
    both = _reading(chat_on=True, chat_prompt_invalid=True, chat_ran_today=3, chat_failed_today=0)
    code, body = evaluate(beats, 1010.0, 120.0, lambda: both)
    assert code == 200 and body["warnings"] == ["chat_prompt_invalid"] and body["chat_ran_today"] == 3
    snap = DaySnapshot(
        date(2026, 12, 9),
        {"facts": 0, "transcripts": 0, "chat": 2 * GB},
        {"facts": 10 * GB, "transcripts": 4 * GB, "chat": 2 * GB},
        {"facts": False, "transcripts": False, "chat": True},
    )
    code, body = evaluate(beats, 1010.0, 120.0, lambda: _reading(), bq_day=lambda: snap)
    assert code == 200 and body["warnings"] == [] and body["info"] == ["chat_bq_spent"]  # not a warning
    assert body["bq_chat_used_gb"] == 2.0 and body["bq_chat_limit_gb"] == 2.0
    plain = DaySnapshot(
        date(2026, 12, 9),
        {"facts": 0, "transcripts": 0},
        {"facts": 10 * GB, "transcripts": 4 * GB},
        {"facts": False, "transcripts": False},
    )
    body = evaluate(beats, 1010.0, 120.0, lambda: _reading(), bq_day=lambda: plain)[1]
    assert not any("chat" in k for k in body) and body["info"] == []


def test_check_prints_transcripts_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hub_worker.db.settings import load_db_settings
    from hub_worker.service import Sources
    from hub_worker.sources.memory import InMemoryTranscriptSource

    db = load_db_settings({"HUB_DATABASE_URL": "postgresql://hub_worker@127.0.0.1:1/none"})
    sources = Sources(transcripts=InMemoryTranscriptSource())
    assert cli.describe_chat_transcripts(load_settings(ON), db, sources) == (
        "chat transcripts: off (HUB_CHAT_TX)",
        True,
    )

    class Stats:
        def stats(self, conn: Any) -> dict[str, Any]:
            return {"calls": 0, "cap_mb": 12}

    class Conn:
        def __enter__(self) -> Conn:
            return self

        def __exit__(self, *a: object) -> None:
            return None

    monkeypatch.setattr(cli, "connect_from", lambda db: Conn())
    monkeypatch.setattr("hub_worker.chat.tx_store.DbTxStore", Stats)
    account = DayAccount({"facts": 10 * GB, "transcripts": 4 * GB, "chat": 1_500_000_000})
    line, ok = cli.describe_chat_transcripts(
        load_settings(TX_ON), db, Sources(InMemoryTranscriptSource(), bq_day=account)
    )
    assert ok and line == (
        "chat transcripts: on, prompt chat-v2 found, store 0 calls of 12 MB cap, "
        "chat BigQuery 0.000 GB of 1.500 GB"
    )
    shutil.copytree(EXAMPLE, tmp_path / "p")
    (tmp_path / "p" / CHAT_PROMPT_V2).unlink()
    broken = load_settings({**TX_ON, "HUB_PRIVATE_DIR": str(tmp_path / "p")})
    line, ok = cli.describe_chat_transcripts(broken, db, sources)
    assert not ok and "NOT USED" in line


def test_check_exits_non_zero_without_prompt_v2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from hub_worker.service import Sources
    from hub_worker.sources.memory import InMemoryTranscriptSource

    shutil.copytree(EXAMPLE, tmp_path / "p")
    (tmp_path / "p" / CHAT_PROMPT_V2).unlink()
    env = {
        **TX_ON,
        "HUB_PRIVATE_DIR": str(tmp_path / "p"),
        "HUB_LOG_SALT": "a-test-salt-of-enough-length",
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": "postgresql://hub_worker@127.0.0.1:1/none",
    }
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr(cli, "check_database", lambda db: None)
    monkeypatch.setattr(cli, "describe_model_limit", lambda settings, db: "model: stub")
    code = cli.main(
        ["--check"], env, sources_factory=lambda s, e: Sources(transcripts=InMemoryTranscriptSource())
    )
    out = capsys.readouterr()
    assert code == 2 and "chat transcripts: on but NOT USED" in out.out and "prompt v2" in out.err


# ------------------------------------------------------------------ chat's own BigQuery allowance
class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


MORNING = datetime(2026, 12, 9, 4, 0, tzinfo=UTC)


def runner(fake: FakeBigQuery, acct: DayAccount, kind: str) -> BigQueryRunner:
    return BigQueryRunner(fake, "US", 2 * GB, 999 * GB, day_zone=IST, account=acct, kind=kind)


def test_chat_allowance_separate() -> None:
    acct = DayAccount({"facts": 10 * GB, "transcripts": 4 * GB, "chat": 1 * GB}, clock=Clock(MORNING))
    chat = runner(FakeBigQuery(dry_bytes=GB // 2), acct, "chat")
    text = runner(FakeBigQuery(dry_bytes=GB // 4), acct, "transcripts")
    chat.query("transcript_text", "SELECT 1")
    assert acct.used("chat") == GB // 2 and acct.used("transcripts") == 0  # counted only as chat
    with pytest.raises(TotalBytesCapExceeded):
        runner(FakeBigQuery(dry_bytes=GB), acct, "chat").query("transcript_text", "SELECT 1")
    snap = acct.snapshot()
    assert snap.spent["chat"] and not snap.spent["transcripts"]
    # a chat refusal never stops the analysis' text fetches, which keep their poll reserve
    text.query("transcript_text", "SELECT 1", keep=GB // 2)
    assert acct.used("transcripts") == GB // 4 and acct.room("transcripts", keep=GB // 2) > 0
    detail = snap.detail()
    assert detail["chat"]["spent"] is True and detail["transcripts"]["spent"] is False
    assert "chat 0.500 GB of 1.000 GB (HUB_BQ_CHAT_DAY_MAX_BYTES) SPENT" in describe(snap)
    # an older stored row without the chat block reads as 0 used
    old = parse_detail({"day": "2026-12-09", "facts": {"used_bytes": 1}, "transcripts": {"used_bytes": 2}})
    assert old is not None and "chat" not in old.used
    fresh = DayAccount({"facts": 10 * GB, "transcripts": 4 * GB, "chat": 1 * GB}, clock=Clock(MORNING))
    fresh.store = type("S", (), {"load": staticmethod(lambda: old), "save": staticmethod(lambda s: None)})()
    assert fresh.load() and fresh.used("chat") == 0 and fresh.used("transcripts") == 2
    # an account without chat is exactly as before
    plain = DayAccount({"facts": 10 * GB, "transcripts": 4 * GB}, clock=Clock(MORNING))
    assert plain.kinds == ("facts", "transcripts") and set(plain.snapshot().detail()) == {
        "day",
        "zone",
        "facts",
        "transcripts",
    }


def test_a_zero_chat_allowance_allows_no_read() -> None:
    acct = DayAccount({"facts": 10 * GB, "transcripts": 4 * GB, "chat": 0}, clock=Clock(MORNING))
    fake = FakeBigQuery(dry_bytes=1)
    with pytest.raises(TotalBytesCapExceeded):
        runner(fake, acct, "chat").query("transcript_text", "SELECT 1")
    assert fake.runs() == []  # refused before any dry run or query
    with pytest.raises(ValueError):
        DayAccount({"facts": 10 * GB, "transcripts": 0})  # the two base allowances stay positive


# ------------------------------------------------------------------ the hand-off and the cache
def _result(*call_ids: str) -> PipelineResult:
    texts = {CALL_A: RAW_A, CALL_B: RAW_B}
    outcomes = tuple(CallOutcome(c, f"tr-{c[-2:]}", Outcome.READY, "ok") for c in call_ids)
    return PipelineResult("L100", outcomes, WriteSet("L100"), masked={c: masked(texts[c]) for c in call_ids})


def test_handoff_stores_wanted_calls_only() -> None:
    tx = FakeTxStore()
    TxHandoff(tx, require_ner=False, passage_chars=1200)(None, _result(CALL_A, CALL_B))
    assert [k["masker"] for k in tx.wants[0]] == [MASK_VERSION, MASK_VERSION]
    assert set(tx.stored) == {CALL_A, CALL_B} and tx.stored[CALL_B].transcript_id == "tr-02"
    nothing = FakeTxStore(want=False)
    TxHandoff(nothing, require_ner=False, passage_chars=1200)(None, _result(CALL_A))
    assert nothing.handoff_puts == []  # one round trip when nothing is wanted
    assert "manual testing" not in repr(_result(CALL_B))  # the masked text is not in the repr


def test_handoff_switches_off_on_an_old_database() -> None:
    class Old(FakeTxStore):
        def handoff_want(self, conn: Any, keys: Any) -> list[str]:
            self.wants.append(keys)
            raise pg_errors.UndefinedFunction("worker.chat_tx_handoff_want")

    old = Old()
    h = TxHandoff(old, require_ner=False, passage_chars=1200)
    h(None, _result(CALL_A))
    h(None, _result(CALL_A))
    assert h.off and len(old.wants) == 1  # one try, then off until restart


def test_peek_copies_cached_texts_and_keeps_them() -> None:
    now = datetime(2026, 12, 9, tzinfo=UTC)
    f = TextFetcher(source=None, clock=lambda: now)  # type: ignore[arg-type]
    key = TranscriptKey(CALL_A, "tr-1", "990000111222", now - timedelta(days=1))
    from hub_worker.text_fetch import _Entry

    f._cache[(CALL_A, "tr-1", "990000111222")] = _Entry(
        TranscriptText(CALL_A, "tr-1", "990000111222", "text"), now
    )
    got = f.peek([key, TranscriptKey(CALL_B, "tr-2", "990000111222", now)])
    assert list(got) == [(CALL_A, "tr-1")] and got[(CALL_A, "tr-1")].text == "text"
    assert f.cached_keys() == [(CALL_A, "tr-1", "990000111222")] and f.counts.hits == 0  # nothing taken out


def test_the_pipeline_result_holds_the_masked_text_of_calls_that_passed_the_gate(example_dir: Path) -> None:
    from pipeline_fixtures import LEAD, StubRunner, call, make_deps

    from hub_worker.analysis.pipeline import analyse_batch
    from hub_worker.analysis.types import LeadState
    from hub_worker.masking import is_issued

    res = analyse_batch(
        [call("callA"), call("callB", text="   ")], LeadState(LEAD), make_deps(example_dir, StubRunner())
    )
    assert list(res.masked) == ["callA"] and is_issued(res.masked["callA"])
    assert res.outcome_of("callB").outcome is Outcome.NO_TRANSCRIPT
