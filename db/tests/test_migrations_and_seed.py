"""Migrations apply up, down and up again cleanly in a separate database; the synthetic
seed fills a fresh database and the api works on it."""

from __future__ import annotations

import os
import sys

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
