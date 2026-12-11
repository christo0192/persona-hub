/**
 * Leads (with the working leads Home links to and the formatted-date filter), Search, Recent calls
 * and Personas against the dev stack, for a PA, a manager,
 * leadership and an admin. What is on screen (and what the screen asks the API for) is compared
 * with what the API returns for the same user at that moment, never with fixed numbers. Nothing
 * here writes.
 */
import { expect, test, type Page, type Request } from "@playwright/test";
import { signIn } from "./helpers";
import { USERS, fmt, rpcAs } from "./stack";

type Role = keyof typeof USERS;

interface LeadRow {
  lead_id: string;
  owner_person_id: number | null;
}
interface ListResult {
  rows: LeadRow[];
  next_cursor: string | null;
  total: number;
}
interface EntryMonthOption {
  code: "m0" | "m1" | "m2" | "m3_older" | "none";
  from: string | null;
  to: string | null;
  leads: number;
}
interface Options {
  total: number;
  default_buckets: string[];
  entry_months?: EntryMonthOption[];
  entry_dates?: { min: string | null; max: string | null };
  people_filters: "none" | "pa" | "pod_and_pa";
  pods: { pod: string; leads: number }[] | null;
  pas: { person_id: number; name: string | null; leads: number }[] | null;
}
interface Me {
  person_id: number | null;
}

const listAs = (role: Role, filters: object = {}, sort = "priority", cursor: string | null = null) =>
  rpcAs<ListResult>(USERS[role], "list_leads", { p_filters: filters, p_sort: sort, p_cursor: cursor, p_size: 50 });

const isList = (r: Request) => r.url().includes("/rpc/list_leads") && r.method() === "POST" && r.postDataJSON()?.p_size === 50;

async function open(page: Page, role: Role, path: string) {
  await signIn(page, USERS[role], path);
  await expect(page.getByTestId("profile")).toBeVisible();
}

/** Lead ids of the rows the virtual table has rendered, top first. */
async function shownIds(page: Page, testId = "leads-table"): Promise<string[]> {
  return page.getByTestId(testId).locator("tbody tr:not(.vpad) th").allTextContents();
}

/**
 * The rows on screen are the API's rows for the same user, filters and sort. The other builder's
 * tests change and restore promises in the same database, so a figure can move between the
 * screen's read and ours: on a mismatch the page is read again (reload) and compared once more.
 */
async function expectRowsMatch(page: Page, api: () => Promise<ListResult>) {
  let attempt = 0;
  await expect(async () => {
    if (attempt++) {
      await page.reload();
      await expect(page.getByTestId("profile")).toBeVisible();
    }
    const want = await api();
    await expect(page.getByTestId("match-line")).toHaveText(new RegExp(`(^|all )${fmt(want.total)} leads?( |$)`), { timeout: 5_000 });
    const ids = await shownIds(page);
    expect(ids.length).toBeGreaterThan(0);
    expect(ids).toEqual(want.rows.slice(0, ids.length).map((r) => r.lead_id));
  }).toPass({ timeout: 45_000 });
}

