"""monitor_schedule.py: the statements, the refusals, idempotence with a fake connection, masking,
and (on the test server) the catalog queries and the job's command against stand-ins of pg_cron,
pg_net and the vault, which the test server does not have."""

from __future__ import annotations

import contextlib
import dataclasses
import os
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import deploylib
import monitor_schedule as ms
import pgtest
import verify
from conftest import ROOT, as_url, write_env
from deploylib import ToolError

REF = "abcdefghij0123456789"
TOKEN = "Tk_0123456789abcdefghijklmnopqrstuvwxyz-ABCD"
URL = "https://monitor.example.workers.dev/run"
DB_PASSWORD = "db-pass-word-9"
DB_URL = f"postgresql://postgres.{REF}:{DB_PASSWORD}@aws-0-xx.pooler.supabase.com:5432/postgres"

FUNCTIONS = {
    "cron.schedule": [("text,text,text", "job_name,schedule,command", 0, True),
                      ("text,text", "schedule,command", 0, True)],
    "cron.unschedule": [("text", "job_name", 0, True), ("bigint", "job_id", 0, True)],
    "net.http_post": [("text,jsonb,jsonb,jsonb,integer", "url,body,params,headers,timeout_milliseconds", 4, True)],
}
VAULT_FUNCTIONS = {
    "vault.create_secret": [("text,text,text,uuid", "new_secret,new_name,new_description,new_key_id", 3, True)],
    "vault.update_secret": [("uuid,text,text,text,uuid", "secret_id,new_secret,new_name,new_description,new_key_id",
                             4, True)],
}
RELATIONS = {
    "cron.job": (["jobid", "schedule", "command", "nodename", "database", "username", "active", "jobname"], True, True),
    "cron.job_run_details": (["jobid", "runid", "job_pid", "database", "username", "command", "status",
                              "return_message", "start_time", "end_time"], True, True),
    "net._http_response": (["id", "status_code", "content_type", "headers", "content", "timed_out", "error_msg",
                            "created"], True, True),
}
VAULT_RELATIONS = {
    "vault.secrets": (["id", "name", "description", "secret", "key_id", "nonce", "created_at", "updated_at"],
                      True, True),
    "vault.decrypted_secrets": (["id", "name", "description", "secret", "decrypted_secret", "key_id", "nonce",
                                 "created_at", "updated_at"], True, False),
}
HTTP_POST = "net.http_post(url text, body jsonb, params jsonb, headers jsonb, timeout_milliseconds integer)"


def R(role, kind, name, *, usage=True, owner_ours=True, grants=1, foreign=0) -> verify.Reach:
    """An invented row of verify.EXTENSION_REACH_SQL (by default: ours, so revocable)."""
    schema = name if kind == "schema" else name.split(".", 1)[0]
    return verify.Reach(role, kind, name, schema, usage, owner_ours, grants, foreign)


def platform(role, kind, name) -> verify.Reach:
    """A pg_net platform default: owned and granted by a role that is not ours."""
    return R(role, kind, name, owner_ours=False, grants=1, foreign=1)


# what a setup may grant the API roles when pg_net is created (revocable: granted by this role)
NET_GRANTS = [R("anon", "function", HTTP_POST), R("anon", "schema", "net"),
              R("authenticated", "function", HTTP_POST), R("authenticated", "schema", "net")]
# the same, as the hosted platform leaves it (owned and granted by its own role: not revocable)
NET_DEFAULTS = [platform("anon", "function", HTTP_POST), platform("anon", "schema", "net"),
                platform("anon", "table", "net._http_response"),
                platform("authenticated", "function", HTTP_POST), platform("authenticated", "schema", "net"),
                platform("authenticated", "table", "net._http_response")]


class FakeDb:
    """Answers the tool's queries from plain state, applies the effect of each statement it runs,
    and records the statements and the transaction's begin, commit or rollback."""

    def __init__(self, *, available=None, installed=None, timezone="GMT", cron_database="postgres", roles=None,
                 jobs=None, vault=None, grants=None, stuck=(), lose_usage_on_revoke=False):
        self.available = dict(available if available is not None else {"pg_cron": "1.6", "pg_net": "0.20",
                                                                         "supabase_vault": "0.3"})
        self.installed = dict(installed if installed is not None else {"supabase_vault": "0.3"})
        self.timezone, self.cron_database = timezone, cron_database
        self.roles = set(roles if roles is not None else ("anon", "authenticated"))
        self.jobs: dict[str, ms.Job] = dict(jobs or {})
        self.vault: dict[str, tuple[str, str]] = dict(vault or {})  # name -> (id, value)
        self.grants: list[verify.Reach] = list(grants or [])
        self.stuck = set(stuck)  # names whose grants this role cannot revoke (platform defaults never go)
        self.lose_usage_on_revoke = lose_usage_on_revoke
        self.usage = {"cron": True, "net": True, "vault": True}
        self.ran: list[tuple[str, object]] = []
        self.events: list[str] = []

    @contextlib.contextmanager
    def transaction(self):
        self.events.append("begin")
        try:
            yield
        except BaseException:
            self.events.append("rollback")
            raise
        self.events.append("commit")

    def _functions(self):
        out = dict(VAULT_FUNCTIONS) if "supabase_vault" in self.installed else {}
        if "pg_cron" in self.installed:
            out.update({k: v for k, v in FUNCTIONS.items() if k.startswith("cron.")})
        if "pg_net" in self.installed:
            out.update({k: v for k, v in FUNCTIONS.items() if k.startswith("net.")})
        return out

    def _relations(self):
        out = dict(VAULT_RELATIONS) if "supabase_vault" in self.installed else {}
        if "pg_cron" in self.installed:
            out.update({k: v for k, v in RELATIONS.items() if k.startswith("cron.")})
        if "pg_net" in self.installed:
            out.update({k: v for k, v in RELATIONS.items() if k.startswith("net.")})
        return out

    def rows(self, sql, params=None):
        if sql == ms.Q_AVAILABLE:
            return list(self.available.items())
        if sql == ms.Q_INSTALLED:
            return list(self.installed.items())
        if sql == ms.Q_FUNCTIONS:
            return [(name, *f) for name, fs in self._functions().items() for f in fs]
        if sql == ms.Q_RELATIONS:
            return [(name, cols, sel, dele) for name, (cols, sel, dele) in self._relations().items()]
        if sql == ms.Q_SCHEMAS:
            present = {n.split(".")[0] for n in self._relations()}
            return [(n, u) for n, u in self.usage.items() if n in present]
        if sql == ms.Q_ROLES:
            return [(r,) for r in sorted(self.roles)]
        if sql == ms.Q_SETTINGS:
            tz = self.timezone if "pg_cron" in self.installed else None
            return [(tz, self.cron_database, "postgres")]
        if sql == ms.Q_JOBS:
            return [(n, j.schedule, j.command, j.active) for n, j in self.jobs.items() if n in params[0]]
        if sql == ms.Q_VAULT:
            return [(n, i, ms.digest(v)) for n, (i, v) in self.vault.items() if n in params[0]]
        if sql == verify.EXTENSION_REACH_SQL:
            assert {k: params[k] for k in ("roles", "schemas", "extensions")} == {
                "roles": ["anon", "authenticated"], "schemas": ["cron", "net", "vault"],
                "extensions": ["pg_cron", "pg_net", "supabase_vault"]}
            assert {"anon", "authenticated", "hub_api", "hub_worker"} <= set(params["ours"])
            return [dataclasses.astuple(g) for g in sorted(self.grants, key=lambda g: (g.role, g.kind, g.name))]
        raise AssertionError(f"unexpected query: {sql[:60]}")

    def run(self, sql, params=None):
        self.ran.append((sql, params))
        m = re.fullmatch(r"create extension if not exists (\w+) with schema (\w+)", sql)
        if m:
            self.installed[m[1]] = self.available[m[1]]
        elif sql == "select vault.create_secret(%s, %s, %s)":
            self.vault[params[1]] = (str(uuid.uuid4()), params[0])
        elif sql == "select vault.update_secret(%s::uuid, %s, %s, %s)":
            assert self.vault[params[2]][0] == params[0]
            self.vault[params[2]] = (params[0], params[1])
        elif sql.startswith("revoke all on "):
            name = sql.split(" ", 4)[4].rsplit(" from ", 1)[0]
            self.grants = [g for g in self.grants if g.name != name or name in self.stuck or g.platform_default]
            if self.lose_usage_on_revoke:
                self.usage["net"] = False
        elif sql == "select cron.schedule(%s, %s, %s)":
            old = self.jobs.get(params[0])
            self.jobs[params[0]] = ms.Job(params[1], params[2], old.active if old else True)
        elif sql == "select cron.unschedule(%s)":
            del self.jobs[params[0]]
        elif sql == "delete from vault.secrets where name = %s":
            self.vault.pop(params[0], None)
        else:
            raise AssertionError(f"unexpected statement: {sql[:60]}")


