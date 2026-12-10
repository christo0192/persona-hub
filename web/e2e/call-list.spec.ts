/**
 * Today's call list and the pre-call brief on Home, against the dev stack for everything but the
 * four call-list functions: api.call_list, api.call_list_team, api.lead_brief and
 * api.call_list_mark are intercepted and answered with invented fixtures, so the screen can be
 * checked against a known list. Checks: the five groups, one line per lead at 1357 and 1440
 * wide, the brief opening from a row with "Next lead" and Escape, "Called" removing the row,
 * nothing else on Home moving while the brief is open, and no sideways scroll, in both looks.
 */
import { expect, test, type Page, type Route } from "@playwright/test";
import { clippedText, signIn } from "./helpers";
import { USERS } from "./stack";

type Json = Record<string, unknown>;

const TODAY = "2026-12-09";

function row(rank: number, lead_id: string, group: string, reason: string, facts: Json, persona_code: string | null, status_bucket: string, last: string | null): Json {
  return { rank, lead_id, group, reason, facts, persona_code, persona_suggested: null, status_bucket, last_connected_at: last, owner_person_id: null };
}

const ROWS = [
  row(1, "104208317764", "promise", "promise_mine_overdue", { what: "Send the fee breakup", due: "2026-12-07", made_by: "advisor", days: 2 }, "P04", "fu", "2026-12-03T10:20:00+05:30"),
  row(2, "104208291530", "promise", "promise_theirs_due", { what: "decide", due: "2026-12-07", made_by: "lead" }, "P02", "fu", "2026-12-02T15:10:00+05:30"),
  row(3, "104208355102", "promise", "promise_mine_today", { what: "share batch dates", due: TODAY, made_by: "advisor" }, "P01", "fu", "2026-12-08T11:00:00+05:30"),
  row(4, "104208340018", "callback", "callback_asked", { on: TODAY }, "P06", "fu", "2026-12-07T17:45:00+05:30"),
  row(5, "104208362297", "signal", "discount_asked", {}, "P03", "int", "2026-12-08T12:30:00+05:30"),
  row(6, "104208301145", "signal", "ready_to_enrol", { on: "2026-12-04" }, "P07", "int", "2026-12-04T09:40:00+05:30"),
  row(7, "104208377410", "new", "new_lead", { on: "2026-12-08" }, null, "dcd", null),
  row(8, "104208378052", "new", "new_lead", { on: "2026-12-07" }, null, "dcd", null),
  row(9, "104208288617", "cold", "cold", { days: 4 }, "P02", "int", "2026-12-05T16:00:00+05:30"),
  row(10, "104208270934", "cold", "cold", { days: 8 }, "P04", "fu", "2026-12-01T13:00:00+05:30"),
  row(11, "104208266408", "cold", "cold", { days: 6 }, "P05", "fu", "2026-12-03T14:00:00+05:30"),
  row(12, "104208259871", "cold", "cold", { days: 5, tried_at: "2026-12-09T11:40:00+05:30" }, "P01", "dcd", "2026-12-04T10:00:00+05:30"),
  row(13, "104208251120", "cold", "cold", { days: 7 }, "P03", "dcd", "2026-12-02T10:00:00+05:30"),
  row(14, "104208248833", "cold", "cold", { days: 9 }, "P06", "dcd", "2026-11-30T10:00:00+05:30"),
  row(15, "104208240017", "cold", "cold", { days: 12 }, "P06", "dcd", "2026-11-27T10:00:00+05:30"),
];

function brief(lead_id: string): Json {
  return {
    today: TODAY,
    lead_id,
    persona_code: "P04",
    persona_suggested: null,
    status_bucket: "fu",
    lead_status: "Follow up - call back",
    analysed: true,
    last_call: { at: "2026-12-03T10:20:00+05:30", duration_ms: 18 * 60_000, summary: "Went through fees and the weekend batch.", summary_at: "2026-12-03T10:20:00+05:30" },
    promise: { made_by: "advisor", what: "send the fee breakup in writing", due: "2026-12-07", days_overdue: 2, more: 0 },
    words: ["Four years in the same pay band, I can't do a fifth.", "Weekends are the only time I have."],
    expect: { theme: "OBJ_C01", label: "Fees", quote: "It is a big amount to pay at one go.", basis: "pushback" },
    worked: { theme: "OBJ_C01", playbook: "Show the monthly plan beside the raise they are aiming for.", summary: null, counts: null },
  };
}

