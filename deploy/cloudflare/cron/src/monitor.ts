/**
 * The decisions of the cron Worker, as pure functions (tested in test/monitor.test.ts).
 */

export type Task = "start-day" | "check" | "start-housekeeping";

export const CRONS: Record<string, Task> = {
  "25 2 * * *": "start-day", // 07:55 IST
  "35 2-15 * * *": "check", // 08:05 to 21:05 IST
  "25 17 * * *": "start-housekeeping", // 22:55 IST
};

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

/** The task for a cron run: by its expression, else by the time of day. */
export function taskFor(cron: string, at: Date, start: string, stop: string): Task {
  const known = CRONS[cron];
  if (known) return known;
  const t = istMinutes(at);
  if (t >= clockMinutes(start) - 10 && t < clockMinutes(start)) return "start-day";
  if (inWorkingHours(at, start, stop)) return "check";
  return "start-housekeeping";
}

export interface MachineCheck {
  name: string;
  status: string; // passing | warning | critical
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

/** Problems with a started machine's checks (names and status only, never their output). */
export function checkProblems(machine: Machine): string[] {
  return (machine.checks ?? [])
    .filter((c) => c.status !== "passing")
    .map((c) => `health check "${c.name}" is ${c.status}`);
}

/**
 * What the proposed database function `api.monitor_status()` returns (see
 * docs/runbooks/alerts.md). Ages and counts only, never lead data.
 */
export interface Freshness {
  server_time: string;
  facts_last_ok_at: string | null;
  last_failed_run: { lane: string; finished_at: string } | null;
  queue_oldest_waiting_at: string | null;
  model_paused: boolean;
  model_health_ok_at: string | null;
}

export interface Thresholds {
  factsMaxAgeMin: number; // 0 = off
  queueMaxWaitMin: number;
  modelHealthMaxAgeMin: number;
}

function minutesSince(iso: string | null, now: Date): number | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  return Number.isNaN(t) ? null : Math.floor((now.getTime() - t) / 60000);
}

/** Data-age problems by the design's thresholds. */
export function freshnessProblems(f: Freshness, now: Date, th: Thresholds): string[] {
  const out: string[] = [];
  if (th.factsMaxAgeMin > 0) {
    const age = minutesSince(f.facts_last_ok_at, now);
    if (age === null) out.push("no facts sync has ever succeeded");
    else if (age > th.factsMaxAgeMin) out.push(`no successful facts sync for ${age} minutes`);
  }
  if (f.last_failed_run) {
    const age = minutesSince(f.last_failed_run.finished_at, now);
    if (age !== null && age <= 65) out.push(`a ${f.last_failed_run.lane} run failed ${age} minutes ago`);
  }
  const wait = minutesSince(f.queue_oldest_waiting_at, now);
  if (wait !== null && wait > th.queueMaxWaitMin && !f.model_paused) {
    out.push(`a call has waited ${wait} minutes for analysis while the model is not paused`);
  }
  const health = minutesSince(f.model_health_ok_at, now);
  if (!f.model_paused && (health === null || health > th.modelHealthMaxAgeMin)) {
    out.push(health === null ? "the model health check has never passed" : `the model health check last passed ${health} minutes ago`);
  }
  return out;
}

export function numberVar(raw: string | undefined, fallback: number): number {
  const n = Number(raw ?? "");
  return raw !== undefined && raw.trim() !== "" && Number.isFinite(n) && n >= 0 ? n : fallback;
}
