/**
 * The database size the worker measured at the end of its last facts run (worker
 * hub_worker/db_size.py), read from the `sync_state` row `facts` / `db_size` that
 * api.admin_ops_status returns. The hosted plan turns the database read-only at its size limit,
 * and the app stops then, so the Ops page shows the size against the limit. Every field is
 * checked: a row the worker has not written yet, or one with odd values, gives `null` parts.
 */
import type { Json, OpsStatus } from "../../api/types";
import type { Tone } from "../../lib/labels";

export const DB_SIZE_SOURCE = { lane: "facts", source: "db_size" } as const;

export interface DbSize {
  sizeMb: number | null;
  limitMb: number | null;
  pct: number | null;
  level: "ok" | "high" | "critical" | null;
  warnPct: number | null;
  critPct: number | null;
  largest: { table: string; mb: number }[];
  measuredAt: string | null;
  error: string | null;
  updatedAt: string;
}

const MB = 1024 * 1024;

function num(v: Json | undefined): number | null {
  return typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : null;
}

/** The measurement, or null when the worker has not measured yet (or the watch is off). */
export function dbSize(d: Pick<OpsStatus, "sync_state">): DbSize | null {
  const row = d.sync_state.find((s) => s.lane === DB_SIZE_SOURCE.lane && s.source === DB_SIZE_SOURCE.source);
  if (!row || !row.detail || typeof row.detail !== "object" || Array.isArray(row.detail)) return null;
  const x = row.detail;
  const level = x.level === "ok" || x.level === "high" || x.level === "critical" ? x.level : null;
  const largest = Array.isArray(x.largest)
    ? x.largest.flatMap((t) =>
        t && typeof t === "object" && !Array.isArray(t) && typeof t.table === "string" && num(t.bytes) !== null
          ? [{ table: t.table, mb: (num(t.bytes) as number) / MB }]
          : [],
      )
    : [];
  return {
    sizeMb: num(x.size_mb),
    limitMb: num(x.limit_mb),
    pct: num(x.pct),
    level,
    warnPct: num(x.warn_pct),
    critPct: num(x.crit_pct),
    largest: largest.slice(0, 5),
    measuredAt: typeof x.measured_at === "string" ? x.measured_at : null,
    error: typeof x.error === "string" ? x.error : null,
    updatedAt: row.updated_at,
  };
}

export function dbSizeTone(level: DbSize["level"]): Tone {
  return level === "critical" ? "bad" : level === "high" ? "warn" : level === "ok" ? "ok" : "neu";
}

export function dbSizeWord(s: DbSize): string {
  if (s.level === "critical") return "Critical: close to read-only";
  if (s.level === "high") return "High: plan the next step";
  if (s.level === "ok") return "Within the limit";
  return "Not judged";
}

/** "362.0 MB" */
export function mb(n: number): string {
  return `${n.toFixed(1)} MB`;
}
