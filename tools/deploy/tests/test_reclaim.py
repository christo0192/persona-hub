"""reclaim.py on scratch databases with every migration: the check changes nothing, the gate stops
before any change, the rewrite happens and the search index comes back with its exact definition,
also when a step fails or the connection is lost, and a missing index is refused."""

from __future__ import annotations

import psycopg
import pytest
from psycopg.types.json import Jsonb

import deploylib
import reclaim
from conftest import as_url, write_env
from deploylib import ToolError

TSV = "jsonb_to_tsvector('simple'::regconfig, card - 'story', '[\"string\"]'::jsonb)"


def fill(conninfo: str, n: int = 200) -> None:
    """Invented leads and cards, then every card rewritten twice (dead rows for the rewrite)."""
    with psycopg.connect(conninfo, autocommit=True) as su:
        su.execute("insert into private.lead (lead_id, status_bucket, stage) "
                   "select 'SYN-RC-' || lpad(g::text, 4, '0'), 'fu', 'followup' from generate_series(1, %s) g", [n])
        su.execute(
            "insert into private.lead_insight (lead_id, card) "
            "select 'SYN-RC-' || lpad(g::text, 4, '0'), jsonb_build_object("
            " 'summary', 'Synthetic reclaim summary rcword' || g || ' ' || repeat('filler ', 40),"
            " 'story', jsonb_build_object('text', 'rcstoryword'))"
            " from generate_series(1, %s) g", [n])
        for _ in range(2):
            su.execute("update private.lead_insight set card = card || %s", [Jsonb({"touched": "rctouched"})])


def state(conninfo: str) -> tuple:
    """The table's file (changes when it is rewritten) and the search index's definition."""
    with psycopg.connect(conninfo) as su:
        return su.execute(
            "select pg_relation_filenode('private.lead_insight'),"
            " pg_get_indexdef(to_regclass('private.lead_insight_search_idx'))").fetchone()


def finds(conninfo: str, word: str) -> list[str]:
    """Leads whose card has the word, read through the search index (asserted from the plan)."""
    query = f"select lead_id from private.lead_insight where {TSV} @@ to_tsquery('simple', %s)"
    with psycopg.connect(conninfo) as su:
        su.execute("set enable_seqscan = off")
        plan = "\n".join(r[0] for r in su.execute("explain " + query, [word]))
        assert "lead_insight_search_idx" in plan, plan
        return [r[0] for r in su.execute(query, [word])]


def env_for(tmp_path, conninfo: str) -> str:
    return str(write_env(tmp_path / ".env.t", {"SUPABASE_DB_URL": as_url(conninfo)}))


def session(conninfo: str):
    conn = deploylib.connect(deploylib.parse_db_url(as_url(conninfo)), [], autocommit=True)
    reclaim.prepare_session(conn)
    return conn


def test_mode_is_required(tmp_path):
    with pytest.raises(SystemExit):
        reclaim.main(["--env-file", str(tmp_path / ".env.t"), "--local"])
    with pytest.raises(SystemExit):
        reclaim.main(["--env-file", str(tmp_path / ".env.t"), "--local", "--check", "--yes"])


def test_check_gate_and_rewrite(migrated_db, tmp_path, capsys):
    fill(migrated_db)
    filenode, definition = state(migrated_db)
    assert definition.startswith("CREATE INDEX lead_insight_search_idx ON private.lead_insight USING gin")
    env = env_for(tmp_path, migrated_db)

    # --check: the numbers, nothing changed
    assert reclaim.main(["--env-file", env, "--local", "--check"]) == 0
    out = capsys.readouterr().out
    assert "search index: present" in out and "gate: database" in out and "490.0 MB: PASS" in out
    assert "check only: nothing was changed" in out
    assert state(migrated_db) == (filenode, definition)

    # the gate stops before any change
    assert reclaim.main(["--env-file", env, "--local", "--yes", "--limit-mb", "1"]) == 1
    out = capsys.readouterr().out
    assert ": STOP" in out and "STOP: not enough room for the rewrite; nothing was changed" in out
    assert "dropped" not in out
    assert state(migrated_db) == (filenode, definition)

    # --yes: the table is rewritten and the index is back with the same definition
    assert reclaim.main(["--env-file", env, "--local", "--yes", "--limit-mb", "100000"]) == 0
    out = capsys.readouterr().out
    assert "before:" in out and "after:" in out and "rewrote private.lead_insight" in out
    assert "search index created again from its definition" in out and "returned" in out
    new_filenode, new_definition = state(migrated_db)
    assert new_filenode != filenode
    assert new_definition == definition
    assert finds(migrated_db, "rcword7") == ["SYN-RC-0007"]
    assert finds(migrated_db, "rcstoryword") == []
    with psycopg.connect(migrated_db) as su:
        assert su.execute("select count(*) from private.lead_insight").fetchone()[0] == 200
        assert su.execute("select pg_get_userbyid(relowner) from pg_class where oid = "
                          "'private.lead_insight_search_idx'::regclass").fetchone()[0] == "hub_api"


