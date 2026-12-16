"""The database layer and the worker role: transactions, timeouts, and least privilege."""

from __future__ import annotations

import psycopg
import pytest
from psycopg import errors

from hub_worker.db import Timeouts, is_transient, transaction


def test_worker_connects_as_its_own_plain_role(wconn):
    user, superuser, bypass = wconn.execute(
        "select current_user, r.rolsuper, r.rolbypassrls from pg_roles r where r.rolname = current_user"
    ).fetchone()
    assert (user, superuser, bypass) == ("hub_worker", False, False)
    memberships = wconn.execute(
        "select count(*) from pg_auth_members m join pg_roles r on r.oid = m.member "
        "where r.rolname = 'hub_worker'"
    ).fetchone()[0]
    assert memberships == 0


def test_transaction_sets_timeouts_for_that_transaction_only(wconn):
    with transaction(wconn, Timeouts(statement_ms=1234, lock_ms=567, idle_in_transaction_ms=8900)):
        got = wconn.execute(
            "select current_setting('statement_timeout'), current_setting('lock_timeout'),"
            " current_setting('idle_in_transaction_session_timeout'), current_setting('search_path')"
        ).fetchone()
    assert got == ("1234ms", "567ms", "8900ms", "")
    after = wconn.execute("select current_setting('statement_timeout')").fetchone()[0]
    assert after != "1234ms"


def test_statement_timeout_cancels_a_slow_statement(wconn):
    with pytest.raises(errors.QueryCanceled), transaction(wconn, Timeouts(statement_ms=200)):
        wconn.execute("select pg_sleep(2)")
    assert not is_transient(errors.QueryCanceled())


def test_failure_rolls_back_everything(wconn, su):
    with pytest.raises(RuntimeError), transaction(wconn):
        wconn.execute("insert into worker.sync_run (lane) values ('facts')")
        raise RuntimeError("boom")
    assert su.execute("select count(*) from private.sync_run").fetchone()[0] == 0


def test_transaction_does_not_nest(wconn):
    with transaction(wconn), pytest.raises(RuntimeError, match="does not nest"), transaction(wconn):
        pass


def test_transaction_needs_autocommit_connection(worker_url):
    with (
        psycopg.connect(worker_url) as conn,
        pytest.raises(RuntimeError, match="autocommit"),
        transaction(conn),
    ):
        pass


@pytest.mark.parametrize(
    "statement",
    [
        "select * from private.lead",
        "select * from private.app_user",
        "select * from app.persona",
        "select api.data_freshness()",
        "select private.current_access()",
    ],
)
def test_worker_cannot_reach_private_app_or_api_directly(wconn, statement):
    with pytest.raises(errors.InsufficientPrivilege), transaction(wconn):
        wconn.execute(statement)


@pytest.mark.parametrize(
    "statement",
    [
        # facts sync never decides analysis state at insert time
        "insert into worker.call (call_id, lead_id, started_at, analysis_state)"
        " values ('C1', 'L1', now(), 'ready')",
        # soft delete only: no deletes of leads, people, calls or aliases
        "delete from worker.lead",
        "delete from worker.person",
        "delete from worker.call",
        "delete from worker.owner_alias",
        # erasure suppression and the calendar are read-only to the worker
        "insert into worker.erasure_suppression (lead_id, requested_by) values ('L1', 'x')",
        "update worker.work_calendar set is_working_day = false",
        # app reference definitions are read-only
        "update worker.persona set name = 'x'",
        # identity columns and keys stay as they are
        "update worker.person set email = 'x@example.test'",
        "update worker.analysis_job set call_id = 'x'",
        # teams: only SQL gives a person their team; the pod leaders are not the worker's
        "update worker.person set team_manager_id = null",
        "update worker.person set team_pod = 'Pod A'",
        "update worker.person set team_from = 'hr'",
        "update worker.pod_member set pa_key = 'x'",
    ],
)
def test_worker_writes_only_what_it_is_granted(wconn, statement):
    with pytest.raises(errors.InsufficientPrivilege), transaction(wconn):
        wconn.execute(statement)


