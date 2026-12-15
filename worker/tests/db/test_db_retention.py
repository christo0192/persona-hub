"""Keeping only working leads, in the database: the rule's SQL copy against the Python one, the
candidates and each reason a lead stays, the batch delete (locks, re-check, refused analysed
leads, the hold flag), the India-id prune, the cascade indexes, and the nightly step in its three
modes. As role hub_worker; every id and value is invented."""

from __future__ import annotations

from pathlib import Path

import psycopg
import pytest
from psycopg import errors
from psycopg.types.json import Jsonb
from test_retention_rule import CASES

from hub_worker.db import connect
from hub_worker.db.connection import transaction
from hub_worker.retention.rule import is_working
from hub_worker.retention.settings import RetentionSettings
from hub_worker.retention.step import run_retention

OPTS = {"months": 2, "quiet": 60, "grace": 7, "keep_enrolled": True}
USER = "00000000-0000-0000-0000-00000000000c"


@pytest.fixture(autouse=True)
def no_hold(su):
    su.execute("update private.app_flag set value = 'false' where name = 'retention_hold'")
    yield
    su.execute("update private.app_flag set value = 'false' where name = 'retention_hold'")


def add_lead(
    su,
    lead_id: str,
    entry_days_ago: int | None = 400,
    *,
    attempt_days_ago: int | None = None,
    enrolled: bool = False,
    india: bool = False,
) -> None:
    """A lead entered `entry_days_ago` IST days ago (None: unknown), last dialled
    `attempt_days_ago` days ago (None: never)."""
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage, entry_date, last_attempt_at, enrolled)"
        " values (%s, 'fu', 'followup', private.today_ist() - %s::integer,"
        " now() - make_interval(days => %s::integer), %s)",
        [lead_id, entry_days_ago, attempt_days_ago, enrolled],
    )
    if india:
        su.execute(
            "insert into private.india_lead_id (lead_id, in_working_set, seen_at) values (%s, false, now())",
            [lead_id],
        )


def add_call(su, call_id: str, lead_id: str, days_ago: int) -> None:
    su.execute(
        "insert into private.call (call_id, lead_id, started_at, duration_ms, connected)"
        " values (%s, %s, now() - make_interval(days => %s), 300000, true)",
        [call_id, lead_id, days_ago],
    )


def ask(su, lead_id: str) -> None:
    su.execute(
        "insert into private.chat_request (user_id, lead_id, client_key, question)"
        " values (%s, %s, gen_random_uuid(), 'What did the lead ask about?')",
        [USER, lead_id],
    )


def tick(su, lead_id: str) -> None:
    su.execute(
        "insert into private.call_list_done (user_id, lead_id, day) values (%s, %s, private.today_ist() - 3)",
        [USER, lead_id],
    )


def candidates(wconn, analysed: bool = False, limit: int = 1000, opts=None) -> list[str]:
    with transaction(wconn):
        return [
            r[0]
            for r in wconn.execute(
                "select lead_id from worker.retention_candidates(%s, %s, %s)",
                [analysed, limit, Jsonb(opts or OPTS)],
            ).fetchall()
        ]


def retire(wconn, ids: list[str], opts=None) -> dict:
    with transaction(wconn):
        return wconn.execute("select worker.retire_leads(%s, %s)", [ids, Jsonb(opts or OPTS)]).fetchone()[0]


def leads_now(su) -> set[str]:
    return {r[0] for r in su.execute("select lead_id from private.lead").fetchall()}


def test_the_sql_rule_matches_the_python_rule(su):
    for entry, last, at, months, quiet, _expected, why in CASES:
        got = su.execute(
            "select private.lead_is_working(%s, %s, %s, %s, %s)", [entry, last, at, months, quiet]
        ).fetchone()[0]
        assert got is is_working(entry, last, at, months, quiet), why


