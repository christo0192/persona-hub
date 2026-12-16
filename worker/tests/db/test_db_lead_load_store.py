"""Load this lead on a real database (sync.lead_load with the in-memory facts source): a load stores
ONE lead with its whole call history and changes no row of any other lead (every table), the lead is
the same, column by column, as a fixed facts run stores it, a fixed run right after changes nothing
on it, it leaves no job for the model, every answer that the lead is not there reads the same through
the real tick, an asker out of scope is answered before the store, a lease lost mid-tick stores
nothing, a lead removed with its analysis gets it back exactly, a read error of the archive leaves
the restore pending, and the nightly removal skips the loaded lead until its request is pruned.
Every id and value is invented."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime

import pytest
from psycopg.types.json import Jsonb
from test_db_retire_analysed import (
    KEPT,
    ON,
    TABLES,
    analysed_lead,
    mirror,
    record,
    returning_source,
    snapshot,
)

from hub_worker.db import connect
from hub_worker.db.connection import transaction
from hub_worker.retention.step import run_retention
from hub_worker.sources import CallRow, InMemoryFactsSource, InMemoryTranscriptSource, LeadRow, PersonRow
from hub_worker.sources.transcripts import TranscriptRow
from hub_worker.status_map import StatusMap
from hub_worker.sync import poller
from hub_worker.sync.facts import run_facts_sync
from hub_worker.sync.lead_load import LeadLoader
from hub_worker.sync.settings import FactsSettings, LeadLoadSettings, PollerSettings
from hub_worker.workdays import IST

DOMAIN = "example.test"
NOW = datetime.now(UTC).replace(microsecond=0)
DAY = timedelta(days=1)
LOADED = "8300000001"  # removed by the nightly step; the source still has it outside the working set
OTHERS = ("8300000011", "8300000012")
ANALYSED = "8300000021"
ELSEWHERE = "8300000031"  # removed too, never asked by its owner: read, then nobody may open it
NEVER = "8300000041"
ERASED = "8300000051"
OPTS = {"months": 2, "quiet": 60, "grace": 7, "keep_enrolled": True}


@pytest.fixture
def status_map(example_dir) -> StatusMap:
    return StatusMap.load(example_dir)


@pytest.fixture
def admin(su):
    """An admin who may open every lead, and lead loads that start empty."""
    if datetime.now(IST).time() >= dtime(23, 58):
        pytest.skip("too close to midnight IST")
    su.execute("delete from private.lead_load_request")
    su.execute("update private.app_flag set value = 'false' where name = 'retention_hold'")
    su.execute("insert into private.app_flag (name, value) values ('allowed_email_domain', %s)"
               " on conflict (name) do update set value = excluded.value", [Jsonb(DOMAIN)])  # fmt: skip
    email = f"load.admin.{uuid.uuid4().hex[:8]}@{DOMAIN}"
    su.execute("insert into private.admin_email (email) values (%s)", [email])
    user = uuid.uuid4()
    su.execute(
        "insert into private.app_user (user_id, email, app_role, is_active) values (%s, %s, 'admin', true)",
        [user, email],
    )
    yield user
    su.execute("delete from private.lead_load_request")
    su.execute("delete from private.app_user where user_id = %s", [user])
    su.execute("delete from private.admin_email where email = %s", [email])


def ask(su, user, lead_id: str) -> int:
    return su.execute(
        "insert into private.lead_load_request (user_id, lead_id, held, client_key, ask_day)"
        " values (%s, %s, true, gen_random_uuid(), current_date) returning request_id",
        [user, lead_id],
    ).fetchone()[0]


def loader(worker_url, source, status_map, reads=None) -> LeadLoader:
    return LeadLoader(
        lambda: connect(worker_url, application_name="hub-worker-test"), source,
        LeadLoadSettings(on=True, release_s=30), FactsSettings(), status_map, worker_id="db-test-worker",
        work_start=dtime(0), work_stop=dtime(23, 59), archive_reader=reads,
    )  # fmt: skip


def source(*, working: bool = False) -> InMemoryFactsSource:
    """Two working leads with recent calls, and two removed leads with their old calls (outside the
    working set, so only the direct lookup finds them; `working`: the loaded one is in the working set
    again, as a fixed run returning it reads it). Every lead is in the India list."""
    return InMemoryFactsSource(
        people_rows=[
            PersonRow("advisor.one@example.test", "Advisor One", pod="Pod A"),
            PersonRow("advisor.two@example.test", "Advisor Two", pod="Pod B"),
        ],
        lead_rows=[
            LeadRow(lead, owner_name="Advisor One", lead_status="chasing", entry_date=NOW.date() - 10 * DAY)
            for lead in OTHERS
        ]
        + ([removed_row(LOADED)] if working else []),
        archive_rows=[removed_row(LOADED), removed_row(ELSEWHERE)],
        call_rows=[
            *(CallRow(f"C-{lead}-1", lead, NOW - DAY, 400_000, True, True) for lead in OTHERS),
            CallRow(f"C-{LOADED}-1", LOADED, NOW - 210 * DAY, 400_000, True, True),
            CallRow(f"C-{LOADED}-2", LOADED, NOW - 200 * DAY, 500_000, True, True),
            CallRow(f"C-{ELSEWHERE}-1", ELSEWHERE, NOW - 220 * DAY, 300_000, True, True),
        ],
        india_ids={*OTHERS, LOADED, ELSEWHERE},
    )


def removed_row(lead_id: str) -> LeadRow:
    return LeadRow(
        lead_id,
        owner_name="Advisor One",
        lead_status="chasing",
        entry_date=date(2026, 1, 5),
        last_attempt_at=NOW - 200 * DAY,
    )


def digest(su, table: str, *, except_lead: str | None = None, only_lead: str | None = None) -> str:
    """The table's rows as text, hashed: every lead but one, or one lead only."""
    column = "hubspot_id" if table == "transcript_seen" else "lead_id"
    where = f"t.{column} is distinct from %s" if except_lead else f"t.{column} = %s"
    rows = "md5(coalesce(string_agg(t::text, '|' order by t::text), ''))"
    got = su.execute(f"select {rows} from private.{table} t where {where}", [except_lead or only_lead])
    return got.fetchone()[0]


