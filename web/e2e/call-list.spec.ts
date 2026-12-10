/**
 * Today's call list and the pre-call brief on Home, against the dev stack for everything but the
 * call-list functions: api.call_list, api.call_list_team, api.lead_brief and api.call_list_mark
 * (and api.personas, for known long names) are intercepted and answered with invented fixtures,
 * so the screen can be checked against a known list. Checks: the five groups; one line per lead at
 * 1357 and 1440 wide, in both looks, with the brief open and closed, on the rows with the longest
 * reason and persona the fixtures have; the brief with "Next lead" and Escape; "Called" only on
 * the person's own leads; one call_list read per page load; nothing else on Home moving while the
 * brief is open; the manager's table and drill-down; leadership's pod picker. No assertion here
 * passes on an empty list: every check first requires the rows it looks at.
 */
import { expect, test, type Page, type Route } from "@playwright/test";
import { clippedText, signIn } from "./helpers";
import { USERS, rpcAs } from "./stack";

type Json = Record<string, unknown>;

const TODAY = "2026-12-09";
/** the longest reason and the longest persona cell the fixtures have, on purpose on these rows */
const LONGEST_REASON = "SYN-000310";
const LONGEST_PERSONA = "SYN-000312";
const LONG_NAME = "Weekend-only career changer";

const PERSONAS = {
  today: TODAY,
  groups: [],
  personas: [
    ["P01", "Steady switcher"],
    ["P02", "Late starter"],
    ["P03", "Weekend learner"],
    ["P04", "Pay-gap climber"],
    ["P05", "Curious explorer"],
    ["P06", "Second-offer weigher"],
    ["P07", "Team-mandate learner"],
    ["P08", LONG_NAME],
  ].map(([pid, name]) => ({ pid, name, one_liner: null, portrait: null, tier: null, stats: null, in_scope: { placed: 1, provisional: 0 } })),
};

function row(rank: number, lead_id: string, group: string, reason: string, facts: Json, persona_code: string | null, status_bucket: string, last: string | null, suggested: string | null = null): Json {
  return { rank, lead_id, group, reason, facts, persona_code, persona_suggested: suggested, status_bucket, last_connected_at: last, owner_person_id: null };
}

const ROWS = [
  row(1, "SYN-000301", "promise", "promise_mine_overdue", { what: "Send the fee breakup", due: "2026-12-07", made_by: "advisor", days: 2 }, "P04", "fu", "2026-12-03T10:20:00+05:30"),
  row(2, "SYN-000302", "promise", "promise_theirs_due", { what: "decide", due: "2026-12-02", made_by: "lead" }, "P07", "fu", "2026-12-02T15:10:00+05:30"),
  row(3, "SYN-000303", "promise", "promise_mine_today", { what: "share batch dates", due: TODAY, made_by: "advisor" }, "P01", "fu", "2026-12-08T11:00:00+05:30"),
  row(4, "SYN-000304", "callback", "callback_asked", { on: TODAY }, "P06", "fu", "2026-12-07T17:45:00+05:30"),
  row(5, "SYN-000305", "signal", "discount_asked", {}, "P03", "int", "2026-12-08T12:30:00+05:30"),
  row(6, "SYN-000306", "signal", "ready_to_enrol", { on: "2026-12-04" }, "P07", "int", "2026-12-04T09:40:00+05:30"),
  row(7, "SYN-000307", "new", "new_lead", { on: "2026-12-08" }, null, "dcd", null),
  row(8, "SYN-000308", "new", "new_lead", { on: "2026-12-07" }, null, "dcd", null),
  row(9, "SYN-000309", "cold", "cold", { days: 4 }, "P02", "int", "2026-12-05T16:00:00+05:30"),
  row(10, LONGEST_REASON, "cold", "date_passed", { what: "appraisal", on: "2026-11-30" }, "PROV", "fu", "2026-12-01T13:00:00+05:30", "P08"),
  row(11, "SYN-000311", "cold", "cold", { days: 6 }, "P05", "fu", "2026-12-03T14:00:00+05:30"),
  row(12, LONGEST_PERSONA, "cold", "cold", { days: 14, tried_at: "2026-12-09T11:40:00+05:30" }, "P08", "dcd", "2026-12-04T10:00:00+05:30"),
  row(13, "SYN-000313", "cold", "cold", { days: 7 }, "P03", "dcd", "2026-12-02T10:00:00+05:30"),
  row(14, "SYN-000314", "cold", "cold", { days: 9 }, "P06", "dcd", "2026-11-30T10:00:00+05:30"),
  row(15, "SYN-000315", "cold", "cold", { days: 12 }, "P06", "dcd", "2026-11-27T10:00:00+05:30"),
];

