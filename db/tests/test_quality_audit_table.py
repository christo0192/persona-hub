"""The weekly quality audit's table (migration 20261204001000): private, row-level security on,
reachable only by hub_worker through its view (read and insert, never change or delete), no text
column beyond codes and ids, and pruned after 90 days by worker.prune_retention()."""

from __future__ import annotations

import psycopg
import pytest

API_ROLES = ("anon", "authenticated", "service_role")
COLUMNS = [
    "audit_id", "audit_week", "call_id", "lead_id", "audited_at", "analysis_version", "stratum", "model", "effort",
    "outcome", "persona_stored", "persona_reread", "persona_agrees", "objections_stored", "objections_reread",
    "objections_matched", "promises_stored", "promises_reread", "promises_matched", "quotes_checked",
    "quotes_passed", "tokens",
]  # fmt: skip


def columns(su: psycopg.Connection, schema: str) -> list[str]:
    return [
        r[0]
        for r in su.execute(
            "select a.attname from pg_attribute a where a.attrelid = %s::regclass and a.attnum > 0"
            " and not a.attisdropped order by a.attnum",
            [f"{schema}.quality_audit"],
        ).fetchall()
    ]


def test_the_table_holds_codes_and_counts_only(su):
    assert columns(su, "private") == COLUMNS
    assert columns(su, "worker") == COLUMNS
    rls, owner = su.execute(
        "select relrowsecurity, pg_get_userbyid(relowner) from pg_class where oid = 'private.quality_audit'::regclass"
    ).fetchone()
    assert rls and owner == "hub_api"
    assert su.execute("select obj_description('private.quality_audit'::regclass)").fetchone()[0]


@pytest.mark.parametrize("relation", ["private.quality_audit", "worker.quality_audit"])
def test_no_web_role_can_touch_it(su, relation):
    for role in API_ROLES:
        for privilege in ("select", "insert", "update", "delete", "truncate", "references", "trigger"):
            got = su.execute("select has_table_privilege(%s, %s, %s)", [role, relation, privilege]).fetchone()[0]
            assert got is False, f"{role} has {privilege} on {relation}"


def test_the_worker_reads_and_inserts_through_its_view_only(su):
    def can(relation: str, privilege: str) -> bool:
        return su.execute("select has_table_privilege('hub_worker', %s, %s)", [relation, privilege]).fetchone()[0]

    assert can("worker.quality_audit", "select")
    # insert is granted column by column (never audit_id)
    assert su.execute(
        "select has_any_column_privilege('hub_worker', 'worker.quality_audit', 'insert')"
    ).fetchone()[0]
    for privilege in ("update", "delete", "truncate"):
        assert not can("worker.quality_audit", privilege), privilege
    assert not su.execute(
        "select has_any_column_privilege('hub_worker', 'worker.quality_audit', 'update')"
    ).fetchone()[0]
    for privilege in ("select", "insert", "update", "delete"):
        assert not can("private.quality_audit", privilege), privilege
    assert not su.execute(
        "select has_column_privilege('hub_worker', 'worker.quality_audit', 'audit_id', 'insert')"
    ).fetchone()[0]


def test_the_retention_prune_removes_audit_rows_after_90_days(su):
    with su.transaction(force_rollback=True):
        su.execute("insert into private.lead (lead_id, status_bucket, stage) values ('QA-1', 'fu', 'followup')")
        su.execute(
            "insert into private.call (call_id, lead_id, started_at, duration_ms) values ('QA-C1', 'QA-1', now(), 1)"
        )
        for days in (91, 89):
            su.execute(
                "insert into private.quality_audit (audit_week, call_id, lead_id, stratum, outcome, audited_at)"
                " values (current_date - %s, 'QA-C1', 'QA-1', 'P91', 'ready', now() - make_interval(days => %s))",
                [days, days],
            )
        su.execute("set local role hub_worker")
        counts = su.execute("select worker.prune_retention()").fetchone()[0]
        su.execute("reset role")
        assert counts["quality_audit"] == 1 and set(counts) == {
            "rate_counter", "access_log", "lead_insight_history", "quality_audit"
        }  # fmt: skip
        assert su.execute("select count(*) from private.quality_audit").fetchone()[0] == 1
