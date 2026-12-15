"""reclaim.py: the estimate and the gates as plain arithmetic; the refusals before any statement
(bad names, the transaction pooler's port, a session that loses its settings); then on scratch
databases with every migration and invented tables: the check changes nothing, the rewrite
shrinks a table and its indexes still answer, bloated indexes are rebuilt first so the table fits,
wide rows are never under-estimated, the order is computed and stopped tables get a second pass,
busy and failing tables, a rewrite that did not happen, a lost connection and an index build
running elsewhere."""

from __future__ import annotations

import re
import threading
import time

import psycopg
import pytest
from psycopg import sql

import deploylib
import reclaim
from conftest import as_url, write_env
from deploylib import ToolError
from reclaim import (
    MB,
    REINDEX,
    REWRITE,
    SKIP,
    STOP,
    Plan,
    TableStats,
    estimate_copy,
    estimate_heap,
    gate,
    index_decision,
    parse_tables,
    unreliable,
)

PAGE = 8192

# ---------------------------------------------------------------- arithmetic


def stats(**kw) -> TableStats:
    base = {"total": 100 * PAGE, "heap": 60 * PAGE, "toast": 20 * PAGE, "n_live": 0, "reltuples": -1,
            "toast_n_live": 0, "toast_reltuples": -1, "data_width": 100, "natts": 3, "fillfactor": 100}
    base.update(kw)
    return TableStats(**base)


def test_gate_arithmetic_and_margin_bounds():
    assert gate(100, 10, 112, 1.1)  # 100 + 11 < 112
    assert not gate(100, 10, 111, 1.1)  # not strictly under the limit
    assert gate(100, 10, 111, 1.0)
    assert not gate(100, 10, 120, 2.0)
    with pytest.raises(ValueError):
        gate(1, 1, 10, 0.99)
    with pytest.raises(ValueError):
        gate(1, 1, 10, 2.01)
    assert index_decision(MB - 1, 0, 10 * MB, 1.1) == SKIP
    assert index_decision(5 * MB, 4 * MB, 10 * MB, 1.1) == REINDEX  # 4 + 5.5 < 10
    assert index_decision(6 * MB, 4 * MB, 10 * MB, 1.1) == STOP  # 4 + 6.6 is over 10


def test_row_width_and_whole_rows_per_page():
    # header 23 + 1 bitmap byte -> 24; 24 + 100 -> 128; plus the line pointer
    assert stats(data_width=100, natts=3).row_width == 132
    assert stats(data_width=100, natts=9).row_width == 140  # a 2-byte bitmap: header 32
    # rows of 1692 bytes: 4 whole rows a page need 1000 pages; with a wide row's gap left at the
    # end of every page, 4000 * 1692 / (8168 - 2048) need 1106, and the greater count is used
    wide = stats(heap=10**9, n_live=4000, data_width=1664, natts=2)
    assert wide.row_width == 1692
    assert estimate_heap(wide) == 1106 * PAGE
    # a row wider than a page: the whole heap
    assert estimate_heap(stats(n_live=10, data_width=9000)) == 60 * PAGE
    # a half fill factor: 300 * 132 / (8192 - 24 - 4096 - 2048)
    assert estimate_heap(stats(heap=10**9, n_live=300, fillfactor=50)) == 20 * PAGE
    # a fill factor that leaves no room for the reasoning: the whole heap
    assert estimate_heap(stats(n_live=300, fillfactor=30)) == 60 * PAGE
    # tiny rows: 28 bytes each
    assert estimate_heap(stats(heap=10**9, n_live=2910, data_width=0, natts=1)) == 14 * PAGE
    # never more than the current heap; unknown width: the whole heap
    assert estimate_heap(stats(n_live=10**9)) == 60 * PAGE
    assert estimate_heap(stats(n_live=10, data_width=None)) == 60 * PAGE


