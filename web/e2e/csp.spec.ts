/**
 * Runs only under playwright.csp.config.ts: the production-style build served with the
 * Cloudflare Pages headers. Checks that the strict policy is really in force and that every
 * screen loads without a single Content-Security-Policy violation in the console.
 */
import { expect, test, type Page } from "@playwright/test";
import { SELFTEST_MARK } from "./csp-teardown";
import { signIn } from "./helpers";
import { USERS } from "./stack";

// "/my-leads" is an old address that now redirects to Leads: it proves the redirect works under the policy.
const SCREENS = ["/", "/my-leads", "/leads", "/personas", "/calls", "/search?q=synthetic"];

function watchConsole(page: Page): string[] {
  const problems: string[] = [];
  page.on("console", (m) => {
    if (/content security policy|refused to (load|execute|apply|connect|frame)/i.test(m.text())) problems.push(m.text());
  });
  page.on("pageerror", (e) => {
    if (/content security policy/i.test(e.message)) problems.push(e.message);
  });
  return problems;
}

test("the response carries the strict policy and the other security headers", async ({ request }) => {
  for (const path of ["/", "/leads/SYN-000001", "/index.html", "/look.js"]) {
    const r = await request.get(path);
    expect(r.status(), path).toBe(200);
    const h = r.headers();
    const csp = h["content-security-policy"] ?? "";
    expect(csp, path).toContain("default-src 'none'");
    expect(csp).toContain("script-src 'self'");
    expect(csp).toContain("frame-ancestors 'none'");
    expect(csp).not.toContain("unsafe-inline");
    expect(csp).not.toContain("unsafe-eval");
    expect(csp).not.toContain("__SUPABASE_ORIGIN__");
    expect(h["x-content-type-options"]).toBe("nosniff");
    expect(h["referrer-policy"]).toBe("no-referrer");
    expect(h["strict-transport-security"]).toContain("max-age=");
    expect(h["permissions-policy"]).toContain("camera=()");
  }
  expect((await request.get("/leads/SYN-000001")).headers()["content-type"]).toContain("text/html");
});

for (const role of ["pa", "manager", "admin"] as const) {
  test(`no CSP violation on the main screens as ${role}`, async ({ page }) => {
    const problems = watchConsole(page);
    await signIn(page, USERS[role]);
    await expect(page.locator("h1").first()).toBeVisible();
    for (const path of [...SCREENS, ...(role === "admin" ? ["/admin", "/ops"] : [])]) {
      await page.goto(path);
      await expect(page.locator("h1").first()).toBeVisible();
      await page.waitForLoadState("networkidle");
    }
    // a lead page, reached the way a user does
    await page.goto("/leads");
    const first = page.locator("table a[href^='/leads/']").first();
    if (await first.count()) {
      await first.click();
      await expect(page.locator("h1").first()).toBeVisible();
      await page.waitForLoadState("networkidle");
    }
    expect(problems).toEqual([]);
  });
}

test("Export to Excel works under the policy: no eval, no worker, the file downloads", async ({ page }) => {
  const problems = watchConsole(page);
  await signIn(page, USERS.pa, "/leads");
  await expect(page.locator("table a[href^='/leads/']").first()).toBeVisible();
  const [file] = await Promise.all([
    page.waitForEvent("download", { timeout: 60_000 }),
    page.getByTestId("export-leads").getByRole("button", { name: "Export to Excel" }).click(),
  ]);
  expect(file.suggestedFilename()).toMatch(/\.xlsx$/);
  await page.locator("table a[href^='/leads/']").first().click();
  await expect(page.getByTestId("lead-page")).toBeVisible();
  const [lead] = await Promise.all([
    page.waitForEvent("download", { timeout: 60_000 }),
    page.getByTestId("export-lead").getByRole("button", { name: "Export to Excel" }).click(),
  ]);
  expect(lead.suggestedFilename()).toMatch(/\.xlsx$/);
  expect(problems).toEqual([]);
});

test("a blocked inline script would be reported (the check can fail)", async ({ page }) => {
  const problems = watchConsole(page);
  // the marker in the address tells csp-teardown.ts to ignore this page's (expected) report
  await page.goto("/?csp-selftest=1");
  await page.evaluate(() => {
    const s = document.createElement("script");
    s.textContent = "window.__inline_ran = true;";
    document.head.appendChild(s);
  });
  await expect.poll(() => problems.length).toBeGreaterThan(0);
  expect(await page.evaluate(() => (window as unknown as { __inline_ran?: boolean }).__inline_ran)).toBeUndefined();
  // and the browser's report reached the server, which is what csp-teardown.ts relies on
  // (the app may already have sent this signed-out page to /signin?next=..., so the marker may be URL-encoded)
  await expect
    .poll(async () => JSON.stringify(await (await page.request.get("/__csp-report")).json()))
    .toMatch(SELFTEST_MARK);
});