def test_candidates_leave_out_every_lead_with_a_reason_to_stay(su, wconn):
    add_lead(su, "R1")  # entered long ago, never dialled: removable
    add_lead(su, "W1", 5)  # entered this month
    add_lead(su, "A1", attempt_days_ago=10)  # dialled recently
    add_lead(su, "G1", attempt_days_ago=65)  # quiet today, not yet a week ago
    add_lead(su, "E1", enrolled=True)
    add_lead(su, "N1", None)
    add_lead(su, "J1")
    su.execute(
        "insert into private.analysis_job (call_id, transcript_id, lead_id, state)"
        " values ('cj1', 'tj1', 'J1', 'queued')"
    )
    add_lead(su, "J2")  # a finished job created recently
    su.execute(
        "insert into private.analysis_job (call_id, transcript_id, lead_id, state)"
        " values ('cj2', 'tj2', 'J2', 'done')"
    )
    add_lead(su, "T1")
    su.execute(
        "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, state)"
        " values ('ct1', 'tt1', 'T1', 'pending_lead')"
    )
    add_lead(su, "Q1")
    add_call(su, "cq1", "Q1", 400)
    su.execute(
        "insert into private.quality_audit (audit_week, call_id, lead_id, stratum, outcome)"
        " values (private.today_ist(), 'cq1', 'Q1', 'NONE', 'ready')"
    )
    add_lead(su, "X1")
    su.execute("insert into private.lead_insight (lead_id, card) values ('X1', %s)", [Jsonb({"s": "card"})])
    add_lead(su, "C1")
    add_call(su, "cc1", "C1", 20)  # a recent stored call is activity too
    add_lead(su, "U1")  # a lead chat question
    ask(su, "U1")
    add_lead(su, "U2")  # an old "Called" tick
    tick(su, "U2")

    assert candidates(wconn) == ["R1"]
    assert candidates(wconn, analysed=True) == ["X1"]
    assert candidates(wconn, limit=0) == []
    # keep_enrolled off lets the enrolled lead go
    assert candidates(wconn, opts={**OPTS, "keep_enrolled": False}) == ["E1", "R1"]
    with transaction(wconn):
        preview = wconn.execute("select worker.retention_preview(%s, %s)", [["R1"], Jsonb(OPTS)]).fetchone()[
            0
        ]
    assert preview["kept"] == {
        "audit": 1, "enrolled": 1, "grace": 1, "job": 2, "null_entry": 1, "open_transcript": 1, "user": 2,
        "working": 3,
    }  # fmt: skip
    assert preview["candidates"] == {"unanalysed": 1, "analysed": 1}
    assert preview["leads"] == 14 and preview["held"] is False and preview["retired_records"] == 0
    assert preview["bytes"]["lead"] > 0 and preview["bytes"]["call"] == 0


def test_bad_options_and_ids_are_refused(wconn):
    for opts in ({**OPTS, "months": 1}, {**OPTS, "quiet": 181}, {**OPTS, "grace": "7"}, {"months": 2}):
        with pytest.raises(errors.InvalidParameterValue), transaction(wconn):
            wconn.execute("select * from worker.retention_candidates(false, 10, %s)", [Jsonb(opts)])
    for ids in (["bad id"], [f"L{i}" for i in range(2001)]):
        with pytest.raises(errors.InvalidParameterValue), transaction(wconn):
            wconn.execute("select worker.retire_leads(%s, %s)", [ids, Jsonb(OPTS)])
    with pytest.raises(errors.InvalidParameterValue), transaction(wconn):
        wconn.execute("select * from worker.retention_candidates(false, 60001, %s)", [Jsonb(OPTS)])


