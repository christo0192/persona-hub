"""Load this lead, the worker side without a database (sync.lead_load): when a tick reads nothing,
that an erased, stored or not-held id is never read, that no calls are read when no asker may open
the lead, one pair of reads for a whole batch, a read error that fails the whole claim alike, the
settings, the sweep check, the `lookup` allowance of the day account and the /healthz conditions.
A scripted connection and a fake source; every id and figure is invented."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from datetime import time as dtime
from typing import Any

import pytest
from fakes.fake_bigquery import FakeBigQuery
from psycopg.pq import TransactionStatus

from hub_worker.config import ConfigError, load_settings
from hub_worker.health import MonitorReading, lead_load_conditions
from hub_worker.retention.settings import RetentionSettings
from hub_worker.scheduler import LOOP_NAMES, default_loops
from hub_worker.sources.bq_day import DayAccount
from hub_worker.sources.bq_runner import BigQueryRunner, TotalBytesCapExceeded
from hub_worker.sources.facts import CallRow, LeadRow
from hub_worker.sync import facts as facts_sync
from hub_worker.sync.lead_load import READ_PAIR_BYTES, LeadLoader
from hub_worker.sync.settings import (
    FactsSettings,
    LeadLoadSettings,
    PollerSettings,
    lead_load_sweep_problem,
    load_lead_load_settings,
    load_poller_settings,
)
from hub_worker.workdays import IST

GB = 1_000_000_000
NOW = datetime(2026, 12, 2, 6, 30, tzinfo=UTC)  # 12:00 IST
A, B, C = "8100000001", "8100000002", "8100000003"


class Cursor:
    def __init__(self, rows: list[tuple]) -> None:
        self.rows = rows

    def fetchone(self) -> tuple | None:
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[tuple]:
        return self.rows


class Info:
    transaction_status = TransactionStatus.IDLE


class Conn:
    """Answers the statements a tick sends, by the function they call; records every call."""

    autocommit = True
    info = Info()

    def __init__(self, *, claim: list[tuple] = (), scope: dict[str, int] | None = None,
                 counts: dict[str, Any] | None = None, lost: set[str | None] = frozenset(),
                 marked: int = 1, erased: bool = False, declined: int = 0) -> None:  # fmt: skip
        self.claim = list(claim)
        self.scope = scope or {}
        self.counts = {"loaded": 0, "queued": 1, **(counts or {})}
        self.lost = set(lost)  # leads (None: the whole claim) a reclaim took back
        self.marked = marked
        self.erased = erased
        self.declined = declined
        self.calls: list[tuple[str, list]] = []

    def __enter__(self) -> Conn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    @contextmanager
    def transaction(self):
        yield self

    def execute(self, sql: str, params: Any = None) -> Cursor:
        params = list(params or [])
        for name in ("lead_load_reclaim", "lead_load_counts", "lead_load_claim", "lead_load_scope",
                     "lead_load_finish", "lead_load_fail", "lead_load_mark_loaded", "restore_record",
                     "sync_state", "lead_load_extend", "lead_load_decline",
                     "erasure_suppression"):  # fmt: skip
            if name in sql:
                self.calls.append((name, params))
                break
        if "lead_load_reclaim" in sql:
            return Cursor([({"requeued": 0, "failed": 0, "expired": 0},)])
        if "lead_load_counts" in sql:
            return Cursor([(self.counts,)])
        if "lead_load_claim" in sql:
            return Cursor(self.claim)
        if "lead_load_scope" in sql:
            return Cursor([(self.scope.get(params[1], 0),)])
        if "restore_record" in sql:
            return Cursor([])
        if "lead_load_extend" in sql:
            return Cursor([(0 if params[1] in self.lost else 1,)])
        if "lead_load_decline" in sql:
            return Cursor([(self.declined,)])
        if "lead_load_mark_loaded" in sql:
            return Cursor([(self.marked,)])
        if "erasure_suppression" in sql:
            return Cursor([(1,)] if self.erased else [])
        if "select now()" in sql:
            return Cursor([(NOW,)])
        return Cursor([(1,)])

    def named(self, name: str) -> list[list]:
        return [p for n, p in self.calls if n == name]


class Source:
    """The lookups: the leads it knows, and an error to raise on a read."""

    def __init__(self, known: set[str], *, fail_leads: bool = False, fail_calls: bool = False) -> None:
        self.known = known
        self.fail_leads = fail_leads
        self.fail_calls = fail_calls
        self.reads: list[tuple[str, list[str]]] = []

    def lookup_leads(self, ids: list[str]) -> list[LeadRow]:
        self.reads.append(("leads", list(ids)))
        if self.fail_leads:
            raise RuntimeError("invented read error")
        return [LeadRow(lead_id=i, owner_name="Invented Owner") for i in ids if i in self.known]

    def lookup_calls(self, ids: list[str]) -> list[CallRow]:
        self.reads.append(("calls", list(ids)))
        if self.fail_calls:
            raise RuntimeError("invented read error")
        return [CallRow(call_id=f"C{i}", lead_id=i, started_at=NOW) for i in ids]


class Room:
    """A day account stand-in: the lookup allowance's room."""

    def __init__(self, room: int) -> None:
        self._room = room

    def room(self, kind: str, *, keep: int = 0) -> int:
        assert kind == "lookup"
        return self._room

    def used(self, kind: str) -> int:
        return 0

    def limit(self, kind: str) -> int:
        return 25 * GB

    def snapshot(self) -> Any:
        return type("Snap", (), {"stopped": False})()


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """store_one_lead and lead_owner stubbed: the leads stored, in order."""
    out: list[str] = []

    def store(conn, row, calls, dials, status_map, settings, now, report):
        out.append(row.lead_id)
        return True

    monkeypatch.setattr(facts_sync, "store_one_lead", store)
    monkeypatch.setattr(facts_sync, "lead_owner", lambda conn, row, status_map: (11, 12))
    return out