def test_estimate_copy_and_its_statistics():
    # no live rows counted for a heap with pages: the whole current size
    assert estimate_copy(stats()) == 100 * PAGE
    assert estimate_copy(stats(n_live=0, reltuples=0)) == 100 * PAGE
    # the greater of the counter and reltuples (a counter reset leaves reltuples alone)
    assert estimate_copy(stats(n_live=0, reltuples=124)) == estimate_copy(stats(n_live=124, reltuples=3))
    # 124 rows of 132 bytes fill 3 pages; TOAST with nothing counted counts whole
    assert estimate_copy(stats(n_live=124)) == 20 * PAGE + 3 * PAGE + 20 * PAGE
    # live chunks: a quarter page each
    assert estimate_copy(stats(n_live=124, toast_n_live=6)) == 20 * PAGE + 3 * PAGE + 6 * 2048
    assert estimate_copy(stats(n_live=124, toast_reltuples=10)) == 20 * PAGE + 3 * PAGE + 10 * 2048
    # an empty heap: indexes and TOAST only
    assert estimate_copy(stats(heap=0, total=40 * PAGE, n_live=0)) == 40 * PAGE

    assert unreliable(stats()) == "no live rows counted"
    assert unreliable(stats(n_live=10, data_width=None)) == "no column widths (never analysed)"
    assert unreliable(stats(n_live=10, reltuples=-1)) == "never vacuumed or analysed"
    assert unreliable(stats(n_live=0, reltuples=5000)).startswith("row counts disagree")
    assert unreliable(stats(n_live=5000, reltuples=4800)) is None


def test_plan_decisions():
    kw = {"database": 300 * MB, "limit": 490 * MB, "margin": 1.1, "min_gain": MB}
    assert Plan(total=50 * MB, copy=10 * MB, **kw).decision == REWRITE
    assert Plan(total=50 * MB, copy=49.5 * MB, **kw).decision == SKIP
    assert Plan(total=300 * MB, copy=180 * MB, **kw).decision == STOP
    line = Plan(total=300 * MB, copy=180 * MB, **kw).line("private.x")
    assert "total 300.0 MB" in line and "estimated copy 180.0 MB" in line and "room 190.0 MB" in line
    assert line.endswith("STOP (not enough room for the copy)")


def test_parse_tables():
    assert parse_tables(None) == (list(reclaim.DEFAULT_TABLES), False)
    assert parse_tables("private.call, lead,call") == (["call", "lead"], True)
    for bad in ["", "call,", "Call", "call;drop", "public.call", "a.b.c", '"call"', "x y", "1call", "a" * 64]:
        with pytest.raises(ToolError, match="REFUSED"):
            parse_tables(bad)


def test_cli_arguments(tmp_path):
    env = str(tmp_path / ".env.t")
    for args in (["--check", "--yes"], ["--margin", "2.5"], ["--margin", "0.9"], ["--limit-mb", "0"],
                 ["--limit-mb", "495.5"], ["--limit-mb", "nan"], ["--min-gain-mb", "-1"]):
        with pytest.raises(SystemExit):
            reclaim.main(["--env-file", env, "--local", *args])
    assert reclaim.build_parser().parse_args(["--env-file", env, "--limit-mb", "495"]).limit_mb == 495


def test_refused_before_connecting(tmp_path, monkeypatch, capsys):
    def refuse(*_a, **_k):
        raise AssertionError("connected")

    monkeypatch.setattr(deploylib, "connect_from_env", refuse)
    env = str(write_env(tmp_path / ".env.t", {"SUPABASE_DB_URL": "postgresql://u@127.0.0.1/x"}))
    for bad in ("call;drop table private.call", "public.call", "Call"):
        assert reclaim.main(["--env-file", env, "--local", "--yes", "--tables", bad]) == 1
        assert "REFUSED" in capsys.readouterr().err
    pooled = str(write_env(tmp_path / ".env.p", {"SUPABASE_DB_URL": "postgresql://u:pw-secret@127.0.0.1:6543/x"}))
    assert reclaim.main(["--env-file", pooled, "--local", "--check"]) == 1
    err = capsys.readouterr().err
    assert "REFUSED: port 6543 is the transaction-mode pooler" in err and "pw-secret" not in err


def test_cli_refuses_a_hosted_url_without_the_matching_ref(tmp_path, capsys):
    env = write_env(tmp_path / ".env.t", {
        "SUPABASE_DB_URL": "postgresql://postgres.zyxwvutsrq9876543210:very-secret@aws-0-xx.pooler.supabase.com:5432/postgres",
        "SUPABASE_PROJECT_REF": "abcdefghij0123456789",
    })
    assert reclaim.main(["--env-file", str(env), "--check"]) == 1
    err = capsys.readouterr().err
    assert "REFUSED" in err and "very-secret" not in err


