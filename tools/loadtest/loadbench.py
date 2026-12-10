"""Timing harness for the load test: calls the api functions the way the web app does.

    python tools/loadtest/loadbench.py --name hub_load [--reps 60] [--cold 5] [--http]
                                       [--target-ms 300] [--out results.json] [--label before]

Runs against a database made by loadgen.py. Every call runs as role ``authenticated`` with the
request's JWT claims set the way PostgREST sets them (one transaction per call, committed, so
the access-log row and the rate counter each read writes are part of the time), for five users:
an advisor with few leads, the advisor with the most leads, the manager with the most team leads,
leadership and admin. The call mix per screen follows web/src/api and web/src/pages:

  Home        me, data_freshness, home_counts, home_breakdown, list_leads (to-do today, 25 rows)
  Leads       lead_filter_options, list_leads (default, each sort, common filters, load more)
  My leads    list_leads (the four working buckets)
  Search      search_leads (a common word, a rare word, a lead id, part of a lead id)
  Calls       recent_calls (first page and the next)
  Personas    personas, persona_page, list_leads (one persona, 25 rows)
  Lead page   open_lead (few calls, many calls, most dials), lead_activity (second page; first
              page of the lead with most dials), call_card
  Admin       admin_ops_status, admin_access_log, admin_unmatched_owners (admin only)

Warm runs repeat the whole mix --reps times, round robin, so no call type has the cache to
itself. Cold runs evict this database's pages from shared buffers (pg_buffercache_evict,
PostgreSQL 17) and open a new connection before each call; the operating system's file cache
stays warm, so "cold" here means cold for Postgres only. Anything whose p95 is over the target
gets its inner query plans captured with auto_explain (ANALYZE, BUFFERS) at notice level, on
this session only. Also measured: the two writes every read makes (rate counter, access log),
the nightly retention prune (worker.prune_retention, rolled back so runs repeat), and with
--http a subset through the real PostgREST from tools/devstack, started on its own ports
against this database and stopped at the end.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import platform
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "pgtest"))
sys.path.insert(0, str(ROOT / "tools" / "devstack"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import loadgen  # noqa: E402

import pgtest  # noqa: E402

ROLES = ("pa_few", "pa_many", "manager", "leadership", "admin")
WORKING = ["dcd", "fu", "int", "ni"]
COLD_CASES = ("home_counts", "home_breakdown", "list_leads default", "lead_filter_options", "open_lead many calls",
              "search common word")
HTTP_CASES = ("home_counts", "list_leads default", "open_lead many calls")


@dataclass
class Case:
    name: str
    screen: str
    fn: str
    args: dict = field(default_factory=dict)


@dataclass
class Actor:
    role: str
    user_id: uuid.UUID
    email: str
    person_id: int | None
    app_role: str
    pod: str | None
    leads_in_scope: int = 0

    def claims(self) -> str:
        return json.dumps({"sub": str(self.user_id), "role": "authenticated", "aud": "authenticated",
                           "email": self.email})


class CallError(Exception):
    pass


def call(conn: psycopg.Connection, actor: Actor, fn: str, args: dict) -> tuple[float, object]:
    """One api call as the actor, in its own committed transaction; returns (seconds, result)."""
    query = sql.SQL("select api.{}({})").format(
        sql.Identifier(fn),
        sql.SQL(", ").join(sql.SQL("{} => %s").format(sql.Identifier(k)) for k in args))
    values = [Jsonb(v) if isinstance(v, (dict, list)) else v for v in args.values()]
    started = time.perf_counter()
    try:
        with conn.transaction():
            conn.execute("select set_config('request.jwt.claims', %s, true)", [actor.claims()])
            conn.execute("set local role authenticated")
            result = conn.execute(query, values).fetchone()[0]
    except psycopg.Error as exc:
        raise CallError(f"{fn}: {exc.sqlstate} {exc.diag.message_primary}") from exc
    return time.perf_counter() - started, result


def percentile(values: list[float], q: float) -> float:
    """Linear interpolation between closest ranks (q in 0..100)."""
    data = sorted(values)
    if not data:
        return float("nan")
    if len(data) == 1:
        return data[0]
    pos = (len(data) - 1) * q / 100
    lo = int(pos)
    hi = min(lo + 1, len(data) - 1)
    return data[lo] + (data[hi] - data[lo]) * (pos - lo)


def summary(samples: list[float]) -> dict:
    ms = [s * 1000 for s in samples]
    return {"n": len(ms), "p50": round(percentile(ms, 50), 1), "p95": round(percentile(ms, 95), 1),
            "p99": round(percentile(ms, 99), 1), "max": round(max(ms), 1) if ms else None,
            "mean": round(statistics.fmean(ms), 1) if ms else None}


# ---------------------------------------------------------------------------
# Who and what to call
# ---------------------------------------------------------------------------

def pick_actors(su: psycopg.Connection) -> dict[str, Actor]:
    rows = {}
    owned = su.execute(
        """select u.user_id, u.email, u.person_id, u.pod, count(l.lead_id) as n
           from private.app_user u
           join private.person p on p.person_id = u.person_id and p.is_active and p.level = 'L2'
           join private.lead l on l.owner_person_id = u.person_id and l.removed_at is null
           group by u.user_id, u.email, u.person_id, u.pod
           order by n, u.email""").fetchall()
    if not owned:
        raise SystemExit("no active advisor owns a lead; generate more leads")
    few, many = owned[0], owned[-1]
    rows["pa_few"] = Actor("pa_few", few[0], few[1], few[2], "pa", few[3])
    rows["pa_many"] = Actor("pa_many", many[0], many[1], many[2], "pa", many[3])
    mgr = su.execute(
        """select u.user_id, u.email, u.person_id, u.pod, count(l.lead_id) as n
           from private.app_user u
           join private.person p on p.person_id = u.person_id and p.level = 'L4'
           left join private.lead l on l.manager_person_id = u.person_id and l.removed_at is null
           group by u.user_id, u.email, u.person_id, u.pod
           order by n desc, u.email limit 1""").fetchone()
    rows["manager"] = Actor("manager", mgr[0], mgr[1], mgr[2], "manager", mgr[3])
    for role, table in (("leadership", "leadership_allowlist"), ("admin", "admin_email")):
        r = su.execute(sql.SQL(
            "select u.user_id, u.email from private.app_user u join private.{} a on a.email = u.email "
            "order by u.email limit 1").format(sql.Identifier(table))).fetchone()
        rows[role] = Actor(role, r[0], r[1], None, role, None)
    return rows


def scope_sql(actor: Actor) -> tuple[str, list]:
    if actor.app_role in ("leadership", "admin"):
        return "l.removed_at is null", []
    return "l.removed_at is null and (l.owner_person_id = %s or l.manager_person_id = %s)", [
        actor.person_id, actor.person_id]


def cases_for(su: psycopg.Connection, actor: Actor, meta: dict) -> list[Case]:
    where, params = scope_sql(actor)
    actor.leads_in_scope = su.execute(f"select count(*) from private.lead l where {where}", params).fetchone()[0]
    few = su.execute(
        f"""select l.lead_id from private.lead l join private.lead_insight li on li.lead_id = l.lead_id
            where {where} and l.n_attempts between 1 and 3 order by l.lead_id limit 1""", params).fetchone()
    many = su.execute(
        f"select l.lead_id from private.lead l where {where} order by l.n_attempts desc, l.lead_id limit 1",
        params).fetchone()
    # 20261212001900: the lead with the most packed dials (open_lead sends at most 400 merged rows)
    dialled = None
    if su.execute("select to_regclass('private.lead_dial') is not null").fetchone()[0]:
        dialled = su.execute(
            f"""select l.lead_id from private.lead l join private.lead_dial d on d.lead_id = l.lead_id
                where {where} order by cardinality(d.dialled_at) desc, l.lead_id limit 1""", params).fetchone()
    card = su.execute(
        f"""select c.call_id from private.call c join private.lead l on l.lead_id = c.lead_id
            where {where} and c.analysis_state = 'ready' order by l.n_attempts desc, c.call_id limit 1""",
        params).fetchone()
    common, rare = meta["common_word"], meta["rare_word"]

    out = [
        Case("me", "shell", "me"),
        Case("data_freshness", "shell", "data_freshness"),
        Case("home_counts", "home", "home_counts"),
        Case("home_breakdown", "home", "home_breakdown"),
        Case("list_leads today queue", "home", "list_leads",
             {"p_filters": {"todo": "today"}, "p_sort": "priority", "p_size": 25}),
        Case("lead_filter_options", "leads", "lead_filter_options"),
        Case("list_leads default", "leads", "list_leads", {"p_filters": {}, "p_sort": "priority", "p_size": 50}),
        Case("list_leads sort last_call", "leads", "list_leads",
             {"p_filters": {}, "p_sort": "last_call", "p_size": 50}),
        Case("list_leads sort entry_date", "leads", "list_leads",
             {"p_filters": {}, "p_sort": "entry_date", "p_size": 50}),
        Case("list_leads sort lead_id", "leads", "list_leads", {"p_filters": {}, "p_sort": "lead_id", "p_size": 50}),
        Case("list_leads stage going_quiet", "leads", "list_leads",
             {"p_filters": {"stages": ["going_quiet"]}, "p_sort": "priority", "p_size": 50}),
        Case("list_leads promises due", "leads", "list_leads",
             {"p_filters": {"todo": "promise"}, "p_sort": "priority", "p_size": 50}),
        Case("list_leads my leads", "my leads", "list_leads",
             {"p_filters": {"buckets": WORKING}, "p_sort": "priority", "p_size": 50}),
        Case("search common word", "search", "search_leads", {"p_q": common}),
        Case("search rare word", "search", "search_leads", {"p_q": rare}),
        Case("recent_calls", "calls", "recent_calls", {"p_cursor": None}),
        Case("personas", "personas", "personas"),
        Case("persona_page", "personas", "persona_page", {"p_pid": "P01"}),
        Case("list_leads one persona", "personas", "list_leads",
             {"p_filters": {"personas": ["P01"]}, "p_sort": "priority", "p_size": 25}),
    ]
    if many:
        out += [Case("search lead id", "search", "search_leads", {"p_q": many[0]}),
                Case("search part of an id", "search", "search_leads", {"p_q": many[0][:5]}),
                Case("open_lead many calls", "lead page", "open_lead", {"p_lead_id": many[0]})]
    if few:
        out.append(Case("open_lead few calls", "lead page", "open_lead", {"p_lead_id": few[0]}))
    if dialled:
        out += [Case("open_lead most dials", "lead page", "open_lead", {"p_lead_id": dialled[0]}),
                Case("lead_activity most dials", "lead page", "lead_activity", {"p_lead_id": dialled[0]})]
    if card:
        out.append(Case("call_card", "lead page", "call_card", {"p_call_id": card[0]}))
    if actor.app_role in ("leadership", "admin"):
        pod_pa = su.execute(
            "select l.pod, l.owner_person_id, count(*) from private.lead l where l.pod is not null "
            "and l.removed_at is null group by 1, 2 order by 3 desc, 1, 2 limit 1").fetchone()
        if pod_pa:
            out += [Case("lead_filter_options one pod", "leads", "lead_filter_options", {"p_pod": pod_pa[0]}),
                    Case("list_leads one pod", "leads", "list_leads",
                         {"p_filters": {"pod": pod_pa[0]}, "p_sort": "priority", "p_size": 50}),
                    Case("list_leads one advisor", "leads", "list_leads",
                         {"p_filters": {"pa": pod_pa[1]}, "p_sort": "priority", "p_size": 50})]
    # 20261216002300: today's call list (the caller's own, one advisor's, the team table) and the brief
    if su.execute("select to_regclass('private.lead_signal') is not null").fetchone()[0]:
        out += [Case("call_list", "home", "call_list"), Case("call_list all", "home", "call_list", {"p_all": True})]
        top = su.execute(
            f"""select l.owner_person_id, l.pod from private.lead l where {where} and l.owner_person_id is not null
                group by 1, 2 order by count(*) desc, 1, 2 limit 1""", params).fetchone()
        if actor.app_role == "manager":
            out.append(Case("call_list_team", "home", "call_list_team"))
        if actor.app_role in ("leadership", "admin") and top and top[1]:
            out.append(Case("call_list_team one pod", "home", "call_list_team", {"p_pod": top[1]}))
        if actor.app_role != "pa" and top:
            out.append(Case("call_list one advisor", "home", "call_list", {"p_pa": top[0]}))
        if few:
            out.append(Case("lead_brief few calls", "home", "lead_brief", {"p_lead_id": few[0]}))
        if many:
            out.append(Case("lead_brief many calls", "home", "lead_brief", {"p_lead_id": many[0]}))
    if actor.app_role == "admin":
        out += [Case("admin_ops_status", "admin", "admin_ops_status"),
                Case("admin_access_log", "admin", "admin_access_log", {"p_size": 50}),
                Case("admin_unmatched_owners", "admin", "admin_unmatched_owners")]
    return out


def add_followups(conn: psycopg.Connection, actor: Actor, cases: list[Case], depth: int) -> list[Case]:
    """Cases that need a cursor from an earlier call: deeper list pages, the next page of recent
    calls and of the lead's activity. The cursors are fetched here, untimed."""
    out = []
    names = {c.name: c for c in cases}
    base = names["list_leads default"]
    cursor = None
    page = 1
    while page < depth:
        _t, res = call(conn, actor, "list_leads", {**base.args, "p_cursor": cursor})
        cursor = res["next_cursor"]
        page += 1
        if cursor is None:
            break
        if page in (2, depth):
            out.append(Case(f"list_leads load more (page {page})", "leads", "list_leads",
                            {**base.args, "p_cursor": cursor}))
    _t, res = call(conn, actor, "recent_calls", {"p_cursor": None})
    if res["next_cursor"]:
        out.append(Case("recent_calls next page", "calls", "recent_calls", {"p_cursor": res["next_cursor"]}))
    if "open_lead many calls" in names:
        lead_id = names["open_lead many calls"].args["p_lead_id"]
        _t, res = call(conn, actor, "open_lead", {"p_lead_id": lead_id})
        nxt = res["activity"]["next_cursor"]
        if nxt:
            out.append(Case("lead_activity next page", "lead page", "lead_activity",
                            {"p_lead_id": lead_id, "p_cursor": nxt}))
    return out