test.describe("Leads", () => {
  test("a PA: filters change the request and the rows match the API; no people filters", async ({ page }) => {
    const first = page.waitForRequest(isList);
    await open(page, "pa", "/leads?stages=going_quiet");
    expect((await first).postDataJSON().p_filters).toEqual({ stages: ["going_quiet"] });
    await expectRowsMatch(page, () => listAs("pa", { stages: ["going_quiet"] }));
    await expect(page.getByLabel("PA", { exact: true })).toHaveCount(0);
    await expect(page.getByLabel("Pod", { exact: true })).toHaveCount(0);

    const next = page.waitForRequest(isList);
    await page.getByLabel("Stage", { exact: true }).selectOption("overdue");
    expect((await next).postDataJSON().p_filters).toEqual({ stages: ["overdue"] });
    await expect(page).toHaveURL(/stages=overdue/);
    await expectRowsMatch(page, () => listAs("pa", { stages: ["overdue"] }));

    const sorted = page.waitForRequest(isList);
    await page.getByRole("button", { name: "Lead ID" }).click();
    expect((await sorted).postDataJSON().p_sort).toBe("lead_id");
    await expectRowsMatch(page, () => listAs("pa", { stages: ["overdue"] }, "lead_id"));

    await page.getByRole("button", { name: "Clear filters" }).click();
    await expect(page).toHaveURL(/\/leads\?sort=lead_id$/);
    await expectRowsMatch(page, () => listAs("pa", {}, "lead_id"));
  });

  test("the Lead status panel: whole buckets, then exact statuses", async ({ page }) => {
    await open(page, "pa", "/leads");
    await expect(page.getByTestId("leads-table")).toBeVisible();
    await page.getByRole("button", { name: /^Lead status/ }).click();
    const panel = page.getByRole("group", { name: "Lead status" });
    const req = page.waitForRequest(isList);
    const other = panel.getByRole("checkbox", { name: /^Other statuses/ });
    await other.click();
    await expect(other).not.toBeChecked();
    const filters = (await req).postDataJSON().p_filters;
    expect(filters).toEqual({ buckets: ["dcd", "fu", "int", "ni"] });
    await expectRowsMatch(page, () => listAs("pa", filters));
  });

  test("a manager gets one PA dropdown with the team's PAs", async ({ page }) => {
    const opts = await rpcAs<Options>(USERS.manager, "lead_filter_options");
    await open(page, "manager", "/leads");
    await expect(page.getByTestId("leads-table")).toBeVisible();
    await expect(page.getByLabel("Pod", { exact: true })).toHaveCount(0);
    const pa = page.getByLabel("PA", { exact: true });
    await expect(pa.locator("option")).toHaveCount((opts.pas?.length ?? 0) + 1);
    const chosen = opts.pas?.[0];
    expect(chosen).toBeTruthy();
    const req = page.waitForRequest(isList);
    await pa.selectOption(String(chosen!.person_id));
    expect((await req).postDataJSON().p_filters).toEqual({ pa: chosen!.person_id });
    await expectRowsMatch(page, () => listAs("manager", { pa: chosen!.person_id }));
  });

  for (const role of ["leadership", "admin"] as const) {
    test(`${role}: Pod and PA dropdowns; a pod narrows the PA list`, async ({ page }) => {
      const all = await rpcAs<Options>(USERS[role], "lead_filter_options");
      const pod = all.pods?.[1]?.pod ?? all.pods?.[0]?.pod;
      expect(pod).toBeTruthy();
      const narrowed = await rpcAs<Options>(USERS[role], "lead_filter_options", { p_pod: pod });
      await open(page, role, "/leads");
      await expect(page.getByTestId("leads-table")).toBeVisible();
      await expect(page.getByLabel("Pod", { exact: true }).locator("option")).toHaveCount((all.pods?.length ?? 0) + 1);
      await expect(page.getByLabel("PA", { exact: true }).locator("option")).toHaveCount((all.pas?.length ?? 0) + 1);

      // a PA outside the pod is dropped once the pod is chosen
      const outside = all.pas?.find((p) => !narrowed.pas?.some((n) => n.person_id === p.person_id));
      if (outside) await page.getByLabel("PA", { exact: true }).selectOption(String(outside.person_id));
      await page.getByLabel("Pod", { exact: true }).selectOption(pod!);
      await expect(page.getByLabel("PA", { exact: true }).locator("option")).toHaveCount((narrowed.pas?.length ?? 0) + 1);
      await expect(page).toHaveURL(new RegExp(`pod=${encodeURIComponent(pod!).replace(/%20/g, "(%20|\\+)")}`));
      await expect(page).not.toHaveURL(/[?&]pa=/);
      await expectRowsMatch(page, () => listAs(role, { pod }));
    });
  }

  test("keyset Load more appends the next page without duplicates", async ({ page }) => {
    const pages: ListResult[] = [];
    page.on("response", async (r) => {
      if (r.url().includes("/rpc/list_leads") && isList(r.request())) pages.push((await r.json()) as ListResult);
    });
    await open(page, "leadership", "/leads");
    await expect.poll(() => pages.length).toBe(1);
    const first = pages[0]!;
    expect(first.next_cursor).toBeTruthy();
    await expect(page.getByTestId("leads-card").locator(".tfoot")).toContainText(`Showing 50 of ${fmt(first.total)} leads`);
    const req = page.waitForRequest(isList);
    await page.getByRole("button", { name: "Load more" }).click();
    expect((await req).postDataJSON().p_cursor).toBe(first.next_cursor);
    await expect(page.getByTestId("leads-card").locator(".tfoot")).toContainText(`Showing ${fmt(Math.min(100, first.total))} of ${fmt(first.total)} leads`);
    await expect.poll(() => pages.length).toBe(2);
    const ids = pages.flatMap((p) => p.rows.map((r) => r.lead_id));
    expect(ids).toHaveLength(Math.min(100, first.total));
    expect(new Set(ids).size).toBe(ids.length);
    // the second page is what the API returns for that cursor
    await expect(async () => {
      const api = await listAs("leadership", {}, "priority", first.next_cursor);
      expect(pages[1]!.rows.map((r) => r.lead_id)).toEqual(api.rows.map((r) => r.lead_id));
    }).toPass({ timeout: 20_000 });
  });
});

