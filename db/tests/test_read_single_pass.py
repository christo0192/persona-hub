"""20261208001500_read_single_pass changes how three reads are computed, never what they return.

Proof:
  * The old texts of api.lead_filter_options, api.home_breakdown (20261204000900) and
    api.admin_ops_status (20261203000700) are loaded under another schema, hub_old, in the test
    database only, owned by hub_api like the originals. Each case calls the old and the new
    function in the same transaction as the same user, so both see the same rows, the same clock
    override and the same now() (admin_ops_status returns now() and counts "the last 24 hours"),
    and their JSON text must be identical byte for byte. Errors must match too (code, message,
    detail). This runs on data from the load-test generator with invented edge rows added and on
    the dev seed, as every active advisor and manager, an advisor and a manager with no leads,
    leadership and admin, with every pod argument (each pod, a pod with only removed leads, a
    pod that does not exist, and the bad ones).
  * The edge rows give every bucket, every to-do state and reason, every persona group, a
    persona without a definition, leads with no persona row, no owner, no pod, no lead status,
    removed leads, enrolled by flag and by stage, prior customers, sales this month, objections
    the lead raised and ones quoted from an advisor's turn; and for the quality chart, jobs and
    call analyses just before and just after 00:00 IST at both ends of the 7 days and inside it,
    a day with no row, a day whose jobs have no transcript_seen row, failed jobs in the window,
    and quote pass rates that are not numbers.
  * The migration changes nothing else in the catalog entry of each function (arguments,
    result, owner, security definer, search_path, volatility, grants), and its down file puts
    back exactly the earlier texts.
"""

from __future__ import annotations

import json
import os
import re
import sys
import uuid
from datetime import date, datetime, time, timedelta

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

import pgtest
from helpers import IST, ROOT

sys.path.insert(0, str(ROOT / "tools" / "loadtest"))
sys.path.insert(0, str(ROOT / "db" / "seed"))

import loadbench  # noqa: E402
import loadgen  # noqa: E402

import seed  # noqa: E402

NEW = "20261208001500_read_single_pass.sql"
MIGRATIONS = ROOT / "supabase" / "migrations"
DOWN = ROOT / "supabase" / "migrations_down" / NEW
PERF = MIGRATIONS / "20261204000900_read_performance.sql"
APP = MIGRATIONS / "20261203000700_app_support.sql"
# Where each function's previous text is, and how that text starts.
OLD = {
    "lead_filter_options": (PERF, "create or replace function api.lead_filter_options("),
    "home_breakdown": (PERF, "create or replace function api.home_breakdown()"),
    "admin_ops_status": (APP, "create function api.admin_ops_status()"),
}
TODAY = date(2026, 12, 2)
ROLE_KINDS = {"pa", "manager", "leadership", "admin"}


def function_text(path, head: str) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(head)
    end = text.index("\n$$;\n", start) + len("\n$$;\n")
    return text[start:end]


def body(text: str) -> str:
    return text[text.index("as $$\n") + len("as $$\n"):text.rindex("\n$$;")]


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------

def catalog(url: str) -> dict:
    with psycopg.connect(url) as conn:
        rows = conn.execute(
            """select p.proname, p.prosrc, pg_get_function_arguments(p.oid), pg_get_function_result(p.oid),
                      p.prosecdef, p.proconfig, pg_get_userbyid(p.proowner), p.provolatile, p.proacl::text,
                      l.lanname, p.proretset
               from pg_proc p
               join pg_namespace n on n.oid = p.pronamespace
               join pg_language l on l.oid = p.prolang
               where n.nspname = 'api' and p.proname = any (%s)
               order by p.proname""", [list(OLD)]).fetchall()
    return {r[0]: r[1:] for r in rows}


def load_old(url: str) -> None:
    """The previous texts as hub_old.<name>, owned by hub_api, executable by authenticated only."""
    with psycopg.connect(url) as conn:
        conn.execute("create schema hub_old authorization hub_api")
        conn.execute("grant usage on schema hub_old to authenticated")
        conn.execute("set role hub_api")
        for name, (path, head) in OLD.items():
            text = function_text(path, head)
            assert text.count(f"function api.{name}(") == 1
            conn.execute(text.replace(f"function api.{name}(", f"function hub_old.{name}(", 1))
            conn.execute(sql.SQL("revoke all on function {}.{} from public").format(
                sql.Identifier("hub_old"), sql.Identifier(name)))
            conn.execute(sql.SQL("grant all on function {}.{} to authenticated").format(
                sql.Identifier("hub_old"), sql.Identifier(name)))
        conn.execute("reset role")
        conn.commit()