def quiet(*_a):
    return None


# --- statements -----------------------------------------------------------------------------


def test_the_monitor_job_reads_url_and_token_from_the_vault_when_it_runs():
    cmd = ms.monitor_command()
    assert cmd.startswith("select net.http_post(url := (select decrypted_secret from vault.decrypted_secrets "
                          "where name = 'persona_hub_monitor_url'), ")
    assert "body := '{}'::jsonb" in cmd
    assert "'Authorization', 'Bearer' || ' ' || (select decrypted_secret from vault.decrypted_secrets " \
           "where name = 'persona_hub_monitor_token')" in cmd
    assert cmd.endswith("timeout_milliseconds := 20000)")
    assert "%" not in cmd and ";" not in cmd
    # the tools' masking leaves the command readable (no "Bearer <word>" for it to hide)
    assert deploylib.mask(cmd, [], limit=10_000) == cmd
    assert ms.cleanup_command() == ("delete from cron.job_run_details "
                                    "where coalesce(end_time, start_time) < now() - interval '14 days'")
    assert ms.desired_jobs() == {
        "persona-hub-monitor": ("25,35 2-17 * * *", cmd),
        "persona-hub-monitor-log-cleanup": ("15 0 * * *", ms.cleanup_command()),
    }


def test_the_schedule_is_the_workers_and_fires_at_each_of_its_task_moments():
    source = (ROOT / "deploy" / "cloudflare" / "cron" / "src" / "monitor.ts").read_text(encoding="utf-8")
    cron = re.search(r'export const CRON = "([^"]+)";', source)
    assert cron and cron[1] == ms.MONITOR_SCHEDULE
    table = source[source.index("export const SCHEDULE"):]
    moments = re.findall(r'"(\d\d):(\d\d)": "(start-day|check|start-housekeeping)"', table[:table.index("});")])
    assert len(moments) == 16
    day = datetime(2026, 12, 2, tzinfo=UTC)
    for hh, mm, _task in moments:
        assert ms.fires(ms.MONITOR_SCHEDULE, day.replace(hour=int(hh), minute=int(mm)))
    minutes = [day + timedelta(minutes=i) for i in range(1440)]
    fired = [m for m in minutes if ms.fires(ms.MONITOR_SCHEDULE, m)]
    assert len(fired) == 32 and fired[0].strftime("%H:%M") == "02:25" and fired[-1].strftime("%H:%M") == "17:35"
    assert ms.fires(ms.CLEANUP_SCHEDULE, day.replace(hour=0, minute=15))
    for bad in ("25 2 * * 1", "*/5 * * * *", "61 2 * * *", "x"):
        with pytest.raises(ToolError):
            ms.fires(bad, day)


def test_monitor_url_rules():
    assert ms.monitor_url(f" {URL} ") == URL
    assert ms.monitor_url("https://monitor.example.test/hooks/run") == "https://monitor.example.test/hooks/run"
    for bad in ("", "http://monitor.example.workers.dev/run", "https://monitor.example.workers.dev/",
                "https://monitor.example.workers.dev/run/", "https://monitor.example.workers.dev/run?k=secret",
                "https://u:p@monitor.example.workers.dev/run", "https://monitor.example.workers.dev/run#x",
                "https://localhost/run", "https:///run", "monitor.example.workers.dev/run",
                "https://monitor.example.workers.dev/ru n", "https://monitor.example.workers.dev:99999/run"):
        with pytest.raises(ToolError) as e:
            ms.monitor_url(bad)
        assert "secret" not in str(e.value)


def test_token_rules():
    assert ms.check_token(TOKEN) == TOKEN
    for bad in ("", "short", "a" * 31, "a" * 257, "a" * 31 + " ", "a" * 40 + "=", "a" * 40 + "/"):
        with pytest.raises(ToolError) as e:
            ms.check_token(bad)
        assert bad not in str(e.value) or not bad
    tokens = {ms.new_token() for _ in range(20)}
    assert len(tokens) == 20
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{43}", t) for t in tokens)


def test_vault_steps_create_update_or_nothing_and_never_show_the_token():
    created = ms.vault_steps({}, URL, TOKEN)
    assert [s.sql for s in created] == ["select vault.create_secret(%s, %s, %s)"] * 2
    assert created[0].params[:2] == (URL, "persona_hub_monitor_url")
    assert created[1].params[:2] == (TOKEN, "persona_hub_monitor_token")
    for s in created:
        assert TOKEN not in s.sql and URL not in s.sql  # values are bound, never in the text
        assert TOKEN not in s.render() and URL not in s.render()
    assert "<hidden>" in created[1].render() and "<MONITOR_URL>" in created[0].render()

    same = {"persona_hub_monitor_url": ms.VaultEntry("u-id", ms.digest(URL)),
            "persona_hub_monitor_token": ms.VaultEntry("t-id", ms.digest(TOKEN))}
    assert ms.vault_steps(same, URL, TOKEN) == []
    rotated = ms.vault_steps(same, URL, TOKEN + "x")
    assert [(s.what, s.sql, s.params[:2]) for s in rotated] == [
        ("vault: token rotated", "select vault.update_secret(%s::uuid, %s, %s, %s)", ("t-id", TOKEN + "x"))]
    assert TOKEN not in rotated[0].render()
    moved = ms.vault_steps(same, "https://other.example.test/run", TOKEN)
    assert [s.params[:3] for s in moved] == [("u-id", "https://other.example.test/run", "persona_hub_monitor_url")]
    unreadable = dict(same, persona_hub_monitor_token=ms.VaultEntry("t-id", None))
    assert [s.what for s in ms.vault_steps(unreadable, URL, TOKEN)] == ["vault: token rotated"]