def test_retire_deletes_the_lead_with_its_rows_and_refuses_analysed_leads(su, wconn):
    add_lead(su, "R1", india=True)
    add_call(su, "cr1", "R1", 300)
    su.execute(
        "insert into private.activity_event (source, source_id, lead_id, occurred_at, kind)"
        " values ('salesforce', 'ev-r1', 'R1', now() - interval '300 days', 'task')"
    )
    su.execute(
        "insert into private.lead_dial (lead_id, first_at, last_at, dialled_at, duration_ms, pa_person_ids)"
        " values ('R1', now() - interval '300 days', now() - interval '300 days',"
        " array[now() - interval '300 days'], array[1000], array[null::integer])"
    )
    add_lead(su, "R2")
    # an old finished job and a closed transcript row: no foreign key, they stay
    su.execute(
        "insert into private.analysis_job (call_id, transcript_id, lead_id, state, created_at)"
        " values ('cr2', 'tr2', 'R2', 'done', now() - interval '100 days')"
    )
    su.execute(
        "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, state)"
        " values ('cr2', 'tr2', 'R2', 'closed')"
    )
    add_lead(su, "X1")
    su.execute("insert into private.lead_insight (lead_id, card) values ('X1', %s)", [Jsonb({"s": "card"})])
    add_lead(su, "W1", 3)
    add_lead(su, "U1")  # a user's "Called" tick: it stays until the tick is pruned
    tick(su, "U1")

    got = retire(wconn, ["R1", "R2", "X1", "W1", "U1", "GONE1", "R1"])
    assert got == {
        "held": False, "asked": 6, "missing": 1, "locked_elsewhere": 0, "kept": 2, "refused_analysed": 1,
        "retired": 2, "india_ids_deleted": 1,
    }  # fmt: skip
    assert leads_now(su) == {"X1", "W1", "U1"}
    # each removed lead leaves its record, for the facts sync
    assert [r[0] for r in su.execute("select lead_id from private.lead_retired order by 1").fetchall()] == [
        "R1", "R2",
    ]  # fmt: skip
    for name in ("call", "activity_event", "lead_dial", "india_lead_id"):
        assert su.execute(f"select count(*) from private.{name}").fetchone()[0] == 0, name
    assert su.execute("select count(*) from private.analysis_job where lead_id = 'R2'").fetchone()[0] == 1
    assert (
        su.execute("select count(*) from private.transcript_seen where hubspot_id = 'R2'").fetchone()[0] == 1
    )
    # every table that points at a lead or a call lets the row go with it
    blocking = su.execute(
        "select conrelid::regclass::text from pg_constraint where contype = 'f'"
        " and confrelid in ('private.lead'::regclass, 'private.call'::regclass)"
        " and confdeltype not in ('c', 'n')"
    ).fetchall()
    assert blocking == []


def test_every_cascading_foreign_key_leads_an_index(su):
    """A cascading delete looks each child table up by its foreign key: every such column must be
    the first column of an index, or a batch scans whole tables."""
    rows = su.execute(
        """select c.conrelid::regclass::text, a.attname, cardinality(c.conkey),
                  exists (select 1 from pg_index i
                          where i.indrelid = c.conrelid and i.indkey[0] = c.conkey[1])
             from pg_constraint c
             join pg_attribute a on a.attrelid = c.conrelid and a.attnum = c.conkey[1]
            where c.contype = 'f' and c.confdeltype = 'c'
              and c.confrelid in ('private.lead'::regclass, 'private.call'::regclass)
            order by 1, 2"""
    ).fetchall()
    assert rows and all(n == 1 for _, _, n, _ in rows)
    assert [(t, col) for t, col, _, indexed in rows if not indexed] == []
    assert ("private.call_list_done", "lead_id", 1, True) in rows


def test_a_row_held_elsewhere_is_skipped_and_the_rule_is_checked_again(su, wconn, hub_db):
    add_lead(su, "R1")
    add_lead(su, "R2")
    assert candidates(wconn) == ["R1", "R2"]
    other = psycopg.connect(hub_db[0])
    try:
        # a call being written for R1 holds a key-share lock on its lead row until it commits
        add_call(other, "new-r1", "R1", 0)
        assert retire(wconn, ["R1", "R2"]) == {
            "held": False, "asked": 2, "missing": 0, "locked_elsewhere": 1, "kept": 0,
            "refused_analysed": 0, "retired": 1, "india_ids_deleted": 0,
        }  # fmt: skip
        other.commit()
    finally:
        other.close()
    # the candidate list is stale now: the call made R1 working, and the delete checks again
    got = retire(wconn, ["R1"])
    assert (got["kept"], got["retired"]) == (1, 0)
    assert leads_now(su) == {"R1"}


def test_the_hold_flag_stops_every_delete(su, wconn):
    add_lead(su, "R1", india=True)
    su.execute(
        "insert into private.india_lead_id (lead_id, in_working_set, seen_at)"
        " values ('ORPHAN1', false, now())"
    )
    su.execute("update private.app_flag set value = 'true' where name = 'retention_hold'")
    assert retire(wconn, ["R1"]) == {"held": True, "asked": 1, "retired": 0}
    with transaction(wconn):
        assert wconn.execute("select worker.prune_india_ids()").fetchone()[0] == {
            "held": True, "deleted": 0, "retired_erased": 0, "retired_stored": 0, "restore_marked": 0,
        }  # fmt: skip
    assert leads_now(su) == {"R1"}
    assert su.execute("select count(*) from private.india_lead_id").fetchone()[0] == 2