class StubConn:
    """A connection whose statements land on other backends, as through a transaction-mode
    pooler: the settings are lost (or, with `keep_settings`, hold while the backend changes)."""

    def __init__(self, keep_settings: bool) -> None:
        self.statements: list[str] = []
        self.keep = keep_settings
        self.pid = 100
        self.closed = self.broken = False

    def add_notice_handler(self, _fn) -> None:
        pass

    def execute(self, query, params=None):
        text = str(query)
        self.statements.append(text)
        answers = {"select current_user": "hub_api" if self.keep else "postgres",
                   "show lock_timeout": "10s" if self.keep else "0",
                   "show statement_timeout": "15min" if self.keep else "0"}
        if text == "select pg_catalog.pg_backend_pid()":
            self.pid += 1
            value = self.pid
        else:
            value = answers.get(text)
        cursor = type("Cursor", (), {})()
        cursor.fetchone = lambda: (value,)
        cursor.fetchall = lambda: []
        return cursor

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize("keep_settings", [False, True])
def test_a_session_that_loses_its_settings_is_refused(tmp_path, monkeypatch, capsys, keep_settings):
    stub = StubConn(keep_settings)
    monkeypatch.setattr(deploylib, "connect_from_env", lambda *_a, **_k: stub)
    env = str(write_env(tmp_path / ".env.t", {"SUPABASE_DB_URL": "postgresql://u@127.0.0.1/x"}))
    assert reclaim.main(["--env-file", env, "--local", "--yes", "--tables", "call"]) == 1
    assert "REFUSED: the session's role and timeouts did not hold" in capsys.readouterr().err
    assert not [s for s in stub.statements if "vacuum" in s or "reindex" in s or "pg_class" in s]
    assert stub.closed


# ---------------------------------------------------------------- on a database


def owner_exec(conninfo: str, *statements: str) -> None:
    """Fixed test statements as hub_api, the owner of everything in private."""
    with psycopg.connect(conninfo, autocommit=True) as su:
        su.execute("set role hub_api")
        for s in statements:
            su.execute(s)


def make_table(conninfo: str, name: str, rows: int, keep_every: int, *, blob: bool = False,
               body_indexes: int = 1) -> None:
    """An invented table (no autovacuum, so only the tool changes it) with a primary key and
    `body_indexes` indexes on `body`; then every row deleted but one in `keep_every`."""
    t = f"private.{name}"
    stmts = [f"create table {t} (id int primary key, body text not null, blob text)"
             " with (autovacuum_enabled = false, toast.autovacuum_enabled = false)"]
    stmts += [f"create index {name}_body{k}_idx on {t} (body)" for k in range(body_indexes)]
    if blob:  # stored out of line and uncompressed, so the TOAST table holds it
        stmts.append(f"alter table {t} alter column blob set storage external")
    stmts.append(f"insert into {t} select g, 'synthetic row ' || g || ' ' || repeat('z', 200),"
                 f" case when {'true' if blob else 'false'} and g % 2 = 0 then repeat('q', 3000) end"
                 f" from generate_series(1, {rows}) g")
    if keep_every > 1:
        stmts.append(f"delete from {t} where id % {keep_every} <> 0")
    owner_exec(conninfo, *stmts)


def state(conninfo: str, name: str) -> tuple:
    """The table's file (new after a rewrite), its total size and the manual vacuum and analyze counts."""
    with psycopg.connect(conninfo) as su:
        return su.execute(
            "select pg_relation_filenode(c.oid), pg_total_relation_size(c.oid), s.vacuum_count, s.analyze_count"
            "  from pg_class c join pg_stat_user_tables s on s.relid = c.oid"
            " where c.oid = to_regclass(%s)", ["private." + name]).fetchone()


def index_sizes(conninfo: str, name: str) -> list[int]:
    with psycopg.connect(conninfo) as su:
        return [r[0] for r in su.execute("select pg_relation_size(indexrelid) from pg_index"
                                         " where indrelid = to_regclass(%s)", ["private." + name])]


def env_for(tmp_path, conninfo: str) -> str:
    return str(write_env(tmp_path / ".env.t", {"SUPABASE_DB_URL": as_url(conninfo)}))


