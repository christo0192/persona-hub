"""dump.py: the pg_dump commands carry no password; the password travels in the environment."""

from __future__ import annotations

from pathlib import Path

import deploylib
import dump
from conftest import write_env

REF = "abcdefghij0123456789"


def test_commands_hold_no_password_and_name_the_app_tables(tmp_path):
    db = deploylib.parse_db_url(f"postgresql://postgres.{REF}:p@ss:w/rd@aws-0-xx.pooler.supabase.com:5432/postgres")
    cmds = dump.commands("pg_dump", db, tmp_path, "20261202T000000Z", full=False)
    assert [name for name, _ in cmds] == ["schema", "app tables"]
    for _name, cmd in cmds:
        assert "p@ss:w/rd" not in " ".join(cmd)
        assert cmd[cmd.index("--host") + 1] == "aws-0-xx.pooler.supabase.com"
        assert cmd[cmd.index("--username") + 1] == f"postgres.{REF}"
    tables = [cmds[1][1][i + 1] for i, a in enumerate(cmds[1][1]) if a == "--table"]
    assert "private.promise_mark" in tables and "private.lead" not in tables
    assert Path(cmds[0][1][-1]).name == "20261202T000000Z-schema.sql"
    assert [n for n, _ in dump.commands("pg_dump", db, tmp_path, "t", full=True)][-1] == "full"


def test_child_env_drops_other_pg_settings_and_adds_the_password():
    db = deploylib.parse_db_url(f"postgresql://postgres.{REF}:p@ss@h.pooler.supabase.com/postgres")
    env = dump.child_env(db, {"PATH": "/bin", "PGHOST": "elsewhere", "PGPASSWORD": "old", "pgservice": "x"})
    assert env == {"PATH": "/bin", "PGSSLMODE": "require", "PGCONNECT_TIMEOUT": "20", "PGPASSWORD": "p@ss"}


def test_cli_refuses_another_project_and_a_missing_pg_dump(tmp_path, capsys):
    other = write_env(tmp_path / ".env.a", {
        "SUPABASE_DB_URL": "postgresql://postgres.zyxwvutsrq9876543210:secret-pw@h.pooler.supabase.com/postgres",
        "SUPABASE_PROJECT_REF": REF,
    })
    assert dump.main(["--env-file", str(other), "--out-dir", str(tmp_path / "out")]) == 1
    err = capsys.readouterr().err
    assert "REFUSED" in err and "secret-pw" not in err
    ok = write_env(tmp_path / ".env.b", {
        "SUPABASE_DB_URL": f"postgresql://postgres.{REF}:secret-pw@h.pooler.supabase.com/postgres",
        "SUPABASE_PROJECT_REF": REF,
    })
    assert dump.main(["--env-file", str(ok), "--out-dir", str(tmp_path / "out"), "--pg-dump", "no-such-pg-dump"]) == 1
    assert "pg_dump was not found" in capsys.readouterr().err
