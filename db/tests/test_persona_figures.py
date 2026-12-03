"""The persona figures name which row is live and which is the approved analysis (migration
20261207001400_persona_figures): private.persona_figures decides it once, api.personas and
api.persona_page return it as `stats`, who may run what, and the down file. Every figure here is
invented.

The fixture world holds rows without a `source` (approved, as any writer other than the nightly
job): P01 on 30 Nov ("old") and 1 Dec ("latest"), P02 on 1 Dec, P03 none."""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

import pgtest
from helpers import ApiError

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = "20261207001400_persona_figures.sql"
API_ROLES = ("anon", "authenticated", "service_role")
CALLERS = ("pa_a1", "mgr_a", "leader")  # an advisor, a manager and leadership


def stat(pid: str, day: str, stats: dict) -> tuple[str, list]:
    return "insert into app.persona_stat (pid, as_of, stats) values (%s, %s, %s)", [pid, day, Jsonb(stats)]


def nightly(pid: str, day: str, leads: int) -> tuple[str, list]:
    return stat(pid, day, {"leads": leads, "enrolled": 3, "provisional": 2, "source": "nightly",
                           "by_method": {}, "new_method": "example", "new_method_leads": 1})  # fmt: skip


def imported(pid: str, day: str, leads: int) -> tuple[str, list]:
    return stat(pid, day, {"leads": leads, "enrolled": 6, "provisional": 4, "loaded": leads - 1,
                           "provisional_loaded": 4, "source": "earlier_run", "method": "example"})  # fmt: skip


def figures(su, pid: str, *rows) -> dict | None:
    with su.transaction(force_rollback=True):
        for statement, params in rows:
            su.execute(statement, params)
        return su.execute("select private.persona_figures(%s)", [pid]).fetchone()[0]


def both(as_user, key: str, pid: str, *rows) -> tuple[dict | None, dict | None]:
    """`stats` of the persona from the personas list and from its page, for one caller."""
    api = as_user(key)
    listed = api.call("personas", rollback=True, setup=list(rows))
    page = api.call("persona_page", rollback=True, setup=list(rows), p_pid=pid)
    return next(p for p in listed["personas"] if p["pid"] == pid)["stats"], page["stats"]


# ---------------------------------------------------------------------------
# which row is which
# ---------------------------------------------------------------------------


def test_only_approved_rows_the_newest_is_the_main_figure_with_nothing_under_it(su):
    assert figures(su, "P01") == {
        "kind": "approved", "as_of": "2026-12-01", "stats": {"leads": 2, "marker": "latest"}, "approved": None,
    }  # fmt: skip
    assert figures(su, "P02") == {"kind": "approved", "as_of": "2026-12-01", "stats": {"leads": 3}, "approved": None}


def test_the_importers_row_is_approved_too(su):
    got = figures(su, "P03", imported("P03", "2026-10-06", 1200))
    assert got["kind"] == "approved" and got["as_of"] == "2026-10-06" and got["approved"] is None
    assert got["stats"]["leads"] == 1200 and got["stats"]["loaded"] == 1199


def test_no_row_at_all_is_null(su):
    assert figures(su, "P03") is None


def test_both_the_live_row_is_the_main_figure_and_the_approved_row_sits_under_it(su):
    got = figures(su, "P01", nightly("P01", "2026-12-02", 40))
    assert got["kind"] == "live" and got["as_of"] == "2026-12-02"
    assert got["stats"]["leads"] == 40 and got["stats"]["source"] == "nightly"
    assert got["approved"] == {"as_of": "2026-12-01", "stats": {"leads": 2, "marker": "latest"}}


def test_live_wins_even_when_the_approved_row_is_newer(su):
    """An import run for a later as-of day does not push the live figure under it."""
    got = figures(su, "P03", nightly("P03", "2026-12-02", 40), imported("P03", "2026-12-05", 1200))
    assert (got["kind"], got["as_of"], got["approved"]["as_of"]) == ("live", "2026-12-02", "2026-12-05")


def test_only_live_rows_a_database_that_never_had_the_import(su):
    got = figures(su, "P03", nightly("P03", "2026-12-02", 40))
    assert got == {"kind": "live", "as_of": "2026-12-02", "stats": got["stats"], "approved": None}