def test_only_the_pause_flag_is_visible_and_writable(wconn, su):
    with transaction(wconn):
        names = [r[0] for r in wconn.execute("select name from worker.app_flag").fetchall()]
    assert names == []  # maintenance, allowed domain and the rest are invisible
    with pytest.raises(errors.WithCheckOptionViolation), transaction(wconn):
        wconn.execute("insert into worker.app_flag (name, value) values ('maintenance_x', 'true')")
    with transaction(wconn):
        wconn.execute("insert into worker.app_flag (name, value) values ('codex_paused_until', 'null')")
    assert (
        su.execute("select count(*) from private.app_flag where name = 'codex_paused_until'").fetchone()[0]
        == 1
    )


def test_no_other_schema_object_is_granted_to_the_worker(su):
    """hub_worker holds privileges only on views in schema worker (and usage on that schema)."""
    rows = su.execute(
        """select n.nspname, c.relname, c.relkind
             from pg_class c join pg_namespace n on n.oid = c.relnamespace
            where has_table_privilege('hub_worker', c.oid, 'select, insert, update, delete')
              and n.nspname not in ('pg_catalog', 'information_schema')"""
    ).fetchall()
    assert rows and all(schema == "worker" and kind == "v" for schema, _, kind in rows)
    for schema in ("private", "api", "app", "auth"):
        assert not su.execute("select has_schema_privilege('hub_worker', %s, 'usage')", [schema]).fetchone()[
            0
        ]


def test_every_worker_view_shows_every_column_of_its_table(su):
    """The views are `select *`, which Postgres freezes at creation: a column added to a table
    later would be invisible to the worker until the view is recreated."""
    views = su.execute(
        """select c.relname, pg_get_viewdef(c.oid)
             from pg_class c join pg_namespace n on n.oid = c.relnamespace
            where n.nspname = 'worker' and c.relkind = 'v'"""
    ).fetchall()
    assert len(views) >= 20
    cols = """select a.attname from pg_attribute a
               where a.attrelid = %s::regclass and a.attnum > 0 and not a.attisdropped order by a.attnum"""
    for view, definition in views:
        source = "app" if f"app.{view}" in definition else "private"
        view_cols = [r[0] for r in su.execute(cols, [f"worker.{view}"]).fetchall()]
        table_cols = [r[0] for r in su.execute(cols, [f"{source}.{view}"]).fetchall()]
        assert view_cols == table_cols, f"worker.{view} does not match {source}.{view}"


def test_new_analysis_columns_are_reachable_and_lead_facts_writable(wconn, su):
    with transaction(wconn):
        wconn.execute("select what, source, detail, minute from worker.lead_item limit 1")
        wconn.execute("select laid_off, removed_at from worker.lead limit 1")
        wconn.execute("select superseded_at from worker.lead_insight_history limit 1")
    su.execute("insert into private.lead (lead_id, status_bucket, stage) values ('LX', 'fu', 'followup')")
    with transaction(wconn):
        wconn.execute("update worker.lead set laid_off = true where lead_id = 'LX'")
    assert su.execute("select laid_off from private.lead where lead_id = 'LX'").fetchone()[0] is True


