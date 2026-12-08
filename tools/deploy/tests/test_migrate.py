"""migrate.py: ordering and refusals without a database, then up / down / up on a scratch one."""

from __future__ import annotations

from pathlib import Path

import pytest

import deploylib
import migrate
import pgtest
from conftest import as_url, write_env
from deploylib import ToolError

QUIET = {"out": lambda *_: None}


def _files(tmp: Path, names: list[str], body: str = "select 1;") -> Path:
    d = tmp / "migrations"
    d.mkdir(parents=True, exist_ok=True)
    for n in names:
        (d / n).write_text(body, encoding="utf-8")
    return d


def test_files_are_ordered_by_version_not_by_listing(tmp_path):
    d = _files(tmp_path, ["20261203000100_b.sql", "20261202000900_z.sql", "20261202000100_a.sql"])
    assert [f.version for f in migrate.read_migrations(d)] == ["20261202000100", "20261202000900", "20261203000100"]
    assert [f.name for f in migrate.read_migrations(d)] == ["a", "z", "b"]


@pytest.mark.parametrize("bad", ["2026120200010_short.sql", "20261202000100-dash.sql", "20261202000100_Upper.sql"])
def test_badly_named_file_is_refused(tmp_path, bad):
    with pytest.raises(ToolError, match="badly named"):
        migrate.read_migrations(_files(tmp_path, [bad]))


def test_repeated_version_is_refused(tmp_path):
    with pytest.raises(ToolError, match="share version"):
        migrate.read_migrations(_files(tmp_path, ["20261202000100_a.sql", "20261202000100_b.sql"]))


def test_pending_rules(tmp_path):
    files = migrate.read_migrations(_files(tmp_path, ["20261202000100_a.sql", "20261202000200_b.sql",
                                                      "20261202000300_c.sql"]))
    assert [f.version for f in migrate.pending(files, set())] == ["20261202000100", "20261202000200", "20261202000300"]
    assert [f.version for f in migrate.pending(files, {"20261202000100"})] == ["20261202000200", "20261202000300"]
    assert migrate.pending(files, {f.version for f in files}) == []
    with pytest.raises(ToolError, match="does not have"):
        migrate.pending(files, {"20261202000100", "20261299000000"})
    with pytest.raises(ToolError, match="older than the newest applied"):
        migrate.pending(files, {"20261202000100", "20261202000300"})


def test_repository_migrations_are_well_formed_and_each_has_a_down_file():
    files = migrate.read_migrations(migrate.DEFAULT_DIR / "migrations")
    assert files, "no migrations found"
    for f in files:
        assert (migrate.DEFAULT_DIR / "migrations_down" / f.path.name).is_file(), f.path.name


def test_lead_dials_applies_on_a_database_that_already_has_prune_seen():
    """Production has 20261211001800_prune_seen applied when the lead dials ship; a pending file
    numbered before it would be refused, so the dials migration must sort after it."""
    files = migrate.read_migrations(migrate.DEFAULT_DIR / "migrations")
    production = {f.version for f in files if f.version <= "20261211001800"}
    assert "20261211001800" in production
    todo = migrate.pending(files, production)  # refused if any pending file sorted before it
    assert todo[0].path.name == "20261212001900_lead_dials.sql"


def _conn(conninfo: str):
    return deploylib.connect(deploylib.parse_db_url(as_url(conninfo)), [], autocommit=True)


def _history(conn) -> list[tuple[str, str]]:
    return conn.execute(f"select version, name from {migrate.HISTORY} order by version").fetchall()


def test_up_down_up_on_a_scratch_database(scratch_db):
    files = migrate.read_migrations(migrate.DEFAULT_DIR / "migrations")
    down_dir = migrate.DEFAULT_DIR / "migrations_down"
    conn = _conn(scratch_db)
    try:
        lines: list[str] = []
        todo = migrate.migrate_up(conn, files, role=pgtest.MIGRATOR_ROLE, dry_run=True, out=lines.append)
        assert len(todo) == len(files)
        assert conn.execute("select to_regclass(%s)", [migrate.HISTORY]).fetchone()[0] is None  # dry run made nothing
        assert lines[-1].startswith(f"{len(files)} pending")

        migrate.migrate_up(conn, files, role=pgtest.MIGRATOR_ROLE, **QUIET)
        assert _history(conn) == [(f.version, f.name) for f in files]
        stmts = conn.execute(f"select statements from {migrate.HISTORY} order by version limit 1").fetchone()[0]
        assert stmts == [files[0].path.read_text(encoding="utf-8")]
        assert migrate.migrate_up(conn, files, role=pgtest.MIGRATOR_ROLE, **QUIET) == []

        newest = files[-1]
        with pytest.raises(ToolError, match="--confirm"):
            migrate.migrate_down(conn, files, down_dir, confirm=files[0].version, **QUIET)
        migrate.migrate_down(conn, files, down_dir, confirm=newest.version, role=pgtest.MIGRATOR_ROLE, **QUIET)
        assert _history(conn) == [(f.version, f.name) for f in files[:-1]]

        redone = migrate.migrate_up(conn, files, role=pgtest.MIGRATOR_ROLE, **QUIET)
        assert [f.version for f in redone] == [newest.version]
        assert _history(conn) == [(f.version, f.name) for f in files]
    finally:
        conn.close()


