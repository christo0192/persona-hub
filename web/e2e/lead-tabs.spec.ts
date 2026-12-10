/**
 * The lead page's five tabs against the dev stack: nothing clipped at any tested width or look,
 * nothing left under the floating Ask Luna launcher, the keyboard and the address, one api.open_lead
 * request and one access-log row per open, and the pinned bar (its height bounded, focus clear of it).
 *
 * The seed's leads are small (a promise or two, a few items), so the busiest of the PA's leads is
 * used, and where a test needs the worst case (five open promises with long words) the open_lead
 * response is widened in the browser with invented rows. Counts are always read from the API.
 */
import { expect, test, type Page } from "@playwright/test";
import { sql } from "./db";
import { clippedText, signIn } from "./helpers";
import { USERS, rpcAs } from "./stack";

const TABS = [
  ["prepare", "Prepare"],
  ["objections", "Objections and questions"],
  ["calls", "Calls"],
  ["coaching", "Coaching"],
  ["facts", "Facts and activity"],
] as const;
const SIZES = [
  [1024, 768],
  [1280, 800],
  [1357, 688],
  [1440, 900],
  [1920, 1080],
] as const;

interface Lead {
  today: string;
  lead: { lead_id: string; lead_status: string | null };
  items: unknown[];
  exchanges: unknown[];
  promises: Record<string, unknown>[];
  activity: { rows: unknown[] };
  dials?: { rows: unknown[] };
}

let leadId = "";

test.beforeAll(async () => {
  // the PA's lead with the most on it
  const { rows } = await rpcAs<{ rows: { lead_id: string }[] }>(USERS.pa, "list_leads", { p_filters: {}, p_sort: "last_call", p_size: 30 });
  let best = -1;
  for (const r of rows) {
    const d = await rpcAs<Lead>(USERS.pa, "open_lead", { p_lead_id: r.lead_id });
    const score = d.items.length + d.exchanges.length + d.promises.length * 3 + (d.dials?.rows.length ?? 0) + d.activity.rows.length;
    if (score > best) {
      best = score;
      leadId = r.lead_id;
    }
  }
  expect(leadId, "the seed gives the PA a lead").not.toBe("");
});

const tab = (page: Page, name: string) => page.getByRole("tab", { name: new RegExp(`^${name}`) });

async function stubChat(page: Page) {
  await page.route(/\/rest\/v1\/rpc\/chat_open$/, (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        status: { available: true, reason: null, until: null, opens_at: null, user_left_today: 18, user_day_max: 20, typical_wait_s: null, pending_lead_id: null },
        keep_days: 30,
        turns: [],
        more: false,
        pending: null,
      }),
    }),
  );
}

/** Widens the lead to the worst case for the pinned bar: five open promises with long words. */
async function worstCase(page: Page) {
  await page.route(/\/rest\/v1\/rpc\/open_lead$/, async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as Lead;
    const day = (n: number) => new Date(Date.parse(`${body.today}T12:00:00Z`) + n * 86_400_000).toISOString().slice(0, 10);
    const words = [
      "Send the updated fee breakup with every EMI option, the refund policy in writing and the batch calendar",
      "Call back on Saturday morning after the family has talked it over at home",
      "Share two alumni stories from testing into product roles, with their first ninety days",
      "Send the sample practice-interview recording and the schedule of the Sunday cohort",
      "Confirm whether the notice period overlaps the first module",
    ];
    body.promises = words.map((what, i) => ({
      promise_key: `pk-worst-${i}`,
      made_by: i % 2 ? "lead" : "advisor",
      what,
      quote: `${what}, as said on the call.`,
      call_id: null,
      call_no: i + 1,
      minute: 10 + i,
      made_on: day(-3),
      due: day(i - 1),
      due_source: "stated",
      state: "open",
      resolved_by_call_id: null,
      mark: null,
      marked_at: null,
    }));
    body.lead.lead_status = "Follow-up call booked after the family discussion";
    await route.fulfill({ response, json: body });
  });
}