def test_job_steps_schedule_what_is_missing_or_different():
    jobs = {n: ms.Job(s, c, True) for n, (s, c) in ms.desired_jobs().items()}
    assert ms.job_steps(jobs) == []
    steps = ms.job_steps({})
    assert [(s.sql, s.params[:2]) for s in steps] == [
        ("select cron.schedule(%s, %s, %s)", ("persona-hub-monitor", "25,35 2-17 * * *")),
        ("select cron.schedule(%s, %s, %s)", ("persona-hub-monitor-log-cleanup", "15 0 * * *"))]
    changed = dict(jobs, **{"persona-hub-monitor": ms.Job("*/5 * * * *", ms.monitor_command(), True)})
    assert [s.what for s in ms.job_steps(changed)] == ["rescheduled persona-hub-monitor at 25,35 2-17 * * * (UTC)"]
    # a paused job that is otherwise the same is left alone (set never resumes it)
    paused = dict(jobs, **{"persona-hub-monitor": ms.Job("25,35 2-17 * * *", ms.monitor_command(), False)})
    assert ms.job_steps(paused) == []


def test_revoke_steps_use_the_catalogs_quoted_names_and_refuse_anything_else():
    reach = [*NET_GRANTS, R("anon", "table", "vault.decrypted_secrets"), R("anon", "sequence", "cron.jobid_seq"),
             R("anon", "function", '"we""ird".f(x text)')]
    steps = ms.revoke_steps(reach)
    assert [s.sql for s in steps] == [
        "revoke all on function net.http_post(url text, body jsonb, params jsonb, headers jsonb, "
        "timeout_milliseconds integer) from public, anon, authenticated",
        "revoke all on schema net from public, anon, authenticated",
        "revoke all on table vault.decrypted_secrets from public, anon, authenticated",
        "revoke all on sequence cron.jobid_seq from public, anon, authenticated",
        'revoke all on function "we""ird".f(x text) from public, anon, authenticated',
    ]
    for bad in [R("anon", "function", "net.f(); drop table x; --()"), R("anon", "table", "net.t; select 1"),
                R("anon", "view", "net.v"), R("anon", "schema", "Net Schema")]:
        with pytest.raises(ToolError, match="REFUSED"):
            ms.revoke_steps([bad])


# --- the catalog checks ---------------------------------------------------------------------


def _catalog(db: FakeDb) -> ms.Catalog:
    return ms.read_catalog(db)


def test_catalog_checks_pass_on_the_expected_catalog():
    db = FakeDb(installed={"pg_cron": "1.6", "pg_net": "0.20", "supabase_vault": "0.3"})
    cat = _catalog(db)
    for need in ms.NEEDS:
        assert ms.catalog_problems(cat, need) == []
    assert ms.schedule_problems(cat) == [] and ms.availability_problems(cat) == []


@pytest.mark.parametrize(("change", "expected"), [
    (lambda f: f.update({"net.http_post": [("text,jsonb,jsonb,jsonb,integer", "url,body,params,headers,timeout_ms",
                                            4, True)]}), "net.http_post"),
    (lambda f: f.update({"net.http_post": [("text,jsonb,jsonb,jsonb,integer", "url,body,params,headers,"
                                            "timeout_milliseconds", 2, True)]}), "net.http_post"),
    (lambda f: f.update({"net.http_post": [("text,jsonb,jsonb", "url,body,headers", 2, True)]}), "net.http_post"),
    (lambda f: f.update({"net.http_post": [("text,jsonb,jsonb,jsonb,integer", "url,body,params,headers,"
                                            "timeout_milliseconds", 4, False)]}), "net.http_post"),
    (lambda f: f.update({"cron.schedule": [("text,text", "schedule,command", 0, True)]}), "cron.schedule"),
    (lambda f: f.update({"cron.schedule": [("text,text,text,text", "a,b,c,d", 0, True)]}), "cron.schedule"),
    (lambda f: f.pop("cron.unschedule"), None),  # not needed by set
])
def test_catalog_checks_refuse_a_missing_or_different_function(monkeypatch, change, expected):
    functions = {k: list(v) for k, v in FUNCTIONS.items()}
    change(functions)
    monkeypatch.setitem(globals(), "FUNCTIONS", functions)
    cat = _catalog(FakeDb(installed={"pg_cron": "1.6", "pg_net": "0.20", "supabase_vault": "0.3"}))
    problems = ms.catalog_problems(cat, "set")
    if expected is None:
        assert problems == []
    else:
        assert len(problems) == 1 and expected in problems[0]


def test_catalog_checks_refuse_missing_relations_columns_privileges_and_schema_usage(monkeypatch):
    relations = {k: (list(c), s, d) for k, (c, s, d) in RELATIONS.items()}
    relations["cron.job_run_details"] = (relations["cron.job_run_details"][0], True, False)  # no delete
    relations["cron.job"] = ([c for c in relations["cron.job"][0] if c != "active"], True, True)
    monkeypatch.setitem(globals(), "RELATIONS", relations)
    db = FakeDb(installed={"pg_cron": "1.6", "pg_net": "0.20", "supabase_vault": "0.3"})
    db.usage["vault"] = False
    problems = ms.catalog_problems(_catalog(db), "set")
    assert "cron.job lacks the column(s) active" in problems
    assert "this role may not delete from cron.job_run_details" in problems
    assert "this role has no usage on schema vault" in problems
    monkeypatch.setitem(globals(), "RELATIONS", {k: v for k, v in RELATIONS.items() if k != "cron.job"})
    assert "cron.job is missing" in ms.catalog_problems(_catalog(FakeDb(installed={"pg_cron": "1.6"})), "show")


@pytest.mark.parametrize(("tz", "ok"), [("GMT", True), ("UTC", True), ("Etc/UTC", True), (None, False),
                                         ("Asia/Kolkata", False), ("utc", False), ("Europe/London", False)])
def test_cron_timezone_must_be_utc(tz, ok):
    cat = _catalog(FakeDb(installed={"pg_cron": "1.6", "pg_net": "0.20", "supabase_vault": "0.3"}, timezone=tz))
    problems = ms.schedule_problems(cat)
    assert (problems == []) is ok
    if not ok:
        assert "cron.timezone" in problems[0]


def test_cron_database_must_be_this_one():
    cat = _catalog(FakeDb(installed={"pg_cron": "1.6"}, cron_database="other"))
    assert ms.schedule_problems(cat) == ["cron.database_name is not this database: pg_cron would not run jobs "
                                         "scheduled here"]


# --- set, remove with a fake connection -------------------------------------------------------


