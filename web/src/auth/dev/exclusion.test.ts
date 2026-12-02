// @vitest-environment node
/**
 * The dev sign-in must be impossible to ship: a production build contains no trace of it, even
 * when VITE_DEV_SIGNIN=1 is set, while a development build does (so the check is meaningful).
 */
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "vite";
import { afterAll, describe, expect, it } from "vitest";
import { findDevTraces } from "../../../scripts/check-dist.mjs";

const WEB = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../..");
const dirs: string[] = [];

async function buildInto(mode: string): Promise<string> {
  const outDir = mkdtempSync(path.join(tmpdir(), `persona-hub-${mode}-`));
  dirs.push(outDir);
  await build({
    root: WEB,
    configFile: path.join(WEB, "vite.config.ts"),
    mode,
    logLevel: "silent",
    build: { outDir, emptyOutDir: true },
  });
  return outDir;
}

afterAll(() => {
  for (const d of dirs) rmSync(d, { recursive: true, force: true });
});

describe("dev sign-in exclusion", () => {
  it("leaves no trace in a production build, even with VITE_DEV_SIGNIN=1", async () => {
    const before = process.env.VITE_DEV_SIGNIN;
    process.env.VITE_DEV_SIGNIN = "1";
    try {
      const out = await buildInto("production");
      expect(findDevTraces(out)).toEqual([]);
    } finally {
      if (before === undefined) delete process.env.VITE_DEV_SIGNIN;
      else process.env.VITE_DEV_SIGNIN = before;
    }
  }, 120_000);

  it("is present in a development build (so the markers are real)", async () => {
    const out = await buildInto("development");
    expect(findDevTraces(out).length).toBeGreaterThan(0);
  }, 120_000);
});