def test_several_nightly_rows_the_newest_wins(su):
    rows = [nightly("P03", day, n) for day, n in (("2026-12-01", 10), ("2026-12-03", 30), ("2026-12-02", 20))]
    got = figures(su, "P03", *rows, imported("P03", "2026-10-06", 1200), imported("P03", "2026-09-30", 900))
    assert (got["as_of"], got["stats"]["leads"]) == ("2026-12-03", 30)
    assert (got["approved"]["as_of"], got["approved"]["stats"]["leads"]) == ("2026-10-06", 1200)


def test_other_personas_rows_are_never_mixed_in(su):
    got = figures(su, "P03", nightly("P02", "2026-12-02", 40), imported("P01", "2026-12-05", 9))
    assert got is None


# ---------------------------------------------------------------------------
# api.personas and api.persona_page
# ---------------------------------------------------------------------------


CASES = {
    "only approved": ("P01", [], ("approved", "2026-12-01", None)),
    "both": ("P01", [nightly("P01", "2026-12-02", 40)], ("live", "2026-12-02", "2026-12-01")),
    "only live": ("P03", [nightly("P03", "2026-12-02", 40)], ("live", "2026-12-02", None)),
    "several nightly": (
        "P03",
        [nightly("P03", "2026-12-01", 10), nightly("P03", "2026-12-03", 30), nightly("P03", "2026-12-02", 20)],
        ("live", "2026-12-03", None),
    ),
}


@pytest.mark.parametrize("key", CALLERS)
@pytest.mark.parametrize("case", list(CASES))
def test_list_and_page_return_the_same_named_figures_for_every_role(as_user, su, key, case):
    pid, rows, (kind, as_of, approved_as_of) = CASES[case]
    listed, page = both(as_user, key, pid, *rows)
    assert listed == page == figures(su, pid, *rows)
    assert (listed["kind"], listed["as_of"], (listed["approved"] or {}).get("as_of")) == (kind, as_of, approved_as_of)


@pytest.mark.parametrize("key", CALLERS)
def test_a_persona_with_no_figures_is_null_in_both(as_user, key):
    assert both(as_user, key, "P03") == (None, None)


@pytest.mark.parametrize("key", CALLERS)
def test_the_figures_are_the_same_for_every_caller_and_the_scope_counts_are_not(as_user, key):
    """The figures are counted over every lead; only `in_scope` follows the caller."""
    listed, page = both(as_user, key, "P01", nightly("P01", "2026-12-02", 40))
    assert listed["stats"]["leads"] == page["stats"]["leads"] == 40
    pa_page = as_user("pa_a1").call("persona_page", p_pid="P01")
    leader_page = as_user("leader").call("persona_page", p_pid="P01")
    assert pa_page["stats"] == leader_page["stats"]
    assert pa_page["in_scope"]["placed"] <= leader_page["in_scope"]["placed"]


def test_the_only_change_to_the_two_functions_is_the_stats_key():
    up = (ROOT / "supabase/migrations" / MIGRATION).read_text(encoding="utf-8")
    old = (ROOT / "supabase/migrations/20261203000700_app_support.sql").read_text(encoding="utf-8")
    down = (ROOT / "supabase/migrations_down" / MIGRATION).read_text(encoding="utf-8")

    def body(text: str, head: str) -> str:
        start = text.index(head)
        return text[text.index("returns jsonb", start) : text.index("$$;", start)]

    note = "-- 20261207001400: the live figures and the approved analysis, each named\n"
    list_old = """'stats', (
                 select jsonb_build_object('as_of', ps.as_of, 'stats', ps.stats)
                 from app.persona_stat ps
                 where ps.pid = p.pid
                 order by ps.as_of desc
                 limit 1),"""
    page_old = """'stats', (
      select jsonb_build_object('as_of', ps.as_of, 'stats', ps.stats)
      from app.persona_stat ps
      where ps.pid = v_p.pid
      order by ps.as_of desc
      limit 1),"""
    for head, before, after in (
        ("function api.personas()", list_old, note + "               'stats', private.persona_figures(p.pid),"),
        ("function api.persona_page(p_pid text)", page_old, note + "    'stats', private.persona_figures(v_p.pid),"),
    ):
        assert body(up, head) == body(old, head).replace(before, after), head
        assert body(down, head) == body(old, head), head  # the down file restores them exactly