def db_size(conninfo: str) -> int:
    with psycopg.connect(conninfo) as su:
        return su.execute("select pg_database_size(current_database())").fetchone()[0]


def copy_of(out: str, name: str, nth: int = 0) -> float:
    """The estimated copy in MB printed for a table (its nth plan line)."""
    return float(re.findall(rf"private\.{name}: total [\d.]+ MB, estimated copy ([\d.]+) MB", out)[nth])


def test_check_changes_nothing(migrated_db, tmp_path, capsys, monkeypatch):
    make_table(migrated_db, "rc_one", 4000, 10, blob=True)
    make_table(migrated_db, "rc_two", 30000, 2)
    before = {n: state(migrated_db, n) for n in ("rc_one", "rc_two")}
    env = env_for(tmp_path, migrated_db)

    assert reclaim.main(["--env-file", env, "--local", "--tables", "rc_one,private.rc_two",
                         "--min-gain-mb", "0"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("CHECK ONLY (--yes vacuums each table first and decides again on fresh figures):"
                          " limit 490.0 MB, margin 1.10")
    assert "private.rc_one: total" in out and "private.rc_two: total" in out
    assert re.search(r"  index rc_two_body0_idx: [\d.]+ MB, room [\d.]+ MB, needs [\d.]+ MB: REINDEX\n", out)
    assert re.search(r"  index rc_two_pkey: [\d.]+ MB, SKIP \(under 1.0 MB\)", out)
    assert "[the rewrite's figures improve after the index steps]" in out
    assert "rewritten" not in out and "rebuilt" not in out
    assert "returned 0.0 MB" in out and out.rstrip().endswith("check only: nothing was changed")
    assert {n: state(migrated_db, n) for n in before} == before
    assert all(s[2] == 0 and s[3] == 0 for s in before.values())  # not even a plain vacuum ran

    # counters reset after an analyze: the live rows come from reltuples, and the line says so
    owner_exec(migrated_db, "analyze private.rc_two")
    with psycopg.connect(migrated_db, autocommit=True) as su:
        su.execute("select pg_stat_reset_single_table_counters('private.rc_two'::regclass)")
    assert reclaim.main(["--env-file", env, "--local", "--tables", "rc_two", "--min-gain-mb", "0"]) == 0
    out = capsys.readouterr().out
    assert "[statistics unreliable: row counts disagree" in out
    assert 1.0 < copy_of(out, "rc_two") < before["rc_two"][1] / MB  # neither 0 nor the whole size

    # the built-in list on the migrated schema; a table of that list that is missing is skipped
    monkeypatch.setattr(reclaim, "DEFAULT_TABLES", ("rc_absent", *reclaim.DEFAULT_TABLES))
    assert reclaim.main(["--env-file", env, "--local", "--check"]) == 0
    out = capsys.readouterr().out
    assert "private.rc_absent: not found, skipped" in out
    for name in reclaim.DEFAULT_TABLES[1:]:
        assert f"private.{name}: total" in out

    # an unknown table among known ones: refused, nothing done to the others
    assert reclaim.main(["--env-file", env, "--local", "--yes", "--tables", "rc_one,rc_nope"]) == 1
    assert "REFUSED: no such table in private: rc_nope; nothing was changed" in capsys.readouterr().err
    assert state(migrated_db, "rc_one")[:3] == before["rc_one"][:3]


def test_yes_shrinks_a_table_and_its_indexes_work(migrated_db, tmp_path, capsys):
    make_table(migrated_db, "rc_big", 20000, 10, blob=True)
    filenode, total, _, _ = state(migrated_db, "rc_big")
    db_before = db_size(migrated_db)
    env = env_for(tmp_path, migrated_db)

    assert reclaim.main(["--env-file", env, "--local", "--yes", "--tables", "rc_big"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("RECLAIM: limit 490.0 MB")
    assert re.search(r"  index rc_big_body0_idx: .*: REINDEX\n    rebuilt: [\d.]+ MB", out)
    assert re.search(r"  index rc_big_pkey: [\d.]+ MB, SKIP \(under 1.0 MB\)", out)
    assert ": REWRITE\n  rewritten: total" in out
    new_filenode, new_total, vacuums, _ = state(migrated_db, "rc_big")
    assert new_filenode != filenode
    assert new_total < total * 0.3
    assert new_total / MB <= copy_of(out, "rc_big") + 0.1  # the estimate is on the high side
    assert vacuums == 1  # the plain vacuum ran first (a VACUUM FULL is not counted here)
    assert db_size(migrated_db) < db_before
    assert re.search(r"returned [1-9][\d.]* MB", out)

    with psycopg.connect(migrated_db) as su:
        assert su.execute("select count(*), count(blob) from private.rc_big").fetchone() == (2000, 2000)
        su.execute("set enable_seqscan = off")
        query = "select id from private.rc_big where body = %s"
        plan = "\n".join(r[0] for r in su.execute("explain " + query, ["synthetic row 70 " + "z" * 200]))
        assert "rc_big_body0_idx" in plan, plan
        assert su.execute(query, ["synthetic row 70 " + "z" * 200]).fetchall() == [(70,)]
        assert su.execute(query, ["synthetic row 71 " + "z" * 200]).fetchall() == []
        assert su.execute("select length(blob) from private.rc_big where id = 80").fetchone() == (3000,)


def test_bloated_indexes_are_rebuilt_first_so_the_table_fits(migrated_db, tmp_path, capsys):
    """Most of the table is its indexes, bloated: counted whole they would stop the rewrite."""
    make_table(migrated_db, "rc_idx", 30000, 10, body_indexes=3)
    sizes = index_sizes(migrated_db, "rc_idx")
    big = [s for s in sizes if s >= MB]
    filenode, total, _, _ = state(migrated_db, "rc_idx")
    assert sum(sizes) > total / 2  # the indexes are most of the table
    room = 1.1 * max(big) + MB // 2
    assert 1.1 * sum(big) > room  # counted whole, the indexes alone would not fit
    env = env_for(tmp_path, migrated_db)

    limit_mb = (db_size(migrated_db) + room) / MB
    assert reclaim.main(["--env-file", env, "--local", "--yes", "--tables", "rc_idx",
                         "--limit-mb", f"{limit_mb:.3f}"]) == 0
    out = capsys.readouterr().out
    assert out.count(": REINDEX\n    rebuilt:") == len(big) == 3
    assert re.search(r"private\.rc_idx: .*: REWRITE\n  rewritten", out)
    assert state(migrated_db, "rc_idx")[0] != filenode


def test_wide_rows_are_never_under_estimated(migrated_db, tmp_path, capsys):
    """Rows of about 1.7 kB, stored uncompressed: four to a page, not five."""
    owner_exec(migrated_db,
               "create table private.rc_wide (id int not null, body text not null)"
               " with (autovacuum_enabled = false)",
               "alter table private.rc_wide alter column body set storage plain",
               "insert into private.rc_wide select g, repeat('w', 1650) from generate_series(1, 8000) g",
               "delete from private.rc_wide where id % 2 = 0")
    env = env_for(tmp_path, migrated_db)
    assert reclaim.main(["--env-file", env, "--local", "--yes", "--tables", "rc_wide", "--min-gain-mb", "0"]) == 0
    out = capsys.readouterr().out
    assert ": REWRITE\n  rewritten" in out
    with psycopg.connect(migrated_db) as su:
        heap = su.execute("select pg_relation_size('private.rc_wide')").fetchone()[0]
    assert heap == 1000 * PAGE  # 4000 rows, 4 a page
    assert copy_of(out, "rc_wide") * MB >= state(migrated_db, "rc_wide")[1] - 0.05 * MB  # printed to 0.1 MB


def test_rows_of_mixed_width_are_never_under_estimated(migrated_db, tmp_path, capsys):
    """Half the rows narrow, then half wide, so each kind has pages of its own: the average width
    alone would say 8 rows a page, while the wide half takes a page for every 4."""
    owner_exec(migrated_db,
               "create table private.rc_mixed (id int not null, body text not null)"
               " with (autovacuum_enabled = false)",
               "alter table private.rc_mixed alter column body set storage plain",
               "insert into private.rc_mixed select g, repeat('w', case when g <= 4000 then 100 else 1650 end)"
               " from generate_series(1, 8000) g",
               "delete from private.rc_mixed where id % 2 = 0")
    env = env_for(tmp_path, migrated_db)
    assert reclaim.main(["--env-file", env, "--local", "--yes", "--tables", "rc_mixed", "--min-gain-mb", "0"]) == 0
    out = capsys.readouterr().out
    assert ": REWRITE\n  rewritten" in out
    assert copy_of(out, "rc_mixed") * MB >= state(migrated_db, "rc_mixed")[1] - 0.05 * MB  # printed to 0.1 MB


def test_order_is_computed_and_stopped_tables_get_a_second_pass(migrated_db, tmp_path, capsys):
    # rc_many: six bloated indexes; rebuilding them makes the room that rc_half needs
    make_table(migrated_db, "rc_many", 10000, 10, body_indexes=6)
    make_table(migrated_db, "rc_half", 80000, 2, body_indexes=0)
    nodes = {n: state(migrated_db, n)[0] for n in ("rc_many", "rc_half")}
    env = env_for(tmp_path, migrated_db)
    base = ["--env-file", env, "--local", "--yes", "--tables", "rc_many,rc_half", "--min-gain-mb", "0"]

    # every table over the limit: everything STOP, in both passes, nothing rebuilt, exit 0
    assert reclaim.main([*base, "--limit-mb", "1"]) == 0
    out = capsys.readouterr().out
    assert out.count(": STOP (not enough room for the copy)") == 4 and "rewritten" not in out
    assert "rebuilt" not in out and "second pass over the tables the gate stopped:" in out
    assert {n: state(migrated_db, n)[0] for n in nodes} == nodes

    room = 1.1 * max(index_sizes(migrated_db, "rc_many") + index_sizes(migrated_db, "rc_half")) + MB // 2
    limit_mb = (db_size(migrated_db) + room) / MB
    assert reclaim.main([*base, "--limit-mb", f"{limit_mb:.3f}"]) == 0
    out = capsys.readouterr().out
    first, second = out.split("second pass over the tables the gate stopped:\n")
    # the smaller copy first, whatever the order given: rc_half, which does not fit yet
    assert first.index("private.rc_half:") < first.index("private.rc_many:")
    assert re.search(r"private\.rc_half: .*: STOP", first)
    assert re.search(r"private\.rc_many: .*: REWRITE\n  rewritten", first)
    assert re.search(r"private\.rc_half: .*: REWRITE\n  rewritten", second)
    assert all(state(migrated_db, n)[0] != nodes[n] for n in nodes)


def test_busy_failing_and_unchanged_tables(migrated_db, tmp_path, capsys, monkeypatch):
    for name, rows in (("rc_busy", 3000), ("rc_bad", 3100), ("rc_same", 3200), ("rc_fine", 3300)):
        make_table(migrated_db, name, rows, 10)
    nodes = {n: state(migrated_db, n)[0] for n in ("rc_busy", "rc_bad", "rc_same", "rc_fine")}
    env = env_for(tmp_path, migrated_db)
    monkeypatch.setattr(reclaim, "LOCK_TIMEOUT", "1s")
    real = reclaim.vacuum_sql

    def vacuum_sql(name, *, full):
        if full and name == "rc_bad":
            return sql.SQL("select 1 / (select count(*) - count(*) from private.rc_bad)")  # a real error
        if full and name == "rc_same":
            return real(name, full=False)  # runs, but rewrites nothing
        return real(name, full=full)

    monkeypatch.setattr(reclaim, "vacuum_sql", vacuum_sql)
    args = ["--env-file", env, "--local", "--yes", "--min-gain-mb", "0", "--tables", "rc_busy,rc_fine"]

    # a reader holds rc_busy: its rewrite is not waited for, the next table runs, exit 0
    with psycopg.connect(migrated_db) as holder:
        holder.execute("select count(*) from private.rc_busy")  # ACCESS SHARE until the rollback
        assert reclaim.main(args) == 0
        holder.rollback()
    out = capsys.readouterr().out
    assert "private.rc_busy: BUSY during the index steps and the rewrite" in out
    assert re.search(r"private\.rc_fine: .*: REWRITE\n  rewritten", out)
    assert state(migrated_db, "rc_busy")[0] == nodes["rc_busy"]
    assert state(migrated_db, "rc_fine")[0] != nodes["rc_fine"]

    # an error, and a "rewrite" that left the file as it was: both ERROR, the other runs, exit 1
    args[-1] = "rc_bad,rc_same,rc_busy"
    assert reclaim.main(args) == 1
    out = capsys.readouterr().out
    assert "private.rc_bad: ERROR during the index steps and the rewrite (DivisionByZero, SQLSTATE 22012)" in out
    assert "division by zero" not in out
    assert "private.rc_same: ERROR during the index steps and the rewrite (the table was not rewritten" in out
    assert re.search(r"private\.rc_busy: .*: REWRITE\n  rewritten", out)
    assert state(migrated_db, "rc_bad")[0] == nodes["rc_bad"]
    assert state(migrated_db, "rc_same")[0] == nodes["rc_same"]
    assert state(migrated_db, "rc_busy")[0] != nodes["rc_busy"]

    # a vacuum the role may not run only warns: shown by severity and SQLSTATE, and an ERROR
    def not_ours(name, *, full):
        return sql.SQL("vacuum (full) pg_catalog.pg_authid") if full else real(name, full=full)

    monkeypatch.setattr(reclaim, "vacuum_sql", not_ours)
    args[-1] = "rc_same"
    assert reclaim.main(args) == 1
    out = capsys.readouterr().out
    assert re.search(r"    server WARNING \w{5}\n", out)
    assert "private.rc_same: ERROR during the index steps and the rewrite (the server warned" in out
    assert state(migrated_db, "rc_same")[0] == nodes["rc_same"]


def test_a_lost_connection_stops_the_run(migrated_db, tmp_path, capsys, monkeypatch):
    make_table(migrated_db, "rc_first", 2000, 10)
    make_table(migrated_db, "rc_later", 20000, 10)
    nodes = {n: state(migrated_db, n)[0] for n in ("rc_first", "rc_later")}
    env = env_for(tmp_path, migrated_db)
    real = reclaim.vacuum_sql

    def vacuum_sql(name, *, full):
        if full and name == "rc_first":  # the tool's backend ends while the "rewrite" is sent
            with psycopg.connect(migrated_db, autocommit=True) as su:
                su.execute("select pg_terminate_backend(pid) from pg_stat_activity"
                           " where datname = current_database() and pid <> pg_backend_pid()")
            return sql.SQL("select 1")
        return real(name, full=full)

    monkeypatch.setattr(reclaim, "vacuum_sql", vacuum_sql)
    assert reclaim.main(["--env-file", env, "--local", "--yes", "--tables", "rc_later,rc_first",
                         "--min-gain-mb", "0"]) == 1
    out = capsys.readouterr().out
    assert "STOPPED: the connection was lost during private.rc_first" in out
    assert "then look with --check before running again" in out
    assert "private.rc_later: total" not in out  # never started after the loss
    assert {n: state(migrated_db, n)[0] for n in nodes} == nodes


def test_refused_while_an_index_build_runs_elsewhere(migrated_db, tmp_path, capsys):
    make_table(migrated_db, "rc_mine", 2000, 10)
    make_table(migrated_db, "rc_theirs", 2000, 1)
    env = env_for(tmp_path, migrated_db)
    filenode = state(migrated_db, "rc_mine")[0]
    errors: list[BaseException] = []

    def build() -> None:
        try:
            with psycopg.connect(migrated_db, autocommit=True) as su:
                su.execute("create index concurrently rc_theirs_id_idx on private.rc_theirs (id)")
        except BaseException as e:  # checked below
            errors.append(e)

    with psycopg.connect(migrated_db) as writer:
        writer.execute("insert into private.rc_theirs values (-1, 'synthetic', null)")  # the build waits for it
        thread = threading.Thread(target=build)
        thread.start()
        with psycopg.connect(migrated_db) as su:
            for _ in range(200):
                if su.execute("select count(*) from pg_stat_progress_create_index").fetchone()[0]:
                    break
                su.rollback()
                time.sleep(0.05)
            else:
                pytest.fail("the index build did not start")
        assert reclaim.main(["--env-file", env, "--local", "--yes", "--tables", "rc_mine"]) == 1
        err = capsys.readouterr().err
        assert "REFUSED: another CREATE INDEX or REINDEX is running in this database" in err
        assert reclaim.main(["--env-file", env, "--local", "--check", "--tables", "rc_mine"]) == 0
        capsys.readouterr()
        writer.rollback()
    thread.join(30)
    assert not errors
    assert state(migrated_db, "rc_mine")[0] == filenode