// The working statuses: Discovery call done, Follow up, Interested and Not interested (web
// lib/leadsLink.ts WORKING_BUCKETS, the API's default_buckets). Home's "My leads" / "Team leads"
// figures and the "Working leads" columns open Leads with these four checked.
const WORKING = ["dcd", "fu", "int", "ni"];
const WORKING_URL = /\/leads\?buckets=dcd&buckets=fu&buckets=int&buckets=ni(&|$)/;

test.describe("Working leads from Home", () => {
  test("the web's working statuses are the API's default buckets", async () => {
    for (const role of ["pa", "manager", "leadership", "admin"] as const) {
      expect((await rpcAs<Options>(USERS[role], "lead_filter_options")).default_buckets, role).toEqual(WORKING);
    }
  });

  for (const role of ["pa", "manager"] as const) {
    test(`${role}: the Home tile opens Leads with the four working statuses, and the count matches`, async ({ page }) => {
      await open(page, role, "/");
      const tile = page.getByTestId("stat-my-leads");
      await expect(tile).toBeVisible();
      const req = page.waitForRequest(isList);
      await tile.click();
      await expect(page).toHaveURL(WORKING_URL);
      expect((await req).postDataJSON().p_filters).toEqual({ buckets: WORKING });
      await expect(page.getByRole("button", { name: /^Lead status:/ })).toHaveText("Lead status: Working statuses");
      await expect(async () => {
        const counts = await rpcAs<{ my_leads: number }>(USERS[role], "home_counts");
        const api = await listAs(role, { buckets: WORKING });
        expect(api.total).toBe(counts.my_leads);
      }).toPass({ timeout: 20_000 });
      await expectRowsMatch(page, () => listAs(role, { buckets: WORKING }));
    });
  }

  for (const [role, table] of [
    ["manager", "owners-table"],
    ["leadership", "pods-table"],
  ] as const) {
    test(`${role}: a "Working leads" number opens Leads with the four statuses and that many leads`, async ({ page }) => {
      await open(page, role, "/");
      const t = page.getByTestId(table);
      await expect(t.locator("thead")).toContainText("Working leads");
      await expect(t.locator("thead")).not.toContainText("My leads");
      const link = t.getByRole("link", { name: /working leads/ }).first();
      const n = Number((await link.textContent())?.replace(/,/g, ""));
      expect(n).toBeGreaterThan(0);
      await link.click();
      await expect(page).toHaveURL(WORKING_URL);
      await expect(page.getByTestId("match-line")).toHaveText(new RegExp(`^${fmt(n)} leads? match`), { timeout: 20_000 });
    });
  }

  test('leadership: a pod\'s "DCD" number opens Leads with that pod and Discovery call done, and that many leads', async ({ page }) => {
    // the pod and its figure come from the API for the same user, never fixed values
    const b = await rpcAs<{ by_pod: { pod: string | null; dcd?: number }[] | null }>(USERS.leadership, "home_breakdown");
    const row = (b.by_pod ?? []).find((r): r is { pod: string; dcd: number } => !!r.pod && (r.dcd ?? 0) > 0);
    expect(row, "the seed gives some pod leads in Discovery call done").toBeTruthy();
    const pod = row!.pod;
    const esc = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    await open(page, "leadership", "/");
    const t = page.getByTestId("pods-table");
    await expect(t.getByRole("columnheader", { name: "Discovery call done" })).toHaveText("DCD");
    const heads = await t.locator("thead th").allTextContents();
    expect(heads.indexOf("DCD")).toBe(heads.indexOf("Ready to enrol") - 1);
    const link = t.getByRole("link", { name: new RegExp(`^[\\d,]+ leads in Discovery call done in ${esc(pod)}$`) });
    const n = Number((await link.textContent())?.replace(/,/g, ""));
    expect(n).toBeGreaterThan(0);
    const req = page.waitForRequest(isList);
    await link.click();
    await expect(page).toHaveURL(new RegExp(`/leads\\?${esc(new URLSearchParams({ buckets: "dcd", pod }).toString())}(&|$)`));
    expect((await req).postDataJSON().p_filters).toEqual({ buckets: ["dcd"], pod });
    await expect(page.getByRole("button", { name: /^Lead status:/ })).toHaveText("Lead status: Discovery call done");
    await expect(page.getByTestId("match-line")).toHaveText(new RegExp(`^${fmt(n)} leads? match`), { timeout: 20_000 });
    await expect(async () => {
      expect((await listAs("leadership", { buckets: ["dcd"], pod })).total).toBe(n);
    }).toPass({ timeout: 20_000 });
  });

  test("an old /my-leads link opens Leads with its filters kept, and Back does not bounce", async ({ page }) => {
    await open(page, "pa", "/");
    await expect(page.getByTestId("home-pa")).toBeVisible();
    const req = page.waitForRequest(isList);
    await page.goto("/my-leads?buckets=ni&sort=last_call");
    await expect(page).toHaveURL(/\/leads\?buckets=ni&sort=last_call$/);
    expect((await req).postDataJSON()).toMatchObject({ p_filters: { buckets: ["ni"] }, p_sort: "last_call" });
    await expect(page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "My leads" })).toHaveCount(0);
    await page.goBack();
    await expect(page).not.toHaveURL(/\/(my-)?leads/);
  });
});

