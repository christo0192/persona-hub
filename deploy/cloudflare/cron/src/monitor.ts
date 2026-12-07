/**
 * The decisions of the cron Worker, as pure functions (tested in test/monitor.test.ts).
 */

export type Task = "start-day" | "check" | "start-housekeeping";

/**
 * The one schedule of the three tasks, in UTC. It fires at 02:25, 02:35, 03:25, 03:35, ...
 * 17:25, 17:35 UTC (32 moments a day). The task is chosen from the moment (`taskAt`, `taskDue`),
 * never from the expression; the 16 moments that are no task's do nothing.
 *
 * Today the database's scheduler (pg_cron, `tools/deploy/monitor_schedule.py`, same expression)
 * fires it and calls the Worker's `POST /run`; wrangler.toml declares no cron trigger. Putting
 * this expression back into wrangler.toml's `crons` makes Cloudflare fire the `scheduled`
 * handler instead (both at once only cause harmless duplicate runs).
 */
export const CRON = "25,35 2-17 * * *";

/**
 * The task at each UTC "HH:MM"; at any other moment there is none. These moments are fixed here,
 * in UTC, as the three cron expressions fixed them before; WORK_START / WORK_STOP do not move
 * them (they only decide, as before, whether a check moment falls in working hours).
 */
export const SCHEDULE: Readonly<Record<string, Task>> = Object.freeze({
  "02:25": "start-day", // 07:55 IST
  "02:35": "check", // 08:05 IST
  "03:35": "check",
  "04:35": "check",
  "05:35": "check",
  "06:35": "check",
  "07:35": "check",
  "08:35": "check",
  "09:35": "check",
  "10:35": "check",
  "11:35": "check",
  "12:35": "check",
  "13:35": "check",
  "14:35": "check",
  "15:35": "check", // 21:05 IST
  "17:25": "start-housekeeping", // 22:55 IST
});

/** "HH:MM" in UTC for a moment; seconds and milliseconds are ignored. */
export function utcClock(at: Date): string {
  return `${String(at.getUTCHours()).padStart(2, "0")}:${String(at.getUTCMinutes()).padStart(2, "0")}`;
}

/**
 * The task for a cron event, from its scheduled time (`controller.scheduledTime`: the planned
 * moment, also when Cloudflare delivers the event late), matched to the minute in UTC; null when
 * no task is due then.
 */
export function taskAt(scheduled: Date): Task | null {
  return SCHEDULE[utcClock(scheduled)] ?? null;
}

/**
 * The window around a task's minute in which an HTTP call (`POST /run`) runs that task, by the
 * Worker's own clock at arrival. The database calls a second or two after the minute, later when
 * it is busy: a call may come up to LATE_MS after the minute (inclusive), and at most EARLY_MS
 * before it (inclusive; clock skew between the two machines). The window is 5 min 10 s wide; two
 * task minutes are at least 10 minutes apart (02:25 and 02:35), so no moment lies in two windows.
 */
export const LATE_MS = 5 * 60_000;
export const EARLY_MS = 10_000;

export interface Due {
  task: Task;
  /** The task's scheduled minute (seconds zero): the moment the run is for, as a cron event's. */
  moment: Date;
}

/**
 * The task due at `now` (the Worker's clock when a call arrives): the one whose scheduled minute
 * M satisfies M - EARLY_MS <= now <= M + LATE_MS; null when there is none.
 */
export function taskDue(now: Date): Due | null {
  const t = now.getTime();
  if (!Number.isFinite(t)) return null;
  for (let m = Math.ceil((t - LATE_MS) / 60_000) * 60_000; m <= t + EARLY_MS; m += 60_000) {
    const moment = new Date(m);
    const task = taskAt(moment);
    if (task) return { task, moment };
  }
  return null;
}

const IST_OFFSET_MIN = 330;

/** Minutes after midnight in India for a moment. */
export function istMinutes(at: Date): number {
  return (at.getUTCHours() * 60 + at.getUTCMinutes() + IST_OFFSET_MIN) % 1440;
}

/** "HH:MM" -> minutes after midnight; throws on anything else. */
export function clockMinutes(hhmm: string): number {
  const m = /^([01]?\d|2[0-3]):([0-5]\d)$/.exec(hhmm.trim());
  if (!m) throw new Error(`not a time of day: ${hhmm}`);
  return Number(m[1]) * 60 + Number(m[2]);
}

export function inWorkingHours(at: Date, start: string, stop: string): boolean {
  const t = istMinutes(at);
  return t >= clockMinutes(start) && t < clockMinutes(stop);
}

export interface MachineCheck {
  name: string;
  status: string; // passing | warning | critical
  /** Fly's "output of the most recent check run"; read for the worker's /healthz body only. */
  output?: string;
}

export interface Machine {
  id: string;
  state: string; // started | stopped | suspended | starting | stopping | replacing | destroyed | ...
  checks?: MachineCheck[];
}

