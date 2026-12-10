/**
 * Screenshots for a person to look at (not assertions): Leads (also cut to last month by the
 * formatted date, and the working statuses Home links to), Search, Recent calls with
 * the call panel, Personas and a persona page, for each role, both looks, at the widths the app
 * must handle. Runs only with SCREENS=1; files go to test-results/screens/.
 *   SCREENS=1 npx playwright test screens-lists
 * SCREEN_WIDTHS=1440 and SCREEN_LOOKS=Dark narrow the set; SCREEN_DIR moves the files.
 */
import { expect, test } from "@playwright/test";
import { signIn } from "./helpers";
import { USERS, rpcAs } from "./stack";

const WIDTHS = (process.env.SCREEN_WIDTHS ?? "1024,1280,1440,1920").split(",").map(Number);
const LOOKS = (process.env.SCREEN_LOOKS ?? "Dark,Bold").split(",") as ("Dark" | "Bold")[];
const ROLES = ["pa", "manager", "leadership", "admin"] as const;
const DIR = process.env.SCREEN_DIR ?? "test-results/screens";

test.skip(!process.env.SCREENS, "set SCREENS=1 to take screenshots");

for (const role of ROLES) {
  test(`screens: lists for ${role}`, async ({ page }) => {
    test.setTimeout(240_000);
    const calls = await rpcAs<{ rows: { call_id: string }[] }>(USERS[role], "recent_calls");
    const routes: [string, string][] = [
      ["leads", "/leads"],
      ["leads-month", "/leads?entry_month=m1&sort=entry_date"],
      ["leads-working", "/leads?buckets=dcd&buckets=fu&buckets=int&buckets=ni"],
      ["search", "/search?q=synthetic"],
      ["calls", calls.rows[0] ? `/calls/${calls.rows[0].call_id}` : "/calls"],
      ["personas", "/personas"],
      ["persona", "/personas/P03"],
      ["persona-replies", "/personas/P03?tab=replies"],
      ["persona-spot", "/personas/P03?tab=spot"],
    ];
    await signIn(page, USERS[role]);
    await expect(page.getByTestId("profile")).toBeVisible();
    for (const [name, path] of routes) {
      await page.goto(path);
      await expect(page.locator("main h1")).toBeVisible();
      await expect(page.locator(".sk")).toHaveCount(0, { timeout: 30_000 });
      for (const look of LOOKS) {
        await page.getByRole("radio", { name: look }).click();
        await page.mouse.move(0, 0);
        for (const w of WIDTHS) {
          await page.setViewportSize({ width: w, height: 900 });
          const h = await page.evaluate(() => document.documentElement.scrollHeight);
          await page.setViewportSize({ width: w, height: Math.min(3000, Math.max(900, h)) });
          await page.waitForTimeout(250);
          await page.screenshot({ path: `${DIR}/${role}-${name}-${look.toLowerCase()}-${w}.png` });
        }
      }
    }
  });
}
