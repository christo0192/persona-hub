"""reclaim.py: the estimate and the gate as plain arithmetic, then on scratch databases with every
migration and invented tables: the check changes nothing, the rewrite shrinks a table whose rows
were mostly deleted and its indexes still answer, a table over the limit is skipped while the next
one runs, unknown or badly named tables are refused before any statement, a busy table is skipped,
and the exit codes."""

from __future__ import annotations

import re

import psycopg
import pytest
from psycopg import sql

import deploylib
import reclaim
from conftest import as_url, write_env
from deploylib import ToolError
from reclaim import MB, REWRITE, SKIP, STOP, Plan, TableStats, estimate_copy, gate, parse_tables

# ---------------------------------------------------------------- arithmetic


def stats(**kw) -> TableStats:
    base = {"total": 100 * 8192, "heap": 60 * 8192, "toast": 20 * 8192, "live_rows": 0, "dead_rows": 0,
            "toast_live": 0, "toast_dead": 0, "row_width": 100, "fillfactor": 100}
    base.update(kw)
    return TableStats(**base)


def test_gate_arithmetic_and_margin_bounds():
    assert gate(100, 10, 112, 1.1)  # 100 + 11 < 112
    assert not gate(100, 10, 111, 1.1)  # not strictly under the limit
    assert gate(100, 10, 111, 1.0)
    assert not gate(100, 10, 120, 2.0)  # 100 + 20 is not under 120
    with pytest.raises(ValueError):
        gate(1, 1, 10, 0.99)
    with pytest.raises(ValueError):
        gate(1, 1, 10, 2.01)


def test_estimate_copy():
    # no live and no dead rows counted: the whole current size
    assert estimate_copy(stats()) == 100 * 8192
    assert estimate_copy(stats(row_width=None)) == 100 * 8192
    # 100 live rows of 80 bytes fit one page; the TOAST table has no chunks counted: whole
    s = stats(live_rows=100, dead_rows=900, row_width=80)
    assert estimate_copy(s) == 20 * 8192 + 8192 + 20 * 8192
    # a half fill factor needs twice the pages
    assert estimate_copy(stats(live_rows=1000, row_width=80, fillfactor=50)) == (
        20 * 8192 + 20 * 8192 + 20 * 8192)
    # live chunks: a quarter page each
    assert estimate_copy(stats(live_rows=100, row_width=80, toast_live=6, toast_dead=70)) == (
        20 * 8192 + 8192 + 6 * 2048)
    # never more than the current heap or TOAST size
    assert estimate_copy(stats(live_rows=10**9, row_width=200, toast_live=10**9)) == 100 * 8192
    # a column with no statistics: the whole heap
    assert estimate_copy(stats(live_rows=100, row_width=None)) == 20 * 8192 + 60 * 8192 + 20 * 8192


def test_plan_decisions():
    kw = {"database": 300 * MB, "limit": 490 * MB, "margin": 1.1, "min_gain": MB}
    assert Plan(total=50 * MB, copy=10 * MB, **kw).decision == REWRITE
    assert Plan(total=50 * MB, copy=49.5 * MB, **kw).decision == SKIP  # gain under 1 MB
    assert Plan(total=300 * MB, copy=180 * MB, **kw).decision == STOP  # 300 + 198 is over 490
    line = Plan(total=300 * MB, copy=180 * MB, **kw).line("private.x")
    assert "total 300.0 MB" in line and "estimated copy 180.0 MB" in line and "room 190.0 MB" in line
    assert line.endswith("STOP (not enough room for the copy; skipped)")


def test_parse_tables():
    assert parse_tables(None) == (list(reclaim.DEFAULT_TABLES), False)
    assert parse_tables("private.call, lead,call") == (["call", "lead"], True)
    for bad in ["", "call,", "Call", "call;drop", "public.call", "a.b.c", '"call"', "x y", "1call", "a" * 64]:
        with pytest.raises(ToolError, match="REFUSED"):
            parse_tables(bad)


def test_cli_arguments(tmp_path):
    env = str(tmp_path / ".env.t")
    for args in (["--check", "--yes"], ["--margin", "2.5"], ["--margin", "0.9"], ["--limit-mb", "0"],
                 ["--min-gain-mb", "-1"]):
        with pytest.raises(SystemExit):
            reclaim.main(["--env-file", env, "--local", *args])


def test_a_bad_name_is_refused_before_connecting(tmp_path, monkeypatch, capsys):
    def no_connection(*_a, **_k):
        raise AssertionError("connected")

    monkeypatch.setattr(deploylib, "connect_from_env", no_connection)
    env = str(write_env(tmp_path / ".env.t", {"SUPABASE_DB_URL": "postgresql://u@127.0.0.1/x"}))
    for bad in ("call;drop table private.call", "public.call", "Call"):
        assert reclaim.main(["--env-file", env, "--local", "--yes", "--tables", bad]) == 1
        assert "REFUSED" in capsys.readouterr().err


