/**
 * The desktop UI scale (tokens.css: the root zoomed by --ui-scale from 1024px wide), against the
 * dev stack. At desktop widths the app must look like browser zoom 80%: no sideways scroll, the
 * sidebar and top bar at their edges, the filters on fewer rows, virtual rows that fill their box,
 * tooltips next to their target, and a Luna launcher that keeps its on-screen size. Phones and
 * narrow tablets are not scaled. Chat is answered from an invented fixture (no worker locally).
 */
import { expect, test, type Page } from "@playwright/test";
import { signIn } from "./helpers";
import { USERS, rpcAs } from "./stack";

const SCALE = 0.8;

async function settle(page: Page) {
  await expect(page.locator("main h1")).toBeVisible();
  await expect(page.locator(".sk")).toHaveCount(0, { timeout: 30_000 });
  await page.waitForTimeout(150);
}

const zoom = (page: Page) => page.evaluate(() => getComputedStyle(document.documentElement).zoom);

/** Page geometry in viewport px, as the person sees it. */
function geometry(page: Page) {
  return page.evaluate(() => {
    const h = document.documentElement;
    const box = (s: string) => {
      const e = document.querySelector(s);
      if (!e) return null;
      const r = e.getBoundingClientRect();
      return { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height };
    };
    return {
      scrollWidth: h.scrollWidth,
      clientWidth: h.clientWidth,
      innerHeight: window.innerHeight,
      html: box("html"),
      body: box("body"),
      sb: box(".sb"),
      tb: box(".tb"),
    };
  });
}

async function mockChat(page: Page) {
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

async function leadPath(): Promise<string> {
  const r = await rpcAs<{ rows: { lead_id: string }[] }>(USERS.pa, "list_leads", { p_filters: { todo: "promise" }, p_size: 1 });
  return `/leads/${r.rows[0]?.lead_id ?? "SYN-000001"}`;
}

for (const [width, height] of [
  [1357, 688],
  [1440, 900],
] as const) {
  test(`the leads list at ${width}x${height} opens scaled like browser zoom 80%`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    await signIn(page, USERS.leadership, "/leads");
    await expect(page.getByTestId("leads-table")).toBeVisible();
    await settle(page);
    expect(await zoom(page)).toBe(String(SCALE));

    const g = await geometry(page);
    expect(g.scrollWidth, "no sideways scroll").toBeLessThanOrEqual(g.clientWidth + 1);
    // the sidebar: the left edge, full height, 240px laid out = 192px on screen
    expect(g.sb!.left).toBeCloseTo(0, 0);
    expect(g.sb!.top).toBeCloseTo(0, 0);
    expect(g.sb!.width).toBeCloseTo(240 * SCALE, 0);
    expect(Math.abs(g.sb!.bottom - g.innerHeight)).toBeLessThanOrEqual(1);
    // the top bar: right of the sidebar, to the right edge, at the top
    expect(Math.abs(g.tb!.left - g.sb!.right)).toBeLessThanOrEqual(1);
    expect(g.tb!.top).toBeCloseTo(0, 0);
    expect(Math.abs(g.tb!.right - g.clientWidth)).toBeLessThanOrEqual(1);
    expect(g.tb!.height).toBeCloseTo(56 * SCALE, 0);
    // the page fills the window: no gap at the bottom
    expect(g.html!.bottom).toBeGreaterThanOrEqual(g.innerHeight - 1);
    expect(g.body!.bottom).toBeGreaterThanOrEqual(g.innerHeight - 1);

    // the filters take fewer rows than the three they took unscaled at 1357px
    const rows = await page.locator(".leads .toolbar").evaluate((t) => new Set(Array.from(t.children).map((c) => Math.round(c.getBoundingClientRect().top))).size);
    expect(rows).toBeLessThanOrEqual(2);
  });
}

test("virtual rows fill their box after a scroll on the scaled desktop", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await signIn(page, USERS.leadership, "/leads");
  const scroller = page.getByTestId("leads-table");
  await expect(scroller).toBeVisible();
  await settle(page);
  const canScroll = await scroller.evaluate((el) => el.scrollHeight > el.clientHeight + 200);
  test.skip(!canScroll, "too few rows to scroll");
  // 1e6: the end of the list
  for (const top of [600, 1800, 3000, 1e6]) {
    await scroller.evaluate((el, t) => (el.scrollTop = t), top);
    await page.waitForTimeout(250);
    // The band a person sees: from the bottom of the sticky header cells (only the th cells are
    // sticky; the <thead> box itself scrolls away with the rows) to the bottom of the scroll box.
    // Rows rendered above or below the band (overscan) are expected; a spacer row inside it is a gap.
    const band = await scroller.evaluate((el: HTMLElement) => {
      const box = el.getBoundingClientRect();
      const top = Math.max(el.querySelector("thead th")!.getBoundingClientRect().bottom, box.top);
      const bottom = box.top + el.clientHeight * (box.height / el.offsetHeight);
      const shown = (r: DOMRect) => Math.max(0, Math.min(r.bottom, bottom) - Math.max(r.top, top));
      const rows = Array.from(el.querySelectorAll("tbody tr:not(.vpad)"))
        .map((r) => r.getBoundingClientRect())
        .filter((r) => shown(r) > 0);
      const spacer = Array.from(el.querySelectorAll("tbody tr.vpad")).reduce((a, p) => a + shown(p.getBoundingClientRect()), 0);
      return {
        rows: rows.length,
        spacer,
        above: rows.length ? rows[0]!.top - top : 0,
        below: rows.length ? bottom - rows[rows.length - 1]!.bottom : 0,
      };
    });
    expect(band.rows, `rows shown at scrollTop ${top}`).toBeGreaterThan(0);
    // no empty band: no spacer showing, rows from the header down to the bottom of the box
    expect(band.spacer, `spacer shown at scrollTop ${top}`).toBeLessThanOrEqual(1);
    expect(band.above).toBeLessThanOrEqual(1);
    expect(band.below).toBeLessThanOrEqual(1);
  }
});