# ---------------------------------------------------------------------------
# Invented edge rows
# ---------------------------------------------------------------------------

def ist(day: date, hh: int = 10, mm: int = 0, ss: int = 0, us: int = 0) -> datetime:
    return datetime.combine(day, time(hh, mm, ss, us), tzinfo=IST)


# id, bucket, stage, enrolled, prior, attempts, connected days ago, follow-up (days from today),
# re-contact (days from today), promise due (days from today, "default" = no stated date, made 3
# days ago), persona code ("-" = no persona row), lead status, pod, owner ("few", "none"),
# removed, sale (days from today)
T, F, N = True, False, None
EDGE_LEADS = [
    ("overdue", "dcd", "followup", F, F, 3, 4, N, N, -1, "P01", "Edge A", "Pod E", "few", F, N),
    ("due-today", "fu", "followup", F, F, 2, 2, N, N, 0, "P02", "Edge A", "Pod E", "few", F, N),
    ("promise-open", "int", "followup", F, F, 2, 1, N, N, 3, "PROV", "Edge B", N, "few", F, N),
    ("promise-default", "dcd", "followup", F, T, 2, 6, N, N, "default", "NCP", N, "Pod E", "few", F, N),
    ("rte", "int", "rte", F, F, 4, 2, N, N, N, "LOG", "Edge B", "Pod E", "few", F, N),
    ("first-call", "dcd", "new", F, F, 0, N, N, N, N, "NMP", N, N, "few", F, N),
    ("waiting", "fu", "later", F, F, 3, 8, N, 5, N, "INSUF", "Edge C", "Pod E", "few", F, N),
    ("waiting-past", "fu", "later", F, F, 3, 8, N, -2, N, "P42", "Edge C", "Pod E", "few", F, N),
    ("followup-due", "dcd", "followup", F, F, 3, 1, -1, N, N, "-", "Edge A", "Pod E", "few", F, N),
    ("going-quiet", "fu", "followup", F, F, 3, 5, N, N, N, N, "Edge A", "Pod E", "few", F, N),
    ("never-connected", "int", "followup", F, F, 2, N, 4, N, N, "P01", "Edge B", N, "few", F, N),
    ("on-track", "int", "followup", F, T, 3, 1, 3, N, N, "P03", "Edge B", "Pod E", "few", F, N),
    ("connected-today", "dcd", "followup", F, F, 3, 0, -2, N, -3, "P01", "Edge A", "Pod E", "few", F, N),
    ("enrolled-flag", "int", "followup", T, F, 5, 2, N, N, 1, "P02", "Edge B", "Pod E", "few", F, -1),
    ("enrolled-stage", "dcd", "enrolled", F, F, 5, 9, N, N, N, "P02", "Edge A", N, "few", F, -40),
    ("enrolled-no-sale", "fu", "enrolled", F, T, 5, 9, N, N, N, "-", N, "Pod E", "few", F, N),
    ("not-interested", "ni", "lost", F, F, 3, 20, N, N, -1, "P01", "Edge D", "Pod E", "few", F, N),
    ("other", "other", "new", F, F, 1, N, N, N, N, N, "Edge E", "Pod E", "few", F, N),
    ("no-owner-1", "dcd", "followup", F, F, 3, 5, N, N, -2, "P01", "Edge A", "Pod E", "none", F, N),
    ("no-owner-2", "fu", "new", F, T, 0, N, N, N, N, "-", N, N, "none", F, N),
    ("no-owner-3", "ni", "lost", T, F, 2, 30, N, N, N, "PROV", "Edge D", "Pod U", "none", F, 0),
    ("removed-1", "dcd", "followup", F, F, 3, 5, N, N, -1, "P01", "Edge R", "Pod R", "few", T, N),
    ("removed-2", "int", "rte", T, T, 3, 2, N, N, N, "NCP", "Edge R", "Pod R", "none", T, -1),
]


