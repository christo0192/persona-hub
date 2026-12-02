/**
 * Puts the dev database back after an end-to-end test that wrote something the API cannot
 * undo (a promise mark has no "unmark"; a retired program fact stays for the record).
 * Runs one SQL statement through Python and psycopg, as tools/devstack does, against the
 * same database the dev stack serves: HUB_TEST_DATABASE_URL's server when set (CI), else the
 * project-local Postgres on HUB_PGTEST_PORT (default 54329). Test-only; never in the app.
 */
import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.join(HERE, "..", "..");

function python(): string {
  if (process.env.HUB_PYTHON) return process.env.HUB_PYTHON;
  return process.platform === "win32" ? path.join(REPO, ".venv", "Scripts", "python.exe") : "python";
}

function databaseUrl(): string {
  const db = process.env.HUB_DEVSTACK_DB ?? "hub_dev";
  const server = process.env.HUB_TEST_DATABASE_URL;
  if (server) {
    const u = new URL(server);
    u.pathname = `/${db}`;
    return u.toString();
  }
  return `postgresql://postgres@127.0.0.1:${process.env.HUB_PGTEST_PORT ?? "54329"}/${db}`;
}

const SCRIPT = [
  "import json, sys",
  "import psycopg",
  "with psycopg.connect(sys.argv[1], autocommit=True) as c:",
  "    cur = c.execute(sys.argv[2], json.loads(sys.argv[3]))",
  "    print(cur.rowcount)",
].join("\n");

/** Run one statement with %s parameters; returns the number of rows it touched. */
export function sql(statement: string, params: (string | number | null)[] = []): number {
  const out = execFileSync(python(), ["-c", SCRIPT, databaseUrl(), statement, JSON.stringify(params)], { encoding: "utf-8" });
  return Number(out.trim());
}
