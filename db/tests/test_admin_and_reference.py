"""Admin subset, the maintenance flag, data freshness and the app reference tables."""

from __future__ import annotations

import psycopg
import pytest

from helpers import ApiError, expect_error


def test_allowlist_add_list_remove(as_user, su):
    leader = as_user("leader")
    try:
        assert leader.call("admin_add_leadership", p_email="  New.Person@Example.Test ", p_note="synthetic")["ok"]
        emails = [r["email"] for r in leader.call("admin_list_leadership")]
        assert "new.person@example.test" in emails
        row = su.execute("select added_by, note from private.leadership_allowlist where email = %s",
                         ["new.person@example.test"]).fetchone()
        assert row == ("leader@example.test", "synthetic")
        as_user("admin").call("admin_remove_leadership", p_email="new.person@example.test")
        assert "new.person@example.test" not in [r["email"] for r in leader.call("admin_list_leadership")]
    finally:
        su.execute("delete from private.leadership_allowlist where email = 'new.person@example.test'")
    expect_error("not_found", leader.call, "admin_remove_leadership", p_email="nobody.here@example.test")


@pytest.mark.parametrize("email", ["someone@elsewhere.test", "not-an-email", "", None, "a@b@example.test",
                                   "x" * 250 + "@example.test"])
def test_allowlist_only_takes_company_addresses(as_user, email):
    expect_error("invalid_argument", as_user("admin").call, "admin_add_leadership", rollback=True, p_email=email)


def test_admin_cannot_disable_self_and_unknown_user(as_user):
    admin = as_user("admin")
    expect_error("invalid_argument", admin.call, "admin_set_user_disabled", rollback=True,
                 p_email="ADMIN@example.test", p_disabled=True)
    expect_error("not_found", admin.call, "admin_set_user_disabled", rollback=True,
                 p_email="never.signed.in@example.test", p_disabled=True)


def test_unmatched_owners(as_user, world):
    result = as_user("admin").call("admin_unmatched_owners")
    assert {"owner_name_raw": "Unmatched Owner One", "leads": 3} in result["unmatched"]
    no_manager = {r["person_id"]: r["leads"] for r in result["no_manager"]}
    assert no_manager[world.person_ids["pa_solo"]] == 2


def test_add_owner_alias(as_user, su, world):
    admin = as_user("admin")
    try:
        admin.call("admin_add_owner_alias", p_alias=" Unmatched Owner One ", p_person_id=world.person_ids["pa_a1"])
        row = su.execute("select person_id, source from private.owner_alias where alias = 'Unmatched Owner One'"
                         ).fetchone()
        assert row == (world.person_ids["pa_a1"], "manual")
    finally:
        su.execute("delete from private.owner_alias")
    expect_error("not_found", admin.call, "admin_add_owner_alias", rollback=True, p_alias="X", p_person_id=999999)
    expect_error("invalid_argument", admin.call, "admin_add_owner_alias", rollback=True, p_alias=" ",
                 p_person_id=world.person_ids["pa_a1"])


def test_maintenance_blocks_writes_not_reads(as_user, world):
    setup = [("update private.app_flag set value = 'true' where name = 'maintenance'", [])]
    pa = as_user("pa_a1")
    lead = "T-A1-002"
    expect_error("maintenance", pa.call, "mark_promise", rollback=True, setup=setup,
                 p_lead_id=lead, p_promise_key=world.open_promise[lead], p_mark="sent")
    expect_error("maintenance", as_user("admin").call, "admin_add_leadership", rollback=True, setup=setup,
                 p_email="z@example.test")
    assert pa.call("data_freshness", rollback=True, setup=setup)["maintenance"] is True
    assert pa.call("home_counts", rollback=True, setup=setup)["in_scope"] == 5


@pytest.mark.parametrize(
    ("finished_ago", "level"),
    [(None, "red"), ("30 minutes", "fresh"), ("3 hours", "amber"), ("7 hours", "red")],
)
def test_data_freshness_levels(as_user, finished_ago, level):
    setup = [("delete from private.sync_run", [])]
    if finished_ago:
        setup.append((
            "insert into private.sync_run (lane, started_at, finished_at, status) "
            "values ('facts', now() - %s::interval - interval '5 minutes', now() - %s::interval, 'ok')",
            [finished_ago, finished_ago]))
    setup.append((
        "insert into private.analysis_job (call_id, transcript_id, state, finished_at) values "
        "('C-x1', 't1', 'done', now() - interval '10 minutes'), ('C-x2', 't2', 'queued', null), "
        "('C-x3', 't3', 'delayed', null)", []))
    result = as_user("pa_a1").call("data_freshness", rollback=True, setup=setup)
    assert result["facts_level"] == level
    assert result["analysis_waiting"] == 1 and result["analysis_delayed"] == 1
    assert result["analysed_through"] is not None