async function openTab(page: Page, id: string, query = "") {
  await page.goto(`/leads/${id}${query}`);
  await expect(page.getByTestId("lead-page")).toBeVisible();
  await expect(page.locator(".sk")).toHaveCount(0, { timeout: 30_000 });
}

for (const [width, height] of SIZES) {
  test(`every tab at ${width}x${height}, both looks: nothing clipped, no sideways scroll`, async ({ page }) => {
    test.setTimeout(180_000);
    await page.setViewportSize({ width, height });
    await signIn(page, USERS.pa, `/leads/${leadId}`);
    await expect(page.getByTestId("lead-page")).toBeVisible();
    for (const worst of [false, true]) {
      if (worst) {
        await worstCase(page);
        await openTab(page, leadId);
      }
      for (const look of ["Dark", "Bold"] as const) {
        await page.getByRole("radio", { name: look }).click();
        for (const [id, name] of TABS) {
          await tab(page, name).click();
          await expect(page.getByTestId(`tab-${id}`)).toBeVisible();
          await expect(page.locator(".loading")).toHaveCount(0);
          expect(await clippedText(page), `${id} ${look} ${width}${worst ? " worst case" : ""}`).toEqual([]);
        }
      }
    }
  });
}

/** Text and controls inside the page that overlap the launcher's box grown by 8 px. */
function underLauncher(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const l = document.querySelector("[data-testid=chat-launcher]")!.getBoundingClientRect();
    const g = { left: l.left - 8, top: l.top - 8, right: l.right + 8, bottom: l.bottom + 8 };
    const hit = (r: DOMRect) => r.width > 0 && r.height > 0 && r.left < g.right && r.right > g.left && r.top < g.bottom && r.bottom > g.top;
    const out: string[] = [];
    for (const el of Array.from(document.querySelectorAll<HTMLElement>(".lead-page *"))) {
      const text = Array.from(el.childNodes).some((n) => n.nodeType === 3 && n.textContent?.trim());
      if (!text && !el.matches("button, a")) continue;
      if (el.closest(".vh")) continue;
      if (hit(el.getBoundingClientRect())) out.push(`${el.tagName.toLowerCase()}: ${el.textContent?.trim().slice(0, 50)}`);
    }
    return out;
  });
}

for (const [width, height] of [
  [1357, 688],
  [1920, 1080],
] as const) {
  test(`nothing has to stay under the launcher at ${width}x${height}`, async ({ page }) => {
    test.setTimeout(180_000);
    await page.setViewportSize({ width, height });
    await stubChat(page);
    await worstCase(page);
    await signIn(page, USERS.pa, `/leads/${leadId}`);
    await expect(page.getByTestId("chat-launcher")).toBeVisible();
    for (const [id, name] of TABS) {
      await tab(page, name).click();
      await expect(page.getByTestId(`tab-${id}`)).toBeVisible();
      await expect(page.locator(".loading")).toHaveCount(0);
      // (a) at the bottom of the tab nothing is under it
      await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
      await page.waitForTimeout(100);
      expect(await underLauncher(page), `${id}: scrolled to the bottom`).toEqual([]);
      // (b) every button and link can be brought fully clear of it
      const stuck = await page.evaluate(() => {
        const l = document.querySelector("[data-testid=chat-launcher]")!.getBoundingClientRect();
        const out: string[] = [];
        for (const el of Array.from(document.querySelectorAll<HTMLElement>(".lead-page button, .lead-page a"))) {
          if (!el.offsetParent) continue;
          el.scrollIntoView({ block: "center" });
          const r = el.getBoundingClientRect();
          if (r.left < l.right && r.right > l.left && r.top < l.bottom && r.bottom > l.top) out.push(el.textContent?.trim().slice(0, 50) ?? "");
        }
        return out;
      });
      expect(stuck, `${id}: controls that cannot be scrolled clear`).toEqual([]);
      // (c) the pinned bar's controls never meet it, at the top or scrolled
      for (const y of [0, 600]) {
        await page.evaluate((top) => window.scrollTo(0, top), y);
        await page.waitForTimeout(50);
        const bar = await page.evaluate(() => {
          const l = document.querySelector("[data-testid=chat-launcher]")!.getBoundingClientRect();
          return Array.from(document.querySelectorAll<HTMLElement>("[data-testid=case-bar] button, [data-testid=case-bar] a"))
            .filter((el) => {
              const r = el.getBoundingClientRect();
              return r.left < l.right && r.right > l.left && r.top < l.bottom && r.bottom > l.top;
            })
            .map((el) => el.textContent?.trim() ?? "");
        });
        expect(bar, `${id}: the pinned bar at ${y}`).toEqual([]);
      }
    }
  });
}