def test_set_runs_everything_in_order_in_one_transaction():
    db = FakeDb(grants=NET_GRANTS)
    said: list[str] = []
    result = ms.apply_set(db, URL, TOKEN, said.append)
    assert db.events == ["begin", "commit"]
    assert [sql for sql, _ in db.ran] == [
        "create extension if not exists pg_cron with schema pg_catalog",
        "create extension if not exists pg_net with schema extensions",
        "select vault.create_secret(%s, %s, %s)",
        "select vault.create_secret(%s, %s, %s)",
        "revoke all on function net.http_post(url text, body jsonb, params jsonb, headers jsonb, "
        "timeout_milliseconds integer) from public, anon, authenticated",
        "revoke all on schema net from public, anon, authenticated",
        "select cron.schedule(%s, %s, %s)",
        "select cron.schedule(%s, %s, %s)",
    ]
    assert result.changed == 8 and result.not_revoked == [] and result.paused == []
    assert db.vault["persona_hub_monitor_token"][1] == TOKEN and db.vault["persona_hub_monitor_url"][1] == URL
    assert db.jobs["persona-hub-monitor"] == ms.Job("25,35 2-17 * * *", ms.monitor_command(), True)
    assert not any(TOKEN in line for line in said)
    assert db.grants == []


def test_set_again_changes_nothing_and_rotates_only_a_changed_token():
    db = FakeDb(grants=NET_GRANTS)
    ms.apply_set(db, URL, TOKEN, quiet)
    db.ran.clear()
    assert ms.apply_set(db, URL, TOKEN, quiet).changed == 0
    assert db.ran == []
    said: list[str] = []
    result = ms.apply_set(db, URL, TOKEN[::-1], said.append)
    assert result.changed == 1
    assert [sql for sql, _ in db.ran] == ["select vault.update_secret(%s::uuid, %s, %s, %s)"]
    assert said == ["vault: token rotated"]
    assert db.vault["persona_hub_monitor_token"][1] == TOKEN[::-1]
    db.ran.clear()
    ms.apply_set(db, "https://other.example.test/run", TOKEN[::-1], quiet)
    assert [p[2] for _s, p in db.ran] == ["persona_hub_monitor_url"]


def test_set_leaves_a_paused_job_paused_and_says_so():
    jobs = {n: ms.Job(s, c, n != "persona-hub-monitor") for n, (s, c) in ms.desired_jobs().items()}
    db = FakeDb(installed={"pg_cron": "1.6", "pg_net": "0.20", "supabase_vault": "0.3"}, jobs=jobs)
    result = ms.apply_set(db, URL, TOKEN, quiet)
    assert result.paused == ["persona-hub-monitor"]
    assert db.jobs["persona-hub-monitor"].active is False
    assert all("cron.schedule" not in sql for sql, _ in db.ran)


@pytest.mark.parametrize(("db", "message"), [
    (FakeDb(available={"pg_net": "0.20"}), "pg_cron is not available"),
    (FakeDb(available={"pg_cron": "1.6"}), "pg_net is not available"),
    (FakeDb(installed={}), "supabase_vault is not installed"),
    (FakeDb(roles=["anon"]), "the API roles are missing: authenticated"),
])
def test_set_refuses_before_changing_anything(db, message):
    with pytest.raises(ToolError, match="REFUSED") as e:
        ms.apply_set(db, URL, TOKEN, quiet)
    assert message in str(e.value)
    assert db.ran == [] and db.events == ["begin", "rollback"]


def test_set_rolls_back_the_new_extensions_when_the_scheduler_is_not_in_utc():
    db = FakeDb(timezone="Asia/Kolkata")
    with pytest.raises(ToolError, match="cron.timezone is 'Asia/Kolkata'"):
        ms.apply_set(db, URL, TOKEN, quiet)
    assert db.events == ["begin", "rollback"]
    assert [sql for sql, _ in db.ran] == ["create extension if not exists pg_cron with schema pg_catalog",
                                          "create extension if not exists pg_net with schema extensions"]


def test_set_lists_what_it_could_not_revoke():
    stuck = NET_GRANTS[0].name
    db = FakeDb(grants=NET_GRANTS, stuck={stuck})
    result = ms.apply_set(db, URL, TOKEN, quiet)
    assert result.not_revoked == [f"anon: function {stuck}", f"authenticated: function {stuck}"]
    assert result.platform_defaults == 0
    assert db.events == ["begin", "commit"]


def test_set_attempts_every_revoke_and_keeps_platform_defaults_apart():
    cron_open = R("anon", "function", "cron.schedule(job_name text, schedule text, command text)")
    db = FakeDb(grants=[*NET_DEFAULTS, cron_open], stuck={cron_open.name})
    said: list[str] = []
    result = ms.apply_set(db, URL, TOKEN, said.append)
    revokes = [sql for sql, _ in db.ran if sql.startswith("revoke ")]
    assert len(revokes) == 4  # the cron function, http_post, schema net, the response table: all attempted
    assert result.platform_defaults == 3  # objects, not role and object pairs
    assert result.not_revoked == [f"anon: function {cron_open.name}"]
    # only a revoke that closed something is said and counted as a change
    assert not any(line.startswith("revoked ") for line in said)
    assert result.changed == 6  # two extensions, two vault entries, two jobs


def test_set_with_only_platform_defaults_left_counts_no_revoke_as_a_change():
    db = FakeDb(installed={"pg_cron": "1.6", "pg_net": "0.20", "supabase_vault": "0.3"}, grants=NET_DEFAULTS)
    ms.apply_set(db, URL, TOKEN, quiet)
    db.ran.clear()
    result = ms.apply_set(db, URL, TOKEN, quiet)
    assert result.changed == 0 and result.not_revoked == [] and result.platform_defaults == 3
    assert [sql for sql, _ in db.ran if not sql.startswith("revoke ")] == []


def test_set_refuses_when_a_revoke_took_what_the_jobs_need():
    db = FakeDb(grants=NET_GRANTS, lose_usage_on_revoke=True)
    with pytest.raises(ToolError, match="no usage on schema net"):
        ms.apply_set(db, URL, TOKEN, quiet)
    assert db.events == ["begin", "rollback"]


def test_remove_unschedules_and_deletes_only_what_is_there():
    db = FakeDb(grants=NET_GRANTS)
    ms.apply_set(db, URL, TOKEN, quiet)
    db.ran.clear()
    assert ms.apply_remove(db, quiet) == 4
    assert [(sql, p) for sql, p in db.ran] == [
        ("select cron.unschedule(%s)", ["persona-hub-monitor"]),
        ("select cron.unschedule(%s)", ["persona-hub-monitor-log-cleanup"]),
        ("delete from vault.secrets where name = %s", ["persona_hub_monitor_url"]),
        ("delete from vault.secrets where name = %s", ["persona_hub_monitor_token"]),
    ]
    assert db.jobs == {} and db.vault == {}
    assert "pg_cron" in db.installed and "pg_net" in db.installed  # the extensions stay
    db.ran.clear()
    assert ms.apply_remove(db, quiet) == 0 and db.ran == []
    assert ms.apply_remove(FakeDb(), quiet) == 0  # pg_cron never installed


# --- show -----------------------------------------------------------------------------------


