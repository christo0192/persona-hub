import { describe, expect, it } from "vitest";
import type { Json, OpsStatus } from "../../api/types";
import { isWatermark, modelLimit, modelLimitLine, modelLimitStopped } from "./modelLimit";

function status(detail: Json | null): Pick<OpsStatus, "sync_state"> {
  const rows: OpsStatus["sync_state"] = [
    { lane: "facts", source: "calls", watermark: "2026-12-02T06:00:00+00:00", updated_at: "2026-12-02T06:05:00+00:00", age_minutes: 3, detail: {} },
  ];
  if (detail !== null) rows.push({ lane: "analysis", source: "model_limit", watermark: null, updated_at: "2026-12-02T06:05:00+00:00", age_minutes: 3, detail });
  return { sync_state: rows };
}

const READING = {
  floor_pct: 33.0,
  used_pct: 58.0,
  left_pct: 42.0,
  window_minutes: 10080,
  resets_at: "2026-12-09T04:00:00+00:00",
  plan_type: "plus",
  read_at: "2026-12-02T06:04:00+00:00",
  stopped: false,
  stopped_until: null,
  unread_since: null,
  retry_at: null,
  retry_s: null,
};

const NOW = "2026-12-02T06:10:00+00:00";
const when = (ts: string) => `<${ts.slice(5, 16)}>`;

describe("the model's weekly limit floor on the Ops page", () => {
  it("reads the worker's newest reading and says it in one line", () => {
    const m = modelLimit(status(READING));
    expect(m).toEqual({ leftPct: 42, floorPct: 33, resetsAt: "2026-12-09T04:00:00+00:00", stoppedUntil: null, readAt: "2026-12-02T06:04:00+00:00" });
    expect(modelLimitStopped(m!, NOW)).toBe(false);
    expect(modelLimitLine(m!, NOW, when)).toBe("Model weekly limit: 42% left, floor 33%, resets <12-09T04:00>");
  });

  it("adds the stop while the floor holds, and drops it once it has passed", () => {
    const stopped = { ...READING, used_pct: 69.5, left_pct: 30.5, stopped: true, stopped_until: "2026-12-09T04:01:00+00:00" };
    const m = modelLimit(status(stopped))!;
    expect(modelLimitStopped(m, NOW)).toBe(true);
    expect(modelLimitLine(m, NOW, when)).toBe(
      "Model weekly limit: 30.5% left, floor 33%, resets <12-09T04:00>; stopped until <12-09T04:01>",
    );
    expect(modelLimitStopped(m, "2026-12-09T05:00:00+00:00")).toBe(false);
    expect(modelLimitLine(m, "2026-12-09T05:00:00+00:00", when)).not.toMatch(/stopped/);
  });

  it("gives null without a row and leaves out odd values", () => {
    expect(modelLimit(status(null))).toBeNull();
    expect(modelLimit(status("text"))).toBeNull();
    const odd = modelLimit(status({ floor_pct: "33", left_pct: 140, resets_at: "soon", stopped: true, stopped_until: "<b>" }))!;
    expect(odd).toEqual({ leftPct: null, floorPct: null, resetsAt: null, stoppedUntil: null, readAt: null });
    expect(modelLimitLine(odd, NOW, when)).toBe("Model weekly limit: not read yet");
  });

  it("keeps kept-state rows out of the watermarks", () => {
    expect(isWatermark({ lane: "facts", source: "calls" })).toBe(true);
    expect(isWatermark({ lane: "analysis", source: "codex_health" })).toBe(true);
    const kept = [
      { lane: "analysis", source: "model_limit" },
      { lane: "facts", source: "schedule" },
      { lane: "facts", source: "bq_day" },
      { lane: "facts", source: "db_size" },
    ];
    for (const r of kept) expect(isWatermark(r)).toBe(false);
  });
});