test("a tooltip appears next to its target on the scaled desktop", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await signIn(page, USERS.leadership, "/personas");
  await settle(page);
  const target = page.locator("[data-tip]").first();
  await expect(target).toBeVisible();
  // scroll first: the host hides the tip on scroll
  await target.scrollIntoViewIfNeeded();
  await page.waitForTimeout(200);
  await page.mouse.move(1, 1);
  await target.hover();
  await expect(page.locator(".tip.on")).toBeVisible();
  const { t, tip, clientWidth } = await page.evaluate(() => {
    const a = document.querySelector("[data-tip]")!.getBoundingClientRect();
    const b = document.querySelector(".tip")!.getBoundingClientRect();
    return { t: { left: a.left, right: a.right, top: a.top, bottom: a.bottom }, tip: { left: b.left, right: b.right, top: b.top, bottom: b.bottom }, clientWidth: document.documentElement.clientWidth };
  });
  const clamped = tip.left <= 8 || tip.right >= clientWidth - 8;
  if (!clamped) expect(Math.abs((tip.left + tip.right) / 2 - (t.left + t.right) / 2)).toBeLessThanOrEqual(3);
  else expect(tip.right > t.left && tip.left < t.right).toBe(true);
  // 8px laid out from the target, above or below it
  const gap = tip.bottom <= t.top + 1 ? t.top - tip.bottom : tip.top - t.bottom;
  expect(Math.abs(gap - 8 * SCALE)).toBeLessThanOrEqual(3);
});

test("the Luna launcher keeps its on-screen size and corner; the popover stays 420px wide", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await mockChat(page);
  await signIn(page, USERS.pa, await leadPath());
  await expect(page.getByTestId("lead-page")).toBeVisible();
  await settle(page);
  const launcher = page.getByTestId("chat-launcher");
  await expect(launcher).toBeVisible();
  const g = await geometry(page);
  expect(g.scrollWidth, "no sideways scroll").toBeLessThanOrEqual(g.clientWidth + 1);

  const b = (await launcher.boundingBox())!;
  expect(b.width).toBeGreaterThanOrEqual(64);
  expect(b.width).toBeLessThanOrEqual(68);
  expect(Math.abs(b.height - b.width)).toBeLessThanOrEqual(0.5);
  expect(Math.abs(g.clientWidth - (b.x + b.width) - 24)).toBeLessThanOrEqual(2);
  expect(Math.abs(g.innerHeight - (b.y + b.height) - 24)).toBeLessThanOrEqual(2);
  // Luna fills most of the button
  const luna = (await launcher.locator("svg.luna").boundingBox())!;
  expect(luna.width / b.width).toBeGreaterThan(0.9);

  await launcher.click();
  const panel = page.getByRole("dialog", { name: "Ask Luna" });
  await expect(panel).toBeVisible();
  await page.waitForTimeout(300);
  const p = (await panel.boundingBox())!;
  const l = (await launcher.boundingBox())!;
  expect(Math.abs(p.width - 420)).toBeLessThanOrEqual(2);
  expect(Math.abs(p.x + p.width - (l.x + l.width))).toBeLessThanOrEqual(1);
  expect(Math.abs(l.y - (p.y + p.height) - 12)).toBeLessThanOrEqual(2);
  expect(p.y).toBeGreaterThanOrEqual(0);
});

test("a phone is not scaled: today's sizes and the full-screen chat sheet", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockChat(page);
  await signIn(page, USERS.pa, await leadPath());
  await expect(page.getByTestId("lead-page")).toBeVisible();
  await settle(page);
  expect(await zoom(page)).toBe("1");
  const g = await geometry(page);
  expect(g.scrollWidth).toBeLessThanOrEqual(g.clientWidth + 1);
  const launcher = page.getByTestId("chat-launcher");
  const b = (await launcher.boundingBox())!;
  expect(b.width).toBeCloseTo(56, 0);
  expect(Math.abs(g.clientWidth - (b.x + b.width) - 16)).toBeLessThanOrEqual(1);
  await launcher.click();
  const sheet = page.getByRole("dialog", { name: "Ask Luna" });
  await expect(sheet).toBeVisible();
  await page.waitForTimeout(300);
  const p = (await sheet.boundingBox())!;
  for (const [k, v] of [
    [p.x, 0],
    [p.y, 0],
    [p.width, 390],
    [p.height, 844],
  ] as const) {
    expect(Math.abs(k - v)).toBeLessThanOrEqual(0.5);
  }
});

test("a narrow tablet is not scaled", async ({ page }) => {
  await page.setViewportSize({ width: 800, height: 900 });
  await signIn(page, USERS.pa, "/leads");
  await settle(page);
  expect(await zoom(page)).toBe("1");
  const g = await geometry(page);
  expect(g.scrollWidth).toBeLessThanOrEqual(g.clientWidth + 1);
  expect(g.tb!.height).toBeCloseTo(56, 0);
});