def test_last_moment_and_the_verdict_line():
    now = datetime(2026, 12, 3, 6, 36, 5, tzinfo=UTC)
    moment = ms.last_moment(ms.MONITOR_SCHEDULE, now)
    assert moment == datetime(2026, 12, 3, 6, 35, tzinfo=UTC)
    assert ms.last_moment(ms.MONITOR_SCHEDULE, datetime(2026, 12, 3, 6, 35, 30, tzinfo=UTC)) == \
        datetime(2026, 12, 3, 6, 25, tzinfo=UTC)  # the newest moment is judged only after a minute
    assert ms.last_moment(ms.MONITOR_SCHEDULE, datetime(2026, 12, 3, 1, 0, tzinfo=UTC)) == \
        datetime(2026, 12, 2, 17, 35, tzinfo=UTC)
    at = moment + timedelta(seconds=1)
    ok = ms.moment_verdict(moment, [(at, "succeeded")], [(at + timedelta(seconds=1), 200, False)], now)
    assert ok == "last scheduled moment 2026-12-03 06:35 UTC: called and answered 200"
    assert "NOT called" in ms.moment_verdict(moment, [(moment - timedelta(minutes=10), "succeeded")], [], now)
    assert "did not succeed (status failed)" in ms.moment_verdict(moment, [(at, "failed")], [], now)
    assert "answered 401" in ms.moment_verdict(moment, [(at, "succeeded")], [(at, 401, False)], now)
    assert "TIMED OUT" in ms.moment_verdict(moment, [(at, "succeeded")], [(at, None, True)], now)
    assert "kept no HTTP result" in ms.moment_verdict(moment, [(at, "succeeded")], [], now)
    late = moment + timedelta(hours=7)
    assert "no longer kept" in ms.moment_verdict(moment, [(at, "succeeded")], [], late)


class ShowDb(FakeDb):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.now = datetime(2026, 12, 3, 6, 40, tzinfo=UTC)
        t = datetime(2026, 12, 3, 6, 35, 1, tzinfo=UTC)
        self.runs = [(t, "succeeded"), (t - timedelta(minutes=10), "succeeded")]
        self.responses = [(t + timedelta(seconds=1), 200, False), (t - timedelta(minutes=10), 200, False)]

    def rows(self, sql, params=None):
        if sql == ms.Q_RUNS:
            return self.runs
        if sql == ms.Q_RESPONSES:
            return self.responses
        if sql == ms.Q_NOW:
            return [(self.now,)]
        return super().rows(sql, params)


def test_show_prints_the_state_and_never_a_url_or_the_token():
    db = ShowDb(grants=NET_GRANTS)
    ms.apply_set(db, URL, TOKEN, quiet)
    lines: list[str] = []
    assert ms.show(db, {"MONITOR_URL": URL, "MONITOR_RUN_TOKEN": TOKEN}, lines.append) == 0
    text = "\n".join(lines)
    assert "extension pg_cron: 1.6 (installed)" in text and "extension pg_net: 0.20 (installed)" in text
    assert "cron.timezone: GMT" in text
    assert "job persona-hub-monitor: 25,35 2-17 * * * (UTC), active, as this tool sets it" in text
    assert "API roles: no pg_net platform default open; nothing of pg_cron, pg_net or the vault reachable" in text
    assert "vault persona_hub_monitor_token: present (not shown), the same as the env file" in text
    assert "  2026-12-03 06:35:01 UTC  succeeded" in text
    assert "  2026-12-03 06:35:02 UTC  200  timed out: no" in text
    assert text.endswith("last scheduled moment 2026-12-03 06:35 UTC: called and answered 200")
    assert TOKEN not in text and URL not in text and "workers.dev" not in text
    lines.clear()
    ms.show(db, {"MONITOR_RUN_TOKEN": "x" * 40}, lines.append)
    assert "vault persona_hub_monitor_token: present (not shown), DIFFERENT from the env file" in lines
    assert "vault persona_hub_monitor_url: present (not shown), not compared (not in the env file)" in lines
    lines.clear()
    assert ms.show(ShowDb(), {}, lines.append) == 1
    assert lines[-1] == "nothing is scheduled: pg_cron is not installed (run set)"


def test_show_says_how_many_platform_defaults_are_open_and_what_else():
    db = ShowDb(grants=NET_DEFAULTS)
    ms.apply_set(db, URL, TOKEN, quiet)
    lines: list[str] = []
    assert ms.show(db, {}, lines.append) == 0
    assert ("API roles: 3 pg_net platform default object(s) open (not revocable, recorded in "
            "docs/runbooks/alerts.md, \"The monitor's schedule\"); nothing else reachable") in lines
    db.grants.append(R("anon", "sequence", "cron.jobid_seq"))
    lines.clear()
    ms.show(db, {}, lines.append)
    line = next(x for x in lines if x.startswith("API roles:"))
    assert line.endswith("; NOT CLOSED, 1 more reachable (run set; verify.py fails): anon: sequence cron.jobid_seq")


# --- the command line -----------------------------------------------------------------------


def _env(tmp_path: Path, **extra) -> Path:
    values = {"SUPABASE_DB_URL": DB_URL, "SUPABASE_PROJECT_REF": REF, "MONITOR_URL": URL}
    values.update(extra)
    return write_env(tmp_path / ".env.t", values)


def _no_connect(*_a, **_k):
    raise AssertionError("must not connect")


def test_dry_run_prints_every_statement_with_no_secret_and_connects_to_nothing(tmp_path, capsys):
    env = _env(tmp_path, MONITOR_RUN_TOKEN=TOKEN)
    before = env.read_text(encoding="utf-8")
    assert ms.main(["--env-file", str(env), "set", "--dry-run"], connect=_no_connect) == 0
    out = capsys.readouterr()
    text = out.out + out.err
    for secret in (TOKEN, DB_PASSWORD, URL, "workers.dev"):
        assert secret not in text
    lines = [line for line in out.out.splitlines() if re.match(r"\s*\d+\. ", line)]
    assert [re.sub(r"^\s*\d+\. \[[^\]]*\] ", "", line)[:40] for line in lines] == [
        "create extension if not exists pg_cron w",
        "create extension if not exists pg_net wi",
        "select vault.create_secret(<MONITOR_URL>",
        "select vault.create_secret(<hidden>, 'pe",
        "select vault.update_secret('<id>'::uuid,",
        "select vault.update_secret('<id>'::uuid,",
        "revoke all on <schema | function | table",
        "select cron.schedule('persona-hub-monito",
        "select cron.schedule('persona-hub-monito",
    ]
    assert ms.sql_text(ms.monitor_command()) in out.out  # the job's command is shown whole
    assert "select vault.update_secret('<id>'::uuid, <hidden>, 'persona_hub_monitor_token'" in out.out
    assert out.out.count("<hidden>") == 2  # the token's two places, and nothing else masked away
    assert "MONITOR_RUN_TOKEN from the env file (not shown)" in out.out
    assert env.read_text(encoding="utf-8") == before

    env2 = _env(tmp_path)
    assert ms.main(["--env-file", str(env2), "set", "--dry-run"], connect=_no_connect) == 0
    assert "a new MONITOR_RUN_TOKEN would be generated" in capsys.readouterr().out
    assert "MONITOR_RUN_TOKEN" not in deploylib.load_env(env2)  # a dry run writes nothing

    assert ms.main(["--env-file", str(env), "remove", "--dry-run"], connect=_no_connect) == 0
    out = capsys.readouterr().out
    assert "select cron.unschedule('persona-hub-monitor')" in out
    assert "delete from vault.secrets where name = 'persona_hub_monitor_token'" in out