def test_prune_removes_only_expired_rows(wconn, su):
    su.execute("insert into private.lead (lead_id, status_bucket, stage) values ('LP', 'fu', 'followup')")
    su.execute("delete from private.rate_counter")
    su.execute("delete from private.access_log")
    user = "00000000-0000-0000-0000-00000000000a"
    for days in (3, 1):
        su.execute(
            "insert into private.rate_counter (user_id, action, minute, n)"
            " values (%s, 'list', date_trunc('minute', now() - make_interval(days => %s)), 1)",
            [user, days],
        )
    for days in (91, 89):
        su.execute(
            "insert into private.access_log (user_id, action, at)"
            " values (%s, 'list', now() - make_interval(days => %s))",
            [user, days],
        )
    for n, days in ((1, 31), (2, 29), (3, 0)):
        su.execute(
            "insert into private.lead_insight_history (lead_id, analysed_at, card, superseded_at)"
            " values ('LP', now() - make_interval(days => 100 + %s), '{}',"
            " now() - make_interval(days => %s))",
            [n, days],
        )
    with transaction(wconn):
        counts = wconn.execute("select worker.prune_retention()").fetchone()[0]
    assert counts == {"rate_counter": 1, "access_log": 1, "lead_insight_history": 1, "quality_audit": 0}
    assert su.execute("select count(*) from private.rate_counter").fetchone()[0] == 1
    assert su.execute("select count(*) from private.access_log").fetchone()[0] == 1
    assert su.execute("select count(*) from private.lead_insight_history").fetchone()[0] == 2
    with transaction(wconn):
        again = wconn.execute("select worker.prune_retention()").fetchone()[0]
    assert again == {"rate_counter": 0, "access_log": 0, "lead_insight_history": 0, "quality_audit": 0}
    su.execute("delete from private.rate_counter")
    su.execute("delete from private.access_log")


def test_the_call_list_prune_keeps_seven_days(wconn, su):
    from hub_worker.service import Service

    su.execute("insert into private.lead (lead_id, status_bucket, stage) values ('LCL', 'fu', 'followup')")
    user = "00000000-0000-0000-0000-00000000000b"
    for days in (8, 7, 0):
        su.execute(
            "insert into private.call_list_done (user_id, lead_id, day)"
            " values (%s, 'LCL', private.today_ist() - %s)",
            [user, days],
        )
    assert Service.prune_call_list(None, wconn) == {"call_list_done": 1}  # type: ignore[arg-type]
    kept = su.execute("select private.today_ist() - day from private.call_list_done order by day").fetchall()
    assert [k[0] for k in kept] == [7, 0]
    su.execute("delete from private.lead where lead_id = 'LCL'")


def test_the_worker_can_call_only_its_own_narrow_functions(su):
    rows = su.execute(
        """select n.nspname, p.proname
             from pg_proc p join pg_namespace n on n.oid = p.pronamespace
            where has_function_privilege('hub_worker', p.oid, 'execute')
              and n.nspname in ('private', 'api', 'app', 'worker')
            order by 2"""
    ).fetchall()
    assert rows == [
        ("worker", "access_check"),
        ("worker", "apply_person_teams"),
        ("worker", "archive_changed"),
        ("worker", "archive_docs"),
        ("worker", "archive_sweep"),
        ("worker", "chat_claim"),
        ("worker", "chat_context"),
        ("worker", "chat_finish"),
        ("worker", "chat_group"),
        ("worker", "chat_heartbeat"),
        ("worker", "chat_reclaim"),
        ("worker", "chat_set_question"),
        ("worker", "chat_transcript"),
        ("worker", "chat_tx_fill_done"),
        ("worker", "chat_tx_handoff_put"),
        ("worker", "chat_tx_handoff_want"),
        ("worker", "chat_tx_plan"),
        ("worker", "chat_tx_put"),
        ("worker", "chat_tx_stats"),
        ("worker", "clear_retired"),
        ("worker", "export_access_log"),
        ("worker", "export_rows"),
        ("worker", "lead_load_claim"),
        ("worker", "lead_load_counts"),
        ("worker", "lead_load_decline"),
        ("worker", "lead_load_extend"),
        ("worker", "lead_load_fail"),
        ("worker", "lead_load_finish"),
        ("worker", "lead_load_mark_loaded"),
        ("worker", "lead_load_reclaim"),
        ("worker", "lead_load_scope"),
        ("worker", "lead_open_burst"),
        ("worker", "lock_teams"),
        ("worker", "mark_archived"),
        ("worker", "prune_call_list"),
        ("worker", "prune_chat"),
        ("worker", "prune_chat_tx"),
        ("worker", "prune_dials"),
        ("worker", "prune_india_ids"),
        ("worker", "prune_lead_load"),
        ("worker", "prune_retention"),
        ("worker", "prune_seen"),
        ("worker", "restore_drop"),
        ("worker", "restore_expire"),
        ("worker", "restore_lead_analysis"),
        ("worker", "restore_mark_pending"),
        ("worker", "restore_pending_among"),
        ("worker", "restore_pending_list"),
        ("worker", "restore_record"),
        ("worker", "restore_result"),
        ("worker", "retention_candidates"),
        ("worker", "retention_preview"),
        ("worker", "retire_analysed"),
        ("worker", "retire_check"),
        ("worker", "retire_leads"),
        ("worker", "retired_among"),
        ("worker", "retired_counts"),
        ("worker", "retired_persona_counts"),
        ("worker", "retired_units"),
    ]


