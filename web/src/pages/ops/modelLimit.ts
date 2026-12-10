/**
 * The model subscription's weekly limit floor (worker hub_worker/model_limit.py): the worker calls
 * the model only while more than its floor (HUB_MODEL_WEEKLY_MIN_LEFT_PCT) of the weekly limit is
 * left. Its newest reading is the `sync_state` row `analysis` / `model_limit` that
 * api.admin_ops_status returns. Every field is checked: no row (the floor is off, or no reading
 * yet) or odd values give `null`.
 *
 * Also the `sync_state` rows that are kept state, not how far a source has been read: the
 * Watermarks card leaves them out.
 */
import type { Json, OpsStatus } from "../../api/types";

export const MODEL_LIMIT_SOURCE = { lane: "analysis", source: "model_limit" } as const;

/** Rows of sync_state that hold state, not a watermark. */
export const NOT_WATERMARKS: readonly { lane: string; source: string }[] = [
  MODEL_LIMIT_SOURCE,
  { lane: "facts", source: "schedule" },
  { lane: "facts", source: "bq_day" },
  { lane: "facts", source: "db_size" },
  // the pod mapping's health (shown on the Teams card and in Admin, Teams and pods)
  { lane: "facts", source: "pod_mapping" },
];

export function isWatermark(r: { lane: string; source: string }): boolean {
  return !NOT_WATERMARKS.some((x) => x.lane === r.lane && x.source === r.source);
}

export interface ModelLimit {
  leftPct: number | null;
  floorPct: number | null;
  resetsAt: string | null;
  stoppedUntil: string | null;
  readAt: string | null;
}

const ISO = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})$/;

function pctOf(v: Json | undefined): number | null {
  return typeof v === "number" && Number.isFinite(v) && v >= 0 && v <= 100 ? v : null;
}

function isoOf(v: Json | undefined): string | null {
  return typeof v === "string" && ISO.test(v) ? v : null;
}

/** The floor and the newest reading, or null when the worker has saved none. */
export function modelLimit(d: Pick<OpsStatus, "sync_state">): ModelLimit | null {
  const row = d.sync_state.find((s) => s.lane === MODEL_LIMIT_SOURCE.lane && s.source === MODEL_LIMIT_SOURCE.source);
  if (!row || !row.detail || typeof row.detail !== "object" || Array.isArray(row.detail)) return null;
  const x = row.detail;
  return {
    leftPct: pctOf(x.left_pct),
    floorPct: pctOf(x.floor_pct),
    resetsAt: isoOf(x.resets_at),
    stoppedUntil: x.stopped === true ? isoOf(x.stopped_until) : null,
    readAt: isoOf(x.read_at),
  };
}

/** True while the floor stops model calls (as of `now`). */
export function modelLimitStopped(m: ModelLimit, now: string | Date): boolean {
  if (!m.stoppedUntil) return false;
  return new Date(m.stoppedUntil).getTime() > new Date(now).getTime();
}

function num(n: number): string {
  return Number.isInteger(n) ? String(n) : n.toFixed(1);
}

/**
 * "Model weekly limit: 42% left, floor 33%, resets 9 Dec, 09:30" and, while stopped,
 * "; stopped until 9 Dec, 09:31". `when` formats a time for the page.
 */
export function modelLimitLine(m: ModelLimit, now: string | Date, when: (ts: string) => string): string {
  const parts = [
    m.leftPct != null ? `${num(m.leftPct)}% left` : "not read yet",
    m.floorPct != null ? `floor ${num(m.floorPct)}%` : null,
    m.resetsAt ? `resets ${when(m.resetsAt)}` : null,
  ].filter((p): p is string => p !== null);
  const stopped = modelLimitStopped(m, now) && m.stoppedUntil ? `; stopped until ${when(m.stoppedUntil)}` : "";
  return `Model weekly limit: ${parts.join(", ")}${stopped}`;
}
