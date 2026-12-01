"""Project-local Postgres 17 for tests.

No Docker and nothing system-wide: the server binaries come from the npm packages
pinned in ``tools/pgtest/package.json`` (installed with ``npm ci`` into
``tools/pgtest/node_modules``), and the data directory lives in ``.pgtest/`` at the
repository root (gitignored).

Use from Python::

    import pgtest
    server = pgtest.server_url()       # HUB_TEST_DATABASE_URL if set, else the local server
    db_url = pgtest.fresh_hub_database("my_test_db", server)   # emulation + all migrations
    ...
    pgtest.drop_database(server, "my_test_db")

``create_database`` gives an empty database instead, and ``bootstrap`` /
``migrate_up`` / ``migrate_down`` apply the pieces separately.

Use from a shell::

    python tools/pgtest/pgtest.py start | stop | status | url

The local server listens on 127.0.0.1 only, port ``HUB_PGTEST_PORT`` (default 54329),
superuser ``postgres`` with trust authentication. It keeps running between test runs
so repeated runs are fast; ``stop`` shuts it down.
"""

from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
STATE_DIR = ROOT / ".pgtest"
DATA_DIR = STATE_DIR / "data17"
LOG_FILE = STATE_DIR / "server.log"
DEFAULT_PORT = 54329
ENV_URL = "HUB_TEST_DATABASE_URL"
ENV_PORT = "HUB_PGTEST_PORT"

_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _package_name() -> str:
    system = platform.system()
    machine = platform.machine().lower()
    if system == "Windows":
        return "windows-x64"
    if system == "Linux":
        return "linux-arm64" if machine in ("aarch64", "arm64") else "linux-x64"
    if system == "Darwin":
        return "darwin-arm64" if machine in ("arm64", "aarch64") else "darwin-x64"
    raise RuntimeError(f"unsupported platform: {system} {machine}")


def _native_dir() -> Path:
    native = HERE / "node_modules" / "@embedded-postgres" / _package_name() / "native"
    if not (native / "bin").is_dir():
        raise RuntimeError(
            f"Postgres binaries not found in {native}. Run: npm ci --prefix tools/pgtest"
        )
    _hydrate_symlinks(native)
    return native


def _hydrate_symlinks(native: Path) -> None:
    """The npm package ships its shared-library symlinks as a list (empty on Windows)."""
    listing = native / "pg-symlinks.json"
    if not listing.exists():
        return
    links = json.loads(listing.read_text(encoding="utf-8") or "[]")
    package_root = native.parent
    for link in links:
        source = (package_root / link["source"]).resolve()
        target = package_root / link["target"]
        if target.exists() or target.is_symlink():
            continue
        target.symlink_to(os.path.relpath(source, target.parent))


def _exe(native: Path, name: str) -> str:
    suffix = ".exe" if platform.system() == "Windows" else ""
    return str(native / "bin" / f"{name}{suffix}")


def port() -> int:
    return int(os.environ.get(ENV_PORT, DEFAULT_PORT))


def local_url(dbname: str = "postgres") -> str:
    return f"postgresql://postgres@127.0.0.1:{port()}/{dbname}"


def _run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, **kwargs)


def is_running() -> bool:
    if not (DATA_DIR / "PG_VERSION").exists():
        return False
    native = _native_dir()
    return _run([_exe(native, "pg_ctl"), "status", "-D", str(DATA_DIR)]).returncode == 0


def start() -> str:
    """Initialise (first time) and start the local server; return its URL."""
    native = _native_dir()
    STATE_DIR.mkdir(exist_ok=True)
    if not (DATA_DIR / "PG_VERSION").exists():
        result = _run(
            [
                _exe(native, "initdb"),
                "-D", str(DATA_DIR),
                "-U", "postgres",
                "-A", "trust",
                "-E", "UTF8",
                "--locale=C",
                "--no-instructions",
            ]
        )
        if result.returncode != 0:
            raise RuntimeError(f"initdb failed:\n{result.stdout}\n{result.stderr}")
    if not is_running():
        options = (
            f"-p {port()} -c listen_addresses=127.0.0.1 -c unix_socket_directories= "
            "-c max_connections=50 -c fsync=off -c synchronous_commit=off "
            "-c full_page_writes=off -c timezone=UTC"
        )
        # The server inherits pg_ctl's handles, so its output goes to a file, never to a
        # pipe (a pipe would keep this call waiting for as long as the server runs).
        ctl_log = STATE_DIR / "pg_ctl.log"
        with open(ctl_log, "w", encoding="utf-8") as out:
            returncode = subprocess.call(
                [
                    _exe(native, "pg_ctl"),
                    "start",
                    "-D", str(DATA_DIR),
                    "-l", str(LOG_FILE),
                    "-w",
                    "-t", "60",
                    "-o", options,
                ],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
            )
        if returncode != 0:
            log = LOG_FILE.read_text(encoding="utf-8", errors="replace") if LOG_FILE.exists() else ""
            ctl = ctl_log.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(f"pg_ctl start failed:\n{ctl}\n{log[-4000:]}")
    _wait_ready()
    return local_url()


