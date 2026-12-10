/**
 * Screenshots for a person to look at (not assertions): the lead page (every tab), every Admin
 * tab and Ops. Runs only with SCREENS=1; files go to test-results/screens/.
 *   SCREENS=1 npx playwright test screens-detail
 * SCREEN_WIDTHS=1440 and SCREEN_LOOKS=Dark narrow the set; SCREEN_DIR moves the files.
 */
import { expect, test } from "@playwright/test";
import { signIn } from "./helpers";
import { USERS, rpcAs } from "./stack";

const WIDTHS = (process.env.SCREEN_WIDTHS ?? "1024,1280,1440,1920").split(",").map(Number);
const LOOKS = (process.env.SCREEN_LOOKS ?? "Dark,Bold").split(",") as ("Dark" | "Bold")[];
const DIR = process.env.SCREEN_DIR ?? "test-results/screens";

test.skip(!process.env.SCREENS, "set SCREENS=1 to take screenshots");

const LEAD_TABS: [string, string][] = ["prepare", "objections", "calls", "coaching", "facts"].map((t) => [`lead-${t}`, `lead?tab=${t}`]);

const SETS: { role: keyof typeof USERS; routes: [string, string][] }[] = [
  { role: "pa", routes: LEAD_TABS },
  { role: "manager", routes: [["lead", "lead"]] },
  {
    role: "leadership",
    routes: [["lead", "lead"], ...["leadership", "facts", "snippets", "log"].map((t): [string, string] => [`admin-${t}`, `/admin?tab=${t}`])],
  },
  {
    role: "admin",
    routes: [
      ...["people", "owners", "days"].map((t): [string, string] => [`admin-${t}`, `/admin?tab=${t}`]),
      ["ops", "/ops"],
    ],
  },
];

for (const { role, routes } of SETS) {
  test(`screens: detail for ${role}`, async ({ page }) => {
    test.setTimeout(240_000);
    const leads = await rpcAs<{ rows: { lead_id: string }[] }>(USERS[role], "list_leads", { p_filters: { todo: "promise" }, p_size: 1 });
    const leadId = leads.rows[0]?.lead_id ?? "SYN-000001";
    await signIn(page, USERS[role]);
    await expect(page.getByTestId("profile")).toBeVisible();
    for (const [name, route] of routes) {
      await page.goto(route.startsWith("lead") ? `/leads/${leadId}${route.slice(4)}` : route);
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