def test_india_ids_without_a_lead_are_pruned(su, wconn):
    add_lead(su, "W1", 3, india=True)
    su.execute(
        "insert into private.india_lead_id (lead_id, in_working_set, seen_at)"
        " values ('ORPHAN1', true, now()), ('ORPHAN2', false, now())"
    )
    # the record of an erased lead goes too: it never loads again (an erasure requested after the
    # removal deletes the record at once, by trigger; this one was requested before it)
    su.execute("insert into private.erasure_suppression (lead_id, requested_by) values ('GONE2', 'ops')")
    su.execute("insert into private.lead_retired (lead_id) values ('GONE1'), ('GONE2'), ('W1')")
    with transaction(wconn):
        assert wconn.execute("select worker.prune_india_ids()").fetchone()[0] == {
            "held": False, "deleted": 2, "retired_erased": 1, "retired_stored": 1, "restore_marked": 0,
        }  # fmt: skip
    assert [r[0] for r in su.execute("select lead_id from private.india_lead_id").fetchall()] == ["W1"]
    assert [r[0] for r in su.execute("select lead_id from private.lead_retired").fetchall()] == ["GONE1"]


def test_the_records_are_read_and_cleared_only_through_the_worker_functions(su, wconn):
    su.execute("insert into private.lead_retired (lead_id) values ('GONE1'), ('GONE2')")
    with transaction(wconn):
        got = wconn.execute("select worker.retired_among(%s)", [["GONE1", "W9"]]).fetchall()
        assert [r[0] for r in got] == ["GONE1"]
        assert wconn.execute("select worker.clear_retired(%s)", [["GONE1", "W9"]]).fetchone()[0] == 1
    assert [r[0] for r in su.execute("select lead_id from private.lead_retired").fetchall()] == ["GONE2"]
    for statement in ("select * from private.lead_retired", "delete from private.lead_retired"):
        with pytest.raises(errors.InsufficientPrivilege), transaction(wconn):
            wconn.execute(statement)
    with pytest.raises(errors.InvalidParameterValue), transaction(wconn):
        wconn.execute("select worker.retired_among(%s)", [[f"L{i}" for i in range(10001)]])


MIGRATION = "20261222002900_lead_retention.sql"
LATER = "20261224003100_retire_analysed.sql"
SUPABASE = Path(__file__).resolve().parents[3] / "supabase"
NEW_FUNCTIONS = (
    "lead_is_working", "retention_opts", "retention_held", "retention_scan",
    "retention_candidates", "retention_preview", "retire_leads", "prune_india_ids", "retired_among",
    "clear_retired",
)  # fmt: skip


def test_the_down_file_removes_everything_and_the_up_file_puts_it_back(su):
    def present() -> tuple[int, int, object]:
        functions = su.execute(
            "select count(*) from pg_proc p join pg_namespace n on n.oid = p.pronamespace"
            " where n.nspname in ('private', 'worker') and p.proname = any(%s)",
            [list(NEW_FUNCTIONS)],
        ).fetchone()[0]
        flags = su.execute("select count(*) from private.app_flag where name = 'retention_hold'").fetchone()[
            0
        ]
        index = su.execute("select to_regclass('private.call_list_done_lead_id_idx')").fetchone()[0]
        table = su.execute("select to_regclass('private.lead_retired')").fetchone()[0]
        return functions, flags, index, table

    up = (10, 1, "private.call_list_done_lead_id_idx", "private.lead_retired")
    assert present() == up
    with su.transaction(force_rollback=True):
        # the later migration that extends the removal records goes down first, and up again last
        su.execute((SUPABASE / "migrations_down" / LATER).read_text(encoding="utf-8"))
        su.execute((SUPABASE / "migrations_down" / MIGRATION).read_text(encoding="utf-8"))
        assert present() == (0, 0, None, None)
        su.execute((SUPABASE / "migrations" / MIGRATION).read_text(encoding="utf-8"))
        assert present() == up
        su.execute((SUPABASE / "migrations" / LATER).read_text(encoding="utf-8"))
        assert present() == up


