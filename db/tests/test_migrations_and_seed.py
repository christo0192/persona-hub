"""Migrations apply up, down and up again cleanly in a separate database; the synthetic
seed fills a fresh database and the api works on it."""

from __future__ import annotations

import os
import sys
import uuid

import psycopg

import pgtest
from helpers import ROOT, Api, User, uid

sys.path.insert(0, str(ROOT / "db" / "seed"))

import seed  # noqa: E402


def objects(url: str) -> dict:
    with psycopg.connect(url) as conn:
        return {
            "schemas": sorted(r[0] for r in conn.execute(
                "select nspname from pg_namespace where nspname in ('private', 'api', 'app')").fetchall()),
            "owned": conn.execute(
                "select count(*) from pg_class where relowner = (select oid from pg_roles where rolname = 'hub_api')"
            ).fetchone()[0] if conn.execute("select 1 from pg_roles where rolname = 'hub_api'").fetchone() else 0,
            "functions": conn.execute(
                "select count(*) from pg_proc p join pg_namespace n on n.oid = p.pronamespace "
                "where n.nspname in ('private', 'api', 'app')").fetchone()[0],
            "default_acl": conn.execute(
                "select count(*) from pg_default_acl d join pg_roles r on r.oid = d.defaclrole "
                "where r.rolname = 'hub_api'").fetchone()[0],
        }


def test_up_down_up(server):
    name = f"hub_test_{os.getpid()}_updown"
    url = pgtest.create_database(server, name)
    try:
        pgtest.bootstrap(url)
        pgtest.migrate_up(url)
        first = objects(url)
        assert first["schemas"] == ["api", "app", "private"]
        assert first["functions"] > 30

        pgtest.migrate_down(url)
        down = objects(url)
        assert down["schemas"] == []
        assert down["owned"] == 0
        assert down["functions"] == 0
        assert down["default_acl"] == 0

        pgtest.migrate_up(url)
        assert objects(url) == first
    finally:
        pgtest.drop_database(server, name)


def test_each_down_undoes_only_its_own_migration(server):
    name = f"hub_test_{os.getpid()}_steps"
    url = pgtest.create_database(server, name)
    try:
        pgtest.bootstrap(url)
        ups = pgtest.migration_files()
        downs = {p.name: p for p in pgtest.down_files()}
        snapshots = [objects(url)]
        for path in ups:
            pgtest.apply_files(url, [path])
            snapshots.append(objects(url))
        # walk back one step at a time and compare with the state before that migration
        for i in range(len(ups) - 1, -1, -1):
            pgtest.apply_files(url, [downs[ups[i].name]])
            now = objects(url)
            before = snapshots[i]
            assert now["schemas"] == before["schemas"], ups[i].name
            assert now["functions"] == before["functions"], ups[i].name
            assert now["owned"] == before["owned"], ups[i].name
    finally:
        pgtest.drop_database(server, name)