def test_the_index_comes_back_whatever_fails(migrated_db, monkeypatch):
    fill(migrated_db, 20)
    filenode, definition = state(migrated_db)

    # a lock held elsewhere: the drop times out, nothing changes
    with psycopg.connect(migrated_db) as holder:
        holder.execute("select count(*) from private.lead_insight")  # ACCESS SHARE until the rollback
        conn = session(migrated_db)
        try:
            with pytest.raises(psycopg.errors.LockNotAvailable):
                reclaim.reclaim(conn, 10**12, lock_timeout="1s", out=lambda *_: None)
        finally:
            conn.close()
        holder.rollback()
    assert state(migrated_db) == (filenode, definition)

    # the rewrite fails after the drop: the index is created again
    monkeypatch.setattr(reclaim, "VACUUM_SQL", "vacuum full private.no_such_table_here")
    lines: list[str] = []
    conn = session(migrated_db)
    try:
        with pytest.raises(psycopg.errors.UndefinedTable):
            reclaim.reclaim(conn, 10**12, out=lines.append)
    finally:
        conn.close()
    assert "dropped private.lead_insight_search_idx" in lines
    assert "search index created again from its definition" in lines
    assert state(migrated_db) == (filenode, definition)
    assert finds(migrated_db, "rcword3") == ["SYN-RC-0003"]

    # the connection dies after the drop: the index is created on a new connection
    monkeypatch.setattr(reclaim, "VACUUM_SQL", "select pg_terminate_backend(pg_backend_pid())")
    lines = []
    conn = session(migrated_db)
    conn.execute("reset role")  # a superuser's backend: only the session's own (superuser) role may end it
    try:
        with pytest.raises(psycopg.OperationalError):
            reclaim.reclaim(conn, 10**12, reconnect=lambda: session(migrated_db), out=lines.append)
    finally:
        conn.close()
    assert "the connection was lost: putting the index back on a new connection" in lines
    assert "search index created again from its definition" in lines
    assert state(migrated_db)[1] == definition


def test_a_missing_index_is_refused(migrated_db, tmp_path, capsys):
    fill(migrated_db, 20)
    with psycopg.connect(migrated_db, autocommit=True) as su:
        su.execute("drop index private.lead_insight_search_idx")
    filenode = state(migrated_db)[0]
    env = env_for(tmp_path, migrated_db)
    assert reclaim.main(["--env-file", env, "--local", "--check"]) == 0
    assert "search index: MISSING" in capsys.readouterr().out
    assert reclaim.main(["--env-file", env, "--local", "--yes"]) == 1
    assert "REFUSED: the index private.lead_insight_search_idx is missing" in capsys.readouterr().err
    assert state(migrated_db) == (filenode, None)
    conn = session(migrated_db)
    try:
        with pytest.raises(ToolError, match="missing"):
            reclaim.reclaim(conn, 10**12, out=lambda *_: None)
    finally:
        conn.close()


def test_cli_refuses_a_hosted_url_without_the_matching_ref(tmp_path, capsys):
    env = write_env(tmp_path / ".env.t", {
        "SUPABASE_DB_URL": "postgresql://postgres.zyxwvutsrq9876543210:very-secret@aws-0-xx.pooler.supabase.com:5432/postgres",
        "SUPABASE_PROJECT_REF": "abcdefghij0123456789",
    })
    assert reclaim.main(["--env-file", str(env), "--check"]) == 1
    err = capsys.readouterr().err
    assert "REFUSED" in err and "very-secret" not in err