# ---------------------------------------------------------------------------
# Measurements
# ---------------------------------------------------------------------------

def warm_runs(url: str, plan: dict[str, tuple[Actor, list[Case]]], reps: int, budget_s: float, log,
              min_passes: int = 10) -> dict:
    samples: dict[tuple[str, str], list[float]] = {}
    errors: dict[tuple[str, str], str] = {}
    with psycopg.connect(url, autocommit=True) as conn:
        # one untimed pass to warm caches and to estimate each call's cost
        cost: dict[tuple[str, str], float] = {}
        for role, (actor, cases) in plan.items():
            for case in cases:
                try:
                    t, _r = call(conn, actor, case.fn, case.args)
                    cost[(role, case.name)] = t
                except CallError as exc:
                    errors[(role, case.name)] = str(exc)
        per_pass = sum(cost.values())
        passes = max(min(min_passes, reps), min(reps, int(budget_s / per_pass))) if per_pass > 0 else reps
        log(f"  warm: one pass takes {per_pass:.1f} s; running {passes} passes")
        for i in range(passes):
            for role, (actor, cases) in plan.items():
                for case in cases:
                    if (role, case.name) in errors:
                        continue
                    t, _r = call(conn, actor, case.fn, case.args)
                    samples.setdefault((role, case.name), []).append(t)
            if (i + 1) % 10 == 0:
                log(f"    pass {i + 1}/{passes}")
    return {"samples": samples, "errors": errors, "passes": passes}