def _wait_ready(timeout: float = 30.0) -> None:
    import psycopg

    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with psycopg.connect(local_url(), connect_timeout=3) as conn:
                conn.execute("select 1")
                return
        except psycopg.OperationalError as exc:
            last_error = exc
            time.sleep(0.3)
    raise RuntimeError(f"local Postgres did not become ready: {last_error}")


def stop() -> None:
    if not (DATA_DIR / "PG_VERSION").exists():
        return
    native = _native_dir()
    _run([_exe(native, "pg_ctl"), "stop", "-D", str(DATA_DIR), "-m", "fast", "-w"])


def server_url() -> str:
    """URL of a server where the caller may create roles and databases.

    ``HUB_TEST_DATABASE_URL`` wins when set (CI uses a postgres:17 service container);
    otherwise the project-local server is started if needed.
    """
    url = os.environ.get(ENV_URL)
    if url:
        return url
    return start()


def _with_dbname(url: str, dbname: str) -> str:
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    params = conninfo_to_dict(url)
    params["dbname"] = dbname
    return make_conninfo(**params)


def create_database(url: str, name: str) -> str:
    """Create (or recreate) database ``name`` on the server at ``url``; return its URL."""
    import psycopg

    if not _NAME_RE.match(name):
        raise ValueError(f"invalid database name: {name!r}")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f'drop database if exists "{name}" with (force)')
        conn.execute(f'create database "{name}" template template0 encoding \'UTF8\'')
    return _with_dbname(url, name)


def drop_database(url: str, name: str) -> None:
    import psycopg

    if not _NAME_RE.match(name):
        raise ValueError(f"invalid database name: {name!r}")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f'drop database if exists "{name}" with (force)')


BOOTSTRAP_SQL = ROOT / "db" / "bootstrap" / "supabase_emulation.sql"
MIGRATIONS_DIR = ROOT / "supabase" / "migrations"
MIGRATIONS_DOWN_DIR = ROOT / "supabase" / "migrations_down"
MIGRATOR_ROLE = "hub_test_migrator"


def migration_files() -> list[Path]:
    return sorted(MIGRATIONS_DIR.glob("*.sql"))


def down_files() -> list[Path]:
    """Down files in the order they must run (newest first)."""
    return sorted(MIGRATIONS_DOWN_DIR.glob("*.sql"), reverse=True)


def bootstrap(db_url: str) -> None:
    """Apply the test-only Supabase emulation to a database (as superuser)."""
    import psycopg
    from psycopg import sql

    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(BOOTSTRAP_SQL.read_text(encoding="utf-8"))
        dbname = conn.info.dbname
        conn.execute(
            sql.SQL("grant create on database {} to {}").format(
                sql.Identifier(dbname), sql.Identifier(MIGRATOR_ROLE)
            )
        )


def apply_files(db_url: str, files: list[Path]) -> None:
    """Run each file in its own transaction as the non-superuser migrator role."""
    import psycopg
    from psycopg import sql

    with psycopg.connect(db_url, autocommit=True) as conn:
        for path in files:
            with conn.transaction():
                conn.execute(sql.SQL("set local role {}").format(sql.Identifier(MIGRATOR_ROLE)))
                try:
                    conn.execute(path.read_text(encoding="utf-8"))
                except psycopg.Error as exc:
                    raise RuntimeError(f"{path.name}: {exc}") from exc
            conn.execute("reset role")


def migrate_up(db_url: str) -> None:
    apply_files(db_url, migration_files())


def migrate_down(db_url: str) -> None:
    apply_files(db_url, down_files())


def fresh_hub_database(name: str, server: str | None = None) -> str:
    """Create database ``name`` with the Supabase emulation and every migration applied."""
    server = server or server_url()
    db_url = create_database(server, name)
    bootstrap(db_url)
    migrate_up(db_url)
    return db_url


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "status"
    if command == "start":
        print(start())
    elif command == "stop":
        stop()
        print("stopped")
    elif command == "status":
        print("running" if is_running() else "stopped")
    elif command == "url":
        print(local_url())
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
