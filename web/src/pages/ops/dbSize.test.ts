import { describe, expect, it } from "vitest";
import type { Json, OpsStatus } from "../../api/types";
import { dbSize, dbSizeTone, dbSizeWord, mb } from "./dbSize";

const MB = 1024 * 1024;

function status(detail: Json | null, source = "db_size"): Pick<OpsStatus, "sync_state"> {
  const rows: OpsStatus["sync_state"] = [
    { lane: "facts", source: "calls", watermark: "2026-12-02T06:00:00+00:00", updated_at: "2026-12-02T06:05:00+00:00", age_minutes: 3, detail: {} },
  ];
  if (detail !== null) rows.push({ lane: "facts", source, watermark: null, updated_at: "2026-12-02T06:05:00+00:00", age_minutes: 3, detail });
  return { sync_state: rows };
}

const MEASURED = {
  size_bytes: 380 * MB,
  size_mb: 380,
  limit_mb: 500,
  warn_pct: 70,
  crit_pct: 85,
  pct: 76,
  level: "high",
  largest: [
    { table: "private.call", bytes: 120 * MB },
    { table: "private.lead", bytes: 60 * MB },
  ],
  measured_at: "2026-12-02T06:04:00+00:00",
};

describe("the database size on the Ops page", () => {
  it("reads the worker's measurement from its sync_state row", () => {
    const s = dbSize(status(MEASURED));
    expect(s).toMatchObject({ sizeMb: 380, limitMb: 500, pct: 76, level: "high", warnPct: 70, critPct: 85, error: null });
    expect(s?.largest).toEqual([
      { table: "private.call", mb: 120 },
      { table: "private.lead", mb: 60 },
    ]);
    expect(s?.measuredAt).toBe("2026-12-02T06:04:00+00:00");
    expect(dbSizeTone(s!.level)).toBe("warn");
    expect(dbSizeWord(s!)).toBe("High: plan the next step");
  });

  it("is null when nothing was measured (first run not done, or the watch is off)", () => {
    expect(dbSize(status(null))).toBeNull();
    expect(dbSize(status(MEASURED, "something_else"))).toBeNull();
    expect(dbSize(status(["not", "an", "object"]))).toBeNull();
  });

  it("keeps odd values out instead of showing them", () => {
    const s = dbSize(status({ size_mb: "a lot", limit_mb: -1, pct: null, level: "huge", largest: [{ table: 7 }, "x", { table: "private.x", bytes: MB }] }));
    expect(s).toMatchObject({ sizeMb: null, limitMb: null, pct: null, level: null });
    expect(s?.largest).toEqual([{ table: "private.x", mb: 1 }]);
    expect(dbSizeTone(null)).toBe("neu");
  });

  it("shows a failed measurement as such", () => {
    expect(dbSize(status({ error: "InsufficientPrivilege" }))?.error).toBe("InsufficientPrivilege");
  });

  it("words and tones each level", () => {
    expect(dbSizeTone("critical")).toBe("bad");
    expect(dbSizeTone("ok")).toBe("ok");
    expect(dbSizeWord({ ...dbSize(status(MEASURED))!, level: "critical" })).toBe("Critical: close to read-only");
    expect(mb(361.96)).toBe("362.0 MB");
  });
});