@pytest.mark.parametrize(("extra", "args", "message"), [
    ({"SUPABASE_DB_URL": DB_URL.replace(REF, "zyxwvutsrq9876543210")}, ["set"], "REFUSED"),
    ({"SUPABASE_DB_URL": DB_URL.replace(REF, "zyxwvutsrq9876543210")}, ["set", "--dry-run"], "REFUSED"),
    ({"MONITOR_URL": "http://monitor.example.workers.dev/run"}, ["set"], "MONITOR_URL"),
    ({"MONITOR_URL": ""}, ["set", "--dry-run"], "missing in the env file: MONITOR_URL"),
    ({"MONITOR_RUN_TOKEN": "too-short"}, ["set"], "MONITOR_RUN_TOKEN must be"),
    ({}, ["show", "--dry-run"], "--dry-run goes with set or remove"),
    ({}, ["remove", "--rotate-token"], "--rotate-token goes with set"),
    ({}, ["set", "--local"], "REFUSED: --local works only"),
])
def test_cli_refusals_connect_to_nothing_and_show_no_secret(tmp_path, capsys, extra, args, message):
    env = _env(tmp_path, **extra)
    assert ms.main(["--env-file", str(env), *args], connect=_no_connect) == 1
    out = capsys.readouterr()
    assert message in out.err
    assert DB_PASSWORD not in out.out + out.err and "too-short" not in out.out + out.err


class _Conn:
    closed = False

    def close(self):
        self.closed = True

    def execute(self, *_a):
        return None