/** Answer the four call-list functions; everything else goes to the dev stack. Ticks are remembered. */
async function mockCallList(page: Page): Promise<{ calls: { fn: string; args: Json }[] }> {
  const calls: { fn: string; args: Json }[] = [];
  const ticked = new Set<string>();
  await page.route(/\/rest\/v1\/rpc\/(call_list|call_list_team|lead_brief|call_list_mark)$/, async (route: Route) => {
    const fn = /rpc\/(\w+)$/.exec(route.request().url())?.[1] ?? "";
    const args = (route.request().postDataJSON() ?? {}) as Json;
    calls.push({ fn, args });
    let body: Json;
    if (fn === "call_list") {
      const rows = ROWS.filter((r) => !ticked.has(r.lead_id as string)).map((r, i) => ({ ...r, rank: i + 1 }));
      const all = !!args.p_all;
      body = { today: TODAY, cap: 12, total: rows.length, shown: all ? rows.length : Math.min(12, rows.length), called_today: 4 + ticked.size, next_refresh_at: null, rows: all ? rows : rows.slice(0, 12) };
    } else if (fn === "call_list_mark") {
      if (args.p_done) ticked.add(args.p_lead_id as string);
      else ticked.delete(args.p_lead_id as string);
      body = { ok: true, lead_id: args.p_lead_id, done: args.p_done, day: TODAY, called_today: 4 + ticked.size };
    } else if (fn === "lead_brief") {
      body = brief(args.p_lead_id as string);
    } else {
      body = { today: TODAY, pod: null, totals: { to_call: 0, overdue_promises: 0, buying_signals: 0, connected_today: 0, called_today: 0 }, rows: [] };
    }
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
  });
  return { calls };
}

const card = (page: Page) => page.getByTestId("calls-today");
const leadRow = (page: Page, id: string) => card(page).locator(`tr[data-lead="${id}"]`);

async function openHome(page: Page) {
  const mock = await mockCallList(page);
  await signIn(page, USERS.pa);
  await expect(page.getByTestId("home-pa")).toBeVisible();
  await expect(page.getByTestId("calls-today-foot")).toBeVisible();
  await expect(page.locator(".sk")).toHaveCount(0, { timeout: 30_000 });
  return mock;
}

async function setLook(page: Page, look: "Dark" | "Bold") {
  await page.getByRole("radio", { name: look }).click();
  await expect(page.locator("html")).toHaveAttribute("data-finish", look.toLowerCase());
}

/** Every text run in every lead row sits on one line, and all rows are the same height (within 1.5 px). */
async function rowsAreOneLine(page: Page): Promise<{ multi: string[]; heights: number[] }> {
  return page.evaluate(() => {
    const multi: string[] = [];
    const heights: number[] = [];
    for (const tr of Array.from(document.querySelectorAll<HTMLTableRowElement>('[data-testid="calls-today"] tr[data-lead]'))) {
      heights.push(tr.getBoundingClientRect().height);
      const walker = document.createTreeWalker(tr, NodeFilter.SHOW_TEXT);
      for (let n = walker.nextNode(); n; n = walker.nextNode()) {
        if (!n.textContent?.trim() || (n.parentElement && n.parentElement.closest(".vh"))) continue;
        const range = document.createRange();
        range.selectNodeContents(n);
        const lines = new Set(Array.from(range.getClientRects()).filter((r) => r.width > 0).map((r) => Math.round(r.top)));
        if (lines.size > 1) multi.push(`${tr.dataset.lead}: ${n.textContent.trim()}`);
      }
    }
    return { multi, heights };
  });
}

async function expectOneLine(page: Page, label: string) {
  const { multi, heights } = await rowsAreOneLine(page);
  expect(multi, label).toEqual([]);
  expect(heights.length, label).toBeGreaterThan(0);
  // the last row of each group has no bottom border, so allow a pixel and a half
  expect(Math.max(...heights) - Math.min(...heights), label).toBeLessThanOrEqual(1.5);
}

/** Boxes of everything on Home that must not move when the brief opens. */
async function fixedBoxes(page: Page) {
  return page.evaluate(() => {
    const box = (sel: string) => {
      const r = document.querySelector(sel)?.getBoundingClientRect();
      return r ? [Math.round(r.left), Math.round(r.top + window.scrollY), Math.round(r.width), Math.round(r.height)] : null;
    };
    const list = document.querySelector('[data-testid="calls-today"]')?.getBoundingClientRect();
    return {
      header: box(".ph"),
      stats: box(".stats"),
      sidebar: box(".sb"),
      topbar: box(".tb"),
      listStart: list ? [Math.round(list.left), Math.round(list.top + window.scrollY)] : null,
      rows: document.querySelectorAll('[data-testid="calls-today"] tr[data-lead]').length,
    };
  });
}

test("the list shows the five groups in order, the first 12, and the rest behind 'Show 3 more'", async ({ page }) => {
  await openHome(page);
  await expect(card(page).locator("tr.grp th")).toHaveText(["Promises", "Asked to be called", "Buying signals", "New leads", "Going cold"]);
  await expect(card(page).locator("tr[data-lead]")).toHaveCount(12);
  await expect(leadRow(page, "104208317764")).toContainText("Your promise is overdue: send the fee breakup");
  await expect(leadRow(page, "104208259871")).toContainText("Tried 11:40 today");
  await expect(page.getByTestId("calls-today-foot")).toContainText("12 of 15 shown, in order. Called today: 4.");
  await expect(page.getByTestId("stat-calls-today-value")).toHaveText("15");
  await expect(page.getByTestId("stat-calls-today")).toContainText("4 called so far");
  await card(page).getByRole("button", { name: "Show 3 more" }).click();
  await expect(card(page).locator("tr[data-lead]")).toHaveCount(15);
});