def evict(su: psycopg.Connection) -> int:
    return su.execute(
        """select count(*) from pg_buffercache b
           where b.reldatabase = (select oid from pg_database where datname = current_database())
             and pg_buffercache_evict(b.bufferid)""").fetchone()[0]


def cold_runs(url: str, plan: dict[str, tuple[Actor, list[Case]]], n: int, log) -> dict:
    out: dict[tuple[str, str], list[float]] = {}
    if n <= 0:
        return out
    with psycopg.connect(url, autocommit=True) as su:
        su.execute("create extension if not exists pg_buffercache")
        for role, (actor, cases) in plan.items():
            for case in cases:
                if case.name not in COLD_CASES:
                    continue
                for _ in range(n):
                    evict(su)
                    with psycopg.connect(url, autocommit=True) as conn:
                        t, _r = call(conn, actor, case.fn, case.args)
                    out.setdefault((role, case.name), []).append(t)
        log(f"  cold: {sum(len(v) for v in out.values())} calls")
    return out


def capture_plans(url: str, actor: Actor, case: Case, min_ms: float) -> str:
    """The inner statements' plans of one call, from auto_explain at notice level (this session only)."""
    notes: list[str] = []
    with psycopg.connect(url, autocommit=True) as conn:
        conn.add_notice_handler(lambda d: notes.append(d.message_primary or ""))
        conn.execute("load 'auto_explain'")
        for setting, value in (("auto_explain.log_min_duration", str(int(min_ms))),
                               ("auto_explain.log_analyze", "on"), ("auto_explain.log_buffers", "on"),
                               ("auto_explain.log_timing", "on"), ("auto_explain.log_nested_statements", "on"),
                               ("auto_explain.log_level", "notice"), ("client_min_messages", "notice")):
            conn.execute("select set_config(%s, %s, false)", [setting, value])
        call(conn, actor, case.fn, case.args)
    return "\n\n".join(notes)