# ---------------------------------------------------------------------------
# privileges
# ---------------------------------------------------------------------------


def test_the_figures_function_is_closed_to_the_api_roles_and_the_worker(su):
    oid = su.execute("select 'private.persona_figures(text)'::regprocedure::oid").fetchone()[0]
    owner, secdef, config = su.execute(
        "select pg_get_userbyid(proowner), prosecdef, proconfig from pg_proc where oid = %s", [oid]
    ).fetchone()
    assert (owner, secdef, config) == ("hub_api", False, ['search_path=""'])
    public = su.execute(
        "select count(*) from aclexplode((select proacl from pg_proc where oid = %s)) a where a.grantee = 0", [oid]
    ).fetchone()[0]
    assert public == 0
    for role in (*API_ROLES, "hub_worker"):
        assert not su.execute("select has_function_privilege(%s, %s, 'execute')", [role, oid]).fetchone()[0], role


@pytest.mark.parametrize("key", [None, "pa_a1", "admin"])
def test_no_web_role_can_call_it_directly(as_user, key):
    with pytest.raises(ApiError) as info:
        as_user(key).query("select private.persona_figures('P01')")
    assert info.value.sqlstate == "42501"


@pytest.mark.parametrize("fn", ["api.personas()", "api.persona_page(text)"])
def test_the_replaced_functions_keep_their_owner_settings_and_grants(su, fn):
    oid = su.execute("select %s::regprocedure::oid", [fn]).fetchone()[0]
    owner, secdef, config = su.execute(
        "select pg_get_userbyid(proowner), prosecdef, proconfig from pg_proc where oid = %s", [oid]
    ).fetchone()
    assert (owner, secdef, config) == ("hub_api", True, ['search_path=""'])
    allowed = {r: su.execute("select has_function_privilege(%s, %s, 'execute')", [r, oid]).fetchone()[0]
               for r in (*API_ROLES, "hub_worker")}  # fmt: skip
    assert allowed == {"anon": False, "authenticated": True, "service_role": False, "hub_worker": False}


# ---------------------------------------------------------------------------
# the down file
# ---------------------------------------------------------------------------


def test_the_down_file_restores_the_newest_row_and_drops_the_function(server):
    name = f"hub_test_{os.getpid()}_figuresdown"
    url = pgtest.create_database(server, name)
    try:
        pgtest.bootstrap(url)
        pgtest.migrate_up(url)
        with psycopg.connect(url, autocommit=True) as su:
            su.execute("insert into app.persona (pid, name) values ('P01', 'Synthetic persona 01')")
            su.execute(*imported("P01", "2026-10-06", 1200))
            su.execute(*nightly("P01", "2026-12-02", 40))
            assert su.execute("select private.persona_figures('P01') ->> 'kind'").fetchone()[0] == "live"
        pgtest.apply_files(url, [pgtest.MIGRATIONS_DOWN_DIR / MIGRATION])
        with psycopg.connect(url, autocommit=True) as su:
            assert su.execute("select to_regprocedure('private.persona_figures(text)')").fetchone()[0] is None
            page_src = "select prosrc from pg_proc where oid = 'api.persona_page(text)'::regprocedure"
            src = su.execute(page_src).fetchone()[0]
            assert "persona_figures" not in src and "order by ps.as_of desc" in src
            rows = su.execute("select count(*) from app.persona_stat").fetchone()[0]
            assert rows == 2  # no row is touched
        pgtest.apply_files(url, [pgtest.MIGRATIONS_DIR / MIGRATION])  # and up again
        with psycopg.connect(url, autocommit=True) as su:
            got = su.execute("select private.persona_figures('P01')").fetchone()[0]
            assert got["kind"] == "live" and got["approved"]["stats"]["leads"] == 1200
    finally:
        pgtest.drop_database(server, name)