const TEAM_ROWS = [
  [900012, "Advisor 12", 15, 1, 2, 4, { group: "promise", reason: "promise_mine_overdue", facts: { what: "send the fee breakup" }, status_bucket: "fu" }],
  [900019, "Advisor 19", 14, 2, 1, 3, { group: "promise", reason: "promise_theirs_due", facts: { what: "decide", due: "2026-12-02" }, status_bucket: "fu" }],
  [900015, "Advisor 15", 0, 0, 0, 8, null],
].map(([person_id, name, to_call, overdue_promises, buying_signals, called_today, top]) => ({ person_id, name, to_call, overdue_promises, buying_signals, connected_today: called_today, called_today, top }));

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
    // the peer reply summary is absent while it is switched off
    worked: { theme: "OBJ_C01", playbook: "Show the monthly plan beside the raise they are aiming for.", counts: { raised: 31, enrolled: 74 } },
  };
}

/** Answer the call-list functions (and personas); everything else goes to the dev stack. Ticks are remembered. */
async function mockCallList(page: Page, owner: number | null, pod: string | null = null): Promise<{ calls: { fn: string; args: Json }[] }> {
  const calls: { fn: string; args: Json }[] = [];
  const ticked = new Set<string>();
  await page.route(/\/rest\/v1\/rpc\/(call_list|call_list_team|lead_brief|call_list_mark|personas)$/, async (route: Route) => {
    const fn = /rpc\/(\w+)$/.exec(route.request().url())?.[1] ?? "";
    const args = (route.request().postDataJSON() ?? {}) as Json;
    calls.push({ fn, args });
    let body: unknown;
    if (fn === "personas") body = PERSONAS;
    else if (fn === "call_list") {
      // a manager's or leadership's drill-down shows another person's leads
      const own = args.p_pa == null ? owner : (args.p_pa as number);
      const rows = ROWS.filter((r) => !ticked.has(r.lead_id as string)).map((r, i) => ({ ...r, rank: i + 1, owner_person_id: own }));
      const all = !!args.p_all;
      body = { today: TODAY, cap: 12, total: rows.length, shown: all ? rows.length : Math.min(12, rows.length), called_today: 4 + ticked.size, next_refresh_at: null, rows: all ? rows : rows.slice(0, 12) };
    } else if (fn === "call_list_mark") {
      if (args.p_done) ticked.add(args.p_lead_id as string);
      else ticked.delete(args.p_lead_id as string);
      body = { ok: true, lead_id: args.p_lead_id, done: args.p_done, day: TODAY, called_today: 4 + ticked.size };
    } else if (fn === "lead_brief") body = brief(args.p_lead_id as string);
    else {
      body = { today: TODAY, pod: (args.p_pod as string | null) ?? pod, totals: { to_call: 29, overdue_promises: 3, buying_signals: 3, connected_today: 15, called_today: 15 }, rows: TEAM_ROWS };
    }
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
  });
  return { calls };
}

const card = (page: Page) => page.getByTestId("calls-today");
const leadRow = (page: Page, id: string) => card(page).locator(`tr[data-lead="${id}"]`);

let paId: number | null = null;
test.beforeAll(async () => {
  paId = (await rpcAs<{ person_id: number | null }>(USERS.pa, "me")).person_id;
});