def write_costs(url: str, actor: Actor, n: int) -> dict:
    """The rate-counter upsert and the access-log insert every read makes, each alone, committed."""
    ctx = sql.SQL("row(%s, %s, %s, %s, %s)::private.access_ctx")
    vals = [actor.user_id, actor.email, actor.person_id, actor.app_role, actor.pod]
    rate, logw = [], []
    with psycopg.connect(url, autocommit=True) as conn:
        for _ in range(n):
            t0 = time.perf_counter()
            conn.execute(sql.SQL("select private.rate_check({}, 'list')").format(ctx), vals)
            rate.append(time.perf_counter() - t0)
            t0 = time.perf_counter()
            conn.execute(sql.SQL("select private.log_access({}, 'list', null, %s, 50)").format(ctx),
                         [*vals, Jsonb({"filters": {}, "sort": "priority", "size": 50, "page": False})])
            logw.append(time.perf_counter() - t0)
        sizes = conn.execute(
            "select (select count(*) from private.rate_counter), (select count(*) from private.access_log), "
            "pg_total_relation_size('private.rate_counter'), pg_total_relation_size('private.access_log')"
        ).fetchone()
    return {"rate_check": summary(rate), "log_access": summary(logw),
            "rate_counter_rows": sizes[0], "access_log_rows": sizes[1],
            "rate_counter_bytes": sizes[2], "access_log_bytes": sizes[3]}


