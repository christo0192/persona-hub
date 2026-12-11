/**
 * The shell and Home for each role, against the local dev stack (real PostgREST, real database
 * functions, synthetic seed). Figures on screen are compared with what the API returns for the
 * same user.
 */
import { expect, test, type Page } from "@playwright/test";
import { clippedText, signIn } from "./helpers";
import { USERS, fmt, rpcAs } from "./stack";

interface Me {
  name: string | null;
  email: string;
  role: string;
  leads_in_scope: number;
}
interface Counts {
  in_scope: number;
  my_leads: number;
  calls_today: number;
  promises_due: number;
  promises_overdue: number;
  enrolled: number;
}
interface Breakdown {
  by_owner: unknown[] | null;
  by_pod: unknown[] | null;
}
interface CallList {
  cap: number;
  total: number;
  called_today: number;
}
interface TeamCalls {
  totals: { to_call: number; called_today: number };
  rows: unknown[];
}

const NAV_MAIN = ["Home", "Leads", "Personas", "Recent calls"];

async function navLinks(page: Page): Promise<string[]> {
  return page.getByRole("navigation", { name: "Main" }).getByRole("link").allTextContents();
}

async function expectShell(page: Page, email: string, sees: RegExp, extraNav: string[]) {
  const me = await rpcAs<Me>(email, "me");
  const profile = page.getByTestId("profile");
  await expect(profile).toContainText(me.name ?? me.email);
  await expect(profile).toContainText(sees);
  await expect(profile).toContainText(fmt(me.leads_in_scope));
  await expect(profile.getByRole("button", { name: "Sign out" })).toBeVisible();
  expect(await navLinks(page)).toEqual([...NAV_MAIN, ...extraNav]);
  await expect(page.getByTestId("freshness")).toContainText("Status and calls as of");
  await expect(page.getByTestId("freshness")).toContainText(/Calls analysed up to|No calls analysed yet/);
  await expect(page.getByRole("search")).toBeVisible();
}

test.describe("PA", () => {
  test("shell and Home show the PA's own figures", async ({ page }) => {
    await signIn(page, USERS.pa);
    await expect(page.getByTestId("home-pa")).toBeVisible();
    await expect(page.getByRole("heading", { level: 1, name: "Today" })).toBeVisible();
    await expectShell(page, USERS.pa, /Sees own leads/, []);

    const c = await rpcAs<Counts>(USERS.pa, "home_counts");
    const l = await rpcAs<CallList>(USERS.pa, "call_list");
    // the seed gives this advisor a list; an empty one would let the checks below pass on nothing
    expect(l.total).toBeGreaterThan(0);
    await expect(page.getByTestId("stat-my-leads-value")).toHaveText(fmt(c.my_leads));
    // "Calls to make today" is the call list's own total
    await expect(page.getByTestId("stat-calls-today-value")).toHaveText(fmt(l.total));
    await expect(page.getByTestId("stat-calls-today")).toContainText(`${fmt(l.called_today)} called so far`);
    await expect(page.getByTestId("stat-promises-value")).toHaveText(fmt(c.promises_due));
    await expect(page.getByTestId("stat-promises")).toContainText(`${fmt(c.promises_overdue)} overdue`);

    const queue = page.getByTestId("calls-today");
    await expect(queue.locator("tr[data-lead]")).toHaveCount(Math.min(l.cap, l.total));
    await expect(queue.locator("thead")).not.toContainText("PA");
    await expect(page.getByTestId("persona-mix")).toBeVisible();
    await expect(page.getByTestId("owners-table")).toHaveCount(0);
  });

  test("cannot open Admin or Ops", async ({ page }) => {
    await signIn(page, USERS.pa, "/admin");
    await expect(page.getByTestId("area-denied")).toContainText("You do not have access");
    await page.goto("/ops");
    await expect(page.getByTestId("area-denied")).toContainText("Ops is open to admins only.");
  });
});