test.describe("Formatted date", () => {
  const monthLabel = (o: EntryMonthOption) => {
    const name = { m0: "M0", m1: "M-1", m2: "M-2", m3_older: "M-3 and older", none: "No formatted date" }[o.code];
    if (!o.from || o.code === "m3_older" || o.code === "none") return name;
    const d = new Date(`${o.from}T12:00:00Z`);
    return `${name}, ${d.toLocaleString("en-GB", { month: "long", timeZone: "UTC" })} ${d.getUTCFullYear()}`;
  };
  const leadsWord = (n: number) => `${fmt(n)} ${n === 1 ? "lead" : "leads"}`;

  test("the options' counts are the list's totals, and the five buckets add up to every lead", async () => {
    for (const role of ["pa", "leadership"] as const) {
      await expect(async () => {
        const opts = await rpcAs<Options>(USERS[role], "lead_filter_options");
        expect(opts.entry_months?.map((o) => o.code)).toEqual(["m0", "m1", "m2", "m3_older", "none"]);
        let sum = 0;
        for (const o of opts.entry_months ?? []) {
          expect((await listAs(role, { entry_month: o.code })).total, `${role} ${o.code}`).toBe(o.leads);
          sum += o.leads;
        }
        expect(sum).toBe(opts.total);
      }).toPass({ timeout: 30_000 });
    }
  });

  test("leadership: choose M-1; the address, the request and the match line follow; Clear filters removes it", async ({ page }) => {
    const opts = await rpcAs<Options>(USERS.leadership, "lead_filter_options");
    const m1 = opts.entry_months?.find((o) => o.code === "m1");
    expect(m1, "the seed spreads leads over M0 to M-4").toBeTruthy();
    expect(m1!.leads).toBeGreaterThan(0);
    await open(page, "leadership", "/leads");
    await expect(page.getByTestId("leads-table")).toBeVisible();
    const button = page.getByRole("button", { name: /^Formatted date:/ });
    await expect(button).toHaveText("Formatted date: All");
    await button.click();
    const group = page.getByRole("group", { name: "Formatted date" });
    for (const o of opts.entry_months ?? []) {
      const radio = group.getByRole("radio", { name: `${monthLabel(o)}, ${leadsWord(o.leads)}` });
      await expect(radio).toHaveCount(o.code === "none" && o.leads === 0 ? 0 : 1);
    }
    const req = page.waitForRequest(isList);
    await group.getByRole("radio", { name: new RegExp(`^${monthLabel(m1!)},`) }).check();
    expect((await req).postDataJSON().p_filters).toEqual({ entry_month: "m1" });
    await expect(page).toHaveURL(/[?&]entry_month=m1(&|$)/);
    await expect(button).toHaveText(`Formatted date: ${monthLabel(m1!)}`);
    await expectRowsMatch(page, () => listAs("leadership", { entry_month: "m1" }));

    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "Clear filters" }).click();
    await expect(page).not.toHaveURL(/entry_/);
    await expect(button).toHaveText("Formatted date: All");
  });

  test("a PA: a custom range applies on Apply and equals that month", async ({ page }) => {
    const opts = await rpcAs<Options>(USERS.pa, "lead_filter_options");
    const m1 = opts.entry_months?.find((o) => o.code === "m1");
    expect(m1?.from && m1.to).toBeTruthy();
    await open(page, "pa", "/leads");
    await expect(page.getByTestId("leads-table")).toBeVisible();
    await page.getByRole("button", { name: /^Formatted date:/ }).click();
    const group = page.getByRole("group", { name: "Formatted date" });
    await group.getByRole("radio", { name: "Custom range" }).check();
    let sent = 0;
    page.on("request", (r) => {
      if (isList(r)) sent++;
    });
    await group.getByLabel("From", { exact: true }).fill(m1!.from!);
    await group.getByLabel("To", { exact: true }).fill(m1!.to!);
    expect(sent, "typing a date sends nothing").toBe(0);
    const req = page.waitForRequest(isList);
    await group.getByRole("button", { name: "Apply" }).click();
    expect((await req).postDataJSON().p_filters).toEqual({ entry_from: m1!.from, entry_to: m1!.to });
    await expect(page).toHaveURL(new RegExp(`entry_from=${m1!.from}&entry_to=${m1!.to}`));
    if (m1!.leads > 0) await expectRowsMatch(page, () => listAs("pa", { entry_from: m1!.from, entry_to: m1!.to }));
    else await expect(page.getByTestId("match-line")).toHaveText(/^0 leads match/);
    expect((await listAs("pa", { entry_from: m1!.from, entry_to: m1!.to })).total).toBe((await listAs("pa", { entry_month: "m1" })).total);

    // From after To: an announced message, and nothing is sent
    await group.getByLabel("From", { exact: true }).fill(m1!.to!);
    await group.getByLabel("To", { exact: true }).fill(m1!.from!);
    const before = sent;
    await group.getByRole("button", { name: "Apply" }).click();
    await expect(group.getByRole("alert")).toHaveText("From must be on or before To");
    expect(sent).toBe(before);
  });

  test("works by keyboard only: Tab, arrows, Escape", async ({ page }) => {
    await open(page, "pa", "/leads");
    await expect(page.getByTestId("leads-table")).toBeVisible();
    const button = page.getByRole("button", { name: /^Formatted date:/ });
    await button.focus();
    await page.keyboard.press("Enter");
    await expect(button).toHaveAttribute("aria-expanded", "true");
    await page.keyboard.press("Tab");
    await expect(page.getByRole("radio", { name: "All dates" })).toBeFocused();
    // arrowing through the months reads the list once, for the month the arrows stop on
    const filters: unknown[] = [];
    page.on("request", (r) => {
      if (isList(r)) filters.push(r.postDataJSON().p_filters);
    });
    const req = page.waitForRequest(isList);
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("ArrowDown");
    expect((await req).postDataJSON().p_filters).toEqual({ entry_month: "m1" });
    await expect(page).toHaveURL(/entry_month=m1/);
    await expect(page.getByRole("radio", { name: /^M-1,/ })).toBeChecked();
    expect(filters, "the month passed over is never applied").not.toContainEqual({ entry_month: "m0" });
    await page.keyboard.press("Escape");
    await expect(button).toHaveAttribute("aria-expanded", "false");
    await expect(button).toBeFocused();
  });

  test("the column shows each row's formatted date and the header sorts newest first", async ({ page }) => {
    await open(page, "leadership", "/leads");
    const table = page.getByTestId("leads-table");
    await expect(table).toBeVisible();
    await expect(table.locator("thead")).toContainText("Formatted date");
    const req = page.waitForRequest(isList);
    await table.getByRole("button", { name: /Formatted date/ }).click();
    expect((await req).postDataJSON().p_sort).toBe("entry_date");
    await expect(page).toHaveURL(/sort=entry_date/);
    await expectRowsMatch(page, () => listAs("leadership", {}, "entry_date"));
  });
});

