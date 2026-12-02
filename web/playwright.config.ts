import { defineConfig, devices } from "@playwright/test";

/**
 * End-to-end tests against the local dev stack (tools/devstack/devstack.py start), which must be
 * running first; Playwright starts the Vite dev server itself. Chromium only.
 */
const PORT = Number(process.env.HUB_E2E_PORT ?? 5174);

export default defineConfig({
  testDir: "./e2e",
  // csp.spec.ts runs only against the production-style build (playwright.csp.config.ts)
  testIgnore: ["**/csp.spec.ts"],
  timeout: 60_000,
  expect: { timeout: 15_000 },
  fullyParallel: true,
  workers: process.env.CI ? 2 : 3,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [["list"], ["html", { open: "never" }]] : [["list"]],
  globalSetup: "./e2e/global-setup.ts",
  use: {
    baseURL: `http://127.0.0.1:${PORT}`,
    trace: "retain-on-failure",
    viewport: { width: 1440, height: 900 },
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 } } }],
  webServer: {
    command: `npm run dev -- --port ${PORT} --strictPort`,
    url: `http://127.0.0.1:${PORT}`,
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
  },
});
