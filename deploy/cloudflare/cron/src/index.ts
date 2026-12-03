/**
 * Persona Hub cron Worker (design 4.7, 7.12, 9): keeps the Fly worker running in working hours
 * and tells a person when something is wrong.
 *
 *   07:55 IST  start-day           start the machine (the worker waits for 08:00)
 *   08:05 to 21:05 IST, hourly at :05
 *              check               the machine should be running: start it and alert if it is
 *                                  not; alert on a failing /healthz check, and on the warnings
 *                                  the worker's /healthz body carries (no good facts sync in
 *                                  the window, a call waiting too long while the model is not
 *                                  paused, a failing model health record), all read from the
 *                                  Fly Machines API, so the worker needs no public address and
 *                                  the database no function for anonymous callers
 *   22:55 IST  start-housekeeping  start the machine; it runs the nightly housekeeping and stops
 *
 * All three come from one schedule (`CRON` in monitor.ts, "25,35 2-17 * * *" UTC). The
 * database's scheduler (pg_cron, set up by tools/deploy/monitor_schedule.py) fires it and calls
 * `POST /run` with `Authorization: Bearer <RUN_TOKEN>`; the task is chosen from the Worker's own
 * clock at arrival (`taskDue`), never from anything the caller sends. The `scheduled` handler
 * still works for a Cloudflare cron trigger, should one be declared again in wrangler.toml; it
 * takes the task from the event's scheduled time (`taskAt`). At the other moments the
 * expression fires, a run does nothing at all and says "no task at this time".
 *
 * It holds only a Fly token for the one app, the webhook URL and the run token; never a
 * database credential. `POST /run` is its only way in from outside.
 */
import { FlyApi, alertBody, sendAlert, type AlertFormat, type FetchFn } from "./clients";
import { STOPPED_STATES, checkProblems, inWorkingHours, pickMachine, taskAt, taskDue, type Task } from "./monitor";

export interface Env {
  FLY_APP: string;
  FLY_MACHINE_ID?: string;
  WORK_START?: string;
  WORK_STOP?: string;
  ALERT_FORMAT?: string;
  /** "webhook" (the default when unset): a run with a task refuses without ALERT_WEBHOOK_URL.
   * "log": without a webhook, alerts are written to the Worker's log only. Anything else: refused. */
  ALERTS?: string;
  // secrets
  FLY_API_TOKEN?: string;
  ALERT_WEBHOOK_URL?: string;
  /** The bearer token `POST /run` must carry (at least RUN_TOKEN_MIN characters). */
  RUN_TOKEN?: string;
}

export interface RunResult {
  /** "none" when no task is due at the scheduled time. */
  task: Task | "none";
  problems: string[];
  started: boolean;
  /** Set only when there was no task: "no task at this time". */
  note?: string;
  /** Set only when alerts went to the Worker's log instead of a webhook (ALERTS = "log", no webhook). */
  alerts?: "log-only";
}

export const NO_TASK = "no task at this time";

export type AlertMode = "webhook" | "log";

/** The ALERTS variable: unset means "webhook"; any value other than the two is a misconfiguration. */
export function alertMode(value: string | undefined): AlertMode {
  if (value === undefined || value === "" || value === "webhook") return "webhook";
  if (value === "log") return "log";
  throw new Error('ALERTS must be "webhook" or "log"');
}

/**
 * One run, for a task's scheduled moment. Returns what it found; sends one alert when there is
 * any problem. At a moment with no task it returns at once: no Fly call, no alert.
 */
