"""The nightly housekeeping steps against a real Postgres as role hub_worker: persona_stat,
approach_stat, the access check, the alert readings behind /healthz and the export of the
app-owned tables (to an in-memory client: the real export has never run). Every id, name and
number is invented."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest
from fakes.fake_export import FakeExportClient
from psycopg.types.json import Jsonb

import hub_worker.app_export as export_module
from hub_worker.app_export import TABLES, AppTableExport, ExportConfig
from hub_worker.config import load_settings
from hub_worker.db import Timeouts, load_db_settings, transaction
from hub_worker.health import conditions
from hub_worker.service import AccessCheckFailed, ExportFailed, Service, Sources
from hub_worker.sources import InMemoryTranscriptSource
from hub_worker.stats import write_approach_stats, write_persona_stats

PIDS = ("P71", "P72")
DAY = date(2026, 12, 3)
NEW, OLD = "per_call_test", "whole_lead_test"
ALLOWLIST_ROW = (
    "insert into private.leadership_allowlist (email, added_by) values ('lead@example.test', 'test')"
)


def make_service(worker_url, example_dir, exports=None, **env_extra) -> Service:
    env = {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": worker_url,
        "HUB_ITEM_METHOD": NEW,
        "HUB_WORK_START": "00:00",
        "HUB_WORK_STOP": "23:59",
        **env_extra,
    }
    return Service(
        load_settings(env), load_db_settings(env), Sources(InMemoryTranscriptSource(), exports=exports),
        env=env, clock=lambda: 5000.0,
    )  # fmt: skip


@pytest.fixture
def personas(su):
    for pid in PIDS:
        su.execute("insert into app.persona (pid, name) values (%s, %s) on conflict do nothing",
                   [pid, f"Invented persona {pid}"])  # fmt: skip
    su.execute("delete from app.persona_stat where pid = any(%s)", [list(PIDS)])
    su.execute("delete from app.approach_stat where pid = any(%s)", [list(PIDS)])
    yield
    su.execute("delete from app.persona where pid = any(%s)", [list(PIDS)])


def lead(su, lead_id, *, code=None, suggested=None, method=NEW, enrolled=False, prior=False, sale=None,
         removed=False, owner=None, manager=None) -> None:  # fmt: skip
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage, enrolled, prior_customer, sale_date,"
        " removed_at, owner_person_id, manager_person_id)"
        " values (%s, 'fu', 'followup', %s, %s, %s, %s, %s, %s)",
        [lead_id, enrolled or sale is not None, prior, sale, datetime.now(UTC) if removed else None, owner,
         manager],
    )
    if code is not None:
        su.execute(
            "insert into private.lead_persona (lead_id, persona_code, persona_suggested, method)"
            " values (%s, %s, %s, %s)",
            [lead_id, code, suggested, method],
        )


def stat(su, pid, as_of=DAY):
    row = su.execute(
        "select stats from app.persona_stat where pid = %s and as_of = %s", [pid, as_of]
    ).fetchone()
    return None if row is None else row[0]


# ------------------------------------------------------------------ persona_stat
def test_persona_stat_counts_the_current_rows_with_the_method_split(su, wconn, personas):
    lead(su, "PS-1", code="P71", method=OLD, enrolled=True)
    lead(su, "PS-2", code="P71")
    lead(su, "PS-3", code="P71", enrolled=True, prior=True)  # an earlier buyer: not counted as enrolled
    lead(su, "PS-4", code="PROV", suggested="P71")
    lead(su, "PS-5", code="P71", removed=True)  # removed by the facts sync: not counted
    lead(su, "PS-6", code="P71", enrolled=True)
    su.execute("insert into private.erasure_suppression (lead_id, requested_by) values ('PS-6', 'test')")
    lead(su, "PS-7", code="P72", method=OLD)
    lead(su, "PS-8", code="NCP")
    earlier = {"leads": 99, "enrolled": 9, "provisional": 1, "source": "earlier_import", "method": OLD}
    su.execute(
        "insert into app.persona_stat (pid, as_of, stats) values ('P71', '2026-11-01', %s)", [Jsonb(earlier)]
    )

    report = write_persona_stats(wconn, NEW, as_of=DAY)
    assert (report.personas >= 2, report.written >= 2) == (True, True)
    assert stat(su, "P71") == {
        "leads": 3, "enrolled": 1, "provisional": 1, "source": "nightly",
        "by_method": {OLD: {"leads": 1, "enrolled": 1, "provisional": 0},
                      NEW: {"leads": 2, "enrolled": 0, "provisional": 1}},
        "new_method": NEW, "new_method_leads": 2,
    }  # fmt: skip
    assert stat(su, "P72")["leads"] == 1 and stat(su, "P72")["new_method_leads"] == 0

    # a rerun the same day changes nothing; new data replaces that day's row; earlier days stay
    again = write_persona_stats(wconn, NEW, as_of=DAY)
    assert again.written == 0 and again.unchanged == report.personas
    lead(su, "PS-9", code="P71", enrolled=True)
    write_persona_stats(wconn, NEW, as_of=DAY)
    assert stat(su, "P71")["leads"] == 4 and stat(su, "P71")["enrolled"] == 2
    one = "select count(*) from app.persona_stat where pid = 'P71' and as_of = %s"
    assert su.execute(one, [DAY]).fetchone()[0] == 1
    assert stat(su, "P71", date(2026, 11, 1)) == earlier

    # the newest row is what the app reads (latest as_of)
    latest = su.execute(
        "select stats ->> 'source' from app.persona_stat where pid = 'P71' order by as_of desc limit 1"
    ).fetchone()[0]
    assert latest == "nightly"


def test_persona_stat_keeps_an_import_row_of_the_same_day(su, wconn, personas):
    lead(su, "PS-1", code="P72")
    imported = {"leads": 5, "enrolled": 1, "provisional": 0, "source": "earlier_import", "method": OLD}
    su.execute(
        "insert into app.persona_stat (pid, as_of, stats) values ('P72', %s, %s)", [DAY, Jsonb(imported)]
    )
    report = write_persona_stats(wconn, NEW, as_of=DAY)
    assert report.kept_import_rows == 1
    assert stat(su, "P72") == imported


# ------------------------------------------------------------------ approach_stat
def call(su, call_id, lead_id, at: datetime) -> None:
    su.execute(
        "insert into private.call (call_id, lead_id, started_at) values (%s, %s, %s)", [call_id, lead_id, at]
    )


def exchange(su, xid, lead_id, call_id, *, theme="OBJ_A", approach=None, before_sale=True, outcome="neutral"):
    su.execute(
        "insert into private.objection_exchange (exchange_id, lead_id, call_id, objection_theme,"
        " approach_code, before_sale, outcome, advisor_turn)"
        " values (%s, %s, %s, %s, %s, %s, %s, 'Invented advisor turn')",
        [xid, lead_id, call_id, theme, approach, before_sale, outcome],
    )


def at(day: date, hour: int = 6) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


def test_approach_stat_writes_nothing_without_approach_codes(su, wconn, personas, caplog):
    raised = DAY - timedelta(days=90)
    lead(su, "AS-1", code="P71")
    call(su, "AS-1-c1", "AS-1", at(raised))
    exchange(su, "AS-1-x1", "AS-1", "AS-1-c1")
    with caplog.at_level(logging.INFO, logger="hub_worker.stats"):
        report = write_approach_stats(wconn, as_of=DAY)
    assert report.skipped_no_codes
    assert "no exchange carries an approach code yet; nothing written" in caplog.text
    n = su.execute("select count(*) from app.approach_stat where pid = any(%s)", [list(PIDS)]).fetchone()[0]
    assert n == 0


def test_approach_stat_units_are_first_raises_before_the_sale(su, wconn, personas):
    raised = DAY - timedelta(days=90)
    # U1: first raise APP_A (a later one APP_B does not count); enrolled 30 days after
    lead(su, "U1", code="P71", sale=raised + timedelta(days=30))
    call(su, "U1-c1", "U1", at(raised))
    call(su, "U1-c2", "U1", at(raised + timedelta(days=2)))
    exchange(su, "U1-x2", "U1", "U1-c2", approach="APP_B")
    exchange(su, "U1-x1", "U1", "U1-c1", approach="APP_A", outcome="advanced")
    # U2: the first raise has no approach code: not a unit
    lead(su, "U2", code="P71")
    call(su, "U2-c1", "U2", at(raised))
    call(su, "U2-c2", "U2", at(raised + timedelta(days=1)))
    exchange(su, "U2-x1", "U2", "U2-c1")
    exchange(su, "U2-x2", "U2", "U2-c2", approach="APP_B")
    # U3: raised after the sale: not a unit
    lead(su, "U3", code="P71", sale=raised - timedelta(days=1))
    call(su, "U3-c1", "U3", at(raised))
    exchange(su, "U3-x1", "U3", "U3-c1", approach="APP_A")
    # U4: raised 59 days ago: its 60 days have not passed
    lead(su, "U4", code="P71")
    call(su, "U4-c1", "U4", at(DAY - timedelta(days=59)))
    exchange(su, "U4-x1", "U4", "U4-c1", approach="APP_A")
    # U5: enrolled 61 days after the raise: a unit that did not enrol within 60 days
    lead(su, "U5", code="P71", sale=raised + timedelta(days=61))
    call(su, "U5-c1", "U5", at(raised))
    exchange(su, "U5-x1", "U5", "U5-c1", approach="APP_A")
    # U6 removed, U7 marked after the sale, U8 on a group code: none is a unit
    lead(su, "U6", code="P71", removed=True)
    call(su, "U6-c1", "U6", at(raised))
    exchange(su, "U6-x1", "U6", "U6-c1", approach="APP_A")
    lead(su, "U7", code="P71")
    call(su, "U7-c1", "U7", at(raised))
    exchange(su, "U7-x1", "U7", "U7-c1", approach="APP_A", before_sale=False)
    lead(su, "U8", code="NCP")
    call(su, "U8-c1", "U8", at(raised))
    exchange(su, "U8-x1", "U8", "U8-c1", approach="APP_A")
    # an earlier night's row stays as it is
    su.execute(
        "insert into app.approach_stat (pid, objection_theme, approach_code, as_of, leads, enrolled)"
        " values ('P71', 'OBJ_A', 'APP_Z', '2026-11-01', 1, 0)"
    )

    report = write_approach_stats(wconn, as_of=DAY)
    assert (report.units, report.cells, report.rows, report.passed) == (2, 1, 1, 0)
    rows = su.execute(
        "select approach_code, leads, enrolled, rate, gate_passed, example_exchange_ids"
        " from app.approach_stat where pid = 'P71' and as_of = %s", [DAY]
    ).fetchall()  # fmt: skip
    assert rows == [("APP_A", 2, 1, 0.5, False, ["U1-x1", "U5-x1"])]
    write_approach_stats(wconn, as_of=DAY)  # a rerun replaces the day
    assert su.execute("select count(*) from app.approach_stat where pid = 'P71'").fetchone()[0] == 2


def test_approach_stat_gate_passes_with_enough_evidence(su, wconn, personas):
    raised = DAY - timedelta(days=100)
    rows = []
    for approach, n, k in (("APP_A", 30, 15), ("APP_B", 40, 4)):
        for i in range(n):
            lead_id = f"G-{approach}-{i:02d}"
            rows.append((lead_id, approach, raised + timedelta(days=10) if i < k else None))
    for lead_id, approach, sale in rows:
        lead(su, lead_id, code="P72", sale=sale)
        call(su, f"{lead_id}-c", lead_id, at(raised))
        exchange(su, f"{lead_id}-x", lead_id, f"{lead_id}-c", theme="OBJ_B", approach=approach)
    report = write_approach_stats(wconn, as_of=DAY)
    got = dict(
        (r[0], r[1:]) for r in su.execute(
            "select approach_code, leads, enrolled, gate_passed, rate_low, rate_high from app.approach_stat"
            " where pid = 'P72' and as_of = %s", [DAY]
        ).fetchall()
    )  # fmt: skip
    assert report.passed == 1
    assert got["APP_A"][:3] == (30, 15, True) and got["APP_B"][:3] == (40, 4, False)
    assert float(got["APP_A"][3]) < 0.5 < float(got["APP_A"][4])


def test_gaps_the_model_assessed_change_neither_statistic(su, wconn, personas):
    """Skill gaps stored as `ai_assessed` (migration 20261206001200) are the model's judgement: the
    nightly persona_stat and approach_stat come out the same with or without them."""
    raised = DAY - timedelta(days=90)
    lead(su, "AG-1", code="P71", sale=raised + timedelta(days=5))
    lead(su, "AG-2", code="PROV", suggested="P71")
    call(su, "AG-1-c1", "AG-1", at(raised))
    exchange(su, "AG-1-x1", "AG-1", "AG-1-c1", approach="APP_A", outcome="advanced")

    def snapshot() -> tuple:
        write_persona_stats(wconn, NEW, as_of=DAY)
        write_approach_stats(wconn, as_of=DAY)
        rows = su.execute(
            "select approach_code, leads, enrolled, rate, gate_passed, example_exchange_ids"
            " from app.approach_stat where pid = 'P71' and as_of = %s order by approach_code", [DAY]
        ).fetchall()  # fmt: skip
        return stat(su, "P71"), rows

    before = snapshot()
    assert before[0]["leads"] == 1 and before[0]["provisional"] == 1 and len(before[1]) == 1
    detail = Jsonb({"gap_source": "ai_assessed", "confidence": "high"})
    for n, lead_id in enumerate(("AG-1", "AG-2", "AG-1")):
        su.execute(
            "insert into private.lead_item (item_id, lead_id, call_id, call_started_at, kind, category,"
            " quote, method, source, detail)"
            " values (%s, %s, 'AG-1-c1', %s, 'gap', 'GAP_E01', 'Invented line of the lead', %s,"
            " 'ai_assessed', %s)",
            [f"AG-g{n}", lead_id, at(raised), NEW, detail],
        )
    assert snapshot() == before


# ------------------------------------------------------------------ the access check
@pytest.fixture
def access_world(su):
    su.execute(
        "update private.app_flag set value = '\"example.test\"'::jsonb where name = 'allowed_email_domain'"
    )
    ids = {}
    for key, manager in (("mgr", None), ("pa1", "mgr"), ("pa2", None), ("off", None)):
        ids[key] = su.execute(
            "insert into private.person (email, name, manager_email, level, role_hr, is_active)"
            " values (%s, %s, %s, %s, 'IC', %s) returning person_id",
            [f"{key}@example.test", f"Invented {key}", f"{manager}@example.test" if manager else None,
             "L4" if key == "mgr" else "L2", key != "off"],
        ).fetchone()[0]  # fmt: skip
    su.execute(ALLOWLIST_ROW)
    su.execute("insert into private.admin_email (email) values ('adm@example.test')")
    users = ("mgr", "pa1", "pa2", "off", "lead", "adm", "nobody", "dis")
    for i, key in enumerate(users):
        su.execute(
            "insert into private.app_user (user_id, email, disabled_by_admin, disabled_at)"
            " values (%s, %s, %s, %s)",
            [f"00000000-0000-0000-0000-0000000001{i:02d}", f"{key}@example.test", key == "dis",
             datetime.now(UTC) if key == "dis" else None],
        )  # fmt: skip
    su.execute(
        "insert into private.app_user (user_id, email) values ('00000000-0000-0000-0000-000000000199', "
        "'someone@elsewhere.test')"
    )
    lead(su, "AC-1", owner=ids["pa1"], manager=ids["mgr"])
    lead(su, "AC-2", owner=ids["pa2"])
    lead(su, "AC-3")
    lead(su, "AC-4", owner=ids["pa1"], manager=ids["mgr"], removed=True)
    lead(su, "AC-5", owner=ids["off"])
    yield ids
    su.execute("delete from private.leadership_allowlist where email = 'lead@example.test'")
    su.execute("delete from private.admin_email where email = 'adm@example.test'")
    su.execute("update private.app_flag set value = 'null'::jsonb where name = 'allowed_email_domain'")


def test_the_access_check_passes_and_writes_no_log(su, worker_url, example_dir, access_world, wconn):
    logs = su.execute("select count(*) from private.access_log").fetchone()[0]
    counters = su.execute("select count(*) from private.rate_counter").fetchone()[0]
    svc = make_service(worker_url, example_dir)
    assert svc.access_check() == {"users_checked": 9, "differences": 0}
    detail = su.execute(
        "select detail from private.sync_state where lane = 'housekeeping' and source = 'access_check'"
    ).fetchone()[0]
    assert detail["status"] == "ok" and detail["users_checked"] == 9 and detail["users"] == []
    assert su.execute("select count(*) from private.access_log").fetchone()[0] == logs
    assert su.execute("select count(*) from private.rate_counter").fetchone()[0] == counters
    # the request claims are back as they were once the function returns
    with transaction(wconn):
        wconn.execute("select worker.access_check()")
        claims = wconn.execute("select current_setting('request.jwt.claims', true)").fetchone()[0]
    assert not claims
    assert svc.read_monitor().access_check_status == "ok"


def test_the_access_check_finds_a_difference_and_warns(su, worker_url, example_dir, access_world):
    # the lead row names another manager than HR does: the rules and the API now disagree
    su.execute("update private.lead set manager_person_id = %s where lead_id = 'AC-1'", [access_world["pa2"]])
    svc = make_service(worker_url, example_dir)
    with pytest.raises(AccessCheckFailed):
        svc.access_check()
    detail = su.execute(
        "select detail from private.sync_state where lane = 'housekeeping' and source = 'access_check'"
    ).fetchone()[0]
    assert detail["status"] == "failed" and detail["differences"] == 2
    assert sorted((d["expected"], d["api"]) for d in detail["users"]) == [(1, 0), (1, 2)]
    keys = {"user_key", "expected", "api"}
    assert all(len(d["user_key"]) == 16 and set(d) == keys for d in detail["users"])
    assert "example.test" not in str(detail)
    reading = svc.read_monitor()
    assert reading.access_check_status == "failed" and reading.access_check_differences == 2
    assert "access_check_failed" in conditions(reading, 5000.0, svc.monitor_limits)["warnings"]


# ------------------------------------------------------------------ the two alert readings
def test_quote_pass_rate_alerts_only_on_enough_calls(su, worker_url, example_dir):
    lead(su, "QP-1")
    svc = make_service(worker_url, example_dir)

    def calls(n, checked, passed, start):
        for i in range(start, start + n):
            su.execute("insert into private.call (call_id, lead_id, started_at) values (%s, 'QP-1', now())",
                       [f"QP-c{i}"])  # fmt: skip
            su.execute(
                "insert into private.call_analysis (call_id, version, lead_id, card, checks)"
                " values (%s, 1, 'QP-1', '{}', %s)",
                [f"QP-c{i}", Jsonb({"quotes_checked": checked, "quotes_passed": passed})],
            )

    calls(3, 10, 5, 0)  # 50% on three calls: too few to alert
    r = svc.read_monitor()
    assert (r.quote_calls_today, r.quote_pass_rate_today) == (3, 0.5)
    assert "quote_pass_low" not in conditions(r, 5000.0, svc.monitor_limits)["warnings"]
    calls(17, 10, 10, 3)  # 20 calls: 185 of 200 quotes = 92.5%
    r = svc.read_monitor()
    assert r.quote_calls_today == 20 and r.quote_pass_rate_today == pytest.approx(0.925)
    body = conditions(r, 5000.0, svc.monitor_limits)
    assert "quote_pass_low" in body["warnings"] and body["quote_pass_rate"] == 0.925
    calls(100, 10, 10, 20)  # 1185 of 1200 = 98.75%: above the threshold
    assert "quote_pass_low" not in conditions(svc.read_monitor(), 5000.0, svc.monitor_limits)["warnings"]


def test_a_burst_of_lead_opens_alerts_without_saying_who(su, worker_url, example_dir):
    su.execute("delete from private.access_log")
    busy, calm = "00000000-0000-0000-0000-0000000002aa", "00000000-0000-0000-0000-0000000002bb"
    su.execute(
        "insert into private.access_log (user_id, action, lead_id, at)"
        " select %s, 'open_lead', 'LX', now() - interval '10 minutes' from generate_series(1, 201)", [busy]
    )  # fmt: skip
    su.execute(
        "insert into private.access_log (user_id, action, lead_id, at)"
        " select %s, 'open_lead', 'LX', now() - interval '2 hours' from generate_series(1, 300)", [calm]
    )  # fmt: skip
    svc = make_service(worker_url, example_dir)
    r = svc.read_monitor()
    assert (r.lead_open_users_over, r.lead_open_max) == (1, 201)
    body = conditions(r, 5000.0, svc.monitor_limits)
    assert "lead_open_burst" in body["warnings"] and busy not in str(body)
    su.execute("delete from private.access_log where user_id = %s and ctid in"
               " (select ctid from private.access_log where user_id = %s limit 1)", [busy, busy])  # fmt: skip
    r = svc.read_monitor()
    assert (r.lead_open_users_over, r.lead_open_max) == (0, 200)  # 200 is not more than 200
    higher = make_service(worker_url, example_dir, HUB_HEALTH_LEAD_OPENS_MAX="100").read_monitor()
    assert higher.lead_open_users_over == 1
    su.execute("delete from private.access_log")


def test_the_burst_function_takes_only_a_sane_limit(wconn):
    for bad in (0, -1, 100001):
        with pytest.raises(psycopg.errors.InvalidParameterValue), transaction(wconn):
            wconn.execute("select worker.lead_open_burst(%s)", [bad])


# ------------------------------------------------------------------ the export
@pytest.fixture
def app_rows(su):
    su.execute("delete from private.leadership_allowlist")
    su.execute("delete from private.access_log")
    su.execute("delete from private.promise_mark")
    lead(su, "EX-1")
    pid = su.execute(
        "insert into private.person (email, name) values ('pa@example.test', 'Invented PA')"
        " returning person_id"
    ).fetchone()[0]
    su.execute(ALLOWLIST_ROW)
    su.execute(
        "insert into private.owner_alias (alias, person_id, source) values"
        " ('Invented Alias', %s, 'manual'), ('Invented Hr Name', %s, 'hr_name')", [pid, pid]
    )  # fmt: skip
    su.execute(
        "insert into private.promise (lead_id, promise_key, made_by, what, made_on, due_source)"
        " values ('EX-1', 'k1', 'advisor', 'Invented promise', '2026-12-01', 'default_2_working_days')"
    )
    su.execute(
        "insert into private.promise_mark (lead_id, promise_key, marked_by, mark)"
        " values ('EX-1', 'k1', '00000000-0000-0000-0000-0000000003aa', 'sent')"
    )
    su.execute("delete from app.playbook_snippet where text like 'Invented export%%'")
    su.execute("delete from app.program_fact where text like 'Invented export%%'")
    fact = su.execute(
        "insert into app.program_fact (topic, text, value)"
        " values ('fee_plan', 'Invented export fact', '{\"a\": 1}') returning fact_id"
    ).fetchone()[0]
    su.execute(
        "insert into app.playbook_snippet (trigger_kind, trigger_code, text, fact_ids, evidence_exchange_ids)"
        " values ('objection', 'OBJ_A', 'Invented export snippet', %s, %s)", [[fact], ["X-1"]]
    )  # fmt: skip
    su.execute("insert into private.erasure_suppression (lead_id, requested_by) values ('EX-9', 'test')")
    su.execute(
        "insert into private.access_log (user_id, app_role, action, lead_id, filters, rows_returned)"
        " values ('00000000-0000-0000-0000-0000000003aa', 'pa', 'list', null, '{\"q\": \"x\"}', 3)"
    )
    yield
    su.execute("delete from app.playbook_snippet where text like 'Invented export%%'")
    su.execute("delete from app.program_fact where text like 'Invented export%%'")
    su.execute("delete from private.leadership_allowlist")
    su.execute("delete from private.access_log")


DEST = {t: f"example-project.results_x.{t}" for t in TABLES}


def test_the_export_replaces_each_table_and_keeps_dated_copies(su, worker_url, example_dir, app_rows):
    old_copy = DEST["promise_mark"] + "_20261101"
    client = FakeExportClient(existing=[old_copy])
    export = AppTableExport(ExportConfig(DEST, keep_days=7), client)
    svc = make_service(worker_url, example_dir, exports=export)
    report = export.run(svc.connect, Timeouts(), today=DAY)
    assert report.failed == [] and report.copies_deleted == 1 and old_copy not in client.tables
    for table, columns in TABLES.items():
        rows = client.tables[DEST[table]]
        assert all(list(r) == [c.name for c in columns] for r in rows), table
        if table == "access_log":
            assert DEST[table] + "_20261203" not in client.tables  # no dated copy of the log
        else:
            assert client.tables[DEST[table] + "_20261203"] == rows
    assert client.tables[DEST["leadership_allowlist"]][0]["email"] == "lead@example.test"
    assert [r["alias"] for r in client.tables[DEST["owner_alias"]]] == ["Invented Alias"]  # manual rows only
    assert client.tables[DEST["access_log"]][0]["filters"] == '{"q": "x"}'
    snippets = client.tables[DEST["playbook_snippet"]]
    snippet = next(r for r in snippets if r["text"] == "Invented export snippet")
    assert snippet["evidence_exchange_ids"] == ["X-1"] and len(snippet["fact_ids"]) == 1
    assert report.rows["promise_mark"] == 1 and report.rows["erasure_suppression"] == 1
    assert ("replace", DEST["access_log"]) not in client.calls
    assert ("append", DEST["access_log"]) in client.calls

    # one table failing does not stop the others, and the step reports it
    client.fail_on = {DEST["promise_mark"]}
    with pytest.raises(ExportFailed, match="promise_mark"):
        svc.export_app_tables()


def log_rows(su, n: int) -> list[int]:
    return [r[0] for r in su.execute(
        "insert into private.access_log (user_id, app_role, action, lead_id)"
        " select '00000000-0000-0000-0000-0000000004aa', 'pa', 'open_lead', 'LX'"
        " from generate_series(1, %s) returning id", [n]
    ).fetchall()]  # fmt: skip


def kept_id(su) -> int | None:
    row = su.execute(
        "select detail ->> 'last_id' from private.sync_state"
        " where lane = 'housekeeping' and source = 'export_access_log'"
    ).fetchone()
    return None if row is None else int(row[0])


def test_the_access_log_is_appended_in_increments(su, worker_url, example_dir):
    su.execute("delete from private.access_log")
    client = FakeExportClient()
    export = AppTableExport(ExportConfig(DEST), client, log_batch_rows=4)
    svc = make_service(worker_url, example_dir, exports=export)
    sent = lambda: [r["id"] for r in client.tables.get(DEST["access_log"], [])]  # noqa: E731

    # first run: everything so far, in batches of 4, in id order
    first = log_rows(su, 10)
    report = export.run(svc.connect, Timeouts(), today=DAY)
    assert report.failed == [] and report.rows["access_log"] == 10 and report.access_log_batches == 3
    assert sent() == first and kept_id(su) == first[-1]

    # nothing new: nothing sent, nothing moves
    report = export.run(svc.connect, Timeouts(), today=DAY)
    assert report.rows["access_log"] == 0 and sent() == first and kept_id(su) == first[-1]

    # incremental: only the new rows; rows pruned from the database before export leave a gap
    more = log_rows(su, 5)
    su.execute("delete from private.access_log where id = any(%s)", [more[1:3]])
    report = export.run(svc.connect, Timeouts(), today=DAY)
    assert report.rows["access_log"] == 3 and sent() == [*first, more[0], more[3], more[4]]
    assert kept_id(su) == more[4]
    # the earlier rows stay in the destination even after the database prunes them
    su.execute("delete from private.access_log where id = any(%s)", [first])
    export.run(svc.connect, Timeouts(), today=DAY)
    assert sent()[:10] == first


def test_a_failed_load_leaves_the_kept_id_and_is_sent_again(su, worker_url, example_dir):
    su.execute("delete from private.access_log")
    client = FakeExportClient()
    export = AppTableExport(ExportConfig(DEST), client, log_batch_rows=3)
    svc = make_service(worker_url, example_dir, exports=export)
    ids = log_rows(su, 5)
    client.fail_on = {DEST["access_log"]}
    report = export.run(svc.connect, Timeouts(), today=DAY)
    assert report.failed == ["access_log"] and kept_id(su) is None and DEST["access_log"] not in client.tables
    client.fail_on = set()
    export.run(svc.connect, Timeouts(), today=DAY)
    assert [r["id"] for r in client.tables[DEST["access_log"]]] == ids and kept_id(su) == ids[-1]

    # a crash after a load succeeded but before the kept id was written: the batch goes again
    # (at least once; the duplicates carry the same id and can be removed by it)
    more = log_rows(su, 2)
    real_put = export_module.bookkeeping.put_state

    def crash(*a, **k):
        raise RuntimeError("invented crash before the kept id is written")

    export_module.bookkeeping.put_state = crash
    try:
        assert export.run(svc.connect, Timeouts(), today=DAY).failed == ["access_log"]
    finally:
        export_module.bookkeeping.put_state = real_put
    assert kept_id(su) == ids[-1]
    export.run(svc.connect, Timeouts(), today=DAY)
    got = [r["id"] for r in client.tables[DEST["access_log"]]]
    assert got == ids + more + more and len(set(got)) == len(ids) + 2
    assert kept_id(su) == more[-1]
    su.execute("delete from private.access_log")


def test_the_export_is_off_without_destinations(su, worker_url, example_dir, caplog):
    svc = make_service(worker_url, example_dir)
    with caplog.at_level(logging.INFO):
        assert svc.export_app_tables() == {"skipped": "not configured"}
    assert "export: not configured" in caplog.text


def test_export_rows_refuses_any_other_table(wconn):
    for bad in ("app_user", "person", "lead", "access_log", "access_log; drop table x"):
        with pytest.raises(psycopg.errors.InvalidParameterValue), transaction(wconn):
            wconn.execute("select worker.export_rows(%s)", [bad]).fetchall()
    for after, limit in ((-1, 10), (0, 0), (0, 100001), (None, 10)):
        with pytest.raises(psycopg.errors.InvalidParameterValue), transaction(wconn):
            wconn.execute("select worker.export_access_log(%s, %s)", [after, limit]).fetchall()