def prune_cost(url: str, n: int) -> dict:
    runs = []
    with psycopg.connect(url) as conn:
        for _ in range(n):
            t0 = time.perf_counter()
            counts = conn.execute("select worker.prune_retention()").fetchone()[0]
            runs.append(time.perf_counter() - t0)
            conn.rollback()
    return {"time": summary(runs), "deleted": counts}


# ---------------------------------------------------------------------------
# The HTTP path, through PostgREST
# ---------------------------------------------------------------------------

def http_runs(url: str, name: str, plan: dict[str, tuple[Actor, list[Case]]], reps: int, port: int, log) -> dict:
    import devjwt
    import devstack

    state = ROOT / ".loadtest"
    state.mkdir(exist_ok=True)
    secret = secrets.token_urlsafe(48)
    from psycopg.conninfo import conninfo_to_dict

    params = conninfo_to_dict(url)
    host, pg_port = params.get("host") or "127.0.0.1", params.get("port") or 5432
    conf = state / "postgrest.conf"
    conf.write_text(
        f'db-uri = "postgresql://authenticator@{host}:{pg_port}/{name}"\n'
        'db-schemas = "api, app"\ndb-anon-role = "anon"\ndb-extra-search-path = "extensions"\n'
        f'db-max-rows = 1000\ndb-pool = 10\njwt-secret = "{secret}"\nserver-host = "127.0.0.1"\n'
        f'server-port = {port}\nadmin-server-port = {port + 1}\nlog-level = "warn"\n',
        encoding="utf-8", newline="\n")
    exe = devstack.postgrest_binary()
    env = dict(os.environ)
    if platform.system() == "Windows":
        env["PATH"] = str(pgtest._native_dir() / "bin") + os.pathsep + env.get("PATH", "")
    logpath = state / "postgrest.log"
    logfile = open(logpath, "ab")  # noqa: SIM115 (closed below)
    kwargs: dict = {}
    if platform.system() == "Windows":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    proc = subprocess.Popen([str(exe), str(conf)], stdin=subprocess.DEVNULL, stdout=logfile,
                            stderr=subprocess.STDOUT, env=env, **kwargs)
    out: dict[tuple[str, str], list[float]] = {}
    try:
        try:
            devstack.wait_for(f"http://127.0.0.1:{port + 1}/ready", "PostgREST", timeout=180)
        except SystemExit as exc:
            tail = logpath.read_text(encoding="utf-8", errors="replace")[-2000:]
            raise SystemExit(f"{exc}\n{tail}") from exc
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        now = int(time.time())
        for role, (actor, cases) in plan.items():
            token = devjwt.sign({"sub": str(actor.user_id), "role": "authenticated", "aud": "authenticated",
                                 "email": actor.email, "iat": now, "exp": now + 7200}, secret)
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                       "Accept": "application/json", "Content-Profile": "api"}
            for case in cases:
                if case.name not in HTTP_CASES:
                    continue
                body = json.dumps(case.args)
                for i in range(reps + 1):
                    t0 = time.perf_counter()
                    conn.request("POST", f"/rpc/{case.fn}", body=body, headers=headers)
                    resp = conn.getresponse()
                    data = resp.read()
                    elapsed = time.perf_counter() - t0
                    if resp.status != 200:
                        raise SystemExit(f"PostgREST {case.fn} as {role}: HTTP {resp.status} {data[:300]!r}")
                    if i:  # the first call warms the connection pool and the plan cache
                        out.setdefault((role, case.name), []).append(elapsed)
        conn.close()
        log(f"  http: {sum(len(v) for v in out.values())} calls")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
        logfile.close()
    return out


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def environment(url: str) -> dict:
    with psycopg.connect(url) as conn:
        settings = dict(conn.execute(
            "select name, current_setting(name) from pg_settings where name in ('shared_buffers', "
            "'work_mem', 'effective_cache_size', 'jit', 'max_parallel_workers_per_gather', 'random_page_cost', "
            "'fsync', 'synchronous_commit')").fetchall())
        version = conn.execute("show server_version").fetchone()[0]
        size = conn.execute("select pg_database_size(current_database())").fetchone()[0]
    return {"server_version": version, "settings": settings, "database_bytes": size,
            "cpus": os.cpu_count(), "platform": platform.platform(),
            "free_disk_gb": round(shutil.disk_usage(ROOT).free / 1024 ** 3, 1)}