def test_seed_fills_a_fresh_database(server):
    name = f"hub_test_{os.getpid()}_seed"
    url = pgtest.fresh_hub_database(name, server)
    try:
        counts = seed.main(["--database-url", url, "--leads", "300", "--set-domain"])
        assert counts["leads"] == 300
        assert counts["calls"] > 300
        # running again replaces the synthetic rows instead of adding to them
        again = seed.main(["--database-url", url, "--leads", "300"])
        assert again == counts

        with psycopg.connect(url, autocommit=True) as conn:
            assert conn.execute("select count(*) from private.lead").fetchone()[0] == 300
            assert conn.execute(
                "select count(*) from private.lead where lead_id not like 'SYN-%'").fetchone()[0] == 0
            leader = User("leader", "synthetic.leader001@example.test", uid("seed-leader"), "leadership")
            advisor_email = "synthetic.advisor001@example.test"
            advisor = User("advisor", advisor_email, uid("seed-advisor"), "pa")
            for user in (leader, advisor):
                conn.execute("insert into private.app_user (user_id, email) values (%s, %s)",
                             [user.user_id, user.email])
            assert Api(conn, leader).call("home_counts")["in_scope"] == 300
            owned = conn.execute(
                "select count(*) from private.lead l join private.person p on p.person_id = l.owner_person_id "
                "where p.email = %s", [advisor_email]).fetchone()[0]
            assert Api(conn, advisor).call("home_counts")["in_scope"] == owned
            page = Api(conn, leader).call("list_leads", p_size=100)
            assert len(page["rows"]) == 100 and page["total"] == 300

            # the screens added by 20261203000700 have something to show
            assert counts["stories"] > 0 and counts["stale_stories"] > 0 and counts["approach_stats"] > 0
            persona = Api(conn, leader).call("persona_page", p_pid="P01")
            assert persona["persona"]["portrait"] and persona["persona"]["mix_up_with"] == "P02"
            assert persona["snippets"] and persona["stats"] and persona["facts"]
            with_examples = [a for pid in ("P01", "P02", "P03")
                             for a in Api(conn, leader).call("persona_page", p_pid=pid)["approaches"] if a["examples"]]
            assert with_examples
            admin = User("admin", "synthetic.admin001@example.test", uid("seed-admin"), "admin")
            conn.execute("insert into private.app_user (user_id, email) values (%s, %s)", [admin.user_id, admin.email])
            ops = Api(conn, admin).call("admin_ops_status")
            assert ops["queue"]["by_state"]["done"] > 0 and ops["model"]["health"] is not None
            assert {f["state"] for f in Api(conn, admin).call("admin_list_program_facts")} == {"current", "draft"}
            assert {s["state"] for s in Api(conn, admin).call("admin_list_playbook_snippets")} == {"active", "draft"}

            # stories: some fresh, some stale, some leads without one; never searchable
            cards = [r[0] for r in conn.execute(
                "select card from private.lead_insight where card ? 'story'").fetchall()]
            assert {c["story"]["stale"] for c in cards} == {True, False}
            assert all(len(c["story"]["text"]) <= 600 for c in cards)
            assert all(c["story"]["what_changed"] is None or len(c["story"]["what_changed"]) <= 240 for c in cards)
            assert all(c["situation"] for c in cards)
            assert conn.execute("select count(*) from private.lead_insight where not card ? 'story'").fetchone()[0]
            assert Api(conn, leader).call("search_leads", p_q="weekday")["rows"] == []  # a word only stories use

            # 20261212001900: synthetic dials without a call row, marked loaded, listed on the lead page
            assert counts["dials"] > 0
            synthetic = "select count(*) from private.lead_dial where lead_id not like 'SYN-%'"
            assert conn.execute(synthetic).fetchone()[0] == 0
            lead_id = conn.execute("select lead_id from private.lead_dial"
                                   " order by cardinality(dialled_at) desc, lead_id limit 1").fetchone()[0]
            dials = Api(conn, leader).call("open_lead", p_lead_id=lead_id)["dials"]
            assert dials["complete"] is True and any(r["kind"] == "attempt" for r in dials["rows"])
            assert dials["listed"] == len(dials["rows"])

            # 20261213002000: synthetic chat turns on synthetic leads, asked by dev-stack accounts,
            # a week of the ledger, and a status row that says chat is on
            assert counts["chat_turns"] > 0 and counts["chat_usage_days"] == 7
            assert conn.execute("select count(*) from private.chat_request").fetchone()[0] == counts["chat_turns"]
            assert conn.execute(
                "select count(*) from private.chat_request where lead_id not like 'SYN-%'").fetchone()[0] == 0
            assert conn.execute("select count(*) from private.chat_usage").fetchone()[0] == 7
            assert conn.execute("select detail -> 'on' from private.sync_state "
                                "where lane = 'analysis' and source = 'chat'").fetchone()[0] is True
            asker_id, lead_id = conn.execute(
                "select user_id, lead_id from private.chat_request order by request_id limit 1").fetchone()
            email = next(f"synthetic.advisor{n:03d}@example.test" for n in range(1, 6)
                         if seed.devstack_user_id(f"synthetic.advisor{n:03d}@example.test") == asker_id)
            conn.execute("delete from private.app_user where email = %s", [email])  # rebind to the dev-stack id
            conn.execute("insert into private.app_user (user_id, email) values (%s, %s)", [asker_id, email])
            thread = Api(conn, User("asker", email, asker_id, "pa")).call("chat_open", p_lead_id=lead_id)
            assert thread["turns"] and thread["keep_days"] == 30
            assert Api(conn, leader).call("chat_open", p_lead_id=lead_id)["turns"] == []  # asker only

            # 20261214002100: stored transcripts of invented lines on the chat leads only, every body one the
            # store's own masking check accepts, the leads counted as asked, the flag left off
            assert counts["chat_tx_calls"] > 0
            assert conn.execute("select count(*) from private.chat_tx_call").fetchone()[0] == counts["chat_tx_calls"]
            assert conn.execute(
                "select count(*) from private.chat_tx_call t where t.lead_id not like 'SYN-%' or t.lead_id not in"
                " (select r.lead_id from private.chat_request r)").fetchone()[0] == 0
            assert conn.execute(
                "select count(*) from private.chat_tx_call where private.chat_mask_basic(body) <> body"
                " or body not like 'L Synthetic line%' and body not like 'A Synthetic line%'").fetchone()[0] == 0
            readable = conn.execute(
                "select count(*) from private.chat_tx_call t join private.call c on c.call_id = t.call_id"
                " and c.lead_id = t.lead_id and c.transcript_id = t.transcript_id").fetchone()[0]
            assert readable == counts["chat_tx_calls"]
            assert conn.execute("select bool_and(last_used_at is not null and bytes > 0) from private.chat_tx_lead"
                                ).fetchone()[0] is True
            assert conn.execute("select value -> 'use' from private.app_flag where name = 'chat_transcripts'"
                                ).fetchone()[0] is False

            # 20261215002200: an invented pod mapping and decisions; teams still from HR, nothing out of step
            assert counts["pod_members"] > 0 and counts["pod_decisions"] == 7
            assert conn.execute("select count(*) from private.pod_leader").fetchone()[0] == 7
            assert conn.execute("select private.team_source()").fetchone()[0] == "hr"
            teams = Api(conn, admin).call("admin_teams")
            assert teams["mapping"]["status"] == "ok" and teams["warnings"]["out_of_step"] == 0
            assert teams["warnings"]["pods_undecided"] >= 2 and teams["warnings"]["people_unplaced"] >= 3
            assert any(p["proposal"]["note"] == "name_in_managers_pod" for p in teams["pods"])
            assert teams["unmatched_spellings"] == [
                {"pa_name": "Synthetic Advisor 999", "pod": "Manager 03", "match_state": "none"}]
            placed = conn.execute("select map_state, count(*) from private.person where email like 'synthetic.%' "
                                  "group by 1").fetchall()
            assert {s for s, _n in placed} >= {"pa_name", "alias", "no_row", "empty_pod"}
            # 20261216002300: call signals copied by the trigger, the first advisors' open leads shaped into
            # each group of today's list, a tick by the advisor's dev-stack account counted as called today
            assert counts["call_signals"] > 0 and counts["call_list_leads"] > 0
            assert conn.execute("select count(*) from private.lead_signal where lead_id not like 'SYN-%'"
                                ).fetchone()[0] == 0
            devstack = seed.devstack_user_id(advisor_email)
            conn.execute("delete from private.app_user where email = %s", [advisor_email])
            conn.execute("insert into private.app_user (user_id, email) values (%s, %s)", [devstack, advisor_email])
            own = Api(conn, User("advisor", advisor_email, devstack, "pa")).call("call_list", p_all=True)
            assert own["total"] == len(own["rows"]) > 0
            assert [r["rank"] for r in own["rows"]] == list(range(1, own["total"] + 1))
            groups = set()
            for n in (1, 2):
                pid = conn.execute("select person_id from private.person where email = %s",
                                   [f"synthetic.advisor{n:03d}@example.test"]).fetchone()[0]
                groups |= {r["group"] for r in Api(conn, leader).call("call_list", p_pa=pid, p_all=True)["rows"]}
            assert len(groups) >= 3, groups

            # 20261218002500: every "Formatted date" bucket has leads, one lead is future-dated, three have none
            assert counts["entry_date_leads"] == 13
            options = Api(conn, leader).call("lead_filter_options")
            assert [m["code"] for m in options["entry_months"]] == ["m0", "m1", "m2", "m3_older", "none"]
            assert all(m["leads"] > 0 for m in options["entry_months"]), options["entry_months"]
            assert sum(m["leads"] for m in options["entry_months"]) == 300
            assert options["entry_dates"]["max"] > options["today"]
            assert options["entry_months"][4]["leads"] == 3
            assert conn.execute("select count(*) from private.lead where entry_date < %s",
                                [options["entry_months"][3]["to"]]).fetchone()[0] > 0

            # 20261219002600: a leads export on the seed holds what the list holds; a lead export opens
            m0 = options["entry_months"][0]["leads"]
            run = Api(conn, leader).call("export_leads_start", p_filters={"entry_month": "m0"}, p_sort="last_call")
            assert run["ok"] is True and run["total"] == m0
            got = Api(conn, leader).call("export_leads_page", p_export_id=uuid.UUID(run["export_id"]))
            assert len(got["rows"]) == got["sent"] == m0 and got["next_after"] is None
            assert Api(conn, leader).call("export_lead_start", p_lead_id=got["rows"][0]["lead_id"])["export_id"]
    finally:
        pgtest.drop_database(server, name)