for (const look of ["Dark", "Bold"] as const) {
  test(`one line per lead at 1357 and 1440 wide, with and without the brief, no sideways scroll (${look})`, async ({ page }) => {
    await openHome(page);
    await setLook(page, look);
    for (const [w, h] of [
      [1357, 688],
      [1440, 900],
    ] as const) {
      await page.setViewportSize({ width: w, height: h });
      await page.waitForTimeout(150);
      await expectOneLine(page, `${look} ${w} closed`);
      expect(await clippedText(page), `${look} ${w} closed`).toEqual([]);
      const tw = await card(page).locator(".tw").evaluate((el) => el.scrollWidth <= el.clientWidth + 1);
      expect(tw, `${look} ${w}: the table fits its card`).toBe(true);

      await leadRow(page, "104208317764").locator("td.cl-w").click();
      await expect(page.getByTestId("brief-panel")).toContainText("Before you call 104208317764");
      await page.waitForTimeout(150);
      await expectOneLine(page, `${look} ${w} open`);
      expect(await clippedText(page), `${look} ${w} open`).toEqual([]);
      await page.keyboard.press("Escape");
      await expect(page.getByTestId("brief-panel")).toHaveCount(0);
    }
  });
}

test("the brief opens from a row in the side column; nothing else on Home moves", async ({ page }) => {
  await openHome(page);
  await page.setViewportSize({ width: 1357, height: 688 });
  await page.waitForTimeout(150);
  const before = await fixedBoxes(page);
  await expect(page.getByText("My persona mix")).toBeVisible();

  await leadRow(page, "104208355102").locator("td.cl-w").click();
  const panel = page.getByTestId("brief-panel");
  await expect(panel).toContainText("Before you call 104208355102");
  await expect(panel.locator("dl > div > dt")).toHaveText(["Last call", "Open promise", "Their words", "Expect", "What worked"]);
  await expect(page.getByText("My persona mix")).toHaveCount(0);
  await expect(leadRow(page, "104208355102")).toHaveClass(/\bon\b/);

  const after = await fixedBoxes(page);
  expect(after).toEqual(before);
  // the panel is beside the list, not above it, at this width
  const p = (await panel.boundingBox())!;
  const l = (await card(page).boundingBox())!;
  expect(p.x).toBeGreaterThan(l.x + l.width - 1);
  // only "Open lead" carries the accent
  await expect(panel.locator(".btn-p")).toHaveText(["Open lead"]);
});

test("'Next lead' moves down the list; Escape closes and returns focus to the row", async ({ page }) => {
  const { calls } = await openHome(page);
  await card(page).getByRole("button", { name: "Brief for lead 104208317764" }).click();
  const panel = page.getByTestId("brief-panel");
  await expect(panel).toContainText("Before you call 104208317764");
  await panel.getByRole("button", { name: "Next lead" }).click();
  await expect(panel).toContainText("Before you call 104208291530");
  await panel.getByRole("button", { name: "Next lead" }).click();
  await expect(panel).toContainText("Before you call 104208355102");
  expect(calls.filter((c) => c.fn === "lead_brief").map((c) => c.args.p_lead_id)).toEqual(["104208317764", "104208291530", "104208355102"]);
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  await expect(card(page).getByRole("button", { name: "Brief for lead 104208355102" })).toBeFocused();
});

test("the list works from the keyboard", async ({ page }) => {
  await openHome(page);
  const first = card(page).getByRole("button", { name: "Brief for lead 104208317764" });
  await first.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("brief-panel")).toContainText("Before you call 104208317764");
  await expect(page.locator("#bf-h")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(first).toBeFocused();
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  await expect(card(page).getByRole("button", { name: "Mark lead 104208317764 as called today" })).toBeFocused();
});

test("'Called' removes the row at once and counts it", async ({ page }) => {
  const { calls } = await openHome(page);
  await card(page).getByRole("button", { name: "Mark lead 104208291530 as called today" }).click();
  await expect(leadRow(page, "104208291530")).toHaveCount(0);
  await expect(page.getByTestId("calls-today-foot")).toContainText("Called today: 5.");
  await expect(page.getByTestId("calls-today-foot")).toContainText("Marked 104208291530 as called.");
  expect(calls.find((c) => c.fn === "call_list_mark")?.args).toEqual({ p_lead_id: "104208291530", p_done: true });
  await expect(page.getByTestId("stat-calls-today-value")).toHaveText("14");
  // the next lead past the cap moves up after the list is read again
  await expect(card(page).locator("tr[data-lead]")).toHaveCount(12);
});