def test_cli_set_generates_saves_and_keeps_the_token_without_showing_it(tmp_path, capsys, monkeypatch):
    db = FakeDb(grants=NET_GRANTS)
    monkeypatch.setattr(ms, "PgDb", lambda _conn: db)
    conns: list[_Conn] = []

    def connect(env, *, local, autocommit):
        assert autocommit and not local and env["SUPABASE_PROJECT_REF"] == REF
        conns.append(_Conn())
        return conns[-1]

    env = _env(tmp_path)
    assert ms.main(["--env-file", str(env), "set"], connect=connect) == 0
    token = deploylib.load_env(env)["MONITOR_RUN_TOKEN"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
    assert db.vault["persona_hub_monitor_token"][1] == token
    out = capsys.readouterr()
    assert token not in out.out + out.err
    assert "MONITOR_RUN_TOKEN generated and saved to the env file (not shown)" in out.out
    assert all(c.closed for c in conns)

    assert ms.main(["--env-file", str(env), "set"], connect=connect) == 0
    assert deploylib.load_env(env)["MONITOR_RUN_TOKEN"] == token
    assert "nothing to change" in capsys.readouterr().out

    assert ms.main(["--env-file", str(env), "set", "--rotate-token"], connect=connect) == 0
    rotated = deploylib.load_env(env)["MONITOR_RUN_TOKEN"]
    assert rotated != token and db.vault["persona_hub_monitor_token"][1] == rotated
    out = capsys.readouterr()
    assert rotated not in out.out + out.err and "vault: token rotated" in out.out


def test_cli_set_exits_2_when_an_api_role_keeps_access(tmp_path, capsys, monkeypatch):
    db = FakeDb(grants=NET_GRANTS, stuck={NET_GRANTS[0].name})
    monkeypatch.setattr(ms, "PgDb", lambda _conn: db)
    env = _env(tmp_path, MONITOR_RUN_TOKEN=TOKEN)
    assert ms.main(["--env-file", str(env), "set"], connect=lambda *_a, **_k: _Conn()) == 2
    out = capsys.readouterr().out
    assert "NOT CLOSED: these stay reachable by an API role" in out and "net.http_post(" in out
    assert "verify.py fails until they are closed" in out
    assert "pg_net platform defaults" not in out


def test_cli_set_exits_0_when_only_platform_defaults_stay(tmp_path, capsys, monkeypatch):
    db = FakeDb(grants=NET_DEFAULTS)
    monkeypatch.setattr(ms, "PgDb", lambda _conn: db)
    env = _env(tmp_path, MONITOR_RUN_TOKEN=TOKEN)
    assert ms.main(["--env-file", str(env), "set"], connect=lambda *_a, **_k: _Conn()) == 0
    out = capsys.readouterr().out
    assert "NOT CLOSED" not in out
    lines = [line for line in out.splitlines() if line.startswith("pg_net platform defaults:")]
    assert lines == [ms.platform_defaults_line(3)]
    assert "3 object(s) of schema net" in lines[0] and "docs/runbooks/alerts.md" in lines[0]
    assert "The monitor's schedule" in lines[0]
    assert ms.main(["--env-file", str(env), "set"], connect=lambda *_a, **_k: _Conn()) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "nothing to change"  # the attempted revokes changed nothing


def test_cli_set_exits_2_when_something_besides_the_platform_defaults_stays(tmp_path, capsys, monkeypatch):
    vault_open = R("authenticated", "table", "vault.decrypted_secrets")
    db = FakeDb(grants=[*NET_DEFAULTS, vault_open], stuck={vault_open.name})
    monkeypatch.setattr(ms, "PgDb", lambda _conn: db)
    env = _env(tmp_path, MONITOR_RUN_TOKEN=TOKEN)
    assert ms.main(["--env-file", str(env), "set"], connect=lambda *_a, **_k: _Conn()) == 2
    out = capsys.readouterr().out
    assert ms.platform_defaults_line(3) in out.splitlines()
    assert "NOT CLOSED: these stay reachable by an API role and are no pg_net platform default" in out
    assert "authenticated: table vault.decrypted_secrets" in out and "http_post" not in out.split("NOT CLOSED")[1]


def test_cli_set_exits_2_when_a_net_item_was_granted_by_one_of_our_roles(tmp_path, capsys, monkeypatch):
    ours = R("anon", "function", "net.http_get(url text)", owner_ours=False, grants=2, foreign=1)
    db = FakeDb(grants=[*NET_DEFAULTS, ours], stuck={ours.name})
    monkeypatch.setattr(ms, "PgDb", lambda _conn: db)
    env = _env(tmp_path, MONITOR_RUN_TOKEN=TOKEN)
    assert ms.main(["--env-file", str(env), "set"], connect=lambda *_a, **_k: _Conn()) == 2
    assert "anon: function net.http_get(url text)" in capsys.readouterr().out


def test_cli_masks_a_secret_in_a_failure(tmp_path, capsys, monkeypatch):
    class Boom(FakeDb):
        def run(self, sql, params=None):
            raise RuntimeError(f"server said: bad value {TOKEN} for {DB_PASSWORD}\nDETAIL: more")

    monkeypatch.setattr(ms, "PgDb", lambda _conn: Boom())
    env = _env(tmp_path, MONITOR_RUN_TOKEN=TOKEN)
    assert ms.main(["--env-file", str(env), "set"], connect=lambda *_a, **_k: _Conn()) == 1
    out = capsys.readouterr()
    assert TOKEN not in out.err and DB_PASSWORD not in out.err and "DETAIL" not in out.err
    assert out.err.startswith("failed: RuntimeError: server said: bad value <hidden> for <hidden>")


# --- on the test server: stand-ins of the three extensions ---------------------------------

STANDINS = """
create schema cron;
create table cron.job (jobid bigserial primary key, schedule text not null, command text not null,
  nodename text default 'localhost', database text default current_database(), username text default current_user,
  active boolean not null default true, jobname text unique);
create table cron.job_run_details (jobid bigint, runid bigserial primary key, job_pid int, database text,
  username text, command text, status text, return_message text, start_time timestamptz, end_time timestamptz);
create function cron.schedule(job_name text, schedule text, command text) returns bigint language sql as $$
  insert into cron.job (jobname, schedule, command) values (job_name, schedule, command)
  on conflict (jobname) do update set schedule = excluded.schedule, command = excluded.command returning jobid $$;
create function cron.unschedule(job_name text) returns boolean language sql as $$
  with d as (delete from cron.job where jobname = job_name returning 1) select count(*) = 1 from d $$;
create schema net;
create table net._http_response (id bigint, status_code int, content_type text, headers jsonb, content text,
  timed_out boolean, error_msg text, created timestamptz not null default now());
create table net.calls (url text, body jsonb, params jsonb, headers jsonb, timeout_milliseconds int);
create function net.http_post(url text, body jsonb default '{}'::jsonb, params jsonb default '{}'::jsonb,
  headers jsonb default '{"Content-Type": "application/json"}'::jsonb, timeout_milliseconds int default 5000)
  returns bigint language sql as $$
  insert into net.calls values (url, body, params, headers, timeout_milliseconds) returning 1::bigint $$;
grant usage on schema net to anon, authenticated;
grant execute on function net.http_post(text, jsonb, jsonb, jsonb, int) to anon, authenticated;
create schema vault;
create table vault.secrets (id uuid primary key default gen_random_uuid(), name text unique, description text,
  secret text not null);
create view vault.decrypted_secrets as select id, name, description, secret, secret as decrypted_secret
  from vault.secrets;
create function vault.create_secret(new_secret text, new_name text default null, new_description text default '',
  new_key_id uuid default null) returns uuid language sql as $$
  insert into vault.secrets (name, description, secret) values (new_name, new_description, new_secret) returning id $$;
create function vault.update_secret(secret_id uuid, new_secret text default null, new_name text default null,
  new_description text default null, new_key_id uuid default null) returns void language sql as $$
  update vault.secrets set secret = coalesce(new_secret, secret), name = coalesce(new_name, name),
    description = coalesce(new_description, description) where id = secret_id $$;
"""


class StandinDb(ms.PgDb):
    """The real connection, with the three answers the stand-ins cannot give: the extensions are
    'available' and 'installed', and pg_cron's settings are those of a hosted project."""

    def rows(self, sql, params=None):
        if sql == ms.Q_AVAILABLE:
            return [("pg_cron", "1.6"), ("pg_net", "0.20"), ("supabase_vault", "0.3")]
        if sql == ms.Q_INSTALLED:
            return [("pg_cron", "1.6"), ("pg_net", "0.20"), ("supabase_vault", "0.3")]
        if sql == ms.Q_SETTINGS:
            return [("GMT", None, "postgres")]
        return super().rows(sql, params)


@pytest.fixture
def standins(scratch_db):
    conn = deploylib.connect(deploylib.parse_db_url(as_url(scratch_db)), [], autocommit=True)
    try:
        conn.execute(STANDINS)
        yield conn
    finally:
        conn.close()


def test_catalog_queries_read_the_standins_as_the_tool_expects(standins):
    cat = ms.read_catalog(ms.PgDb(standins))
    assert cat.functions["net.http_post"] == [ms.Function(
        ("text", "jsonb", "jsonb", "jsonb", "integer"), ("url", "body", "params", "headers", "timeout_milliseconds"),
        4, True)]
    assert cat.functions["vault.update_secret"][0].argtypes == ("uuid", "text", "text", "text", "uuid")
    assert {"jobname", "schedule", "command", "active"} <= cat.relations["cron.job"].columns
    assert cat.relations["vault.decrypted_secrets"].can_select
    assert cat.schema_usage == {"cron": True, "net": True, "vault": True}
    assert cat.roles == {"anon", "authenticated"}
    assert cat.timezone is None  # no pg_cron here
    assert cat.available == {} and "pg_cron" not in cat.installed
    for need in ms.NEEDS:
        assert ms.catalog_problems(cat, need) == []


def test_the_job_command_calls_http_post_with_the_vault_values(standins):
    standins.execute("select vault.create_secret(%s, %s, %s)", [URL, ms.URL_SECRET, "d"])
    standins.execute("select vault.create_secret(%s, %s, %s)", [TOKEN, ms.TOKEN_SECRET, "d"])
    standins.execute(ms.monitor_command())
    url, body, params, headers, timeout = standins.execute("select * from net.calls").fetchone()
    assert (url, body, params, timeout) == (URL, {}, {}, 20000)
    assert headers == {"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"}
    standins.execute(ms.cleanup_command())


def test_set_show_and_remove_on_the_standins(standins):
    db = StandinDb(standins)
    assert [(r.role, r.kind, r.name) for r in verify.extension_reach(db.rows) if r.kind == "schema"] == [
        ("anon", "schema", "net"), ("authenticated", "schema", "net")]
    said: list[str] = []
    result = ms.apply_set(db, URL, TOKEN, said.append)
    assert result.not_revoked == []  # the test connection owns everything, so every revoke works
    assert verify.extension_reach(db.rows) == []
    assert said[:2] == ["vault: created persona_hub_monitor_url", "vault: created persona_hub_monitor_token"]
    assert said[-2:] == ["scheduled persona-hub-monitor at 25,35 2-17 * * * (UTC)",
                         "scheduled persona-hub-monitor-log-cleanup at 15 0 * * * (UTC)"]
    jobs = dict(standins.execute("select jobname, command from cron.job").fetchall())
    assert jobs == {n: c for n, (_s, c) in ms.desired_jobs().items()}
    stored = dict(standins.execute("select name, secret from vault.secrets").fetchall())
    assert stored == {ms.URL_SECRET: URL, ms.TOKEN_SECRET: TOKEN}

    assert ms.apply_set(db, URL, TOKEN, quiet).changed == 0  # idempotent on a real database
    assert ms.apply_set(db, URL, "n" * 40, quiet).changed == 1
    assert standins.execute("select secret from vault.secrets where name = %s", [ms.TOKEN_SECRET]).fetchone()[0] == \
        "n" * 40

    lines: list[str] = []
    assert ms.show(db, {"MONITOR_RUN_TOKEN": "n" * 40}, lines.append) == 0
    assert "vault persona_hub_monitor_token: present (not shown), the same as the env file" in lines
    assert any(line.startswith("last scheduled moment") for line in lines)
    assert not any("n" * 40 in line or URL in line for line in lines)

    assert ms.apply_remove(db, quiet) == 4
    assert standins.execute("select count(*) from cron.job").fetchone()[0] == 0
    assert standins.execute("select count(*) from vault.secrets").fetchone()[0] == 0


def test_verify_names_what_the_api_roles_reach_and_passes_once_closed(standins):
    q = ms.PgDb(standins).rows
    reach = verify.extension_reach(q)
    names = {r.label() for r in reach}
    assert "anon: schema net" in names and "authenticated: schema net" in names
    assert f"anon: function {HTTP_POST}" in names
    # the test connection (a superuser) owns and granted all of it: nothing is a platform default
    assert not any(r.platform_default for r in reach) and all(r.owner_ours for r in reach)
    # functions are executable by PUBLIC by default, but without usage on schema vault or cron the
    # API roles cannot use them, so they are not counted ...
    assert not any(n.split(": ", 1)[1].split(" ", 1)[1].startswith(("vault.", "cron.")) for n in names)
    # ... until a role has usage there
    standins.execute("grant usage on schema vault to anon")
    names = {r.label() for r in verify.extension_reach(q)}
    assert any(n.startswith("anon: function vault.create_secret(") for n in names)
    assert not any(n.startswith("authenticated: function vault.") for n in names)
    for step in ms.revoke_steps(verify.extension_reach(q)):
        standins.execute(step.sql)
    assert verify.extension_reach(q) == []


def test_verify_counts_extension_objects_in_the_full_check(migrated_db):
    conn = deploylib.connect(deploylib.parse_db_url(as_url(migrated_db)), [], autocommit=True)
    try:
        checks = {c.name: c for c in verify.database_checks(conn)}
        assert checks["anon and authenticated cannot reach pg_cron, pg_net or the vault"].ok
        conn.execute("create schema net")
        conn.execute("create function net.http_post(url text) returns int language sql as 'select 1'")
        conn.execute("create sequence net.s")
        conn.execute("grant usage on schema net to authenticated")
        conn.execute("grant usage on sequence net.s to anon")
        failed = {c.name: c.detail for c in verify.database_checks(conn) if not c.ok}
        detail = failed["anon and authenticated cannot reach pg_cron, pg_net or the vault"]
        assert "authenticated: schema net" in detail and "authenticated: function net.http_post(url text)" in detail
        # anon has no usage on schema net: its EXECUTE (PUBLIC's) and its sequence grant give it nothing
        assert "anon:" not in detail
        conn.execute("grant usage on schema net to anon")
        failed = {c.name: c.detail for c in verify.database_checks(conn, api_refuses_net=True) if not c.ok}
        detail = failed["anon and authenticated cannot reach pg_cron, pg_net or the vault"]
        assert "anon: function net.http_post(url text)" in detail and "anon: sequence net.s" in detail
        assert "platform defaults" not in detail  # ours (the superuser's), so never accepted
        allowed = verify.database_checks(conn, allow_anon=["net.http_post"])
        detail = next(c.detail for c in allowed if c.name.startswith("anon and authenticated cannot reach"))
        assert "http_post" not in detail and "schema net" in detail
    finally:
        conn.close()


def test_reach_query_tells_the_platforms_grants_from_ours(scratch_db):
    # A stand-in for the hosting platform's own role owns schema net and cron and grants from them;
    # the check is read as the (non-superuser) migrator role, as the hosted migration role would.
    platform_role = f"deploy_tools_platform_{os.getpid()}"
    conn = deploylib.connect(deploylib.parse_db_url(as_url(scratch_db)), [], autocommit=True)
    try:
        conn.execute(f'create role "{platform_role}" nologin')
        conn.execute(f'create schema net authorization "{platform_role}"')
        conn.execute(f'create schema cron authorization "{platform_role}"')
        conn.execute(f'set role "{platform_role}"')
        conn.execute("create function net.check_worker_is_up() returns text language sql as $$ select 'ok' $$")
        conn.execute("create table net.queue (id int)")
        conn.execute("create function net.mixed() returns int language sql as 'select 1'")
        conn.execute("create function cron.f() returns int language sql as 'select 1'")
        conn.execute("grant usage on schema net to public, anon, authenticated")
        conn.execute("grant all on table net.queue to public")
        conn.execute("revoke execute on function net.mixed() from public")
        conn.execute(f"grant execute on function net.mixed() to {pgtest.MIGRATOR_ROLE} with grant option")
        conn.execute(f"grant create on schema net to {pgtest.MIGRATOR_ROLE}")
        conn.execute(f"set role {pgtest.MIGRATOR_ROLE}")
        conn.execute("grant execute on function net.mixed() to anon")  # granted by "us"
        conn.execute("create function net.ours() returns int language sql as 'select 1'")  # owned by "us"

        reach = verify.extension_reach(ms.PgDb(conn).rows)
        defaults = sorted({r.name for r in reach if r.platform_default})
        assert defaults == ["net", "net.check_worker_is_up()", "net.queue"]
        assert {r.label() for r in reach if not r.platform_default} == {
            "anon: function net.mixed()", "anon: function net.ours()", "authenticated: function net.ours()"}
        assert not any(r.name.startswith("cron") for r in reach)  # PUBLIC may execute cron.f, but no usage
        check = verify.extension_check(reach, api_refuses_net=True)
        assert not check.ok and "net.mixed()" in check.detail and "net.ours()" in check.detail
        only_defaults = [r for r in reach if r.platform_default]
        assert verify.extension_check(only_defaults, api_refuses_net=True) == verify.Check(
            verify.EXTENSION_CHECK, True, note="3 pg_net platform defaults, not revocable; the API refuses the schema")
        assert not verify.extension_check(only_defaults, api_refuses_net=None).ok

        conn.execute("reset role")  # the superuser inherits every role: all of it is ours
        assert not any(r.platform_default for r in verify.extension_reach(ms.PgDb(conn).rows))
    finally:
        conn.execute("reset role")
        conn.execute("drop schema if exists net, cron cascade")
        conn.execute(f'drop owned by "{platform_role}"')
        conn.execute(f'drop role if exists "{platform_role}"')
        conn.close()


def test_cli_set_on_a_local_database_without_the_extensions_refuses_and_changes_nothing(scratch_db, tmp_path, capsys):
    env = write_env(tmp_path / ".env.t", {"SUPABASE_DB_URL": as_url(scratch_db), "MONITOR_URL": URL,
                                          "MONITOR_RUN_TOKEN": TOKEN})
    assert ms.main(["--env-file", str(env), "--local", "set"]) == 1
    err = capsys.readouterr().err
    assert "REFUSED: pg_cron is not available on this server" in err and TOKEN not in err
    conn = deploylib.connect(deploylib.parse_db_url(as_url(scratch_db)), [], autocommit=True)
    try:
        assert conn.execute("select to_regnamespace('cron'), to_regnamespace('net')").fetchone() == (None, None)
    finally:
        conn.close()