def test_seed_refuses_a_database_with_real_looking_leads(server):
    name = f"hub_test_{os.getpid()}_guard"
    url = pgtest.fresh_hub_database(name, server)
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("insert into private.lead (lead_id, status_bucket, stage) values ('REAL-1', 'dcd', 'new')")
        try:
            seed.main(["--database-url", url, "--leads", "10"])
        except SystemExit as exc:
            assert "refusing to seed" in str(exc)
        else:
            raise AssertionError("seed ran on a database with non-synthetic leads")
    finally:
        pgtest.drop_database(server, name)


POD_TEAMS = "20261215002200_pod_teams.sql"
RESTORED = {"api": ("me", "lead_filter_options", "home_breakdown", "admin_list_people"), "worker": ("access_check",)}


def restored_functions(url: str) -> dict:
    with psycopg.connect(url) as conn:
        return {f"{s}.{n}": conn.execute(
            """select p.prosrc, p.proacl::text, p.prosecdef, p.proconfig from pg_proc p
               join pg_namespace ns on ns.oid = p.pronamespace where ns.nspname = %s and p.proname = %s""",
            [s, n]).fetchall() for s, names in RESTORED.items() for n in names}


def worker_person_grants(url: str) -> list:
    with psycopg.connect(url) as conn:
        return conn.execute(
            """select column_name, privilege_type from information_schema.column_privileges
               where table_schema = 'worker' and table_name = 'person' and grantee = 'hub_worker'
               order by 1, 2""").fetchall()