def loader(conn: Conn, source: Source, *, room: int = 25 * GB, **settings: Any) -> LeadLoader:
    return LeadLoader(
        lambda: conn, source, LeadLoadSettings(on=True, **settings), FactsSettings(), None,  # type: ignore[arg-type]
        worker_id="test-worker", work_start=dtime(8), work_stop=dtime(22), account=Room(room),
    )  # fmt: skip


def group(lead: str | None, *, erased: bool = False, stored: bool = False, retired: bool = True) -> tuple:
    return (lead, 1, erased, stored, retired if lead else False)


def test_no_claim_while_the_lookup_allowance_cannot_hold_a_pair_of_reads(stored) -> None:
    conn = Conn(claim=[group(A)])
    got = loader(conn, Source({A}), room=READ_PAIR_BYTES - 1).tick()
    assert got.outcome == "limit" and not conn.named("lead_load_claim")
    detail = conn.named("sync_state")[0][3].obj
    assert detail["limit"] is True and detail["on"] is True


def test_no_claim_once_the_days_loads_are_done_or_nothing_is_queued(stored) -> None:
    conn = Conn(claim=[group(A)], counts={"loaded": 40})
    assert loader(conn, Source({A})).tick().outcome == "limit" and not conn.named("lead_load_claim")
    conn = Conn(claim=[group(A)], counts={"queued": 0})
    assert loader(conn, Source({A})).tick().outcome == "idle" and not conn.named("lead_load_claim")


def test_ids_that_need_no_read_are_never_read(stored) -> None:
    conn = Conn(claim=[group(A, erased=True), group(B, stored=True), group(C, retired=False), group(None)],
                scope={B: 1})  # fmt: skip
    source = Source({A, B, C})
    got = loader(conn, source).tick()
    assert source.reads == [] and stored == []
    assert [p[1] for p in conn.named("lead_load_scope")] == [B]  # the stored row decides
    finished = {p[1]: p[2] for p in conn.named("lead_load_finish")}
    assert finished == {A: "erased", B: "out_of_scope", C: "not_held", None: "not_held"}
    assert got.reads == 0 and got.loaded == 0


def test_no_calls_read_when_no_asker_may_open_the_lead(stored) -> None:
    conn = Conn(claim=[group(A), group(B)], scope={A: 0})
    source = Source({A})
    loader(conn, source).tick()
    assert source.reads == [("leads", [A, B])]
    assert {p[1]: p[2] for p in conn.named("lead_load_finish")} == {A: "out_of_scope", B: "not_in_source"}
    assert stored == []


def test_one_pair_of_reads_serves_the_whole_batch(stored) -> None:
    conn = Conn(claim=[group(A), group(B), group(C), group(None)], scope={A: 1, B: 2, C: 1})
    source = Source({A, B, C})
    got = loader(conn, source).tick()
    assert source.reads == [("leads", [A, B, C]), ("calls", [A, B, C])]
    assert stored == [A, B, C] and got.loaded == 3
    assert [p[1] for p in conn.named("lead_load_mark_loaded")] == [A, B, C]
    # each loaded lead is finished with its analysis (never analysed here: none)
    assert {p[1]: p[3] for p in conn.named("lead_load_finish") if p[1]} == {A: "none", B: "none", C: "none"}