/** The one machine of the app (or the one named), or a problem. */
export function pickMachine(machines: Machine[], wantedId?: string): { machine?: Machine; problem?: string } {
  const live = machines.filter((m) => m.state !== "destroyed" && m.state !== "destroying");
  if (wantedId) {
    const m = live.find((x) => x.id === wantedId);
    return m ? { machine: m } : { problem: `machine ${wantedId} was not found in the app` };
  }
  if (live.length === 0) return { problem: "the app has no machine" };
  if (live.length > 1) return { problem: `the app has ${live.length} machines; it must have exactly one` };
  return { machine: live[0] };
}

export const STOPPED_STATES = new Set(["stopped", "suspended", "created"]);

/** The Fly check of the worker's /healthz (deploy/fly/fly.toml, `[checks.healthz]`). */
export const HEALTH_CHECK = "healthz";

/**
 * Problems with a started machine's checks: each check that is not passing (name and status),
 * then the warnings the worker's /healthz body carries, when Fly's check output holds that body.
 * The output itself never goes into an alert: only known condition names and numbers from it.
 */
export function checkProblems(machine: Machine): string[] {
  const checks = machine.checks ?? [];
  const out = checks.filter((c) => c.status !== "passing").map((c) => `health check "${c.name}" is ${c.status}`);
  const health = checks.find((c) => c.name === HEALTH_CHECK);
  if (health?.output) out.push(...healthWarnings(health.output));
  return out;
}

/**
 * The worker's /healthz body (worker/src/hub_worker/health.py): 200 with `warnings` for the
 * conditions the design alerts on, 503 only for a stale loop. Ages in seconds, counts, names.
 */
export interface HealthBody {
  status?: string;
  warnings?: unknown;
  info?: unknown;
  facts_age_s?: unknown;
  waiting_jobs?: unknown;
  oldest_wait_s?: unknown;
  model_paused_until?: unknown;
  model_health?: unknown;
  monitor_age_s?: unknown;
  quote_pass_rate?: unknown;
  quote_calls?: unknown;
  lead_open_users_over?: unknown;
  lead_open_max?: unknown;
  access_check?: unknown;
  access_check_differences?: unknown;
  db_size_mb?: unknown;
  db_size_limit_mb?: unknown;
  db_size_pct?: unknown;
  bq_facts_used_gb?: unknown;
  bq_facts_limit_gb?: unknown;
  bq_transcripts_used_gb?: unknown;
  bq_transcripts_limit_gb?: unknown;
  model_floor_pct?: unknown;
  model_left_pct?: unknown;
  model_stopped_until?: unknown;
}

/** The JSON object inside a check's output, or null when there is none (Fly may not pass the
 * response body on, or may cut it short; then nothing is read from it). */
export function healthBody(output: string): HealthBody | null {
  const from = output.indexOf("{");
  const to = output.lastIndexOf("}");
  if (from < 0 || to <= from) return null;
  const text = output.slice(from, to + 1);
  for (const candidate of [text, text.replace(/\\"/g, '"')]) {
    try {
      const v = JSON.parse(candidate) as unknown;
      if (v && typeof v === "object" && !Array.isArray(v)) return v as HealthBody;
    } catch {
      // try the next form
    }
  }
  return null;
}

function count(v: unknown): number | null {
  return typeof v === "number" && Number.isInteger(v) && v >= 0 ? v : null;
}

function minutes(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) && v >= 0 ? Math.floor(v / 60) : null;
}

function amount(v: unknown): string | null {
  return typeof v === "number" && Number.isFinite(v) && v >= 0 && v < 1e9 ? (Math.round(v * 10) / 10).toString() : null;
}

/** " at 72.4% of its 500 MB limit (362 MB)", from what /healthz carries; parts it lacks are left out. */
function sizeText(body: HealthBody): string {
  const pct = amount(body.db_size_pct);
  const limit = amount(body.db_size_limit_mb);
  const mb = amount(body.db_size_mb);
  const share = pct !== null && limit !== null ? ` at ${pct}% of its ${limit} MB limit` : limit !== null ? ` near its ${limit} MB limit` : " near its size limit";
  return `${share}${mb !== null ? ` (${mb} MB)` : ""}`;
}

const SIZE_RUNBOOK = 'see docs/runbooks/alerts.md, "Database size"';

/** " (facts 2.1 of 25 GB, transcripts 4.6 of 5 GB)", from what /healthz carries; a kind it lacks is left out. */
function bqText(body: HealthBody): string {
  const parts: string[] = [];
  const kinds = [
    ["facts", body.bq_facts_used_gb, body.bq_facts_limit_gb],
    ["transcripts", body.bq_transcripts_used_gb, body.bq_transcripts_limit_gb],
  ] as const;
  for (const [kind, used, limit] of kinds) {
    const u = amount(used);
    const l = amount(limit);
    if (u !== null && l !== null) parts.push(`${kind} ${u} of ${l} GB`);
  }
  return parts.length ? ` (${parts.join(", ")})` : "";
}

const BQ_RUNBOOK = 'see docs/runbooks/alerts.md, "BigQuery day account"';
const MODEL_RUNBOOK = 'see docs/runbooks/model-cli-login.md, "The weekly limit floor"';

const CODE = /^[a-z][a-z0-9_]{0,39}$/;
const ISO = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})$/;

