import { defineConfig } from "@playwright/test";
import base from "./playwright.config";

/**
 * The end-to-end tests once more, against a production-style build served with the
 * Cloudflare Pages headers of public/_headers (strict Content-Security-Policy) by
 * scripts/serve-dist.mjs, plus e2e/csp.spec.ts. Any CSP violation fails the run: the browser
 * reports each one to the server, and e2e/csp-teardown.ts fails when any was reported.
 * The dev stack must be running (python tools/devstack/devstack.py start).
 *   npm run e2e:csp
 */
const PORT = Number(process.env.HUB_E2E_CSP_PORT ?? 5175);

export default defineConfig({
  ...base,
  testIgnore: [],
  outputDir: "test-results/csp",
  reporter: process.env.CI ? [["list"], ["html", { open: "never", outputFolder: "playwright-report/csp" }]] : [["list"]],
  globalTeardown: "./e2e/csp-teardown.ts",
  use: { ...base.use, baseURL: `http://127.0.0.1:${PORT}` },
  webServer: {
    command: `node scripts/serve-dist.mjs --build --port ${PORT}`,
    url: `http://127.0.0.1:${PORT}`,
    reuseExistingServer: false,
    timeout: 240_000,
  },
});