def test_pod_teams_down_refuses_in_pod_mode_and_restores_the_earlier_texts(server):
    name = f"hub_test_{os.getpid()}_poddown"
    url = pgtest.create_database(server, name)
    try:
        pgtest.bootstrap(url)
        files = pgtest.migration_files()
        down = [p for p in pgtest.down_files() if p.name == POD_TEAMS]
        pgtest.apply_files(url, [p for p in files if p.name < POD_TEAMS])
        before, grants = restored_functions(url), worker_person_grants(url)
        pgtest.apply_files(url, [p for p in files if p.name == POD_TEAMS])
        assert restored_functions(url) != before
        assert ("map_state", "UPDATE") in worker_person_grants(url)
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("""update private.app_flag set value = '"pod"' where name = 'team_source'""")
        try:
            pgtest.apply_files(url, down)
        except RuntimeError as exc:  # pgtest wraps the database error
            assert "switch teams back to HR first" in str(exc)
        else:
            raise AssertionError("the down file ran while teams come from the pod mapping")
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("""update private.app_flag set value = '"hr"' where name = 'team_source'""")
        pgtest.apply_files(url, down)
        assert restored_functions(url) == before
        assert worker_person_grants(url) == grants
        pgtest.apply_files(url, [p for p in files if p.name == POD_TEAMS])
    finally:
        pgtest.drop_database(server, name)