test("on a phone the last block ends above the launcher when scrolled to the bottom", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await stubChat(page);
  await signIn(page, USERS.pa, `/leads/${leadId}`);
  await expect(page.getByTestId("chat-launcher")).toBeVisible();
  for (const [id, name] of TABS) {
    await tab(page, name).click();
    await expect(page.getByTestId(`tab-${id}`)).toBeVisible();
    await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
    await page.waitForTimeout(100);
    const g = await page.evaluate(() => {
      const cards = Array.from(document.querySelectorAll(".lead-panels .card"));
      const last = cards[cards.length - 1]!.getBoundingClientRect();
      return { last: last.bottom, launcher: document.querySelector("[data-testid=chat-launcher]")!.getBoundingClientRect().top };
    });
    expect(g.last, id).toBeLessThanOrEqual(g.launcher);
    expect(await clippedText(page), `${id} at 390`).toEqual([]);
  }
});

test("keyboard: the arrows, Home and End move and select, the address follows, Tab enters the panel", async ({ page }) => {
  await signIn(page, USERS.pa, `/leads/${leadId}`);
  await expect(page.getByTestId("tab-prepare")).toBeVisible();
  await tab(page, "Prepare").focus();
  await page.keyboard.press("ArrowRight");
  await expect(tab(page, "Objections and questions")).toBeFocused();
  await expect(tab(page, "Objections and questions")).toHaveAttribute("aria-selected", "true");
  await expect(page).toHaveURL(/[?&]tab=objections/);
  await page.keyboard.press("End");
  await expect(tab(page, "Facts and activity")).toBeFocused();
  await expect(page).toHaveURL(/[?&]tab=facts/);
  await page.keyboard.press("ArrowRight");
  await expect(tab(page, "Prepare")).toBeFocused();
  await expect(page).not.toHaveURL(/tab=/);
  await page.keyboard.press("ArrowLeft");
  await expect(page).toHaveURL(/[?&]tab=facts/);
  await page.keyboard.press("Home");
  await expect(tab(page, "Prepare")).toHaveAttribute("aria-selected", "true");
  await page.keyboard.press("Tab");
  await expect(page.getByRole("tabpanel")).toBeFocused();
});

test("the address keeps the tab: reload, Back, and the earlier tab names", async ({ page }) => {
  await signIn(page, USERS.pa, `/leads/${leadId}?tab=coaching`);
  await expect(page.getByTestId("tab-coaching")).toBeVisible();
  await page.reload();
  await expect(page.getByTestId("tab-coaching")).toBeVisible();
  await tab(page, "Calls").click();
  await expect(page.getByTestId("tab-calls")).toBeVisible();
  await tab(page, "Facts and activity").click();
  await expect(page.getByTestId("tab-facts")).toBeVisible();
  await page.goBack();
  await expect(page.getByTestId("tab-calls")).toBeVisible();
  await expect(page).toHaveURL(/[?&]tab=calls/);
  await page.goBack();
  await expect(page.getByTestId("tab-coaching")).toBeVisible();
  await openTab(page, leadId, "?tab=activity");
  await expect(page.getByTestId("tab-facts")).toBeVisible();
  await expect(page).toHaveURL(/[?&]tab=facts/);
  await openTab(page, leadId, "?tab=overview");
  await expect(page.getByTestId("tab-prepare")).toBeVisible();
  await expect(page).not.toHaveURL(/tab=/);
});