def test_negatives_are_answered_only_after_the_reads(stored) -> None:
    conn = Conn(claim=[group(None), group(A)], scope={A: 0})
    loader(conn, Source({A})).tick()
    names = [n for n, _ in conn.calls]
    assert names.index("lead_load_finish") > names.index("lead_load_scope")


@pytest.mark.parametrize("which", ["leads", "calls"])
def test_a_read_error_fails_every_request_of_the_claim_alike(stored, which: str) -> None:
    conn = Conn(claim=[group(None), group(A, stored=True), group(B)], scope={A: 0, B: 1})
    source = Source({B}, fail_leads=which == "leads", fail_calls=which == "calls")
    got = loader(conn, source).tick()
    assert not conn.named("lead_load_finish") and stored == []
    fails = conn.named("lead_load_fail")
    assert {p[1] for p in fails} == {None, A, B}
    assert all(p[2:] == ["read_error", True, True] for p in fails)
    assert got.failed == 3


def test_a_write_error_fails_that_lead_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(facts_sync, "lead_owner", lambda conn, row, status_map: (11, 12))

    def store(conn, row, *rest):
        if row.lead_id == A:
            raise ValueError("invented write error")
        return True

    monkeypatch.setattr(facts_sync, "store_one_lead", store)
    conn = Conn(claim=[group(A), group(B)], scope={A: 1, B: 1})
    got = loader(conn, Source({A, B})).tick()
    assert conn.named("lead_load_fail") == [["test-worker", A, "write_error", True, False]]
    assert [p[1] for p in conn.named("lead_load_finish")] == [B] and got.loaded == 1


def test_out_of_scope_co_askers_are_answered_before_any_store(stored) -> None:
    conn = Conn(claim=[group(A), group(None)], scope={A: 1}, declined=1)
    loader(conn, Source({A})).tick()
    names = [n for n, _ in conn.calls]
    assert conn.named("lead_load_decline") == [["test-worker", A, "out_of_scope"]]
    assert names.index("lead_load_decline") < names.index("lead_load_mark_loaded")
    assert stored == [A]


def test_a_lead_whose_requests_a_reclaim_took_back_is_not_stored(stored) -> None:
    conn = Conn(claim=[group(A), group(B)], scope={A: 1, B: 1}, lost={A})
    got = loader(conn, Source({A, B})).tick()
    assert stored == [B] and got.lost == 1 and got.loaded == 1
    assert [p[1] for p in conn.named("lead_load_finish")] == [B]


def test_no_calls_are_read_when_the_whole_claim_was_taken_back(stored) -> None:
    conn = Conn(claim=[group(A)], scope={A: 1}, lost={None})
    source = Source({A})
    loader(conn, source).tick()
    assert source.reads == [("leads", [A])] and stored == [] and not conn.named("lead_load_finish")


def test_the_store_rolls_back_when_no_request_is_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(facts_sync, "lead_owner", lambda conn, row, status_map: (11, 12))
    monkeypatch.setattr(facts_sync, "store_one_lead", lambda *a: True)
    conn = Conn(claim=[group(A)], scope={A: 1}, marked=0)
    got = loader(conn, Source({A})).tick()
    assert got.lost == 1 and got.loaded == 0
    assert not conn.named("lead_load_finish") and not conn.named("lead_load_fail")


def test_an_erasure_seen_last_rolls_the_store_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(facts_sync, "lead_owner", lambda conn, row, status_map: (11, 12))
    monkeypatch.setattr(facts_sync, "store_one_lead", lambda *a: True)
    conn = Conn(claim=[group(A)], scope={A: 1}, erased=True)
    got = loader(conn, Source({A})).tick()
    assert got.loaded == 0 and conn.named("lead_load_finish") == [["test-worker", A, "erased", None]]


def test_the_restore_beats(stored, monkeypatch: pytest.MonkeyPatch) -> None:
    beats: list[str] = []
    conn = Conn(claim=[group(A)], scope={A: 1})
    ld = loader(conn, Source({A}))
    monkeypatch.setattr(ld, "_restore_now", lambda c, lead: beats.append("restore") or "none")
    ld.tick(lambda: beats.append("beat"))
    i = beats.index("restore")
    assert "beat" in beats[:i] and "beat" in beats[i:]


def test_publish_off_once() -> None:
    conn = Conn()
    ld = loader(conn, Source(set()))
    ld.publish_off()
    ld.publish_off()
    assert [p[3].obj for p in conn.named("sync_state")] == [{"on": False}]