def test_pod_teams_down_refuses_while_an_apply_back_to_hr_is_unfinished(server):
    """Flip to pods, flip back to HR moving one batch only: the down file refuses (leads still carry
    pod leaders); once the apply is finished it succeeds and every lead carries its HR manager."""
    name = f"hub_test_{os.getpid()}_podback"
    url = pgtest.fresh_hub_database(name, server)
    down = [p for p in pgtest.down_files() if p.name == POD_TEAMS]
    try:
        seed.main(["--database-url", url, "--leads", "1500", "--set-domain"])
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("update private.rate_limit set per_hour = 1000000")
            admin = User("admin", "synthetic.admin001@example.test", uid("podback-admin"), "admin")
            conn.execute("insert into private.app_user (user_id, email) values (%s, %s)", [admin.user_id, admin.email])
            api = Api(conn, admin)
            for pod in api.call("admin_teams")["pods"]:
                if pod["decision"] == "undecided":
                    api.call("admin_decide_pod", p_pod=pod["pod"], p_decision="no_leader")

            def flip(to: str, batch: int, finish: bool) -> int:
                n = api.call("admin_teams")["preview"]["leads_changing"]
                out = api.call("admin_set_team_source", p_source=to, p_expect_leads=n, p_batch=batch)
                while finish and out["remaining"]:
                    out = api.call("admin_apply_teams", p_batch=batch)
                return n

            flip("pod", 20000, True)
            back = flip("hr", 500, False)
            assert back > 500
            try:
                pgtest.apply_files(url, down)
            except RuntimeError as exc:
                assert "finish the teams apply first" in str(exc)
            else:
                raise AssertionError("the down file ran with leads still carrying pod leaders")
            out = {"remaining": 1}
            while out["remaining"]:
                out = api.call("admin_apply_teams", p_batch=500)
            assert conn.execute("select count(*) from private.app_flag where name = 'team_apply'").fetchone()[0] == 0
        pgtest.apply_files(url, down)
        with psycopg.connect(url) as conn:
            wrong = conn.execute(
                """select count(*) from private.lead l
                   left join private.person o on o.person_id = l.owner_person_id
                   left join private.person m on m.email = o.manager_email and m.person_id <> o.person_id
                   where l.removed_at is null and l.manager_person_id is distinct from m.person_id""").fetchone()[0]
            assert wrong == 0
    finally:
        pgtest.drop_database(server, name)


HOME_DCD = "20261220002700_home_dcd.sql"


def home_breakdown_entry(url: str) -> tuple:
    with psycopg.connect(url) as conn:
        return conn.execute(
            """select p.prosrc, pg_get_function_arguments(p.oid), pg_get_function_result(p.oid), p.prosecdef,
                      p.proconfig, pg_get_userbyid(p.proowner), p.provolatile, p.proacl::text, p.prolang
               from pg_proc p join pg_namespace ns on ns.oid = p.pronamespace
               where ns.nspname = 'api' and p.proname = 'home_breakdown'""").fetchall()


def function_text(path, head: str) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(head)
    return text[start:text.index("\n$$;\n", start) + len("\n$$;\n")]


def test_home_dcd_replaces_only_the_text_and_its_down_puts_the_pod_teams_text_back(server):
    """20261220002700_home_dcd changes the text of api.home_breakdown and nothing else in its catalog
    entry; the down file holds the 20261215002200 text verbatim and puts it back (up, down, up)."""
    head = "create or replace function api.home_breakdown()"
    migrations = ROOT / "supabase" / "migrations"
    down_path = ROOT / "supabase" / "migrations_down" / HOME_DCD
    previous = function_text(migrations / POD_TEAMS, head)
    assert previous in down_path.read_text(encoding="utf-8")
    assert later_texts(head) == [HOME_DCD], "a later migration replaces api.home_breakdown"
    new = function_text(migrations / HOME_DCD, head)
    assert new.count("'dcd', x.dcd") == 2 and "status_bucket = 'dcd') as dcd" in new
    # the only lines the migration adds or changes are the dcd ones
    added = [line for line in new.splitlines() if line not in previous.splitlines()]
    assert all("dcd" in line or "going_quiet, g.ready_to_enrol" in line for line in added), added
    assert len(added) == 7, added

    name = f"hub_test_{os.getpid()}_homedcd"
    url = pgtest.create_database(server, name)
    try:
        pgtest.bootstrap(url)
        files = pgtest.migration_files()
        down = [p for p in pgtest.down_files() if p.name == HOME_DCD]
        pgtest.apply_files(url, [p for p in files if p.name < HOME_DCD])
        before = home_breakdown_entry(url)
        pgtest.apply_files(url, [p for p in files if p.name == HOME_DCD])
        after = home_breakdown_entry(url)
        assert len(before) == len(after) == 1
        assert before[0][0] != after[0][0]
        assert before[0][1:] == after[0][1:]
        pgtest.apply_files(url, down)
        assert home_breakdown_entry(url) == before
        pgtest.apply_files(url, [p for p in files if p.name == HOME_DCD])
        assert home_breakdown_entry(url) == after
    finally:
        pgtest.drop_database(server, name)


def later_texts(head: str) -> list[str]:
    """The migrations after 20261215002200 that define api.home_breakdown."""
    return [p.name for p in sorted((ROOT / "supabase" / "migrations").glob("*.sql"))
            if p.name > POD_TEAMS and head in p.read_text(encoding="utf-8")]
