/**
 * The three outside services the Worker talks to: the Fly Machines API (list and start the
 * worker's machine), the alert webhook, and (once it exists) the database's monitor function.
 * Every call has a timeout; no token ever appears in an error or an alert.
 */
import type { Freshness, Machine } from "./monitor";

export type FetchFn = typeof fetch;

const FLY_API = "https://api.machines.dev/v1";
const APP_RE = /^[a-z0-9][a-z0-9-]{1,62}$/;
const MACHINE_RE = /^[0-9a-z]{6,32}$/;

async function call(fetchFn: FetchFn, url: string, init: RequestInit, timeoutMs = 15000): Promise<Response> {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    return await fetchFn(url, { ...init, signal: ctl.signal });
  } finally {
    clearTimeout(timer);
  }
}

export class FlyApi {
  private readonly auth: string;

  constructor(
    private readonly app: string,
    token: string,
    private readonly fetchFn: FetchFn = fetch,
    private readonly base: string = FLY_API,
  ) {
    if (!APP_RE.test(app)) throw new Error("FLY_APP is not a Fly app name");
    if (!token) throw new Error("FLY_API_TOKEN is not set");
    // tokens made by `fly tokens create` start with "FlyV1 " and are sent as they are
    this.auth = token.startsWith("FlyV1 ") ? token : `Bearer ${token}`;
  }

  private headers(): HeadersInit {
    return { Authorization: this.auth, "Content-Type": "application/json", "User-Agent": "persona-hub-cron" };
  }

  async machines(): Promise<Machine[]> {
    const r = await call(this.fetchFn, `${this.base}/apps/${this.app}/machines`, { headers: this.headers() });
    if (!r.ok) throw new Error(`the Fly API answered ${r.status} when listing machines`);
    const body = (await r.json()) as unknown;
    if (!Array.isArray(body)) throw new Error("the Fly API did not return a machine list");
    return body.map((m: Record<string, unknown>) => ({
      id: String(m.id ?? ""),
      state: String(m.state ?? "unknown"),
      checks: Array.isArray(m.checks)
        ? m.checks.map((c: Record<string, unknown>) => ({ name: String(c.name ?? "?"), status: String(c.status ?? "unknown") }))
        : [],
    }));
  }

  async start(id: string): Promise<void> {
    if (!MACHINE_RE.test(id)) throw new Error("not a machine id");
    const r = await call(this.fetchFn, `${this.base}/apps/${this.app}/machines/${id}/start`, {
      method: "POST",
      headers: this.headers(),
    });
    if (!r.ok) throw new Error(`the Fly API answered ${r.status} when starting the machine`);
  }
}

export type AlertFormat = "chat" | "json";

export function alertBody(format: AlertFormat, task: string, problems: string[], at: Date): unknown {
  if (format === "json") return { source: "persona-hub-cron", task, at: at.toISOString(), problems };
  return { text: `Persona Hub worker (${task}, ${at.toISOString()}):\n- ${problems.join("\n- ")}` };
}

export async function sendAlert(
  fetchFn: FetchFn,
  webhook: string,
  format: AlertFormat,
  task: string,
  problems: string[],
  at: Date,
): Promise<void> {
  let u: URL;
  try {
    u = new URL(webhook);
  } catch {
    throw new Error("ALERT_WEBHOOK_URL is not a URL");
  }
  if (u.protocol !== "https:") throw new Error("ALERT_WEBHOOK_URL must be an https:// address");
  const r = await call(fetchFn, webhook, {
    method: "POST",
    headers: { "Content-Type": "application/json; charset=UTF-8" },
    body: JSON.stringify(alertBody(format, task, problems, at)),
  });
  if (!r.ok) throw new Error(`the alert webhook answered ${r.status}`);
}

/** The proposed `api.monitor_status()`: anon key plus the monitor token in its own header. */
export async function readFreshness(
  fetchFn: FetchFn,
  supabaseUrl: string,
  anonKey: string,
  monitorToken: string,
): Promise<Freshness> {
  const u = new URL(supabaseUrl);
  if (u.protocol !== "https:") throw new Error("SUPABASE_URL must be an https:// address");
  const r = await call(fetchFn, `${u.origin}/rest/v1/rpc/monitor_status`, {
    method: "POST",
    headers: {
      apikey: anonKey,
      Authorization: `Bearer ${anonKey}`,
      "Content-Type": "application/json",
      "Content-Profile": "api",
      "X-Hub-Monitor-Token": monitorToken,
    },
    body: "{}",
  });
  if (!r.ok) throw new Error(`the database's monitor function answered ${r.status}`);
  return (await r.json()) as Freshness;
}