export async function run(env: Env, now: Date, fetchFn: FetchFn = fetch): Promise<RunResult> {
  const task = taskAt(now);
  if (!task) {
    console.log(JSON.stringify({ task: "none", at: now.toISOString(), note: NO_TASK }));
    return { task: "none", problems: [], started: false, note: NO_TASK };
  }
  const start = env.WORK_START || "08:00";
  const stop = env.WORK_STOP || "22:00";
  const problems: string[] = [];
  let started = false;

  const mode = alertMode(env.ALERTS);
  if (mode === "webhook" && !env.ALERT_WEBHOOK_URL) {
    throw new Error("ALERT_WEBHOOK_URL is not set: nobody would hear of a problem");
  }
  // With ALERTS = "log" a webhook that is set still wins: setting the secret and forgetting the
  // variable must not keep alerts away from a person.
  const webhook = env.ALERT_WEBHOOK_URL || "";
  const format: AlertFormat = env.ALERT_FORMAT === "json" ? "json" : "chat";

  try {
    const fly = new FlyApi(env.FLY_APP, env.FLY_API_TOKEN ?? "", fetchFn);
    const { machine, problem } = pickMachine(await fly.machines(), env.FLY_MACHINE_ID || undefined);
    if (problem || !machine) {
      problems.push(problem ?? "no machine");
    } else if (task === "start-day" || task === "start-housekeeping") {
      if (STOPPED_STATES.has(machine.state)) {
        await fly.start(machine.id);
        started = true;
      } else if (task === "start-housekeeping" && machine.state === "started") {
        problems.push("the worker is still running at 22:55; the nightly housekeeping did not start");
      }
    } else if (inWorkingHours(now, start, stop)) {
      if (STOPPED_STATES.has(machine.state)) {
        await fly.start(machine.id);
        started = true;
        problems.push(`the worker was ${machine.state} during working hours; it has been started`);
      } else if (machine.state === "started") {
        problems.push(...checkProblems(machine));
      } else {
        problems.push(`the worker's machine is ${machine.state}`);
      }
    }
  } catch (e) {
    problems.push(`cannot manage the worker: ${e instanceof Error ? e.message : "unknown error"}`);
  }

  if (problems.length && webhook) await sendAlert(fetchFn, webhook, format, task, problems, now);
  // log-only mode: the alert that would have been posted, as one JSON line (same body, no secret)
  else if (problems.length) console.log(JSON.stringify({ alert: "log-only", body: alertBody(format, task, problems, now) }));
  console.log(JSON.stringify({ task, started, problems: problems.length, ...(webhook ? {} : { alerts: "log-only" }) }));
  return webhook ? { task, problems, started } : { task, problems, started, alerts: "log-only" };
}

/** The only path the Worker answers. */
export const RUN_PATH = "/run";
/** A RUN_TOKEN shorter than this counts as not set: every request is refused. */
export const RUN_TOKEN_MIN = 32;
/** An Authorization header longer than this is refused without further reading. */
const AUTH_MAX = 512;
/** What a bearer token may be made of (the tool generates URL-safe tokens). */
const BEARER = /^Bearer ([A-Za-z0-9_-]{1,256})$/i;

/** The fixed answers. Bodies never carry anything from the request or a secret; no CORS headers. */
export const ANSWER = {
  notFound: "not found",
  notAllowed: "method not allowed",
  unauthorized: "unauthorized",
  failed: "task failed",
} as const;
export const ALREADY = "already handled";

function plain(status: number, body: string, extra: Record<string, string> = {}): Response {
  return new Response(body, {
    status,
    headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store", ...extra },
  });
}

function jsonAnswer(body: Record<string, unknown>): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
  });
}

/**
 * Byte arrays compared in time that depends only on the longer length: every index is read,
 * a length difference is folded into the result, and nothing returns early.
 */
export function constantTimeEqual(a: ArrayLike<number>, b: ArrayLike<number>): boolean {
  const n = Math.max(a.length, b.length);
  let diff = a.length ^ b.length;
  for (let i = 0; i < n; i++) diff |= (a[i] ?? 0) ^ (b[i] ?? 0);
  return diff === 0;
}

/**
 * Does the given token equal the expected one? Both are hashed (SHA-256) first, so the compare
 * always reads two 32-byte digests, whatever the lengths; then compared in constant time.
 */