test.describe("Search", () => {
  test("a PA finds their own lead by id and sees words that matched", async ({ page }) => {
    const own = (await listAs("pa")).rows[0]!.lead_id;
    await open(page, "pa", `/search?q=${own}`);
    const table = page.getByTestId("search-table");
    await expect(table.locator("tbody th").first()).toHaveText(own);
    await expect(table).toContainText("Lead ID");

    const api = await rpcAs<{ rows: { lead_id: string }[] }>(USERS.pa, "search_leads", { p_q: "synthetic" });
    await page.goto("/search?q=synthetic");
    if (api.rows.length) {
      await expect(page.getByTestId("search-table").locator("tbody th").first()).toHaveText(api.rows[0]!.lead_id);
      await expect(page.getByTestId("search-table").locator("tbody tr")).toHaveCount(api.rows.length);
    } else {
      await expect(page.getByRole("heading", { name: 'No leads match "synthetic"' })).toBeVisible();
    }
  });

  test("a query under 2 characters is not sent", async ({ page }) => {
    let searched = false;
    page.on("request", (r) => {
      if (r.url().includes("/rpc/search_leads")) searched = true;
    });
    await open(page, "pa", "/search?q=x");
    await expect(page.getByRole("heading", { name: "Type at least 2 characters" })).toBeVisible();
    expect(searched).toBe(false);
  });

  test("a PA cannot see another PA's lead by its id: search finds nothing, the link shows not found", async ({ page }) => {
    const me = await rpcAs<Me>(USERS.pa, "me");
    const others = await listAs("leadership");
    const other = others.rows.find((r) => r.owner_person_id != null && r.owner_person_id !== me.person_id);
    expect(other).toBeTruthy();
    const api = await rpcAs<{ rows: unknown[] }>(USERS.pa, "search_leads", { p_q: other!.lead_id });
    expect(api.rows).toHaveLength(0);
    await open(page, "pa", `/search?q=${other!.lead_id}`);
    await expect(page.getByRole("heading", { name: `No leads match "${other!.lead_id}"` })).toBeVisible();
    await page.goto(`/leads/${other!.lead_id}`);
    await expect(page.getByText(/not found/i).first()).toBeVisible();
    await expect(page.getByTestId("route-error")).toHaveCount(0);
    await expect(page.locator("main")).not.toContainText(/not_found|P0002|42501|stack/);
  });
});

