"""Load this lead on a real database (sync.lead_load with the in-memory facts source): a load stores
ONE lead with its whole call history and changes no row of any other lead, a fixed facts run right
after it changes nothing on that lead, it leaves no job for the model, a lead removed with its
analysis gets it back exactly, a read error of the archive leaves the restore pending, and the
nightly removal skips the loaded lead until its request is pruned. Every id and value is invented."""

from __future__ import annotations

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
from hub_worker.sources import CallRow, InMemoryFactsSource, LeadRow, PersonRow
from hub_worker.status_map import StatusMap
from hub_worker.sync.facts import run_facts_sync
from hub_worker.sync.lead_load import LeadLoader
from hub_worker.sync.settings import FactsSettings, LeadLoadSettings
from hub_worker.workdays import IST

DOMAIN = "example.test"
NOW = datetime.now(UTC).replace(microsecond=0)
DAY = timedelta(days=1)
LOADED = "8300000001"  # removed by the nightly step; the source still has it outside the working set
OTHERS = ("8300000011", "8300000012")
ANALYSED = "8300000021"
OPTS = {"months": 2, "quiet": 60, "grace": 7, "keep_enrolled": True}
# the tables a lead's own rows live in that a load writes, or that a stray write could touch
LEAD_TABLES = ("lead", "call", "lead_dial", "india_lead_id", "activity_event", "lead_retired", "analysis_job",
               "transcript_seen")  # fmt: skip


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


def source() -> InMemoryFactsSource:
    """Two working leads with recent calls, and the removed lead with its old calls (outside the working
    set, so only the direct lookup finds it). Every lead is in the India list."""
    return InMemoryFactsSource(
        people_rows=[PersonRow("advisor.one@example.test", "Advisor One", pod="Pod A")],
        lead_rows=[
            LeadRow(lead, owner_name="Advisor One", lead_status="chasing", entry_date=NOW.date() - 10 * DAY)
            for lead in OTHERS
        ],
        archive_rows=[
            LeadRow(
                LOADED,
                owner_name="Advisor One",
                lead_status="chasing",
                entry_date=date(2026, 1, 5),
                last_attempt_at=NOW - 200 * DAY,
            )
        ],
        call_rows=[
            *(CallRow(f"C-{lead}-1", lead, NOW - DAY, 400_000, True, True) for lead in OTHERS),
            CallRow(f"C-{LOADED}-1", LOADED, NOW - 210 * DAY, 400_000, True, True),
            CallRow(f"C-{LOADED}-2", LOADED, NOW - 200 * DAY, 500_000, True, True),
        ],
        india_ids={*OTHERS, LOADED},
    )


def digest(su, table: str, *, except_lead: str | None = None, only_lead: str | None = None) -> str:
    """The table's rows as text, hashed: every lead but one, or one lead only."""
    column = "hubspot_id" if table == "transcript_seen" else "lead_id"
    where = f"t.{column} is distinct from %s" if except_lead else f"t.{column} = %s"
    rows = "md5(coalesce(string_agg(t::text, '|' order by t::text), ''))"
    got = su.execute(f"select {rows} from private.{table} t where {where}", [except_lead or only_lead])
    return got.fetchone()[0]


def test_a_load_stores_one_lead_and_changes_no_row_of_any_other_lead(
    su, wconn, worker_url, admin, status_map
):
    assert run_facts_sync(wconn, source(), status_map, FactsSettings(), now=NOW - DAY / 2).ok
    su.execute("delete from private.lead where lead_id = %s", [LOADED])  # removed by the nightly step
    su.execute("insert into private.lead_retired (lead_id) values (%s)", [LOADED])
    before = {t: digest(su, t, except_lead=LOADED) for t in LEAD_TABLES}
    rid = ask(su, admin, LOADED)

    got = loader(worker_url, source(), status_map).tick()

    assert (got.outcome, got.loaded, got.reads) == ("ran", 1, 2)
    assert {t: digest(su, t, except_lead=LOADED) for t in LEAD_TABLES} == before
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


def test_a_second_tick_reads_nothing_and_the_lookup_is_one_pair(
    su, wconn, worker_url, admin, status_map
):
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
    # the erasure deleted the request (and the removal record) at once: nothing of the lead is left
    assert not su.execute("select 1 from private.lead_load_request where request_id = %s", [rid]).fetchone()
    assert not su.execute("select 1 from private.lead where lead_id = %s", [LOADED]).fetchone()