def every_table(su, except_lead: str) -> dict[str, str]:
    """Every private table hashed: in a table that names a lead, the rows of every lead but one;
    elsewhere every row. The requests and the status rows are left out: a load writes them."""
    tables = su.execute(
        "select c.table_name, bool_or(c.column_name = 'lead_id'), bool_or(c.column_name = 'hubspot_id')"
        "  from information_schema.columns c join information_schema.tables t"
        "    on t.table_schema = c.table_schema and t.table_name = c.table_name"
        " where c.table_schema = 'private' and t.table_type = 'BASE TABLE' group by c.table_name"
    ).fetchall()
    rows = "md5(coalesce(string_agg(t::text, '|' order by t::text), ''))"
    out = {}
    for name, by_lead, by_hub in tables:
        if name in ("lead_load_request", "sync_state"):
            continue
        column = "lead_id" if by_lead else "hubspot_id" if by_hub else None
        where = f" where t.{column} is distinct from %s" if column else ""
        out[name] = su.execute(f"select {rows} from private.{name} t{where}", [except_lead] if column else []
                               ).fetchone()[0]  # fmt: skip
    return out


def test_a_load_stores_one_lead_and_changes_no_row_of_any_other_lead(
    su, wconn, worker_url, admin, status_map
):
    assert run_facts_sync(wconn, source(), status_map, FactsSettings(), now=NOW - DAY / 2).ok
    su.execute("delete from private.lead where lead_id = %s", [LOADED])  # removed by the nightly step
    su.execute("insert into private.lead_retired (lead_id) values (%s)", [LOADED])
    before = every_table(su, LOADED)
    rid = ask(su, admin, LOADED)

    got = loader(worker_url, source(), status_map).tick()

    assert (got.outcome, got.loaded, got.reads) == ("ran", 1, 2)
    after = every_table(su, LOADED)
    assert [t for t in before if before[t] != after[t]] == []
    assert su.execute("select count(*) from private.call where lead_id = %s", [LOADED]).fetchone()[0] == 2
    assert su.execute("select in_working_set from private.india_lead_id where lead_id = %s",
                      [LOADED]).fetchone()[0] is False  # fmt: skip
    assert not su.execute("select 1 from private.lead_retired where lead_id = %s", [LOADED]).fetchone()
    req = su.execute("select state, outcome, analysis from private.lead_load_request where request_id = %s",
                     [rid]).fetchone()  # fmt: skip
    assert req == ("done", "loaded", "none")
    # the load leaves no job for the model and decides no transcript
    assert su.execute("select count(*) from private.analysis_job").fetchone()[0] == 0
    assert su.execute("select count(*) from private.transcript_seen").fetchone()[0] == 0

    # a fixed facts run right after changes nothing on that lead
    mine = {t: digest(su, t, only_lead=LOADED) for t in ("lead", "call", "lead_dial", "india_lead_id")}
    assert run_facts_sync(wconn, source(), status_map, FactsSettings(), now=NOW).ok
    assert {t: digest(su, t, only_lead=LOADED) for t in mine} == mine