export async function tokenMatches(given: string, expected: string): Promise<boolean> {
  const enc = new TextEncoder();
  const [a, b] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(given)),
    crypto.subtle.digest("SHA-256", enc.encode(expected)),
  ]);
  return constantTimeEqual(new Uint8Array(a), new Uint8Array(b));
}

/** The bearer token of an Authorization header, or "" when there is none in the expected form. */
export function bearerToken(header: string | null): string {
  if (!header || header.length > AUTH_MAX) return "";
  const m = BEARER.exec(header);
  return m ? m[1]! : "";
}

/** The last moment this isolate ran a task for (isolates are recycled: a hint, never relied on). */
export interface Memory {
  lastMoment: number | null;
}

const memory: Memory = { lastMoment: null };

/**
 * One HTTP request. `POST /run` with the right bearer token runs the task due by `now` (the
 * Worker's clock at arrival); the request body, query string and every other header are ignored.
 *   404 another path; 405 another method on /run; 401 a missing or wrong token, or RUN_TOKEN not
 *   set on the Worker (then every request is refused); 200 {task, started, problems} after a run,
 *   {task: "none", note} outside every task's window, {task, note: "already handled"} for a
 *   repeat of a moment this isolate already ran; 500 when the task throws (the alert path as
 *   for a cron event).
 */
export async function handle(
  request: Request,
  env: Env,
  ctx: ExecutionContext,
  now: Date,
  fetchFn: FetchFn = fetch,
  mem: Memory = memory,
): Promise<Response> {
  if (new URL(request.url).pathname !== RUN_PATH) return plain(404, ANSWER.notFound);
  if (request.method !== "POST") return plain(405, ANSWER.notAllowed, { Allow: "POST" });

  const expected = (env.RUN_TOKEN ?? "").trim();
  const given = bearerToken(request.headers.get("Authorization"));
  const matches = await tokenMatches(given, expected); // always computed, also for a refusal
  if (expected.length < RUN_TOKEN_MIN) {
    console.error(JSON.stringify({ refused: "RUN_TOKEN is not set (or too short): every request is refused" }));
    return plain(401, ANSWER.unauthorized);
  }
  if (!given || !matches) return plain(401, ANSWER.unauthorized);

  const due = taskDue(now);
  if (!due) {
    console.log(JSON.stringify({ via: "http", task: "none", at: now.toISOString(), note: NO_TASK }));
    return jsonAnswer({ task: "none", note: NO_TASK });
  }
  const moment = due.moment.getTime();
  if (mem.lastMoment === moment) {
    console.log(JSON.stringify({ via: "http", task: due.task, at: due.moment.toISOString(), note: ALREADY }));
    return jsonAnswer({ task: due.task, note: ALREADY });
  }
  mem.lastMoment = moment;
  const pending = run(env, due.moment, fetchFn);
  // finish the run even if the caller stops waiting (the database's call has a timeout)
  ctx.waitUntil(pending.catch(() => undefined));
  try {
    const r = await pending;
    return jsonAnswer({ task: r.task, started: r.started, problems: r.problems.length, ...(r.alerts ? { alerts: r.alerts } : {}) });
  } catch (e) {
    if (mem.lastMoment === moment) mem.lastMoment = null; // a later call may try again
    console.error(JSON.stringify({ via: "http", task: due.task, failed: e instanceof Error ? e.message : "unknown error" }));
    return plain(500, ANSWER.failed);
  }
}

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    return handle(request, env, ctx, new Date());
  },
  async scheduled(controller: ScheduledController, env: Env, ctx: ExecutionContext): Promise<void> {
    // scheduledTime is the planned moment, also when the event is delivered late
    ctx.waitUntil(run(env, new Date(controller.scheduledTime)));
  },
} satisfies ExportedHandler<Env>;