def test_a_failing_file_applies_nothing_and_leaves_maintenance_on(migrated_db, tmp_path):
    conn = _conn(migrated_db)
    try:
        real = migrate.read_migrations(migrate.DEFAULT_DIR / "migrations")
        d = tmp_path / "migrations"
        d.mkdir()
        (d / "20991231000100_good.sql").write_text("create table private.deploy_tools_probe (x int);", encoding="utf-8")
        (d / "20991231000200_bad.sql").write_text("select * from no_such_table_here;", encoding="utf-8")
        files = real + migrate.read_migrations(d)
        with pytest.raises(ToolError, match="20991231000200_bad.sql failed, nothing was applied"):
            migrate.migrate_up(conn, files, role=pgtest.MIGRATOR_ROLE, maintenance=True, **QUIET)
        assert conn.execute("select to_regclass('private.deploy_tools_probe')").fetchone()[0] is None
        assert len(_history(conn)) == len(real)
        flag = conn.execute("select value from private.app_flag where name = 'maintenance'").fetchone()[0]
        assert flag is True  # left on after a failure

        (d / "20991231000200_bad.sql").write_text("drop table private.deploy_tools_probe;", encoding="utf-8")
        fixed = real + migrate.read_migrations(d)
        migrate.migrate_up(conn, fixed, role=pgtest.MIGRATOR_ROLE, maintenance=True, **QUIET)
        assert conn.execute("select value from private.app_flag where name = 'maintenance'").fetchone()[0] is False
        assert len(_history(conn)) == len(real) + 2
    finally:
        conn.close()


def test_refuses_existing_schemas_without_history(migrated_db):
    conn = _conn(migrated_db)
    try:
        conn.execute(f"drop table {migrate.HISTORY}")
        with pytest.raises(ToolError, match="no migration history"):
            migrate.migrate_up(conn, migrate.read_migrations(migrate.DEFAULT_DIR / "migrations"), **QUIET)
    finally:
        conn.close()


def test_down_without_a_down_file_is_refused(migrated_db, tmp_path):
    conn = _conn(migrated_db)
    try:
        real = migrate.read_migrations(migrate.DEFAULT_DIR / "migrations")
        d = _files(tmp_path, ["20991231000100_extra.sql"], "select 1;")
        files = real + migrate.read_migrations(d)
        migrate.migrate_up(conn, files, **QUIET)
        with pytest.raises(ToolError, match="no down file"):
            migrate.migrate_down(conn, files, tmp_path / "migrations_down", confirm="20991231000100", **QUIET)
    finally:
        conn.close()


def test_cli_refuses_a_hosted_url_without_the_matching_ref(tmp_path, capsys):
    env = write_env(tmp_path / ".env.t", {
        "SUPABASE_DB_URL": "postgresql://postgres.zyxwvutsrq9876543210:very-secret@aws-0-xx.pooler.supabase.com:5432/postgres",
        "SUPABASE_PROJECT_REF": "abcdefghij0123456789",
    })
    assert migrate.main(["--env-file", str(env), "status"]) == 1
    err = capsys.readouterr().err
    assert "REFUSED" in err and "very-secret" not in err


def test_cli_local_flag_refuses_a_remote_host(tmp_path, capsys):
    env = write_env(tmp_path / ".env.t", {"SUPABASE_DB_URL": "postgresql://u:very-secret@db.example.test/x"})
    assert migrate.main(["--env-file", str(env), "--local", "status"]) == 1
    err = capsys.readouterr().err
    assert "REFUSED" in err and "very-secret" not in err


def test_cli_dry_run_and_status_on_a_local_database(scratch_db, tmp_path, capsys):
    env = write_env(tmp_path / ".env.t", {"SUPABASE_DB_URL": as_url(scratch_db)})
    assert migrate.main(["--env-file", str(env), "--local", "up", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "dry run, nothing changed" in out and "pending: " in out
    assert migrate.main(["--env-file", str(env), "--local", "--role", pgtest.MIGRATOR_ROLE, "up"]) == 0
    assert migrate.main(["--env-file", str(env), "--local", "status"]) == 0
    out = capsys.readouterr().out
    assert "pending:" not in out.split("applied")[-1]


def test_rehearsal_goes_up_down_up_with_the_checks(server):
    import os

    import rehearse

    name = f"deploy_tools_rehearse_{os.getpid()}"
    lines: list[str] = []
    try:
        assert rehearse.rehearse(server, name, out=lines.append) == 0
    finally:
        pgtest.drop_database(server, name)
    text = "\n".join(lines)
    assert "FAIL" not in text
    assert "after every down file: 0 recorded, 0 app schemas left" in text


def test_cli_masks_a_failing_connection(tmp_path, capsys):
    env = write_env(tmp_path / ".env.t", {"SUPABASE_DB_URL": "postgresql://nobody:pw-should-not-show@127.0.0.1:1/x"})
    assert migrate.main(["--env-file", str(env), "--local", "status"]) == 1
    err = capsys.readouterr().err
    assert "cannot connect" in err and "pw-should-not-show" not in err