def test_a_second_tick_reads_nothing_and_the_lookup_is_one_pair(su, wconn, worker_url, admin, status_map):
    assert run_facts_sync(wconn, source(), status_map, FactsSettings(), now=NOW - DAY / 2).ok
    su.execute("delete from private.lead where lead_id = %s", [LOADED])
    su.execute("insert into private.lead_retired (lead_id) values (%s)", [LOADED])
    ask(su, admin, LOADED)
    ask(su, admin, LOADED)  # two asks of the same lead: one read, one store
    src = source()
    assert loader(worker_url, src, status_map).tick().loaded == 1
    assert src.lookups == [(LOADED,)]
    assert loader(worker_url, src, status_map).tick().outcome == "idle"
    assert src.lookups == [(LOADED,)]


def test_the_loaded_lead_is_kept_until_its_request_is_pruned(su, wconn, worker_url, admin, status_map):
    test_a_load_stores_one_lead_and_changes_no_row_of_any_other_lead(su, wconn, worker_url, admin, status_map)
    with transaction(wconn):
        kept = wconn.execute("select worker.retire_leads(%s, %s)", [[LOADED], Jsonb(OPTS)]).fetchone()[0]
    assert (kept["kept"], kept["retired"]) == (1, 0)
    su.execute("update private.lead_load_request set finished_at = now() - interval '15 days'")
    with transaction(wconn):
        assert wconn.execute("select worker.prune_lead_load(14)").fetchone()[0] == {"lead_load_request": 1}
        gone = wconn.execute("select worker.retire_leads(%s, %s)", [[LOADED], Jsonb(OPTS)]).fetchone()[0]
    assert gone["retired"] == 1
    assert su.execute("select 1 from private.lead_retired where lead_id = %s", [LOADED]).fetchone()


def _removed_with_analysis(su, worker_url):
    analysed_lead(su, ANALYSED)
    reads = mirror(su, worker_url)
    before = snapshot(su, ANALYSED)
    connect_ = lambda: connect(worker_url, application_name="hub-worker-test")  # noqa: E731
    assert run_retention(connect_, ON, reader=reads, archive_check=KEPT)["analysed"]["retired"] == 1
    return reads, before


