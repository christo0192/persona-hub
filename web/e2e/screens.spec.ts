/**
 * Screenshots for a person to look at (not assertions): Home for each role, both looks, at the
 * widths the app must handle. Runs only with SCREENS=1; files go to test-results/screens/.
 *   SCREENS=1 npx playwright test screens
 */
import { expect, test } from "@playwright/test";
import { signIn } from "./helpers";
import { USERS } from "./stack";

const WIDTHS = [1024, 1280, 1440, 1920];
const ROLES = ["pa", "manager", "leadership", "admin", "none"] as const;

test.skip(!process.env.SCREENS, "set SCREENS=1 to take screenshots");

for (const role of ROLES) {
  test(`screens: ${role}`, async ({ page }) => {
    await signIn(page, USERS[role]);
    await expect(page.locator("h1").first()).toBeVisible();
    await page.waitForLoadState("networkidle");
    await expect(page.locator(".sk")).toHaveCount(0, { timeout: 30_000 });
    for (const look of ["Dark", "Bold"] as const) {
      const radio = page.getByRole("radio", { name: look });
      if (await radio.count()) await radio.click();
      else await page.evaluate((l) => document.documentElement.setAttribute("data-finish", l.toLowerCase()), look);
      await page.mouse.move(0, 0);
      for (const w of WIDTHS) {
        await page.setViewportSize({ width: w, height: 900 });
        const h = await page.evaluate(() => document.documentElement.scrollHeight);
        await page.setViewportSize({ width: w, height: Math.max(900, h) });
        await page.waitForTimeout(300);
        await page.screenshot({ path: `test-results/screens/${role}-${look.toLowerCase()}-${w}.png` });
      }
    }
  });
}