def _connect(worker_url):
    return lambda: connect(worker_url, application_name="hub-worker-test")


def _state(su) -> dict | None:
    row = su.execute(
        "select detail from private.sync_state where lane = 'housekeeping' and source = 'retention'"
    ).fetchone()
    return row[0] if row else None


def test_the_step_off_reads_nothing_and_dry_run_deletes_nothing(su, worker_url):
    add_lead(su, "R1")
    add_lead(su, "W1", 3)
    su.execute(
        "insert into private.india_lead_id (lead_id, in_working_set, seen_at)"
        " values ('ORPHAN1', false, now())"
    )
    assert run_retention(_connect(worker_url), RetentionSettings()) == {"mode": "off"}
    assert _state(su) is None

    got = run_retention(_connect(worker_url), RetentionSettings(mode="dry_run"))
    assert got["mode"] == "dry_run" and got["candidates"] == 1 and got["candidates_unanalysed"] == 1
    assert got["kept"] == {"working": 1} and got["orphan_india_ids"] == 1 and got["held"] is False
    assert leads_now(su) == {"R1", "W1"}
    assert su.execute("select count(*) from private.india_lead_id").fetchone()[0] == 1
    state = _state(su)
    assert state is not None and state["mode"] == "dry_run" and state["candidates"] == 1


def test_the_step_on_deletes_in_capped_batches_then_prunes_india_ids(su, worker_url):
    for i in range(5):
        add_lead(su, f"R{i}", india=True)
    add_lead(su, "W1", 3)
    su.execute(
        "insert into private.india_lead_id (lead_id, in_working_set, seen_at)"
        " values ('ORPHAN1', false, now())"
    )
    settings = RetentionSettings(mode="on", night_max=4, batch=3)
    got = run_retention(_connect(worker_url), settings)
    assert got == {
        "mode": "on", "candidates": 4, "batches": 2, "batches_timed_out": 0, "out_of_time": False,
        "held": False,
        "asked": 4, "missing": 0, "locked_elsewhere": 0, "kept": 0, "refused_analysed": 0, "retired": 4,
        "india_ids_deleted": 4, "orphan_india_ids_deleted": 1, "retired_erased": 0, "retired_stored": 0,
        "restore_marked": 0,
    }  # fmt: skip
    assert leads_now(su) == {"R4", "W1"}  # the oldest entry first, then lead id; one left for the next night
    assert _state(su)["retired"] == 4


def test_the_step_stops_at_its_time_budget_and_at_the_hold_flag(su, worker_url):
    for i in range(3):
        add_lead(su, f"R{i}")
    ticks = iter([0.0, 0.0, 61.0, 61.0])
    got = run_retention(
        _connect(worker_url), RetentionSettings(mode="on", batch=1, minutes=1), clock=lambda: next(ticks)
    )
    assert (got["retired"], got["batches"], got["out_of_time"]) == (1, 1, True)
    su.execute("update private.app_flag set value = 'true' where name = 'retention_hold'")
    got = run_retention(_connect(worker_url), RetentionSettings(mode="on"))
    assert got["held"] is True and got["retired"] == 0 and got["orphan_india_ids_deleted"] == 0
    assert len(leads_now(su)) == 2


class _FailingSecondBatch:
    """A worker connection whose second batch delete fails with an unexpected error."""

    def __init__(self, conn):
        self._conn = conn
        self._batches = 0

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._conn.close()

    def execute(self, query, *args, **kwargs):
        if "worker.retire_leads" in str(query):
            self._batches += 1
            if self._batches == 2:
                raise RuntimeError("invented failure")
        return self._conn.execute(query, *args, **kwargs)


def test_an_unexpected_error_keeps_the_counts_of_the_batches_already_done(su, worker_url):
    for i in range(3):
        add_lead(su, f"R{i}")
    connect_once = _connect(worker_url)
    with pytest.raises(RuntimeError):
        run_retention(lambda: _FailingSecondBatch(connect_once()), RetentionSettings(mode="on", batch=1))
    state = _state(su)
    assert state["failed"] == "RuntimeError" and state["retired"] == 1 and state["batches"] == 1
    assert len(leads_now(su)) == 2