def test_a_lead_removed_with_its_analysis_gets_it_back_exactly(su, worker_url, admin, status_map):
    reads, before = _removed_with_analysis(su, worker_url)
    jobs = su.execute("select count(*) from private.analysis_job").fetchone()[0]
    rid = ask(su, admin, ANALYSED)

    got = loader(worker_url, returning_source(ANALYSED, new_call=False), status_map, reads).tick()

    assert got.loaded == 1
    after = snapshot(su, ANALYSED)
    for table in (*TABLES, "call", "events"):
        assert after[table] == before[table], table
    assert record(su, ANALYSED) is None
    assert su.execute("select analysis from private.lead_load_request where request_id = %s",
                      [rid]).fetchone()[0] == "restored"  # fmt: skip
    assert su.execute("select count(*) from private.analysis_job").fetchone()[0] == jobs  # no new job


def test_an_archive_read_error_leaves_the_restore_pending(su, worker_url, admin, status_map):
    reads, _ = _removed_with_analysis(su, worker_url)
    reads.fail = RuntimeError("the warehouse did not answer")
    rid = ask(su, admin, ANALYSED)

    got = loader(worker_url, returning_source(ANALYSED, new_call=False), status_map, reads).tick()

    assert got.loaded == 1
    assert record(su, ANALYSED)["restore_state"] == "pending"  # the poller holds its transcripts meanwhile
    assert su.execute("select analysis from private.lead_load_request where request_id = %s",
                      [rid]).fetchone()[0] == "restoring"  # fmt: skip


def test_an_erased_lead_is_never_read_or_stored(su, worker_url, admin, status_map):
    su.execute("insert into private.lead_retired (lead_id) values (%s)", [LOADED])
    rid = ask(su, admin, LOADED)
    su.execute("insert into private.erasure_suppression (lead_id, requested_by) values (%s, 'x')", [LOADED])
    src = source()
    loader(worker_url, src, status_map).tick()
    assert src.lookups == []
    # the erasure took the id out of the request at once (and deleted the removal record): the request
    # ends as one of an id never held, and nothing of the lead is left
    assert su.execute(
        "select lead_id, held, state, outcome, reason from private.lead_load_request where request_id = %s",
        [rid],
    ).fetchone() == (None, False, "done", "not_available", "not_held")
    assert not su.execute("select 1 from private.lead_retired where lead_id = %s", [LOADED]).fetchone()
    assert not su.execute("select 1 from private.lead where lead_id = %s", [LOADED]).fetchone()


# ------------------------------------------------------------------ through the real tick, by the API


@pytest.fixture
def people(su, admin):
    """Two advisors who may ask (the owner of the removed leads, and one from another team), with
    loading on for every role and the worker's status row fresh."""
    su.execute("delete from private.app_flag where name = 'clock_override'")
    su.execute("insert into private.app_flag (name, value) values ('lead_load_roles', %s)"
               " on conflict (name) do update set value = excluded.value",
               [Jsonb(["pa", "manager", "leadership", "admin"])])  # fmt: skip
    su.execute(
        "insert into private.sync_state (lane, source, detail) values ('facts', 'lead_load', %s)"
        " on conflict (lane, source) do update set detail = excluded.detail",
        [
            Jsonb(
                {
                    "on": True,
                    "beat_at": datetime.now(UTC).isoformat(),
                    "work_start": "00:00",
                    "work_stop": "23:59",
                }
            )
        ],
    )
    users = {}
    for key in ("one", "two"):
        users[key] = uuid.uuid4()
        su.execute("insert into private.app_user (user_id, email, app_role, is_active)"
                   " values (%s, %s, 'pa', true)",
                   [users[key], f"advisor.{key}@{DOMAIN}"])  # fmt: skip
    yield users
    su.execute("update private.app_flag set value = '[]' where name = 'lead_load_roles'")
    su.execute("delete from private.app_user where user_id = any(%s)", [list(users.values())])
    su.execute("delete from private.access_log where action = 'lead_load'")


def as_api(su, user, statement: str, params: list):
    with su.transaction():
        su.execute("select set_config('request.jwt.claims', %s, true)",
                   [json.dumps({"sub": str(user), "role": "authenticated"})])  # fmt: skip
        su.execute("set local role authenticated")
        out = su.execute(statement, params).fetchone()[0]
        su.execute("reset role")
    return out