def table(results: dict, target_ms: float) -> str:
    lines = ["| Screen | Call | Role | n | p50 ms | p95 ms | p99 ms | max ms | p95 vs target |",
             "|---|---|---|---|---|---|---|---|---|"]
    for row in results["warm"]:
        s = row["stats"]
        verdict = "over" if s["p95"] > target_ms else "ok"
        lines.append(f"| {row['screen']} | {row['case']} | {row['role']} | {s['n']} | {s['p50']} | {s['p95']} | "
                     f"{s['p99']} | {s['max']} | {verdict} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", default=loadgen.DB_PREFIX)
    ap.add_argument("--label", default="run")
    ap.add_argument("--reps", type=int, default=60, help="warm passes over the whole mix (at most)")
    ap.add_argument("--min-passes", type=int, default=10, help="warm passes even when over the budget")
    ap.add_argument("--budget-min", type=float, default=25.0, help="time budget for the warm passes")
    ap.add_argument("--cases", default=None, help="only the call types whose name matches this regex")
    ap.add_argument("--plans-max", type=int, default=12,
                    help="capture plans for at most this many slow call types (the worst role of each)")
    ap.add_argument("--cold", type=int, default=5, help="cold samples per cold case and role (0 to skip)")
    ap.add_argument("--depth", type=int, default=20, help="the deepest 'load more' page measured")
    ap.add_argument("--target-ms", type=float, default=300.0)
    ap.add_argument("--roles", default=",".join(ROLES))
    ap.add_argument("--http", action="store_true", help="also time a subset through PostgREST")
    ap.add_argument("--http-port", type=int, default=54341)
    ap.add_argument("--http-reps", type=int, default=30)
    ap.add_argument("--writes", type=int, default=200, help="samples of each read-caused write (0 to skip)")
    ap.add_argument("--prune", type=int, default=3, help="prune runs, each rolled back (0 to skip)")
    ap.add_argument("--no-plans", action="store_true", help="skip auto_explain for calls over the target")
    ap.add_argument("--out", type=Path, default=None, help="write the full results as JSON here")
    args = ap.parse_args(argv)

    name = loadgen.check_name(args.name)
    server = pgtest.server_url()
    url = pgtest._with_dbname(server, name)

    def log(message: str) -> None:
        print(message, flush=True)

    with psycopg.connect(url, autocommit=True) as su:
        meta = {k: v for k, v in su.execute("select key, value from loadtest.meta").fetchall()}
        actors = pick_actors(su)
        wanted = [r.strip() for r in args.roles.split(",") if r.strip()]
        plan = {role: (actors[role], cases_for(su, actors[role], meta)) for role in wanted}
    with psycopg.connect(url, autocommit=True) as conn:
        for _role, (actor, cases) in plan.items():
            cases += add_followups(conn, actor, cases, args.depth)
    if args.cases:
        pattern = re.compile(args.cases)
        for _role, (_actor, cases) in plan.items():
            cases[:] = [c for c in cases if pattern.search(c.name)]
    log(f"{name}: {meta['params']['n_leads']} leads; roles: "
        + ", ".join(f"{r} {a.leads_in_scope} leads" for r, (a, _c) in plan.items()))

    started = datetime.now(UTC)
    warm = warm_runs(url, plan, args.reps, args.budget_min * 60, log, args.min_passes)
    cold = cold_runs(url, plan, args.cold, log)
    results: dict = {"label": args.label, "database": name, "started_at": started.isoformat(),
                     "params": meta["params"], "target_ms": args.target_ms, "environment": environment(url),
                     "actors": {r: {"leads_in_scope": a.leads_in_scope, "app_role": a.app_role}
                                for r, (a, _c) in plan.items()},
                     "passes": warm["passes"], "errors": {f"{r}/{c}": e for (r, c), e in warm["errors"].items()},
                     "warm": [], "cold": [], "http": [], "plans": {}}
    screen_of = {(r, c.name): c.screen for r, (_a, cases) in plan.items() for c in cases}
    for (role, case), samples in warm["samples"].items():
        results["warm"].append({"role": role, "case": case, "screen": screen_of[(role, case)],
                                "stats": summary(samples)})
    for (role, case), samples in cold.items():
        results["cold"].append({"role": role, "case": case, "stats": summary(samples)})

    if not args.no_plans:
        worst: dict[str, dict] = {}
        for r in results["warm"]:
            if r["stats"]["p95"] > args.target_ms and (
                    r["case"] not in worst or r["stats"]["p95"] > worst[r["case"]]["stats"]["p95"]):
                worst[r["case"]] = r
        over = sorted(worst.values(), key=lambda r: -r["stats"]["p95"])[:args.plans_max]
        for row in over:
            actor, cases = plan[row["role"]]
            case = next(c for c in cases if c.name == row["case"])
            results["plans"][f"{row['role']}/{row['case']}"] = capture_plans(url, actor, case, 5)
        log(f"  plans captured for {len(over)} slow calls")
    if args.writes:
        results["writes"] = write_costs(url, plan[wanted[-1]][0], args.writes)
    if args.prune:
        results["prune"] = prune_cost(url, args.prune)
    if args.http:
        http = http_runs(url, name, plan, args.http_reps, args.http_port, log)
        for (role, case), samples in http.items():
            results["http"].append({"role": role, "case": case, "stats": summary(samples)})

    print()
    print(table(results, args.target_ms))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(results, indent=2, default=str) + "\n", encoding="utf-8", newline="\n")
        print(f"\nresults written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