/** Alert lines for the warnings in a /healthz body (unknown names are counted, not echoed). */
export function healthWarnings(output: string): string[] {
  const body = healthBody(output);
  if (!body || !Array.isArray(body.warnings)) return [];
  const warnings = body.warnings.filter((w): w is string => typeof w === "string");
  const info = Array.isArray(body.info) ? body.info : [];
  const out: string[] = [];
  let unknown = 0;
  for (const w of warnings) {
    if (w === "facts_stale") {
      const m = minutes(body.facts_age_s);
      out.push(m === null ? "no successful facts sync yet in working hours" : `no successful facts sync for ${m} minutes`);
    } else if (w === "queue_waiting") {
      const m = minutes(body.oldest_wait_s);
      const n = typeof body.waiting_jobs === "number" ? ` (${body.waiting_jobs} waiting)` : "";
      out.push(`a call has waited ${m ?? "over 30"} minutes for analysis while the model is not paused${n}`);
    } else if (w === "model_health_failing") {
      const s = typeof body.model_health === "string" && CODE.test(body.model_health) ? `: ${body.model_health}` : "";
      out.push(`the model health check is failing${s}`);
    } else if (w === "monitor_stale") {
      const m = minutes(body.monitor_age_s);
      out.push(m === null ? "the worker has not read its own status yet" : `the worker could not read its status for ${m} minutes (the database?)`);
    } else if (w === "quote_pass_low") {
      const r = body.quote_pass_rate;
      const pct = typeof r === "number" && Number.isFinite(r) && r >= 0 && r <= 1 ? ` (${(100 * r).toFixed(1)}%)` : "";
      out.push(`today's share of quotes that passed the verbatim check is under the alert threshold${pct}; see the Ops page, daily figures`);
    } else if (w === "lead_open_burst") {
      const n = count(body.lead_open_users_over);
      const top = count(body.lead_open_max);
      out.push(`${n ?? "some"} user(s) opened more leads in the last hour than the alert limit${top === null ? "" : ` (highest ${top})`}; see the access log on the Admin page`);
    } else if (w === "access_check_failed") {
      const n = count(body.access_check_differences);
      const what = body.access_check === "error" ? "could not run" : `found ${n ?? "some"} user(s) whose lead access differs from the rules`;
      out.push(`the nightly access check ${what}; see the Ops page, the housekeeping run`);
    } else if (w === "quality_persona_low") {
      // health.py adds no body keys for the two quality warnings, so their lines carry no figures
      out.push("the weekly quality audit's high-effort re-reads matched the stored persona less often than the alert limit; see the sync_state row housekeeping / quality_audit");
    } else if (w === "quality_objection_recall_low") {
      out.push("the weekly quality audit's high-effort re-reads found fewer of the stored objections than the alert limit; see the sync_state row housekeeping / quality_audit");
    } else if (w === "db_size_critical") {
      out.push(`URGENT: the database is${sizeText(body)}; at the limit the hosted plan turns it read-only and the app stops; act today, ${SIZE_RUNBOOK}`);
    } else if (w === "model_floor_reached") {
      const left = amount(body.model_left_pct);
      const floor = amount(body.model_floor_pct);
      const what = left !== null ? `${left}% of the model's weekly limit is left` : "the model's weekly limit is low";
      const until = typeof body.model_stopped_until === "string" && ISO.test(body.model_stopped_until) ? ` until ${body.model_stopped_until}` : " until the weekly limit resets";
      out.push(`${what}, at or under the worker's floor${floor !== null ? ` of ${floor}%` : ""}: no model calls${until}; the calls wait, nothing fails; ${MODEL_RUNBOOK}`);
    } else if (w === "model_limit_unread") {
      out.push(`the worker has not been able to read the model's weekly limit for 30 minutes or more, so it makes no model calls; ${MODEL_RUNBOOK}`);
    } else if (w === "bq_day_spent") {
      out.push(`a BigQuery day allowance of the worker is used up${bqText(body)}; reads of that kind stop until 00:00 IST; ${BQ_RUNBOOK}`);
    } else if (w === "bq_day_high") {
      out.push(`the worker has used 80% or more of a BigQuery day allowance${bqText(body)}; ${BQ_RUNBOOK}`);
    } else if (w === "bq_day_unsaved") {
      out.push(`the worker cannot read or save its BigQuery day account, so no BigQuery read runs (the database?); ${BQ_RUNBOOK}`);
    } else if (w === "db_size_high") {
      out.push(`the database is${sizeText(body)}; plan the next step this week, ${SIZE_RUNBOOK}`);
    } else {
      unknown += 1;
    }
  }
  if (unknown) out.push(`the worker reports ${unknown} other warning(s); see the Ops page`);
  if (out.length && info.includes("model_paused")) {
    const until = typeof body.model_paused_until === "string" && ISO.test(body.model_paused_until) ? ` until ${body.model_paused_until}` : "";
    out.push(`(information) the model is paused${until}`);
  }
  return out;
}