def api_ask(su, user, lead_id: str) -> dict:
    return as_api(su, user, "select api.lead_load_ask(%s, %s)", [lead_id, uuid.uuid4()])


def api_poll(su, user, request_id: int) -> dict:
    return as_api(su, user, "select api.lead_load_poll(%s)", [request_id])


def removed(su, *leads: str) -> None:
    for lead in leads:
        su.execute("delete from private.lead where lead_id = %s", [lead])
        su.execute("insert into private.lead_retired (lead_id) values (%s) on conflict do nothing", [lead])


def test_every_answer_that_a_lead_is_not_there_reads_the_same_through_the_tick(
    su, wconn, worker_url, people, status_map
):
    assert run_facts_sync(wconn, source(), status_map, FactsSettings(), now=NOW - DAY / 2).ok
    removed(su, LOADED, ELSEWHERE)
    su.execute("insert into private.erasure_suppression (lead_id, requested_by) values (%s, 'x')", [ERASED])
    one, two = people["one"], people["two"]
    mine = api_ask(su, one, LOADED)["request_id"]
    # the other team's advisor: never held, erased, someone else's stored, someone else's removed (read,
    # nobody asking may open it) and someone else's removed lead loaded in the same tick for its owner
    asked = [api_ask(su, two, lead) for lead in (NEVER, ERASED, OTHERS[0], ELSEWHERE, LOADED)]
    assert len({a["request_id"] for a in asked}) == 5
    bodies = [{k: v for k, v in a.items() if k != "request_id"} for a in asked]
    assert all(b == bodies[0] for b in bodies) and bodies[0]["state"] == "queued"

    got = loader(worker_url, source(), status_map).tick()

    assert got.loaded == 1 and got.reads == 2
    rids = [a["request_id"] for a in asked]
    assert [api_poll(su, two, r) for r in rids] == [{"state": "loading"}] * 5
    assert api_poll(su, one, mine) == {"state": "ready", "analysis": "none"}
    # the other advisor's request for the loaded lead was answered before the lead was written
    declined_at = su.execute("select finished_at from private.lead_load_request where request_id = %s",
                             [rids[4]]).fetchone()[0]  # fmt: skip
    written_at = su.execute("select synced_at from private.lead where lead_id = %s", [LOADED]).fetchone()[0]
    assert declined_at <= written_at
    su.execute("update private.lead_load_request set release_at = now() - interval '1 second'")
    assert [api_poll(su, two, r) for r in rids] == [{"state": "not_available"}] * 5


def test_the_loaded_lead_is_the_lead_a_fixed_run_stores(su, wconn, worker_url, admin, status_map):
    assert run_facts_sync(wconn, source(), status_map, FactsSettings(), now=NOW - DAY / 2).ok
    removed(su, LOADED)
    ask(su, admin, LOADED)
    assert loader(worker_url, source(), status_map).tick().loaded == 1
    by_load = stored_rows(su, LOADED)

    removed(su, LOADED)  # gone again; a fixed run now brings it back with its whole call history
    su.execute("delete from private.india_lead_id where lead_id = %s", [LOADED])
    assert run_facts_sync(wconn, source(working=True), status_map, FactsSettings(), now=NOW).ok
    by_run = stored_rows(su, LOADED)
    assert by_run["india"].pop("in_working_set") is True and by_load["india"].pop("in_working_set") is False
    for part in ("lead", "calls", "india"):
        assert by_load[part] == by_run[part], part
    assert not su.execute("select 1 from private.lead_retired where lead_id = %s", [LOADED]).fetchone()


def stored_rows(su, lead_id: str) -> dict:
    """The lead's row, calls and India id, column by column (times of the write left out)."""
    lead = su.execute("select to_jsonb(l) - 'synced_at' from private.lead l where l.lead_id = %s",
                      [lead_id]).fetchone()[0]  # fmt: skip
    calls = [r[0] for r in su.execute("select to_jsonb(c) - 'state_changed_at' from private.call c"
                                      " where c.lead_id = %s order by c.call_id",
                                      [lead_id]).fetchall()]  # fmt: skip
    india = su.execute("select to_jsonb(i) - 'seen_at' from private.india_lead_id i where i.lead_id = %s",
                       [lead_id]).fetchone()[0]  # fmt: skip
    return {"lead": lead, "calls": calls, "india": india}