def add_edges(url: str) -> None:
    with psycopg.connect(url) as conn:
        few = loadbench.pick_actors(conn)["pa_few"].person_id
        manager = conn.execute(
            "select manager_person_id from private.lead where owner_person_id = %s "
            "and manager_person_id is not null limit 1", [few]).fetchone()
        manager = manager[0] if manager else None
        today = conn.execute("select private.today_ist()").fetchone()[0]
        assert today == TODAY
        for n, (key, bucket, stage, enrolled, prior, attempts, connected, followup, recontact, promise, persona,
                status, pod, owner, removed, sale) in enumerate(EDGE_LEADS, start=1):
            lead_id = f"EDGE-{n:02d}-{key}"
            conn.execute(
                """insert into private.lead (lead_id, owner_person_id, manager_person_id, pod, lead_status,
                       status_bucket, stage, enrolled, prior_customer, n_attempts, n_connected, last_attempt_at,
                       last_connected_at, followup_on, recontact_on, sale_date, removed_at, entry_date)
                   values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                [lead_id, few if owner == "few" else None, manager if owner == "few" else None, pod, status,
                 bucket, stage, enrolled, prior, attempts, 1 if connected is not None else 0,
                 ist(today - timedelta(days=1)) if attempts else None,
                 ist(today - timedelta(days=connected)) if connected is not None else None,
                 today + timedelta(days=followup) if followup is not None else None,
                 today + timedelta(days=recontact) if recontact is not None else None,
                 today + timedelta(days=sale) if sale is not None else None,
                 ist(today - timedelta(days=2)) if removed else None,
                 today - timedelta(days=n)])
            if persona != "-":
                conn.execute(
                    "insert into private.lead_persona (lead_id, persona_code, persona_suggested, method) "
                    "values (%s, %s, %s, 'edge')", [lead_id, persona, "P01" if persona == "PROV" else None])
            if promise is not None:
                default = promise == "default"
                conn.execute(
                    """insert into private.promise (lead_id, promise_key, made_by, what, made_on, due_on, due_source)
                       values (%s, 'edge-1', 'advisor', 'Edge promise', %s, %s, %s)""",
                    [lead_id, today - timedelta(days=3), None if default else today + timedelta(days=promise),
                     "default_2_working_days" if default else "stated"])
                # a marked promise and a kept one never count
                conn.execute(
                    """insert into private.promise (lead_id, promise_key, made_by, what, made_on, due_on, due_source,
                                                    state)
                       values (%s, 'edge-2', 'lead', 'Edge promise', %s, %s, 'stated', 'open'),
                              (%s, 'edge-3', 'lead', 'Edge promise', %s, %s, 'stated', 'kept_in_call')""",
                    [lead_id, today - timedelta(days=9), today - timedelta(days=5),
                     lead_id, today - timedelta(days=9), today - timedelta(days=6)])
                conn.execute(
                    "insert into private.promise_mark (lead_id, promise_key, marked_by, mark) "
                    "values (%s, 'edge-2', %s, 'sent')", [lead_id, uuid.uuid5(uuid.NAMESPACE_URL, "edge-mark")])
            for k, (category, source) in enumerate(
                    [("OBJ_C01", "stated"), ("OBJ_C02", "confirmed_summary"), ("OBJ_C03", "advisor_turn"),
                     (None, "stated"), ("OBJ_C01", "stated")][: 1 + n % 5]):
                conn.execute(
                    """insert into private.lead_item (item_id, lead_id, kind, category, quote, method, source)
                       values (%s, %s, 'objection', %s, 'Edge objection quote', 'edge', %s)""",
                    [f"{lead_id}-o{k}", lead_id, category, source])
            conn.execute(
                """insert into private.lead_item (item_id, lead_id, kind, category, quote, method)
                   values (%s, %s, 'pain', 'OBJ_C09', 'Edge pain quote', 'edge')""", [f"{lead_id}-p", lead_id])
        conn.commit()


def add_chart_edges(url: str) -> None:
    """Rows around 00:00 IST for the 7-day quality chart, a day with no rows, a day whose jobs have
    no transcript_seen row, failed jobs in the window and quote pass rates that are not numbers."""
    first, last = TODAY - timedelta(days=6), TODAY
    one = timedelta(microseconds=1)
    middle = last - timedelta(days=2)
    edges = [
        ist(first, 0) - one,  # 23:59:59.999999 IST the day before the window
        ist(first, 0),  # 00:00 IST, the first instant of the window
        ist(first, 0) + one,
        ist(middle, 0) - one,
        ist(middle, 0),
        ist(last - timedelta(days=1), 12),
        ist(last, 0),
        ist(last, 5, 29, 59, 999999),  # 23:59:59.999999 UTC the day before
        ist(last, 5, 30),  # 00:00 UTC
        ist(last, 23, 59, 59, 999999),  # the last instant of the window
        ist(last + timedelta(days=1), 0),  # the first instant after it
    ]
    empty = TODAY - timedelta(days=4)
    no_seen = TODAY - timedelta(days=1)
    with psycopg.connect(url) as conn:
        lead_id = conn.execute("select lead_id from private.lead where removed_at is null order by lead_id limit 1"
                               ).fetchone()[0]
        for k, at in enumerate(edges):
            for j, (state, seen, rate) in enumerate(
                    [("done", True, Jsonb({"quote_pass_rate": 0.25 + k / 100})),
                     ("done", False, Jsonb({"quote_pass_rate": "0.9"})),
                     ("failed", True, Jsonb({"quote_pass_rate": None})),
                     ("done", True, Jsonb({"other": 1}))]):
                call_id = f"QEDGE-{k:02d}-{j}"
                conn.execute(
                    """insert into private.call (call_id, lead_id, started_at, connected, analysis_state, call_no)
                       values (%s, %s, %s, true, 'ready', 1)""", [call_id, lead_id, at - timedelta(hours=1)])
                conn.execute(
                    """insert into private.analysis_job (call_id, transcript_id, lead_id, state, attempts, created_at,
                                                         started_at, finished_at)
                       values (%s, %s, %s, %s, 1, %s, %s, %s)""",
                    [call_id, f"T-{call_id}", lead_id, state, at - timedelta(minutes=50 + 7 * k + j),
                     at - timedelta(minutes=5), at])
                if seen:
                    conn.execute(
                        """insert into private.transcript_seen (call_id, transcript_id, first_seen_at, state)
                           values (%s, %s, %s, 'job_created')""",
                        [call_id, f"T-{call_id}", at - timedelta(minutes=13 * k + 3 * j + 1)])
                conn.execute(
                    """insert into private.call_analysis (call_id, version, lead_id, card, checks, created_at)
                       values (%s, 1, %s, '{"summary": "Edge call"}', %s, %s)""", [call_id, lead_id, rate, at])
        # a day with no done job and no analysis: move them to the day before
        conn.execute(
            """update private.analysis_job set finished_at = finished_at - interval '1 day'
               where (finished_at at time zone 'Asia/Kolkata')::date = %s""", [empty])
        conn.execute(
            """update private.call_analysis set created_at = created_at - interval '1 day'
               where (created_at at time zone 'Asia/Kolkata')::date = %s""", [empty])
        # a day whose done jobs have no transcript_seen row
        conn.execute(
            """delete from private.transcript_seen t using private.analysis_job j
               where t.call_id = j.call_id and t.transcript_id = j.transcript_id
                 and (j.finished_at at time zone 'Asia/Kolkata')::date = %s""", [no_seen])
        conn.commit()


def add_empty_users(url: str) -> None:
    """An advisor and a manager who sign in and have no lead at all."""
    with psycopg.connect(url) as conn:
        domain = conn.execute("select value #>> '{}' from private.app_flag where name = 'allowed_email_domain'"
                              ).fetchone()[0]
        for key, level in (("edge.advisor.none", "L2"), ("edge.manager.none", "L4")):
            email = f"{key}@{domain}"
            person = conn.execute(
                """insert into private.person (email, name, pa_name, level, role_hr, pod, is_active)
                   values (%s, %s, %s, %s, 'IC', 'Pod Empty', true) returning person_id""",
                [email, f"Edge {key}", f"Edge {key}", level]).fetchone()[0]
            conn.execute(
                "insert into private.app_user (user_id, email, person_id, app_role, is_active) "
                "values (%s, %s, %s, 'pa', true)", [uuid.uuid5(uuid.NAMESPACE_URL, email), email, person])
        conn.commit()


# ---------------------------------------------------------------------------
# Data sets: the load-test generator and the dev seed
# ---------------------------------------------------------------------------

def fill_generated(url: str) -> None:
    p = loadgen.Params(leads=900, today=TODAY, heads=1, managers=3, advisors=12, exited=10, leaders=1, admins=1,
                       pods=3, matched_owners=15, unmatched_owners=6, unmatched_share=0.2,
                       bucket_shares="dcd=0.2,fu=0.15,int=0.15,ni=0.35,other=0.15", analysed_share=0.5,
                       promises_per_analysed=2.5, promise_open_share=0.6, promise_marked_share=0.15,
                       removed_share=0.03, enrolled_share=0.05, prior_customer_share=0.05,
                       stat_days=3, access_log_days=2, access_log_per_user_day=3, rate_counter_days=1,
                       vocabulary=300, sentences=400, personas=4)
    with psycopg.connect(url) as conn:
        loadgen.fill(conn, p, log=lambda _m: None)
        conn.commit()
    add_edges(url)
    add_chart_edges(url)


def fill_seed(url: str) -> None:
    seed.main(["--database-url", url, "--leads", "500", "--seed", "11", "--set-domain"])
    with psycopg.connect(url) as conn:
        conn.execute("insert into private.app_flag (name, value) values ('clock_override', %s) "
                     "on conflict (name) do update set value = excluded.value", [Jsonb("2026-12-02T12:00:00+05:30")])
        conn.execute(
            """insert into private.app_user (user_id, email, person_id, app_role, is_active)
               select md5('seed-user/' || x.email)::uuid, x.email, x.person_id, 'pa', true
               from (select email, person_id from private.person where is_active
                     union all select email, null from private.leadership_allowlist
                     union all select email, null from private.admin_email) as x
               on conflict do nothing""")
        conn.commit()
    add_edges(url)
    add_chart_edges(url)


def prepare(server: str, name: str, fill):
    files = pgtest.migration_files()
    assert NEW in [p.name for p in files], f"{NEW} is missing"
    url = pgtest.create_database(server, name)
    try:
        pgtest.bootstrap(url)
        pgtest.apply_files(url, [p for p in files if p.name < NEW])
        fill(url)
        add_empty_users(url)
        with psycopg.connect(url) as conn:
            conn.execute("update private.rate_limit set per_hour = 1000000")
            conn.commit()
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("vacuum analyze")
        before = catalog(url)
        pgtest.apply_files(url, [p for p in files if p.name == NEW])
        after = catalog(url)
        load_old(url)
    except BaseException:
        pgtest.drop_database(server, name)
        raise
    return url, before, after


@pytest.fixture(scope="module")
def generated(server):
    name = f"hub_test_{os.getpid()}_single_gen"
    yield prepare(server, name, fill_generated)
    pgtest.drop_database(server, name)


@pytest.fixture(scope="module")
def seeded(server):
    name = f"hub_test_{os.getpid()}_single_seed"
    yield prepare(server, name, fill_seed)
    pgtest.drop_database(server, name)


# ---------------------------------------------------------------------------
# Old and new, side by side
# ---------------------------------------------------------------------------

def actors(conn: psycopg.Connection) -> list[loadbench.Actor]:
    """Every user who signs in with a role, as the database resolves it."""
    rows = conn.execute(
        """select u.user_id, u.email, r.person_id, r.app_role, r.pod
           from private.app_user u
           cross join lateral private.resolve_role(u.email) as r
           where not u.disabled_by_admin
           order by r.app_role, u.email""").fetchall()
    return [loadbench.Actor(app_role, user_id, email, person_id, app_role, pod)
            for user_id, email, person_id, app_role, pod in rows if app_role in ROLE_KINDS]


def run(conn: psycopg.Connection, schema: str, fn: str, args: dict) -> tuple:
    query = sql.SQL("select {}.{}({})::text").format(
        sql.Identifier(schema), sql.Identifier(fn),
        sql.SQL(", ").join(sql.SQL("{} => %s").format(sql.Identifier(k)) for k in args))
    try:
        with conn.transaction():
            return ("ok", conn.execute(query, list(args.values())).fetchone()[0])
    except psycopg.Error as exc:
        return ("error", exc.sqlstate, exc.diag.message_primary, exc.diag.message_detail)


def old_and_new(conn: psycopg.Connection, actor: loadbench.Actor, fn: str, args: dict,
                timezone: str | None = None) -> tuple[tuple, tuple]:
    """Both texts in one transaction (same rows, same now()), rolled back afterwards."""
    with conn.transaction(force_rollback=True):
        if timezone:
            conn.execute("select set_config('TimeZone', %s, true)", [timezone])
        conn.execute("select set_config('request.jwt.claims', %s, true)", [actor.claims()])
        conn.execute("set local role authenticated")
        return run(conn, "hub_old", fn, args), run(conn, "api", fn, args)


def cases(conn: psycopg.Connection, actor: loadbench.Actor) -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = [("lead_filter_options", {}), ("home_breakdown", {}), ("admin_ops_status", {})]
    pods = [r[0] for r in conn.execute("select distinct pod from private.lead where pod is not null order by 1")]
    bad = ["", "x" * 101]
    if actor.app_role in ("leadership", "admin"):
        for pod in pods + ["No such pod", "x" * 100] + bad:
            out.append(("lead_filter_options", {"p_pod": pod}))
    else:
        for pod in pods[:1] + bad:
            out.append(("lead_filter_options", {"p_pod": pod}))
    return out


def compare_all(url: str) -> dict[str, int]:
    seen = {"ok": 0, "error": 0, "roles": set()}
    with psycopg.connect(url, autocommit=True) as conn:
        users = actors(conn)
        for actor in users:
            seen["roles"].add(actor.app_role)
            for fn, args in cases(conn, actor):
                old, new = old_and_new(conn, actor, fn, args)
                assert old == new, (actor.email, actor.app_role, fn, args, old, new)
                seen[old[0]] += 1
            if actor.app_role == "admin":
                for tz in ("Asia/Kolkata", "America/Los_Angeles", "Pacific/Kiritimati"):
                    old, new = old_and_new(conn, actor, "admin_ops_status", {}, timezone=tz)
                    assert old[0] == "ok" and old == new, (tz, old, new)
    return seen


def edge_owner(conn: psycopg.Connection) -> loadbench.Actor:
    """The advisor who owns the edge leads."""
    owner = conn.execute("select owner_person_id from private.lead where lead_id like 'EDGE-01-%'").fetchone()[0]
    return next(a for a in actors(conn) if a.person_id == owner and a.app_role == "pa")


def call_new(url: str, role: str, fn: str, args: dict | None = None) -> dict:
    with psycopg.connect(url, autocommit=True) as conn:
        actor = edge_owner(conn) if role == "edge_owner" else loadbench.pick_actors(conn)[role]
        _old, new = old_and_new(conn, actor, fn, args or {})
    assert new[0] == "ok", new
    return json.loads(new[1])


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_the_edge_rows_cover_every_group(generated):
    url, _before, _after = generated
    options = call_new(url, "leadership", "lead_filter_options")
    assert all(b["leads"] > 0 for b in options["buckets"])
    assert all(s["leads"] > 0 for s in options["stages"]), options["stages"]
    assert all(t["leads"] > 0 for t in options["todo"])
    groups = {p["code"]: p["leads"] for p in options["personas"]}
    assert all(groups[g] > 0 for g in ("PROV", "NCP", "LOG", "NMP", "INSUF", "P42"))
    assert len(options["pods"]) >= 4 and len(options["pas"]) >= 10
    assert options["enrolled"]["yes"] > 0 and options["prior_customer"]["yes"] > 0
    few = call_new(url, "edge_owner", "lead_filter_options")
    assert all(s["leads"] > 0 for s in few["stages"]), few["stages"]
    home = call_new(url, "leadership", "home_breakdown")
    assert None in [p["code"] for p in home["persona_mix"]]
    assert None in [o["person_id"] for o in home["by_owner"]]
    assert None in [p["pod"] for p in home["by_pod"]]
    assert None in [s["status"] for s in home["by_status"]]
    assert home["top_objections"] and any(o["enrolled_this_month"] for o in home["by_owner"])
    ops = call_new(url, "admin", "admin_ops_status")
    days = {d["day"]: d for d in ops["daily"]}
    assert len(days) == 7
    empty = days[str(TODAY - timedelta(days=4))]
    assert empty["analysed"] == 0 and empty["median_minutes"] is None and empty["quote_pass_rate"] is None
    no_seen = days[str(TODAY - timedelta(days=1))]
    assert no_seen["analysed"] > 0 and no_seen["median_minutes"] is None
    assert sum(1 for d in days.values() if d["analysed"] > 0 and d["median_minutes"] is not None) >= 4
    assert days[str(TODAY - timedelta(days=6))]["analysed"] > 0 and days[str(TODAY)]["quote_pass_rate"] is not None
    with psycopg.connect(url) as conn:
        removed = conn.execute("select count(*) from private.lead where removed_at is not null").fetchone()[0]
        unowned = conn.execute("select count(*) from private.lead where owner_person_id is null").fetchone()[0]
        unanalysed = conn.execute(
            "select count(*) from private.lead l where not exists "
            "(select 1 from private.lead_insight i where i.lead_id = l.lead_id)").fetchone()[0]
    assert removed > 2 and unowned > 2 and unanalysed > 2


def test_old_and_new_are_identical_on_generated_data(generated):
    url, _before, _after = generated
    seen = compare_all(url)
    assert seen["roles"] == ROLE_KINDS
    assert seen["ok"] > 50 and seen["error"] > 20


def test_old_and_new_are_identical_on_the_seed(seeded):
    url, _before, _after = seeded
    seen = compare_all(url)
    assert seen["roles"] == ROLE_KINDS
    assert seen["ok"] > 30 and seen["error"] > 10


def test_empty_scopes_are_compared(generated):
    url, _before, _after = generated
    with psycopg.connect(url, autocommit=True) as conn:
        empty = [a for a in actors(conn) if a.email.startswith("edge.")]
        assert {a.app_role for a in empty} == {"pa", "manager"}
        for actor in empty:
            for fn in ("lead_filter_options", "home_breakdown"):
                old, new = old_and_new(conn, actor, fn, {})
                assert old[0] == "ok" and old == new
                result = json.loads(new[1])
                if fn == "lead_filter_options":
                    assert result["total"] == 0 and result["pas"] == (None if actor.app_role == "pa" else [])
                else:
                    assert result["persona_mix"] == [] and result["top_objections"] == []


def test_catalog_entries_are_unchanged(generated, seeded):
    for _url, before, after in (generated, seeded):
        assert set(before) == set(after) == set(OLD)
        for name in OLD:
            # everything but the text: arguments, result, definer, search_path, owner, volatility,
            # grants, language, set-returning
            assert before[name][1:] == after[name][1:], name
            assert before[name][0] != after[name][0], f"{name} was not replaced"
            assert after[name][3] is True and after[name][4] == ['search_path=""'] and after[name][5] == "hub_api"


def test_the_down_file_puts_back_the_earlier_texts(generated):
    url, before, after = generated
    down = DOWN.read_text(encoding="utf-8")
    for name, (path, head) in OLD.items():
        assert body(function_text(path, head)) == before[name][0].strip("\n")
        assert head.replace("create function", "create or replace function") in down
    pgtest.apply_files(url, [DOWN])
    try:
        assert catalog(url) == before
    finally:
        pgtest.apply_files(url, [MIGRATIONS / NEW])
    assert catalog(url) == after


def test_the_migration_has_no_dynamic_sql_and_logs_as_before():
    text = (MIGRATIONS / NEW).read_text(encoding="utf-8")
    for name in OLD:
        new_body = body(function_text(MIGRATIONS / NEW, f"create or replace function api.{name}("))
        old_body = body(function_text(*OLD[name]))
        assert new_body.count("private.log_access(") == old_body.count("private.log_access(")
        assert new_body.count("private.rate_check(") == old_body.count("private.rate_check(") == 1
        assert new_body.count("private.in_scope(") >= old_body.count("private.in_scope(")
        assert "execute" not in new_body.lower() and "format(" not in new_body.lower()
    assert not re.search(r"^\s*(create|drop)\s+index\b|^\s*(grant|revoke)\b", text, re.I | re.M)