def test_the_chat_ledger_is_read_only_and_the_chat_table_unreachable(wconn, su):
    """The worker reads chat's daily ledger and nothing else of chat directly: no view of the
    questions, and the ledger only for select."""
    assert su.execute("select to_regclass('worker.chat_request')").fetchone()[0] is None
    privileges = su.execute(
        "select privilege_type from information_schema.role_table_grants"
        " where grantee = 'hub_worker' and table_schema = 'worker' and table_name = 'chat_usage'"
    ).fetchall()
    assert [p[0] for p in privileges] == ["SELECT"]
    with transaction(wconn):
        wconn.execute("select day, ran, failed from worker.chat_usage limit 1").fetchall()
    for statement in (
        "insert into worker.chat_usage (day) values (current_date)",
        "delete from worker.chat_usage",
        "select * from private.chat_request",
    ):
        with pytest.raises(errors.InsufficientPrivilege), transaction(wconn):
            wconn.execute(statement)


def test_transient_classification():
    assert is_transient(errors.SerializationFailure())
    assert is_transient(errors.DeadlockDetected())
    assert is_transient(psycopg.OperationalError("connection lost"))
    assert not is_transient(errors.UniqueViolation())
    assert not is_transient(errors.InsufficientPrivilege())
    assert not is_transient(ValueError("x"))


def test_the_pod_mapping_is_writable_and_the_leaders_out_of_reach(wconn, su):
    """worker.pod_member (select, insert, update except the key, delete), the person's
    mapped_pod and map_state; no view on the pod leaders or the team switch."""
    su.execute(
        "insert into private.person (email, name, is_active)"
        " values ('advisor.p@example.test', 'Advisor P', true)"
    )
    with transaction(wconn):
        pid = wconn.execute("select person_id from worker.person").fetchone()[0]
        wconn.execute(
            "insert into worker.pod_member (pa_key, pa_name, pod, pod_state, match_state, person_id)"
            " values ('advisor p', 'Advisor P', 'Pod A', 'ok', 'pa_name', %s)",
            [pid],
        )
        wconn.execute("update worker.pod_member set pod = 'Pod B' where pa_key = 'advisor p'")
        wconn.execute("update worker.person set mapped_pod = 'Pod B', map_state = 'pa_name'")
        wconn.execute("delete from worker.pod_member")
        names = {r[0] for r in wconn.execute("select name from worker.app_flag").fetchall()}
    assert "team_source" not in names
    assert not su.execute(
        "select exists (select 1 from pg_class c join pg_namespace n on n.oid = c.relnamespace"
        " where n.nspname = 'worker' and c.relname like 'pod_leader%')"
    ).fetchone()[0]
    with pytest.raises(errors.InsufficientPrivilege), transaction(wconn):
        wconn.execute("select private.apply_person_teams()")