class ReclaimDuringCalls(InMemoryFactsSource):
    """The calls lookup takes long enough for the lease to pass and the reclaimer to take it back."""

    su = None

    def lookup_calls(self, lead_ids):
        out = super().lookup_calls(lead_ids)
        self.su.execute("update private.lead_load_request set lease_until = now() - interval '1 second'"
                        " where state = 'running'")  # fmt: skip
        self.su.execute("select worker.lead_load_reclaim(14)")
        return out


def test_a_lease_lost_mid_tick_stores_nothing_and_the_next_tick_loads_with_its_keep_reason(
    su, wconn, worker_url, admin, status_map
):
    assert run_facts_sync(wconn, source(), status_map, FactsSettings(), now=NOW - DAY / 2).ok
    removed(su, LOADED)
    rid = ask(su, admin, LOADED)
    slow = ReclaimDuringCalls(**{f: getattr(source(), f) for f in ("people_rows", "lead_rows", "archive_rows",
                                                                    "call_rows", "india_ids")})  # fmt: skip
    slow.su = su
    got = loader(worker_url, slow, status_map).tick()
    assert got.loaded == 0 and got.lost == 1
    assert not su.execute("select 1 from private.lead where lead_id = %s", [LOADED]).fetchone()
    assert su.execute("select 1 from private.lead_retired where lead_id = %s", [LOADED]).fetchone()
    assert (
        su.execute("select state from private.lead_load_request where request_id = %s", [rid]).fetchone()[0]
        == "queued"
    )
    assert loader(worker_url, source(), status_map).tick().loaded == 1
    assert su.execute("select outcome from private.lead_load_request where request_id = %s",
                      [rid]).fetchone()[0] == "loaded"  # fmt: skip


def test_a_lead_with_an_old_open_transcript_is_loaded_with_no_job(su, wconn, worker_url, admin, status_map):
    assert run_facts_sync(wconn, source(), status_map, FactsSettings(), now=NOW - DAY / 2).ok
    removed(su, LOADED)
    su.execute(
        "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, state, reason,"
        " source_call_at, first_seen_at)"
        " values (%s, 'tx-old', %s, 'pending_lead', 'unknown_lead', %s, now() - interval '1 day')",
        [f"C-{LOADED}-2", LOADED, NOW - 200 * DAY],
    )
    ask(su, admin, LOADED)
    assert loader(worker_url, source(), status_map).tick().loaded == 1
    assert su.execute("select count(*) from private.analysis_job").fetchone()[0] == 0
    assert su.execute("select state from private.transcript_seen where hubspot_id = %s",
                      [LOADED]).fetchone()[0] == "pending_lead"  # fmt: skip


def test_the_polls_and_the_sweep_queue_no_old_call_of_a_loaded_lead(su, wconn, worker_url, admin, status_map):
    assert run_facts_sync(wconn, source(), status_map, FactsSettings(), now=NOW - DAY / 2).ok
    removed(su, LOADED)
    ask(su, admin, LOADED)
    assert loader(worker_url, source(), status_map).tick().loaded == 1
    transcripts = InMemoryTranscriptSource()
    for n, age in ((1, 210), (2, 200)):
        at = NOW - age * DAY
        transcripts.add(
            TranscriptRow(f"C-{LOADED}-{n}", f"tx-{n}", LOADED, "completed", at, at), "Invented text."
        )
    poller.poll(wconn, transcripts, PollerSettings())
    poller.poll(wconn, transcripts, PollerSettings(), sweep=True)
    assert su.execute("select count(*) from private.analysis_job").fetchone()[0] == 0