def test_cli_refuses_a_hosted_url_without_the_matching_ref(tmp_path, capsys):
    env = write_env(tmp_path / ".env.t", {
        "SUPABASE_DB_URL": "postgresql://postgres.zyxwvutsrq9876543210:very-secret@aws-0-xx.pooler.supabase.com:5432/postgres",
        "SUPABASE_PROJECT_REF": "abcdefghij0123456789",
    })
    assert reclaim.main(["--env-file", str(env), "--check"]) == 1
    err = capsys.readouterr().err
    assert "REFUSED" in err and "very-secret" not in err


# ---------------------------------------------------------------- on a database


def make_table(conninfo: str, name: str, rows: int, keep_every: int, *, blob: bool = False) -> None:
    """An invented table owned by hub_api (no autovacuum, so only the tool changes it), with a
    primary key and an index on `body`; then every row deleted but one in `keep_every`."""
    t = sql.Identifier("private", name)
    with psycopg.connect(conninfo, autocommit=True) as su:
        su.execute("set role hub_api")
        su.execute(sql.SQL("create table {} (id int primary key, body text not null, blob text)"
                           " with (autovacuum_enabled = false, toast.autovacuum_enabled = false)").format(t))
        su.execute(sql.SQL("create index {} on {} (body)").format(sql.Identifier(name + "_body_idx"), t))
        if blob:  # stored out of line and uncompressed, so the TOAST table holds it
            su.execute(sql.SQL("alter table {} alter column blob set storage external").format(t))
        su.execute(sql.SQL("insert into {} select g, 'synthetic row ' || g || ' ' || repeat('z', 200),"
                           " case when %s and g %% 2 = 0 then repeat('q', 3000) end"
                           " from generate_series(1, %s) g").format(t), [blob, rows])
        if keep_every > 1:
            su.execute(sql.SQL("delete from {} where id %% %s <> 0").format(t), [keep_every])


def state(conninfo: str, name: str) -> tuple:
    """The table's file (new after a rewrite), its total size and the manual vacuum and analyze counts."""
    with psycopg.connect(conninfo) as su:
        return su.execute(
            "select pg_relation_filenode(c.oid), pg_total_relation_size(c.oid), s.vacuum_count, s.analyze_count"
            "  from pg_class c join pg_stat_user_tables s on s.relid = c.oid"
            " where c.oid = to_regclass(%s)", ["private." + name]).fetchone()


def env_for(tmp_path, conninfo: str) -> str:
    return str(write_env(tmp_path / ".env.t", {"SUPABASE_DB_URL": as_url(conninfo)}))


def db_size(conninfo: str) -> int:
    with psycopg.connect(conninfo) as su:
        return su.execute("select pg_database_size(current_database())").fetchone()[0]