async function openHome(page: Page) {
  expect(paId, "the seeded advisor has a person id").not.toBeNull();
  const mock = await mockCallList(page, paId);
  await signIn(page, USERS.pa);
  await expect(page.getByTestId("home-pa")).toBeVisible();
  await expect(page.getByTestId("calls-today-foot")).toBeVisible();
  await expect(card(page).locator("tr[data-lead]")).toHaveCount(12);
  await expect(page.locator(".sk")).toHaveCount(0, { timeout: 30_000 });
  return mock;
}

async function setLook(page: Page, look: "Dark" | "Bold") {
  await page.getByRole("radio", { name: look }).click();
  await expect(page.locator("html")).toHaveAttribute("data-finish", look.toLowerCase());
}

/** Text runs of the list's rows that take more than one line, and the rows' heights. */
async function lineCheck(page: Page): Promise<{ multi: string[]; heights: Record<string, number> }> {
  return page.evaluate(() => {
    const multi: string[] = [];
    const heights: Record<string, number> = {};
    for (const tr of Array.from(document.querySelectorAll<HTMLTableRowElement>('[data-testid="calls-today"] tr[data-lead]'))) {
      heights[tr.dataset.lead ?? "?"] = tr.getBoundingClientRect().height;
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
  // the rows with the longest texts are on screen and say what they should
  await expect(leadRow(page, LONGEST_REASON)).toContainText("The appraisal date they mentioned, 30 Nov, has passed");
  await expect(leadRow(page, LONGEST_REASON)).toContainText(LONG_NAME);
  await expect(leadRow(page, LONGEST_PERSONA)).toContainText("Discovery call done, no connected call in 14 days");
  await expect(leadRow(page, LONGEST_PERSONA)).toContainText("Tried 11:40 today");
  const { multi, heights } = await lineCheck(page);
  expect(Object.keys(heights), label).toHaveLength(12);
  expect(multi, label).toEqual([]);
  const hs = Object.values(heights);
  // the last row of each group has no bottom border, so allow a pixel and a half
  expect(Math.max(...hs) - Math.min(...hs), label).toBeLessThanOrEqual(1.5);
  const fits = await card(page).locator(".tw").evaluate((el) => el.scrollWidth <= el.clientWidth + 1);
  expect(fits, `${label}: the table fits its card`).toBe(true);
  expect(await clippedText(page), label).toEqual([]);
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

test("the list shows the five groups, the first 12, the rest behind 'Show 3 more', from one read", async ({ page }) => {
  const { calls } = await openHome(page);
  await expect(card(page).locator("tr.grp th")).toHaveText(["Promises", "Asked to be called", "Buying signals", "New leads", "Going cold"]);
  await expect(leadRow(page, "SYN-000301")).toContainText("Your promise is overdue: send the fee breakup");
  await expect(leadRow(page, "SYN-000302")).toContainText("They said they would decide by Wednesday, 2 Dec");
  await expect(page.getByTestId("calls-today-foot")).toContainText("12 of 15 shown, in order. Called today: 4.");
  await expect(page.getByTestId("stat-calls-today-value")).toHaveText("15");
  await expect(page.getByTestId("stat-calls-today")).toContainText("4 called so far");
  // one page load, one read; nothing re-reads on a timer
  await page.waitForTimeout(2000);
  expect(calls.filter((c) => c.fn === "call_list")).toHaveLength(1);
  await card(page).getByRole("button", { name: "Show 3 more" }).click();
  await expect(card(page).locator("tr[data-lead]")).toHaveCount(15);
  await expect(card(page).getByRole("button", { name: /more$/ })).toHaveCount(0);
});

test("the 'Calls to make today' figure leads to the list on Home", async ({ page }) => {
  await openHome(page);
  await page.getByTestId("stat-calls-today").click();
  await expect(page).toHaveURL(/\/#calls-today$/);
  await expect(page.locator("#calls-today")).toBeFocused();
});

for (const look of ["Dark", "Bold"] as const) {
  test(`one line per lead at 1357 and 1440 wide, longest texts, brief open and closed (${look})`, async ({ page }) => {
    await openHome(page);
    await setLook(page, look);
    for (const [w, h] of [
      [1357, 688],
      [1440, 900],
    ] as const) {
      await page.setViewportSize({ width: w, height: h });
      await page.waitForTimeout(150);
      await expectOneLine(page, `${look} ${w} closed`);
      await leadRow(page, LONGEST_REASON).locator("td.cl-w").click();
      await expect(page.getByTestId("brief-panel")).toContainText(`Before you call ${LONGEST_REASON}`);
      await page.waitForTimeout(150);
      await expectOneLine(page, `${look} ${w} open`);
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
  expect(before.rows).toBe(12);
  await expect(page.getByText("My persona mix")).toBeVisible();

  await leadRow(page, "SYN-000303").locator("td.cl-w").click();
  const panel = page.getByTestId("brief-panel");
  await expect(panel).toContainText("Before you call SYN-000303");
  await expect(panel.locator("dl > div > dt")).toHaveText(["Last call", "Open promise", "Their words", "Expect", "What worked"]);
  await expect(panel.locator("dl > div").nth(4)).toContainText("Show the monthly plan beside the raise they are aiming for.");
  await expect(panel.locator("dl > div").nth(4)).toContainText("31 of 74 enrolled leads like this one raised");
  await expect(page.getByText("My persona mix")).toHaveCount(0);
  await expect(leadRow(page, "SYN-000303")).toHaveClass(/\bon\b/);

  expect(await fixedBoxes(page)).toEqual(before);
  const p = (await panel.boundingBox())!;
  const l = (await card(page).boundingBox())!;
  expect(p.x).toBeGreaterThan(l.x + l.width - 1);
  await expect(panel.locator(".btn-p")).toHaveText(["Open lead"]);
});

test("'Next lead' moves down the list; Escape closes and returns focus to the row", async ({ page }) => {
  const { calls } = await openHome(page);
  await card(page).getByRole("button", { name: "Brief for lead SYN-000301" }).click();
  const panel = page.getByTestId("brief-panel");
  await expect(panel).toContainText("Before you call SYN-000301");
  await panel.getByRole("button", { name: "Next lead" }).click();
  await expect(panel).toContainText("Before you call SYN-000302");
  await panel.getByRole("button", { name: "Next lead" }).click();
  await expect(panel).toContainText("Before you call SYN-000303");
  expect(calls.filter((c) => c.fn === "lead_brief").map((c) => c.args.p_lead_id)).toEqual(["SYN-000301", "SYN-000302", "SYN-000303"]);
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  await expect(card(page).getByRole("button", { name: "Brief for lead SYN-000303" })).toBeFocused();
});

test("the list works from the keyboard", async ({ page }) => {
  await openHome(page);
  const first = card(page).getByRole("button", { name: "Brief for lead SYN-000301" });
  await first.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("brief-panel")).toContainText("Before you call SYN-000301");
  await expect(page.locator("#bf-h")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(first).toBeFocused();
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  await expect(card(page).getByRole("button", { name: "Mark lead SYN-000301 as called today" })).toBeFocused();
});

test("'Called' removes the row at once and counts it", async ({ page }) => {
  const { calls } = await openHome(page);
  await expect(card(page).getByRole("button", { name: /as called today/ })).toHaveCount(12);
  await card(page).getByRole("button", { name: "Mark lead SYN-000302 as called today" }).click();
  await expect(leadRow(page, "SYN-000302")).toHaveCount(0);
  await expect(page.getByTestId("calls-today-foot")).toContainText("Called today: 5.");
  await expect(page.getByTestId("calls-today-foot")).toContainText("Marked SYN-000302 as called.");
  expect(calls.find((c) => c.fn === "call_list_mark")?.args).toEqual({ p_lead_id: "SYN-000302", p_done: true });
  await expect(page.getByTestId("stat-calls-today-value")).toHaveText("14");
  await expect(card(page).locator("tr[data-lead]")).toHaveCount(12);
});

test("a manager sees one row per advisor and opens an advisor's list read only", async ({ page }) => {
  await mockCallList(page, null);
  await signIn(page, USERS.manager);
  await expect(page.getByTestId("home-manager")).toBeVisible();
  const table = page.getByTestId("calls-team-table");
  await expect(table.locator("tbody tr")).toHaveCount(3);
  await expect(table.locator("tbody tr").first()).toContainText("Your promise is overdue: send the fee breakup");
  await expect(table.locator("tbody tr").last()).toContainText("Nothing due today");
  await expect(page.getByTestId("calls-team-foot")).toContainText("Team: 29 to call today, 3 overdue promises, 15 called so far.");
  await expect(page.getByTestId("stat-calls-today-value")).toHaveText("29");

  await table.getByRole("link", { name: "Advisor 19" }).click();
  await expect(page).toHaveURL(/\?pa=900019$/);
  await expect(card(page).locator("tr[data-lead]")).toHaveCount(12);
  await expect(card(page).getByRole("heading", { level: 2 })).toHaveText("Advisor 19's calls to make today");
  await expect(card(page).getByRole("button", { name: /as called today/ })).toHaveCount(0);
  await leadRow(page, "SYN-000301").locator("td.cl-w").click();
  const panel = page.getByTestId("brief-panel");
  await expect(panel).toContainText("Before you call SYN-000301");
  await expect(panel.getByRole("button", { name: /as called today/ })).toHaveCount(0);
  await card(page).getByRole("link", { name: "All advisors" }).click();
  await expect(table.locator("tbody tr")).toHaveCount(3);
});

test("leadership picks a pod first, and opening a brief does not change the list", async ({ page }) => {
  const b = await rpcAs<{ by_pod: { pod: string | null }[] | null }>(USERS.leadership, "home_breakdown");
  const pod = (b.by_pod ?? []).map((r) => r.pod).find((p): p is string => !!p);
  expect(pod, "the seed has at least one pod").toBeTruthy();
  const { calls } = await mockCallList(page, null, pod!);
  await signIn(page, USERS.leadership);
  await expect(page.getByTestId("home-org")).toBeVisible();
  const team = page.getByTestId("calls-team");
  await expect(team.getByRole("heading", { name: "Choose a pod" })).toBeVisible();
  expect(calls.filter((c) => c.fn === "call_list_team")).toHaveLength(0);
  // the older count beside it carries its own name
  await expect(page.getByTestId("todays-work")).toContainText("Leads with something due");
  await expect(page.getByTestId("todays-work")).not.toContainText("Calls to make today");

  await team.getByRole("combobox", { name: "Pod" }).selectOption(pod!);
  const table = page.getByTestId("calls-team-table");
  await expect(table.locator("tbody tr")).toHaveCount(3);
  expect(calls.find((c) => c.fn === "call_list_team")?.args).toEqual({ p_pod: pod });
  await expect(table.locator("thead")).toContainText("To call in pod");
  await expect(page.getByTestId("calls-team-foot")).toContainText(`In ${pod}:`);

  await table.getByRole("link", { name: "Advisor 12" }).click();
  await expect(card(page).locator("tr[data-lead]")).toHaveCount(12);
  await page.setViewportSize({ width: 1357, height: 688 });
  await page.waitForTimeout(150);
  const before = (await card(page).boundingBox())!;
  await leadRow(page, "SYN-000301").locator("td.cl-w").click();
  await expect(page.getByTestId("brief-panel")).toContainText("Before you call SYN-000301");
  const after = (await card(page).boundingBox())!;
  expect([after.x, after.y, after.width]).toEqual([before.x, before.y, before.width]);
  await expect(card(page).getByRole("button", { name: /as called today/ })).toHaveCount(0);
});