interface CallRow {
  call_id: string;
  lead_id: string;
  call_no: number | null;
  analysis_state: string;
  delayed: boolean;
}

const LABEL: Record<string, string> = {
  logged: "Waiting for the transcript",
  waiting_transcript: "Waiting for the transcript",
  analysing: "Analysing",
  ready: "Analysed",
  no_transcript: "No transcript for this call",
  failed: "Could not analyse this call",
  not_eligible: "Not analysed",
};
const labelOf = (r: CallRow) => (r.delayed && r.analysis_state !== "ready" ? "Analysis delayed" : LABEL[r.analysis_state]);

test.describe("Recent calls", () => {
  for (const role of ["pa", "manager", "leadership", "admin"] as const) {
    test(`${role}: each call shows its state, and the panel opens`, async ({ page }) => {
      const api = await rpcAs<{ rows: CallRow[]; next_cursor: string | null }>(USERS[role], "recent_calls");
      await open(page, role, "/calls");
      const rows = page.getByTestId("calls-table").locator("tbody tr");
      await expect(rows).toHaveCount(api.rows.length);
      for (const [i, r] of api.rows.slice(0, 15).entries()) {
        await expect(rows.nth(i)).toContainText(r.lead_id);
        await expect(rows.nth(i).locator(".st")).toHaveText(labelOf(r)!);
      }
      if (role === "pa") await expect(page.getByTestId("calls-table").locator("thead")).not.toContainText("PA");
      if (api.next_cursor) await expect(page.getByRole("button", { name: "Load more" })).toBeVisible();

      const first = api.rows[0];
      if (!first) return;
      await rows.first().locator("th a").click();
      await expect(page).toHaveURL(new RegExp(`/calls/${first.call_id}$`));
      const panel = page.getByTestId("call-panel");
      await expect(panel.getByRole("heading", { level: 2 })).toHaveText(
        first.call_no != null ? `Call ${first.call_no} on ${first.lead_id}` : `Call on ${first.lead_id}`,
      );
      await expect(panel.getByTestId("call-state")).toContainText(labelOf(first)!);
      await panel.getByRole("link", { name: "Close the call panel" }).click();
      await expect(page).toHaveURL(/\/calls$/);
      await expect(panel).toHaveCount(0);
    });
  }

  test("a call outside the PA's scope shows not found in the panel", async ({ page }) => {
    const me = await rpcAs<Me>(USERS.pa, "me");
    const all = await rpcAs<{ rows: (CallRow & { pa_person_id: number | null })[] }>(USERS.leadership, "recent_calls");
    const other = all.rows.find((r) => r.pa_person_id !== me.person_id);
    expect(other).toBeTruthy();
    await open(page, "pa", `/calls/${other!.call_id}`);
    await expect(page.getByTestId("call-panel")).toContainText("Call not found");
  });
});