def test_the_status_detail() -> None:
    detail = loader(Conn(), Source(set()), day_max=7, user_day_max=3).detail(NOW, limit=False)
    assert detail["work_start"] == "08:00" and detail["work_stop"] == "22:00"
    assert (detail["day_max"], detail["user_day_max"], detail["queue_max"]) == (7, 3, 50)
    assert detail["limit_day"] == NOW.astimezone(IST).date().isoformat() == "2026-12-02"
    assert detail["lookup_limit"] == 25 * GB


# ------------------------------------------------------------------ settings and the sweep check


def test_settings_defaults_and_bounds() -> None:
    s = load_lead_load_settings({})
    assert s == LeadLoadSettings() and not s.on
    s = load_lead_load_settings({"HUB_LEAD_LOAD": "on", "HUB_LEAD_LOAD_RELEASE_S": "120"})
    assert s.on and s.release_s == 120 and s.batch == 25 and s.day_max == 40 and s.keep_days == 14
    for env in ({"HUB_LEAD_LOAD": "yes"}, {"HUB_LEAD_LOAD_BATCH": "51"}, {"HUB_LEAD_LOAD_RELEASE_S": "29"},
                {"HUB_LEAD_LOAD_EVERY_S": "5"}, {"HUB_LEAD_LOAD_USER_DAY_MAX": "0"}):  # fmt: skip
        with pytest.raises(ConfigError):
            load_lead_load_settings(env)


def test_the_sweep_check_warns_and_never_stops() -> None:
    assert lead_load_sweep_problem(RetentionSettings(), PollerSettings()) is None  # 60 + 7 > 60
    wide = load_poller_settings({"HUB_SWEEP_DAYS": "75"})
    problem = lead_load_sweep_problem(RetentionSettings(), wide)
    assert problem is not None and "HUB_SWEEP_DAYS (75)" in problem


def test_the_loop_runs_at_its_setting() -> None:
    loops = {lp.name: lp for lp in default_loops(load_settings({}), lead_load_every_s=45.0)}
    assert "lead_load" in LOOP_NAMES and loops["lead_load"].every_s == 45.0 and loops["lead_load"].in_window


# ------------------------------------------------------------------ the lookup allowance


def test_the_lookup_allowance_never_touches_the_facts_bytes() -> None:
    acct = DayAccount({"facts": 10 * GB, "transcripts": 4 * GB, "lookup": 3 * GB}, clock=lambda: NOW)
    lookup = BigQueryRunner(FakeBigQuery(dry_bytes=2 * GB), "US", 5 * GB, 3 * GB, day_zone=IST, account=acct,
                            kind="lookup")  # fmt: skip
    lookup.query("lookup_leads", "SELECT 1")
    assert acct.used("lookup") == 2 * GB and acct.used("facts") == 0 and acct.used("transcripts") == 0
    assert acct.room("lookup") == GB < READ_PAIR_BYTES
    with pytest.raises(TotalBytesCapExceeded):
        lookup.query("lookup_calls", "SELECT 1")
    assert acct.used("facts") == 0 and acct.room("facts") == 10 * GB
    assert not acct.snapshot().spent["facts"]


# ------------------------------------------------------------------ /healthz


def reading(**kw: Any) -> MonitorReading:
    base = dict(read_at=0.0, in_window=True, facts_configured=True, facts_age_s=0.0, waiting_jobs=0,
                oldest_wait_s=None, model_paused=False, model_paused_until=None, model_health_status="ok",
                model_health_age_s=0.0)  # fmt: skip
    return MonitorReading(**{**base, **kw})


def test_health_conditions() -> None:
    assert lead_load_conditions(reading()) == ([], {})  # off: nothing at all
    warnings, body = lead_load_conditions(reading(
        lead_load_on=True, lead_load_failed_today=3, lead_load_loaded_today=2, lead_load_probe_max=8,
        lead_load_oldest_queued_s=1801, lead_load_sweep_overlap=True))  # fmt: skip
    assert warnings == [
        "lead_load_failing", "lead_load_probe", "lead_load_queue_old", "lead_load_sweep_overlap",
    ]  # fmt: skip
    assert body["lead_load_probe_max"] == 8
    warnings, _ = lead_load_conditions(reading(
        lead_load_on=True, lead_load_failed_today=3, lead_load_loaded_today=4, lead_load_probe_max=7,
        lead_load_oldest_queued_s=4000, in_window=False))  # fmt: skip
    assert warnings == []
