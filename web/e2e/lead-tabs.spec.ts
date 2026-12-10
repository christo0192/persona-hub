/**
 * The lead page's five tabs against the dev stack: nothing clipped and nothing scrolling sideways at
 * any tested width or look, nothing left under the floating Ask Luna launcher, the keyboard and the
 * address, one api.open_lead request and one access-log row per open, and the pinned bar (its height
 * bounded, focus clear of it).
 *
 * The seed's leads are small (a promise or two, a few items, objections never paired with their
 * exchange), so the busiest of the PA's leads is used for the real data, and the worst case is the
 * invented full lead of the unit tests (src/test/leadFixtures.ts: 5 open promises with long words,
 * 14 objections each paired with its exchange, a full assessment, advisor factors, skill gaps,
 * three-digit call numbers, minutes past 120, a call the dial rows leave out) served in place of the
 * open_lead response, keeping the real lead's id and owner.
 */
import { expect, test, type Page } from "@playwright/test";
import { worstLead } from "../src/test/leadFixtures";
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
  lead: { lead_id: string; owner_person_id: number | null; manager_person_id: number | null; owner_name: string | null; owner_name_raw: string | null };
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

/** Serves the full invented lead for this lead id, owned as the real one is (so the PA can mark). */
async function worstCase(page: Page) {
  await page.route(/\/rest\/v1\/rpc\/open_lead$/, async (route) => {
    const response = await route.fetch();
    const real = (await response.json()) as Lead;
    const w = worstLead();
    const lead = {
      ...w.lead,
      lead_id: real.lead.lead_id,
      owner_person_id: real.lead.owner_person_id,
      manager_person_id: real.lead.manager_person_id,
    };
    await route.fulfill({ response, json: { ...w, lead } });
  });
}

async function openTab(page: Page, id: string, query = "") {
  await page.goto(`/leads/${id}${query}`);
  await expect(page.getByTestId("lead-page")).toBeVisible();
  await expect(page.locator(".sk")).toHaveCount(0, { timeout: 30_000 });
}

/** What the clipped-text helper cannot see: a table scrolling inside its own box, the page scrolling
 * sideways, and a call reference or minute wider than its box. */
function sideways(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const out: string[] = [];
    const h = document.documentElement;
    if (h.scrollWidth > h.clientWidth + 1) out.push(`page ${h.scrollWidth} > ${h.clientWidth}`);
    for (const w of Array.from(document.querySelectorAll<HTMLElement>(".lead-page .lt-w"))) {
      if (w.scrollWidth > w.clientWidth + 1) out.push(`table scrolls: ${w.querySelector("caption")?.textContent ?? ""}`);
    }
    for (const el of Array.from(document.querySelectorAll<HTMLElement>(".lead-page .cref, .lead-page .ci-m"))) {
      if (el.offsetParent && el.scrollWidth > el.clientWidth + 1) out.push(`wider than its box: ${el.textContent}`);
    }
    return out;
  });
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
          const at = `${id} ${look} ${width}${worst ? " worst case" : ""}`;
          expect(await clippedText(page), at).toEqual([]);
          expect(await sideways(page), at).toEqual([]);
        }
      }
    }
  });
}

test("the full lead: each objection once, every section on every tab", async ({ page }) => {
  const w = worstLead();
  await worstCase(page);
  await signIn(page, USERS.pa, `/leads/${leadId}?tab=objections`);
  // an objection and its exchange share an id: one row each, never one for the item and one for the exchange
  const objections = w.items.filter((i) => i.kind === "objection").length;
  await expect(page.getByTestId("objection-row")).toHaveCount(objections);
  await expect(page.getByTestId("question-row")).toHaveCount(w.items.filter((i) => i.kind === "question").length);
  await expect(page.getByTestId("objection-row").filter({ hasText: "Said by the advisor" })).toHaveCount(1);
  await tab(page, "Calls").click();
  await expect(page.getByTestId("unlisted-call")).toHaveCount(1);
  await expect(page.getByTestId("unlisted-call")).toContainText("Call 123");
  await tab(page, "Coaching").click();
  await expect(page.getByTestId("advisor-factor")).toHaveCount(w.not_enrolled!.advisor_factors.length);
  await expect(page.getByTestId("gap")).toHaveCount(w.skill_gaps!.gaps.length);
  await expect(page.getByTestId("ne-quote")).toHaveCount(w.not_enrolled!.assessment!.evidence.lead.length + w.not_enrolled!.assessment!.evidence.advisor.length);
  await tab(page, "Prepare").click();
  await expect(page.getByTestId("brief-tiles").getByRole("heading", { level: 3 })).toHaveCount(6);
  await expect(page.getByTestId("alert-promise")).toHaveCount(3);
});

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
    expect(await sideways(page), `${id} at 390`).toEqual([]);
  }
});