@pytest.fixture
def reference_rows(su, world):
    su.execute("insert into app.persona (pid, name) values ('P91', 'Synthetic persona 91') on conflict do nothing")
    su.execute("delete from app.program_fact")
    su.execute("delete from app.playbook_snippet")
    # Facts are shown only once approved (20261203000700); the draft must stay hidden.
    su.execute("insert into app.program_fact (topic, text, approved_by, approved_at) values "
               "('fee_plan', 'Synthetic fact, current', 'fixture', now())")
    su.execute("insert into app.program_fact (topic, text, valid_from, valid_to, approved_by, approved_at) values "
               "('fee_plan', 'Synthetic fact, expired', now() - interval '2 days', now() - interval '1 day', "
               "'fixture', now() - interval '2 days')")
    su.execute("insert into app.program_fact (topic, text) values ('fee_plan', 'Synthetic fact, draft')")
    su.execute("insert into app.playbook_snippet (pid, trigger_kind, trigger_code, text, active) values "
               "('P91', 'objection', 'OBJ_C01', 'Synthetic active snippet', true), "
               "('P91', 'objection', 'OBJ_C01', 'Synthetic draft snippet', false)")
    yield
    su.execute("delete from app.playbook_snippet")
    su.execute("delete from app.program_fact")
    su.execute("delete from app.persona where pid = 'P91'")


def test_reference_tables_for_active_users(as_user, reference_rows):
    pa = as_user("pa_a1")
    assert pa.query("select pid from app.persona where pid = 'P91'") == [("P91",)]
    assert pa.query("select text from app.program_fact") == [("Synthetic fact, current",)]
    assert pa.query("select text from app.playbook_snippet") == [("Synthetic active snippet",)]


@pytest.mark.parametrize("key", ["nobody", "pa_left", "pa_disabled", "outsider"])
def test_reference_tables_hidden_from_users_without_a_role(as_user, reference_rows, key):
    api = as_user(key)
    for table in ("persona", "persona_stat", "approach_stat", "program_fact", "playbook_snippet"):
        assert api.query(f"select * from app.{table}") == []


def test_reference_tables_read_only_and_closed_to_anon(as_user, reference_rows):
    with pytest.raises(ApiError) as info:
        as_user(None).query("select * from app.persona")
    assert info.value.sqlstate == "42501"
    pa = as_user("pa_a1")
    for statement in ("insert into app.persona (pid, name) values ('P92', 'x')",
                      "update app.persona set name = 'x'",
                      "delete from app.program_fact"):
        with pytest.raises(ApiError) as info:
            pa.query(statement)
        assert info.value.sqlstate == "42501"


PRIVATE_TABLES = [
    "person", "owner_alias", "app_user", "leadership_allowlist", "admin_email", "lead", "lead_persona",
    "india_lead_id", "transcript_seen", "analysis_job", "lead_insight", "lead_insight_history", "promise",
    "promise_mark", "call", "call_analysis", "lead_item", "activity_event", "objection_exchange", "work_calendar",
    "rate_limit", "rate_counter", "app_flag", "access_log", "sync_state", "sync_run", "erasure_suppression",
    # 20261204001000_quality: the weekly quality audit
    "quality_audit",
    # 20261207001300_not_enrolled: what the advisor said or did not do
    "advisor_factor",
    # 20261212001900_lead_dials: the dials without a call row, packed one row a lead
    "lead_dial",
    # 20261213002000_lead_chat: questions and answers, the daily ledger, per-user day counts
    "chat_request", "chat_usage", "chat_user_day",
    # 20261214002100_chat_transcripts: the transcript store (leads, calls, misses), the group figures' cache
    "chat_tx_lead", "chat_tx_call", "chat_tx_miss", "chat_group_cache", "chat_group_cache_reset",
    # 20261216002300_call_list: the latest analysed call's signals, the "Called" ticks
    "lead_signal", "call_list_done",
    # 20261215002200_pod_teams: the stored pod mapping and the pod leader decisions
    "pod_member", "pod_leader",
    # 20261219002600_exports: the export runs
    "export_run",
    # 20261222002900_lead_retention: the leads the nightly retention step removed (ids only)
    "lead_retired",
    # 20261223003000_analysis_archive: what the warehouse archive holds per lead (digest and times)
    "lead_archive_mark",
    # 20261224003100_retire_analysed: the text-free exchanges of leads removed with their analysis
    "retired_exchange",
    # 20261225003200_lead_load: the asks to load a lead again (the id only when the dashboard holds it)
    "lead_load_request",
]


def test_private_table_list_is_complete(su):
    tables = {r[0] for r in su.execute(
        "select tablename from pg_tables where schemaname = 'private'").fetchall()}
    assert tables == set(PRIVATE_TABLES)


def test_second_and_third_walls(su, world):
    """If schema usage were granted by mistake, table grants still refuse; if a table grant
    were added too, RLS with no policies still returns nothing."""
    with su.transaction(force_rollback=True):
        su.execute("grant usage on schema private to authenticated")
        su.execute("set local role authenticated")
        for table in PRIVATE_TABLES:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with su.transaction():
                    su.execute(f"select 1 from private.{table} limit 1")
        su.execute("reset role")
        su.execute("grant select on private.lead to authenticated")
        su.execute("set local role authenticated")
        assert su.execute("select count(*) from private.lead").fetchone()[0] == 0


@pytest.mark.parametrize("table", PRIVATE_TABLES)
@pytest.mark.parametrize("key", ["pa_a1", "leader", "admin", None])
def test_direct_access_to_private_tables_is_denied(as_user, table, key):
    api = as_user(key)
    for statement in (
        f"select * from private.{table} limit 1",
        f"insert into private.{table} default values",
        f"update private.{table} set ctid = ctid",
        f"delete from private.{table}",
        f"truncate private.{table}",
    ):
        with pytest.raises(ApiError) as info:
            api.query(statement)
        assert info.value.sqlstate == "42501", (statement, info.value)