interface Personas {
  personas: { pid: string; name: string; in_scope: { placed: number; provisional: number } }[];
  groups: { code: string; leads: number }[];
}
interface PersonaPage {
  persona: { pid: string; name: string; mix_up_with: string | null };
  approaches: { gate_passed: boolean; leads: number }[];
  snippets: unknown[];
  in_scope: { placed: number; provisional: number };
}

test.describe("Personas", () => {
  for (const role of ["pa", "manager", "leadership", "admin"] as const) {
    test(`${role}: the list and a persona page match the API`, async ({ page }) => {
      const list = await rpcAs<Personas>(USERS[role], "personas");
      await open(page, role, "/personas");
      const table = page.getByTestId("personas-table");
      await expect(table.locator("tbody tr")).toHaveCount(list.personas.length);
      const placed = list.personas.reduce((a, p) => a + p.in_scope.placed, 0);
      await expect(page.getByTestId("personas-summary")).toContainText(fmt(placed));
      for (const p of list.personas) {
        const row = table.locator("tbody tr", { has: page.locator("th", { hasText: p.pid }) });
        await expect(row).toContainText(p.name);
        await expect(row.locator("td").nth(1)).toContainText(fmt(p.in_scope.placed));
        await expect(row.locator("td").nth(2)).toHaveText(fmt(p.in_scope.provisional));
      }

      const pid = list.personas[2]?.pid ?? list.personas[0]!.pid;
      const one = await rpcAs<PersonaPage>(USERS[role], "persona_page", { p_pid: pid });
      await table.locator("tbody tr", { has: page.locator("th", { hasText: pid }) }).getByRole("link").click();
      await expect(page).toHaveURL(new RegExp(`/personas/${pid}$`));
      await expect(page.getByRole("heading", { level: 1 })).toHaveText(one.persona.name);
      await expect(page.getByTestId("stat-placed-value")).toHaveText(fmt(one.in_scope.placed));
      await expect(page.getByTestId("stat-provisional-value")).toHaveText(fmt(one.in_scope.provisional));
      await expect(page.getByTestId("snippets").locator(":scope > li")).toHaveCount(one.snippets.length);

      await page.getByRole("tab", { name: "Objections and replies" }).click();
      await expect(page.getByTestId("approach")).toHaveCount(one.approaches.length);
      const thin = one.approaches.filter((a) => !a.gate_passed).length;
      await expect(page.getByText(/^Not enough evidence yet \(n = /)).toHaveCount(thin);
      await expect(page.getByText(/^Linked to more enrolment/)).toHaveCount(one.approaches.length - thin);

      await page.getByRole("tab", { name: "How to spot" }).click();
      if (one.persona.mix_up_with) {
        await expect(page.getByTestId("persona-spot").getByRole("link", { name: new RegExp(`^${one.persona.mix_up_with}`) })).toBeVisible();
      }
    });
  }

  test("an unknown persona shows not found", async ({ page }) => {
    await open(page, "pa", "/personas/P99");
    await expect(page.getByTestId("persona-not-found")).toContainText("Persona not found");
  });
});
