"""Local development stack for the web app. No Docker and nothing installed system-wide.

    python tools/devstack/devstack.py start [--reset] [--leads N]
    python tools/devstack/devstack.py stop
    python tools/devstack/devstack.py status

``start``:
  1. starts the project-local Postgres through tools/pgtest (or uses HUB_TEST_DATABASE_URL);
  2. creates database ``hub_dev`` (HUB_DEVSTACK_DB) with the Supabase emulation and every
     migration, exactly as the database tests do, and loads the synthetic seed through
     db/seed/seed.py. The database is rebuilt when it is missing, when the set of migration
     files changed since it was built, or with --reset;
  3. downloads PostgREST from its official GitHub release at a pinned version, checks the
     pinned SHA-256, and runs it configured like the Supabase project (schemas api and app,
     anon role anon, a local JWT secret);
  4. runs the gateway (tools/devstack/gateway.py): /rest/v1 in front of PostgREST, as the
     Supabase API gateway does, and the dev-only token endpoint /dev-auth;
  5. writes web/.env.development.local so ``npm run dev`` talks to the stack.

``stop`` stops PostgREST and the gateway started by ``start``. It never stops Postgres (the
local server is shared with the database tests) and never drops a database.

Ports (all on 127.0.0.1): gateway HUB_DEVSTACK_GATEWAY_PORT (54330), PostgREST
HUB_DEVSTACK_POSTGREST_PORT (54331) and its admin port HUB_DEVSTACK_ADMIN_PORT (54332),
Postgres HUB_PGTEST_PORT (54329). State, logs and the downloaded binary live in .devstack/
at the repository root (gitignored).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
STATE_DIR = ROOT / ".devstack"
STATE_FILE = STATE_DIR / "state.json"
SECRET_FILE = STATE_DIR / "jwt-secret"
WEB_ENV_FILE = ROOT / "web" / ".env.development.local"

sys.path.insert(0, str(ROOT / "tools" / "pgtest"))
sys.path.insert(0, str(HERE))
import devjwt  # noqa: E402

import pgtest  # noqa: E402

POSTGREST_VERSION = "v14.18"
# Official release assets (https://github.com/PostgREST/postgrest/releases/tag/v14.18) and
# their SHA-256, checked after every download.
POSTGREST_ASSETS = {
    ("Windows", "x86_64"): (
        "postgrest-v14.18-windows-x86-64.zip",
        "f24ca175b34d1ec0f3fc6d4c778f279f70577f6b3784b19aaa321e22bc3959b9",
    ),
    ("Linux", "x86_64"): (
        "postgrest-v14.18-linux-static-x86-64.tar.xz",
        "98de1c0be7787aea5f5e11a25f303ea0077634d6fc1000b687bfa825fd27d299",
    ),
}
RELEASE_URL = "https://github.com/PostgREST/postgrest/releases/download/{version}/{asset}"

DB_NAME = os.environ.get("HUB_DEVSTACK_DB", "hub_dev")
GATEWAY_PORT = int(os.environ.get("HUB_DEVSTACK_GATEWAY_PORT", "54330"))
POSTGREST_PORT = int(os.environ.get("HUB_DEVSTACK_POSTGREST_PORT", "54331"))
ADMIN_PORT = int(os.environ.get("HUB_DEVSTACK_ADMIN_PORT", "54332"))
SEED_DOMAIN = "example.test"
# Used only when the stack runs against HUB_TEST_DATABASE_URL (CI), where Postgres asks for
# a password; the project-local server uses trust authentication and needs none.
CI_AUTHENTICATOR_PASSWORD = "devstack-authenticator"  # noqa: S105 (throwaway CI database, not a secret)


def log(message: str) -> None:
    print(f"devstack: {message}", flush=True)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def read_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def write_state(state: dict) -> None:
    STATE_DIR.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8", newline="\n")


def jwt_secret() -> str:
    STATE_DIR.mkdir(exist_ok=True)
    if not SECRET_FILE.exists():
        SECRET_FILE.write_text(secrets.token_urlsafe(48), encoding="utf-8", newline="\n")
        (STATE_DIR / "anon-key").unlink(missing_ok=True)  # signed with the old secret
    return SECRET_FILE.read_text(encoding="utf-8").strip()


def migrations_fingerprint() -> str:
    digest = hashlib.sha256()
    for path in [pgtest.BOOTSTRAP_SQL, *pgtest.migration_files()]:
        digest.update(path.name.encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def database_exists(server: str, name: str) -> bool:
    import psycopg

    with psycopg.connect(server, autocommit=True) as conn:
        return conn.execute("select 1 from pg_database where datname = %s", [name]).fetchone() is not None


def build_database(server: str, leads: int) -> str:
    log(f"creating database {DB_NAME} (Supabase emulation and every migration)")
    db_url = pgtest.fresh_hub_database(DB_NAME, server)
    log(f"loading the synthetic seed ({leads} leads)")
    result = subprocess.run(
        [sys.executable, str(ROOT / "db" / "seed" / "seed.py"), "--database-url", db_url,
         "--leads", str(leads), "--domain", SEED_DOMAIN, "--set-domain"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise SystemExit(f"devstack: the seed failed:\n{result.stdout}\n{result.stderr}")
    log(f"seed: {result.stdout.strip()}")
    return db_url


def ensure_authenticator_login(server: str) -> str | None:
    """Return the password PostgREST must use for role authenticator, if any."""
    if not os.environ.get(pgtest.ENV_URL):
        return None
    import psycopg
    from psycopg import sql

    with psycopg.connect(server, autocommit=True) as conn:
        conn.execute(sql.SQL("alter role authenticator login password {}").format(
            sql.Literal(CI_AUTHENTICATOR_PASSWORD)))
    return CI_AUTHENTICATOR_PASSWORD


def postgrest_db_uri(server: str, password: str | None) -> str:
    from urllib.parse import quote

    from psycopg.conninfo import conninfo_to_dict

    params = conninfo_to_dict(server)
    host = params.get("host") or "127.0.0.1"
    port = params.get("port") or "5432"
    auth = "authenticator" + (f":{quote(password, safe='')}" if password else "")
    return f"postgresql://{auth}@{host}:{port}/{DB_NAME}"


# ---------------------------------------------------------------------------
# PostgREST binary
# ---------------------------------------------------------------------------

def postgrest_asset() -> tuple[str, str]:
    system = platform.system()
    machine = platform.machine().lower()
    machine = "x86_64" if machine in ("amd64", "x86_64", "x64") else machine
    try:
        return POSTGREST_ASSETS[(system, machine)]
    except KeyError:
        raise SystemExit(f"devstack: no pinned PostgREST build for {system} {machine}") from None


def postgrest_binary() -> Path:
    asset, sha256 = postgrest_asset()
    target_dir = STATE_DIR / "bin" / f"postgrest-{POSTGREST_VERSION}"
    exe = target_dir / ("postgrest.exe" if platform.system() == "Windows" else "postgrest")
    if exe.exists():
        return exe

    downloads = STATE_DIR / "downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    archive = downloads / asset
    if not archive.exists() or _sha256(archive) != sha256:
        url = RELEASE_URL.format(version=POSTGREST_VERSION, asset=asset)
        log(f"downloading {url}")
        partial = archive.with_suffix(archive.suffix + ".part")
        with urllib.request.urlopen(url, timeout=120) as response, open(partial, "wb") as out:  # noqa: S310 (fixed https URL)
            shutil.copyfileobj(response, out)
        partial.replace(archive)
    actual = _sha256(archive)
    if actual != sha256:
        archive.unlink(missing_ok=True)
        raise SystemExit(f"devstack: SHA-256 mismatch for {asset}: expected {sha256}, got {actual}")

    target_dir.mkdir(parents=True, exist_ok=True)
    if asset.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            member = next(n for n in zf.namelist() if n.endswith("postgrest.exe"))
            with zf.open(member) as src, open(exe, "wb") as out:
                shutil.copyfileobj(src, out)
    else:
        with tarfile.open(archive, "r:xz") as tf:
            member = next(m for m in tf.getmembers() if m.isfile() and m.name.endswith("postgrest"))
            src = tf.extractfile(member)
            assert src is not None
            with src, open(exe, "wb") as out:
                shutil.copyfileobj(src, out)
        exe.chmod(0o755)
    log(f"PostgREST {POSTGREST_VERSION} ready at {exe}")
    return exe


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def write_postgrest_config(db_uri: str, secret: str) -> Path:
    # Mirrors supabase/config.toml [api]: schemas api and app, extra search path extensions,
    # max rows 1000. The request settings the functions read (request.jwt.claims) are set by
    # PostgREST itself from the verified token.
    conf = STATE_DIR / "postgrest.conf"
    lines = {
        "db-uri": db_uri,
        "db-schemas": "api, app",
        "db-anon-role": "anon",
        "db-extra-search-path": "extensions",
        "db-max-rows": 1000,
        "db-pool": 10,
        "jwt-secret": secret,
        "server-host": "127.0.0.1",
        "server-port": POSTGREST_PORT,
        "admin-server-port": ADMIN_PORT,
        "log-level": "warn",
    }
    text = "".join(
        f'{key} = {value}\n' if isinstance(value, int) else f'{key} = "{value}"\n' for key, value in lines.items()
    )
    conf.write_text(text, encoding="utf-8", newline="\n")
    return conf


# ---------------------------------------------------------------------------
# Processes
# ---------------------------------------------------------------------------

def spawn(name: str, args: list[str], env: dict | None = None) -> int:
    logs = STATE_DIR / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    out = open(logs / f"{name}.log", "ab")
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": out, "stderr": subprocess.STDOUT, "env": env}
    if platform.system() == "Windows":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True
    process = subprocess.Popen(args, **kwargs)
    out.close()
    return process.pid


def process_matches(pid: int, marker: str) -> bool:
    """True when pid is alive and is the process we started (its image or command line names it)."""
    if not pid:
        return False
    if platform.system() == "Windows":
        tasklist = shutil.which("tasklist") or "tasklist"
        result = subprocess.run([tasklist, "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH", "/V"],
                                capture_output=True, text=True)
        return marker.lower() in result.stdout.lower()
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        return False
    return marker in cmdline


def kill(pid: int) -> None:
    if platform.system() == "Windows":
        subprocess.run([shutil.which("taskkill") or "taskkill", "/PID", str(pid), "/F"], capture_output=True)
    else:
        import signal

        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def gateway_pid() -> int | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{GATEWAY_PORT}/dev-auth/health", timeout=2) as r:
            return int(json.loads(r.read().decode("utf-8")).get("pid") or 0) or None
    except (OSError, ValueError, urllib.error.URLError):
        return None


def stop_processes(state: dict) -> None:
    # On Windows a venv's python.exe is a launcher that starts the real interpreter as a child,
    # so the gateway reports its own pid (gateway_server_pid) and the launcher's pid is kept too.
    server = state.get("gateway_server_pid")
    if server and gateway_pid() == server:
        kill(server)
        log(f"stopped the gateway (pid {server})")
    launcher = state.get("gateway_pid")
    if launcher and launcher != server and process_matches(launcher, "python"):
        kill(launcher)
    state.pop("gateway_server_pid", None)
    pr = state.get("postgrest_pid")
    if pr and process_matches(pr, "postgrest"):
        kill(pr)
        log(f"stopped PostgREST (pid {pr})")
    state.pop("gateway_pid", None)
    state.pop("postgrest_pid", None)


def wait_for(url: str, what: str, timeout: float = 60.0, log_name: str | None = None) -> None:
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:  # noqa: S310 (fixed local http URL)
                if response.status < 500:
                    return
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
        except OSError as exc:
            last = str(exc)
        time.sleep(0.3)
    tail = ""
    if log_name:
        path = STATE_DIR / "logs" / f"{log_name}.log"
        if path.exists():
            tail = path.read_text(encoding="utf-8", errors="replace")[-3000:]
    raise SystemExit(f"devstack: {what} did not become ready ({last})\n{tail}")


def port_in_use(port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_start(args: argparse.Namespace) -> int:
    free = shutil.disk_usage(ROOT).free
    if free < 1.5 * 1024 ** 3:
        raise SystemExit(f"devstack: only {free / 1024 ** 3:.1f} GB free on this disk; stopping")

    state = read_state()
    stop_processes(state)
    for port, what in ((GATEWAY_PORT, "gateway"), (POSTGREST_PORT, "PostgREST"), (ADMIN_PORT, "PostgREST admin")):
        if port_in_use(port):
            raise SystemExit(f"devstack: port {port} ({what}) is already in use by another program")

    server = pgtest.server_url()
    fingerprint = migrations_fingerprint()
    exists = database_exists(server, DB_NAME)
    if args.reset or not exists or state.get("migrations") != fingerprint or state.get("leads") != args.leads:
        if exists and not args.reset:
            log("the migrations or the seed size changed since the database was built; rebuilding it")
        build_database(server, args.leads)
        state["migrations"] = fingerprint
        state["leads"] = args.leads
    else:
        log(f"reusing database {DB_NAME} (use --reset to rebuild it)")
    db_url = pgtest._with_dbname(server, DB_NAME)

    secret = jwt_secret()
    password = ensure_authenticator_login(server)
    conf = write_postgrest_config(postgrest_db_uri(server, password), secret)
    exe = postgrest_binary()

    env = dict(os.environ)
    if platform.system() == "Windows":
        # The Windows build of PostgREST links libpq; the project-local Postgres ships it.
        env["PATH"] = str(pgtest._native_dir() / "bin") + os.pathsep + env.get("PATH", "")
    state["postgrest_pid"] = spawn("postgrest", [str(exe), str(conf)], env)
    write_state(state)
    wait_for(f"http://127.0.0.1:{ADMIN_PORT}/ready", "PostgREST", log_name="postgrest")

    # Keep the anon key stable between starts, so web/.env.development.local does not change.
    anon_file = STATE_DIR / "anon-key"
    if not anon_file.exists():
        anon_file.write_text(devjwt.anon_key(secret), encoding="utf-8", newline="\n")
    gateway_conf = STATE_DIR / "gateway.json"
    gateway_conf.write_text(json.dumps({
        "port": GATEWAY_PORT,
        "postgrest": f"http://127.0.0.1:{POSTGREST_PORT}",
        "database_url": db_url,
        "jwt_secret": secret,
        "anon_key": anon_file.read_text(encoding="utf-8").strip(),
        "domain": SEED_DOMAIN,
    }, indent=2) + "\n", encoding="utf-8", newline="\n")
    state["gateway_pid"] = spawn("gateway", [sys.executable, str(HERE / "gateway.py"), str(gateway_conf)])
    write_state(state)
    wait_for(f"http://127.0.0.1:{GATEWAY_PORT}/dev-auth/health", "the gateway", log_name="gateway")
    state["gateway_server_pid"] = gateway_pid()
    write_state(state)

    anon = json.loads(gateway_conf.read_text(encoding="utf-8"))["anon_key"]
    WEB_ENV_FILE.write_text(
        "# Written by tools/devstack/devstack.py start. Local development only; never commit.\n"
        f"VITE_SUPABASE_URL=http://127.0.0.1:{GATEWAY_PORT}\n"
        f"VITE_SUPABASE_ANON_KEY={anon}\n"
        "VITE_DEV_SIGNIN=1\n",
        encoding="utf-8", newline="\n",
    )
    log(f"ready: API http://127.0.0.1:{GATEWAY_PORT}/rest/v1, dev sign-in http://127.0.0.1:{GATEWAY_PORT}/dev-auth, "
        f"database {DB_NAME}; web/.env.development.local written. Next: cd web; npm run dev")
    return 0


def cmd_stop(_args: argparse.Namespace) -> int:
    state = read_state()
    stop_processes(state)
    write_state(state)
    log("stopped (Postgres keeps running; it is shared with the database tests)")
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    state = read_state()
    gw = state.get("gateway_server_pid")
    pr = state.get("postgrest_pid")
    print(f"gateway   {'running' if gw and gateway_pid() == gw else 'stopped'}  http://127.0.0.1:{GATEWAY_PORT}")
    print(f"postgrest {'running' if pr and process_matches(pr, 'postgrest') else 'stopped'}  "
          f"http://127.0.0.1:{POSTGREST_PORT}")
    print(f"database  {DB_NAME} (built from migrations {str(state.get('migrations', 'never'))[:12]})")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start", help="start (or restart) the stack")
    start.add_argument("--reset", action="store_true", help="rebuild the database and reload the seed")
    start.add_argument("--leads", type=int, default=2000, help="synthetic leads to seed (default 2000)")
    sub.add_parser("stop", help="stop PostgREST and the gateway")
    sub.add_parser("status", help="show what is running")
    args = parser.parse_args(argv)
    return {"start": cmd_start, "stop": cmd_stop, "status": cmd_status}[args.command](args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