def test_check_changes_nothing(migrated_db, tmp_path, capsys, monkeypatch):
    make_table(migrated_db, "rc_one", 4000, 10, blob=True)
    make_table(migrated_db, "rc_two", 2000, 2)
    before = {n: state(migrated_db, n) for n in ("rc_one", "rc_two")}
    env = env_for(tmp_path, migrated_db)

    assert reclaim.main(["--env-file", env, "--local", "--tables", "rc_one,private.rc_two",
                         "--min-gain-mb", "0"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("CHECK ONLY: limit 490.0 MB, margin 1.10")
    assert re.search(r"private\.rc_one: total [\d.]+ MB, estimated copy [\d.]+ MB, .*: REWRITE", out)
    assert "private.rc_two: total" in out and "rewritten" not in out
    assert "returned 0.0 MB" in out and out.rstrip().endswith("check only: nothing was changed")
    assert {n: state(migrated_db, n) for n in before} == before
    assert all(s[2] == 0 and s[3] == 0 for s in before.values())  # not even a plain vacuum ran

    # the default list on the migrated schema; a table of that list that is missing is skipped
    monkeypatch.setattr(reclaim, "DEFAULT_TABLES", ("rc_absent", *reclaim.DEFAULT_TABLES))
    assert reclaim.main(["--env-file", env, "--local", "--check"]) == 0
    out = capsys.readouterr().out
    assert "private.rc_absent: not found, skipped" in out
    for name in reclaim.DEFAULT_TABLES[1:]:
        assert f"private.{name}: total" in out

    # an unknown table among known ones: refused, nothing done to the others
    assert reclaim.main(["--env-file", env, "--local", "--yes", "--tables", "rc_one,rc_nope"]) == 1
    assert "REFUSED: no such table in private: rc_nope; nothing was changed" in capsys.readouterr().err
    assert state(migrated_db, "rc_one") == before["rc_one"]


def test_yes_shrinks_a_table_and_its_indexes_work(migrated_db, tmp_path, capsys):
    make_table(migrated_db, "rc_big", 20000, 10, blob=True)
    filenode, total, _, _ = state(migrated_db, "rc_big")
    db_before = db_size(migrated_db)
    env = env_for(tmp_path, migrated_db)

    assert reclaim.main(["--env-file", env, "--local", "--yes", "--tables", "rc_big"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("RECLAIM: limit 490.0 MB")
    assert ": REWRITE" in out and "  rewritten: total" in out
    copy_mb = float(re.search(r"estimated copy ([\d.]+) MB", out).group(1))
    new_filenode, new_total, vacuums, _ = state(migrated_db, "rc_big")
    assert new_filenode != filenode
    assert new_total < total * 0.3
    assert new_total / MB <= copy_mb + 0.1  # the estimate is on the high side
    assert vacuums == 1  # the plain vacuum ran first (a VACUUM FULL is not counted here)
    assert db_size(migrated_db) < db_before
    assert re.search(r"returned [1-9][\d.]* MB", out)

    with psycopg.connect(migrated_db) as su:
        assert su.execute("select count(*), count(blob) from private.rc_big").fetchone() == (2000, 2000)
        su.execute("set enable_seqscan = off")
        query = "select id from private.rc_big where body = %s"
        plan = "\n".join(r[0] for r in su.execute("explain " + query, ["synthetic row 70 " + "z" * 200]))
        assert "rc_big_body_idx" in plan, plan
        assert su.execute(query, ["synthetic row 70 " + "z" * 200]).fetchall() == [(70,)]
        assert su.execute(query, ["synthetic row 71 " + "z" * 200]).fetchall() == []
        assert su.execute("select length(blob) from private.rc_big where id = 80").fetchone() == (3000,)


def test_a_table_over_the_limit_is_skipped_and_the_next_runs(migrated_db, tmp_path, capsys):
    make_table(migrated_db, "rc_large", 20000, 2)  # half kept: a copy of a few MB
    make_table(migrated_db, "rc_small", 2000, 10)  # a copy far under 1 MB
    large, small = state(migrated_db, "rc_large"), state(migrated_db, "rc_small")
    env = env_for(tmp_path, migrated_db)
    base = ["--env-file", env, "--local", "--yes", "--tables", "rc_large,rc_small", "--min-gain-mb", "0"]

    # every table over the limit: all STOP, nothing rewritten, exit 0
    assert reclaim.main([*base, "--limit-mb", "1"]) == 0
    out = capsys.readouterr().out
    assert out.count(": STOP (not enough room for the copy; skipped)") == 2 and "rewritten" not in out
    assert state(migrated_db, "rc_large")[0] == large[0] and state(migrated_db, "rc_small")[0] == small[0]

    # room for the small copy only (its indexes count whole: about 1 MB; the large one's is several)
    limit_mb = (db_size(migrated_db) + 3 * MB) / MB
    assert reclaim.main([*base, "--limit-mb", f"{limit_mb:.3f}"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"private\.rc_large: .*: STOP", out)
    assert re.search(r"private\.rc_small: .*: REWRITE\n  rewritten: total", out)
    assert state(migrated_db, "rc_large")[0] == large[0]
    assert state(migrated_db, "rc_small")[0] != small[0]


def test_a_busy_table_is_skipped_and_an_error_sets_the_exit_code(migrated_db, tmp_path, capsys, monkeypatch):
    for name in ("rc_busy", "rc_bad", "rc_fine"):
        make_table(migrated_db, name, 3000, 10)
    nodes = {n: state(migrated_db, n)[0] for n in ("rc_busy", "rc_bad", "rc_fine")}
    env = env_for(tmp_path, migrated_db)
    monkeypatch.setattr(reclaim, "LOCK_TIMEOUT", "1s")

    real_vacuum = reclaim.vacuum

    def vacuum(conn, name, *, full):
        if name == "rc_bad" and full:
            conn.execute("select 1 / (select count(*) - count(*) from private.rc_bad)")  # a real error
        real_vacuum(conn, name, full=full)

    monkeypatch.setattr(reclaim, "vacuum", vacuum)
    args = ["--env-file", env, "--local", "--yes", "--tables", "rc_busy,rc_fine", "--min-gain-mb", "0"]

    # a reader holds rc_busy: its rewrite is not waited for, the next table runs, exit 0
    with psycopg.connect(migrated_db) as holder:
        holder.execute("select count(*) from private.rc_busy")  # ACCESS SHARE until the rollback
        assert reclaim.main(args) == 0
        holder.rollback()
    out = capsys.readouterr().out
    assert "private.rc_busy: BUSY (its lock was not granted within the lock timeout); skipped" in out
    assert re.search(r"private\.rc_fine: .*: REWRITE\n  rewritten", out)
    assert state(migrated_db, "rc_busy")[0] == nodes["rc_busy"]
    assert state(migrated_db, "rc_fine")[0] != nodes["rc_fine"]

    # an error on one table: reported by type only, the next table still runs, exit 1
    args[args.index("rc_busy,rc_fine")] = "rc_bad,rc_busy"
    assert reclaim.main(args) == 1
    out = capsys.readouterr().out
    assert "private.rc_bad: ERROR (DivisionByZero, SQLSTATE 22012); skipped" in out
    assert "division by zero" not in out
    assert re.search(r"private\.rc_busy: .*: REWRITE\n  rewritten", out)
    assert state(migrated_db, "rc_bad")[0] == nodes["rc_bad"]
    assert state(migrated_db, "rc_busy")[0] != nodes["rc_busy"]