test("keyboard: the arrows, Home and End move and select, the address follows, Tab enters the panel, Back leaves the lead", async ({ page }) => {
  await signIn(page, USERS.pa, "/leads");
  await expect(page.getByTestId("leads-table")).toBeVisible();
  await page.goto(`/leads/${leadId}`);
  await expect(page.getByTestId("tab-prepare")).toBeVisible();
  const selected = page.locator("[data-testid=case-bar] [role=tab][aria-selected=true]");
  /** The selected tab has focus before every key, so a key never goes elsewhere. */
  const press = async (key: string, name: string, address: RegExp | null) => {
    await selected.focus();
    await page.keyboard.press(key);
    await expect(tab(page, name)).toHaveAttribute("aria-selected", "true");
    await expect(tab(page, name)).toBeFocused();
    if (address) await expect(page).toHaveURL(address);
    else await expect(page).not.toHaveURL(/tab=/);
  };
  await press("ArrowRight", "Objections and questions", /[?&]tab=objections/);
  await press("End", "Facts and activity", /[?&]tab=facts/);
  await press("ArrowRight", "Prepare", null);
  await press("ArrowLeft", "Facts and activity", /[?&]tab=facts/);
  await press("Home", "Prepare", null);
  await selected.focus();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("tabpanel")).toBeFocused();
  // the keys replaced the address each time: Back leaves the lead for the list
  await page.goBack();
  await expect(page).toHaveURL(/\/leads$/);
});

test("keys pressed back to back are never lost while the address catches up", async ({ page }) => {
  await signIn(page, USERS.pa, `/leads/${leadId}?tab=facts`);
  await expect(page.getByTestId("tab-facts")).toBeVisible();
  // tab order: Prepare, Objections and questions, Calls, Coaching, Facts and activity (the arrows wrap)
  await tab(page, "Facts and activity").focus();
  // Facts -> Prepare -> Facts -> Coaching, with no waiting between the keys
  await page.keyboard.press("ArrowRight");
  await page.keyboard.press("ArrowLeft");
  await page.keyboard.press("ArrowLeft");
  await expect(tab(page, "Coaching")).toHaveAttribute("aria-selected", "true");
  await expect(tab(page, "Coaching")).toBeFocused();
  await expect(page).toHaveURL(/[?&]tab=coaching(&|$)/);
  await expect(page.getByTestId("tab-coaching")).toBeVisible();
  // and a pair that ends where it started: Coaching -> Facts -> Coaching
  await page.keyboard.press("ArrowRight");
  await page.keyboard.press("ArrowLeft");
  await expect(tab(page, "Coaching")).toHaveAttribute("aria-selected", "true");
  await expect(tab(page, "Coaching")).toBeFocused();
  await expect(page).toHaveURL(/[?&]tab=coaching(&|$)/);
});

test("the address keeps the tab: reload, Back, Forward, and the earlier tab names", async ({ page }) => {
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
  await page.goForward();
  await expect(page.getByTestId("tab-calls")).toBeVisible();
  await expect(page).toHaveURL(/[?&]tab=calls/);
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
  // leadership on a lead from the end of its list: no other test opens that pair, and only this
  // user's rows for this lead since just before the open are counted (workers run in parallel)
  const me = await rpcAs<{ user_id: string }>(USERS.leadership, "me");
  const { rows } = await rpcAs<{ rows: { lead_id: string }[] }>(USERS.leadership, "list_leads", { p_filters: {}, p_sort: "last_call", p_size: 50 });
  const lead = rows[rows.length - 1]!.lead_id;
  await signIn(page, USERS.leadership, "/leads");
  await expect(page.getByTestId("leads-table")).toBeVisible();
  const since = new Date(Date.now() - 2_000).toISOString();
  const count = () =>
    sql("select id from private.access_log where action = 'open_lead' and lead_id = %s and user_id = %s::uuid and at >= %s::timestamptz", [lead, me.user_id, since]);
  await page.goto(`/leads/${lead}`);
  await expect(page.getByTestId("tab-prepare")).toBeVisible();
  for (const [id, name] of [...TABS.slice(1), TABS[0]]) {
    await tab(page, name).click();
    await expect(page.getByTestId(`tab-${id}`)).toBeVisible();
  }
  await page.waitForLoadState("networkidle");
  expect(count()).toBe(1);
});

test("the pinned bar: the tabs stay in view while scrolling, and Open in Prepare lands in view below the bar", async ({ page }) => {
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
    return { bar: bar.bottom, top: h.top, bottom: h.bottom, vh: innerHeight };
  });
  // in view, and not under the bar
  expect(pos.top).toBeGreaterThanOrEqual(pos.bar);
  expect(pos.bottom).toBeLessThanOrEqual(pos.vh);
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
    await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
    await page.waitForTimeout(100);
    const m = await page.evaluate(() => {
      const tb = document.querySelector(".tb")!.getBoundingClientRect();
      const bar = document.querySelector("[data-testid=case-bar]")!.getBoundingClientRect();
      const tall = document.documentElement.scrollHeight > innerHeight + bar.height;
      // the room the bars take once the bar is pinned under the top bar
      return { pinned: Math.abs(bar.top - tb.bottom) <= 1, tall, share: (tb.bottom + bar.height) / innerHeight };
    });
    if (m.tall) expect(m.pinned, `${id}: the bar is pinned once scrolled`).toBe(true);
    expect(m.share, id).toBeLessThanOrEqual(0.45);
  }
});