test("switching tabs asks the server for nothing: one open_lead, no activity page, the playbook once at most", async ({ page }) => {
  await signIn(page, USERS.pa, "/leads");
  await expect(page.getByTestId("leads-table")).toBeVisible();
  const seen: string[] = [];
  page.on("request", (r) => {
    const m = /\/rest\/v1\/rpc\/(open_lead|lead_activity|persona_page)$/.exec(r.url());
    if (m) seen.push(m[1]!);
  });
  await page.goto(`/leads/${leadId}`);
  await expect(page.getByTestId("tab-prepare")).toBeVisible();
  for (let round = 0; round < 2; round++) {
    for (const [id, name] of [...TABS.slice(1), TABS[0]]) {
      await tab(page, name).click();
      await expect(page.getByTestId(`tab-${id}`)).toBeVisible();
    }
  }
  await page.waitForLoadState("networkidle");
  expect(seen.filter((s) => s === "open_lead")).toHaveLength(1);
  expect(seen.filter((s) => s === "lead_activity")).toHaveLength(0);
  expect(seen.filter((s) => s === "persona_page").length).toBeLessThanOrEqual(1);
});

test("one open and its tab switches write one access-log row", async ({ page }) => {
  const count = () => sql("select id from private.access_log where action = 'open_lead' and lead_id = %s", [leadId]);
  await signIn(page, USERS.pa, "/leads");
  await expect(page.getByTestId("leads-table")).toBeVisible();
  const before = count();
  await page.goto(`/leads/${leadId}`);
  await expect(page.getByTestId("tab-prepare")).toBeVisible();
  for (const [id, name] of [...TABS.slice(1), TABS[0]]) {
    await tab(page, name).click();
    await expect(page.getByTestId(`tab-${id}`)).toBeVisible();
  }
  await page.waitForLoadState("networkidle");
  expect(count() - before).toBe(1);
});

test("the pinned bar: the tabs stay in view while scrolling, and Open in Prepare lands clear of the bar", async ({ page }) => {
  await page.setViewportSize({ width: 1357, height: 688 });
  await worstCase(page);
  await signIn(page, USERS.pa, `/leads/${leadId}?tab=calls`);
  await expect(page.getByTestId("tab-calls")).toBeVisible();
  await page.evaluate(() => window.scrollTo(0, 600));
  await page.waitForTimeout(100);
  const g = await page.evaluate(() => {
    const tb = document.querySelector(".tb")!.getBoundingClientRect();
    const tl = document.querySelector("[data-testid=case-bar] [role=tablist]")!.getBoundingClientRect();
    return { tb: tb.bottom, top: tl.top, bottom: tl.bottom, h: innerHeight };
  });
  expect(g.top).toBeGreaterThanOrEqual(g.tb - 1);
  expect(g.bottom).toBeLessThan(g.h);
  const open = page.getByTestId("open-in-prepare");
  await expect(open).toHaveText(/and 2 more in Prepare/);
  await open.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("tab-prepare")).toBeVisible();
  const heading = page.getByTestId("lead-promises").getByRole("heading", { name: "Promises" });
  await expect(heading).toBeFocused();
  const pos = await page.evaluate(() => {
    const bar = document.querySelector("[data-testid=case-bar]")!.getBoundingClientRect();
    const h = document.querySelector("[data-testid=lead-promises] h2")!.getBoundingClientRect();
    return { bar: bar.bottom, top: h.top };
  });
  expect(pos.top).toBeGreaterThanOrEqual(pos.bar);
});

test("at 1024x768 the top bar and the pinned bar leave at least 55% of the height to the panel", async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 768 });
  await worstCase(page);
  await signIn(page, USERS.pa, `/leads/${leadId}`);
  await expect(page.getByTestId("promise-alert")).toBeVisible();
  await expect(page.getByTestId("alert-promise")).toHaveCount(3);
  for (const [id, name] of TABS) {
    await tab(page, name).click();
    await expect(page.getByTestId(`tab-${id}`)).toBeVisible();
    await page.evaluate(() => window.scrollTo(0, 400));
    await page.waitForTimeout(100);
    const share = await page.evaluate(() => document.querySelector("[data-testid=case-bar]")!.getBoundingClientRect().bottom / window.innerHeight);
    expect(share, id).toBeLessThanOrEqual(0.45);
  }
});