test.describe("manager", () => {
  test("shell and Home show the team", async ({ page }) => {
    await signIn(page, USERS.manager);
    await expect(page.getByTestId("home-manager")).toBeVisible();
    await expect(page.getByRole("heading", { level: 1, name: "Team overview" })).toBeVisible();
    await expectShell(page, USERS.manager, /Sees the team's leads/, []);

    const c = await rpcAs<Counts>(USERS.manager, "home_counts");
    const b = await rpcAs<Breakdown>(USERS.manager, "home_breakdown");
    const t = await rpcAs<TeamCalls>(USERS.manager, "call_list_team");
    expect(t.rows.length).toBeGreaterThan(0);
    await expect(page.getByTestId("stat-my-leads-value")).toHaveText(fmt(c.my_leads));
    await expect(page.getByTestId("stat-calls-today-value")).toHaveText(fmt(t.totals.to_call));
    await expect(page.getByTestId("calls-team-table").locator("tbody tr")).toHaveCount(t.rows.length);
    await expect(page.getByTestId("owners-table").locator("tbody tr")).toHaveCount(b.by_owner?.length ?? 0);
    await expect(page.getByTestId("owners-table")).toContainText("(you)");
  });
});

test.describe("leadership", () => {
  test("shell and Home show every pod, with Admin but not Ops", async ({ page }) => {
    await signIn(page, USERS.leadership);
    await expect(page.getByTestId("home-org")).toBeVisible();
    await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
    await expectShell(page, USERS.leadership, /Sees every lead/, ["Admin"]);

    const c = await rpcAs<Counts>(USERS.leadership, "home_counts");
    const b = await rpcAs<Breakdown>(USERS.leadership, "home_breakdown");
    await expect(page.getByTestId("stat-leads-value")).toHaveText(fmt(c.in_scope));
    await expect(page.getByTestId("stat-enrolled-value")).toHaveText(fmt(c.enrolled));
    await expect(page.getByTestId("pods-table").locator("tbody tr")).toHaveCount(b.by_pod?.length ?? 0);
    await expect(page.getByTestId("persona-mix-card").locator(".rb-r")).not.toHaveCount(0);
    await expect(page.getByTestId("todays-work")).toContainText(fmt(c.calls_today));
  });
});

test.describe("admin", () => {
  test("shell and Home show every pod, with Admin and Ops", async ({ page }) => {
    await signIn(page, USERS.admin);
    await expect(page.getByTestId("home-org")).toBeVisible();
    await expectShell(page, USERS.admin, /Sees every lead/, ["Admin", "Ops"]);
    const c = await rpcAs<Counts>(USERS.admin, "home_counts");
    await expect(page.getByTestId("stat-leads-value")).toHaveText(fmt(c.in_scope));
    await page.getByRole("link", { name: "Ops" }).click();
    await expect(page).toHaveURL(/\/ops$/);
    await expect(page.getByTestId("area-denied")).toHaveCount(0);
    await expect(page.getByRole("link", { name: "Ops" })).toHaveAttribute("aria-current", "page");
  });
});

test.describe("a person with no role", () => {
  test("sees 'You do not have access' and no data, and can sign out", async ({ page }) => {
    await signIn(page, USERS.none);
    await expect(page.getByTestId("no-access")).toBeVisible();
    await expect(page.getByRole("heading", { name: "You do not have access" })).toBeVisible();
    await expect(page.getByRole("navigation", { name: "Main" })).toHaveCount(0);
    await expect(page.getByTestId("profile")).toHaveCount(0);
    await page.getByRole("button", { name: "Sign out" }).click();
    await expect(page.getByTestId("dev-signin")).toBeVisible();
  });
});

test.describe("shell behaviour", () => {
  test("the Look is remembered in this browser", async ({ page }) => {
    await signIn(page, USERS.pa);
    await expect(page.getByTestId("home-pa")).toBeVisible();
    await page.getByRole("radio", { name: "Bold" }).click();
    await expect(page.locator("html")).toHaveAttribute("data-finish", "bold");
    await page.reload();
    await expect(page.locator("html")).toHaveAttribute("data-finish", "bold");
    await expect(page.getByRole("radio", { name: "Bold" })).toHaveAttribute("aria-checked", "true");
    await page.getByRole("radio", { name: "Dark" }).click();
    await expect(page.locator("html")).toHaveAttribute("data-finish", "dark");
  });

  test("the search box opens the search route", async ({ page }) => {
    await signIn(page, USERS.pa);
    await expect(page.getByTestId("home-pa")).toBeVisible();
    await page.keyboard.press("/");
    await page.keyboard.type("SYN-0001");
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(/\/search\?q=SYN-0001$/);
    await expect(page.getByTestId("search-page")).toContainText('Results for "SYN-0001"');
  });

  test("an unknown address shows the not-found page inside the shell", async ({ page }) => {
    await signIn(page, USERS.pa, "/no-such-page");
    await expect(page.getByTestId("not-found")).toContainText("Page not found");
    await expect(page.getByTestId("profile")).toBeVisible();
  });

  test("signing out ends the session", async ({ page }) => {
    await signIn(page, USERS.pa);
    await expect(page.getByTestId("home-pa")).toBeVisible();
    await page.getByTestId("profile").getByRole("button", { name: "Sign out" }).click();
    await expect(page.getByTestId("dev-signin")).toBeVisible();
    await page.goto("/");
    await expect(page).toHaveURL(/\/signin/);
  });
});

test.describe("no clipped labels", () => {
  for (const role of ["pa", "manager", "leadership"] as const) {
    test(`Home for ${role} at 1024, 1280, 1357, 1440 and 1920 wide, both looks`, async ({ page }) => {
      await signIn(page, USERS[role]);
      await expect(page.locator("main h1")).toBeVisible();
      await expect(page.locator(".sk")).toHaveCount(0, { timeout: 30_000 });
      for (const look of ["Dark", "Bold"] as const) {
        await page.getByRole("radio", { name: look }).click();
        for (const width of [1024, 1280, 1357, 1440, 1920]) {
          await page.setViewportSize({ width, height: 900 });
          await page.waitForTimeout(150);
          await expect(page.locator(".loading")).toHaveCount(0);
          expect(await clippedText(page), `${role} ${look} ${width}`).toEqual([]);
          // the work tables (ten columns for pods) fit their card: no sideways scroll inside it
          const wide = await page.locator('[data-testid="pods-table"], [data-testid="owners-table"]').evaluateAll((els) =>
            els.filter((el) => el.scrollWidth > el.clientWidth + 1).map((el) => `${el.getAttribute("data-testid")} ${el.scrollWidth} > ${el.clientWidth}`),
          );
          expect(wide, `${role} ${look} ${width}`).toEqual([]);
        }
      }
    });
  }

  // Leads, Search, Recent calls (with the call panel) and Personas, for every role.
  const LIST_SCREENS = [
    "/leads",
    "/search?q=synthetic",
    "/calls",
    "call panel",
    "/personas",
    "/personas/P03",
    "/personas/P03?tab=replies",
    "/personas/P03?tab=spot",
    "/personas/P03?tab=leads",
  ];
  for (const role of ["pa", "manager", "leadership", "admin"] as const) {
    for (const screen of LIST_SCREENS) {
      test(`${screen} for ${role} at 1024, 1280, 1440 and 1920 wide, both looks`, async ({ page }) => {
        let path = screen;
        if (screen === "call panel") {
          const calls = await rpcAs<{ rows: { call_id: string }[] }>(USERS[role], "recent_calls");
          path = calls.rows[0] ? `/calls/${encodeURIComponent(calls.rows[0].call_id)}` : "/calls";
        }
        await signIn(page, USERS[role], path);
        await expect(page.locator("main h1")).toBeVisible();
        await expect(page.getByTestId("profile")).toBeVisible();
        await expect(page.locator(".sk")).toHaveCount(0, { timeout: 30_000 });
        for (const look of ["Dark", "Bold"] as const) {
          await page.getByRole("radio", { name: look }).click();
          for (const width of [1024, 1280, 1440, 1920]) {
            await page.setViewportSize({ width, height: 900 });
            await page.waitForTimeout(150);
            await expect(page.locator(".loading")).toHaveCount(0);
            expect(await clippedText(page), `${screen} ${role} ${look} ${width}`).toEqual([]);
          }
        }
      });
    }
  }

  // The Leads toolbar at its longest (every filter on, a custom formatted-date range spanning two
  // years) and the Formatted date panel open with its date fields, for an advisor and for leadership
  // (the most filters and table columns), at every desktop width the app supports.
  for (const role of ["pa", "leadership"] as const) {
    test(`Leads with the formatted-date filter for ${role}: panel closed and open, 1024 to 1920 wide, both looks`, async ({ page }) => {
      const opts = await rpcAs<{ pods: { pod: string }[] | null; pas: { person_id: number }[] | null }>(USERS[role], "lead_filter_options");
      const people = role === "leadership" ? `&pod=${encodeURIComponent(opts.pods?.[0]?.pod ?? "")}&pa=${opts.pas?.[0]?.person_id ?? ""}` : "";
      const longest =
        "/leads?buckets=dcd&buckets=fu&buckets=int&buckets=ni&stages=going_quiet&todo=today&enrolled=false&prior_customer=false" +
        `&entry_from=2026-12-12&entry_to=2027-01-30${people}`;
      // the longest toolbar (its list may well be empty), then every lead (the table with all its rows)
      await signIn(page, USERS[role], longest);
      for (const path of [longest, "/leads"]) {
        if (path !== longest) await page.goto(path);
        await expect(page.locator("main h1")).toBeVisible();
        await expect(page.getByTestId("profile")).toBeVisible();
        await expect(page.locator(".sk")).toHaveCount(0, { timeout: 30_000 });
        const button = page.getByRole("button", { name: /^Formatted date:/ });
        await expect(button).toHaveText(path === longest ? "Formatted date: 12 Dec 2026 to 30 Jan 2027" : "Formatted date: All");
        for (const look of ["Dark", "Bold"] as const) {
          await page.getByRole("radio", { name: look }).click();
          for (const open of [false, true]) {
            if ((await button.getAttribute("aria-expanded")) !== String(open)) await button.click();
            if (open) {
              // show the date fields too: the panel at its tallest
              if (path !== longest) await page.getByRole("radio", { name: "Custom range" }).check();
              await expect(page.getByLabel("From", { exact: true })).toBeVisible();
            }
            for (const width of [1024, 1280, 1357, 1440, 1920]) {
              await page.setViewportSize({ width, height: 900 });
              await page.waitForTimeout(150);
              await expect(page.locator(".loading")).toHaveCount(0);
              const label = `${role} ${path === longest ? "longest" : "all"} ${look} panel ${open ? "open" : "closed"} ${width}`;
              expect(await clippedText(page), label).toEqual([]);
              // the table fits its card: no column hides behind a sideways scroll
              const table = page.getByTestId("leads-table");
              if (await table.count()) {
                const [sw, cw] = await table.evaluate((t) => [t.scrollWidth, t.clientWidth]);
                expect(sw, `${label}: table width`).toBeLessThanOrEqual((cw ?? 0) + 1);
              }
            }
          }
          await page.keyboard.press("Escape");
          await expect(button).toHaveAttribute("aria-expanded", "false");
        }
      }
    });
  }

  // The lead page (every tab, every role), Admin (every section the role sees) and Ops.
  const LEAD_TABS = ["objections", "calls", "coaching", "facts"];
  const DETAIL_SCREENS: { role: keyof typeof USERS; screen: string }[] = [
    ...(["pa", "manager", "leadership", "admin"] as const).flatMap((role) => [
      { role, screen: "lead" },
      ...LEAD_TABS.map((t) => ({ role, screen: `lead?tab=${t}` })),
    ]),
    ...["leadership", "facts", "snippets", "log"].map((t) => ({ role: "leadership" as const, screen: `/admin?tab=${t}` })),
    ...["leadership", "people", "owners", "days", "facts", "snippets", "log"].map((t) => ({ role: "admin" as const, screen: `/admin?tab=${t}` })),
    { role: "admin", screen: "/ops" },
  ];
  for (const { role, screen } of DETAIL_SCREENS) {
    test(`${screen} for ${role} at 1024, 1280, 1440 and 1920 wide, both looks`, async ({ page }) => {
      let path = screen;
      if (screen.startsWith("lead")) {
        const leads = await rpcAs<{ rows: { lead_id: string }[] }>(USERS[role], "list_leads", { p_filters: { todo: "promise" }, p_size: 1 });
        path = `/leads/${leads.rows[0]?.lead_id ?? "SYN-000001"}${screen.slice(4)}`;
      }
      await signIn(page, USERS[role], path);
      await expect(page.locator("main h1")).toBeVisible();
      await expect(page.getByTestId("profile")).toBeVisible();
      await expect(page.locator(".sk")).toHaveCount(0, { timeout: 30_000 });
      for (const look of ["Dark", "Bold"] as const) {
        await page.getByRole("radio", { name: look }).click();
        for (const width of [1024, 1280, 1440, 1920]) {
          await page.setViewportSize({ width, height: 900 });
          await page.waitForTimeout(150);
          await expect(page.locator(".loading")).toHaveCount(0);
          expect(await clippedText(page), `${screen} ${role} ${look} ${width}`).toEqual([]);
        }
      }
    });
  }
});
