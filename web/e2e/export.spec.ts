/**
 * "Export to Excel" against the dev stack: the downloaded workbooks are opened with Node's zlib
 * (e2e/xlsx.ts) and checked against what the API says, never against fixed counts. Leads: per
 * role, the file holds every matching lead in the table's order with the role's columns, and the
 * About sheet names the filter. A lead: every sheet, the objections as on the page, text that looks
 * like a formula kept as text. Cancel, the access log, and nothing clipped while an export runs.
 */
import { expect, test, type Download, type Page, type Route } from "@playwright/test";
import { worstLead } from "../src/test/leadFixtures";
import { clippedText, signIn } from "./helpers";
import { USERS, rpcAs } from "./stack";
import { readXlsxFile, sheetValues } from "./xlsx";

type Role = "pa" | "manager" | "leadership";

const LEAD_SHEETS = [
  "About this export",
  "Lead facts",
  "Story and summary",
  "Call summaries",
  "What they said",
  "Objections",
  "Questions",
  "Skill gaps",
  "Why not enrolled",
  "Advisor by call",
  "Promises",
  "Calls",
  "Activity",
];

const BASE_COLUMNS = [
  "Lead ID",
  "Formatted date",
  "Month",
  "Role",
  "Experience",
  "City",
  "Persona",
  "Persona note",
  "Lead status",
  "Status group",
  "Enrolled",
  "Prior customer",
  "Stage",
  "Promise due",
  "Follow-up date",
  "Last call (IST)",
  "Calls dialled",
  "Calls connected",
];
const COLUMNS: Record<Role, string[]> = {
  pa: BASE_COLUMNS,
  manager: [...BASE_COLUMNS, "PA"],
  leadership: [...BASE_COLUMNS, "PA", "Pod"],
};

const WORKING = { buckets: ["dcd", "fu", "int", "ni"] };
const WORKING_URL = "/leads?buckets=dcd&buckets=fu&buckets=int&buckets=ni&sort=last_call";

/** The status words while an export runs, and once it has saved its file. */
const RUNNING_OR_SAVED = /^(Starting the export|Exporting |Preparing the file|Building the file|Downloaded )/;

/**
 * Clicks the scope's export button and waits for the file. When the export ends without one, the
 * status line says why: the test fails at once with those words instead of waiting out the timeout.
 */
async function download(page: Page, scope: "leads" | "lead"): Promise<Download> {
  const status = page.getByTestId(`export-${scope}-status`);
  const saved = page.waitForEvent("download", { timeout: 60_000 });
  const failed = status
    .filter({ hasText: /\S/, hasNotText: RUNNING_OR_SAVED })
    .waitFor({ timeout: 60_000 })
    .then(async (): Promise<Download> => {
      throw new Error(`The ${scope} export ended without a file: "${await status.innerText()}"`);
    });
  // whichever of the two loses the race still settles later (a timeout, or the page closing):
  // mark both as handled so the loser never surfaces as an unhandled rejection in another test
  saved.catch(() => undefined);
  failed.catch(() => undefined);
  await exportButton(page, scope).click();
  return Promise.race([saved, failed]);
}

function exportButton(page: Page, scope: "leads" | "lead") {
  return page.getByTestId(scope === "leads" ? "export-leads" : "export-lead").getByRole("button", { name: "Export to Excel" });
}

/** Holds every call to an API function until released (the export stays in progress meanwhile). */
async function hold(page: Page, fn: string) {
  let release: () => void = () => undefined;
  const gate = new Promise<void>((r) => (release = r));
  await page.route(new RegExp(`/rest/v1/rpc/${fn}$`), async (route: Route) => {
    await gate;
    await route.continue().catch(() => undefined);
  });
  return release;
}

/**
 * The PA's lead served as the full invented lead (as lead-tabs.spec.ts does), except its first
 * activity page: that stays the server's own, because the export goes on to read the next pages
 * with its cursor, and the server refuses a cursor it did not issue.
 */
async function worstLeadFor(page: Page, edit?: (w: ReturnType<typeof worstLead>) => void) {
  await page.route(/\/rest\/v1\/rpc\/open_lead$/, async (route) => {
    const response = await route.fetch();
    const real = (await response.json()) as {
      lead: { lead_id: string; owner_person_id: number | null; manager_person_id: number | null };
      activity: ReturnType<typeof worstLead>["activity"];
    };
    const w = worstLead();
    edit?.(w);
    await route.fulfill({
      response,
      json: {
        ...w,
        activity: real.activity,
        lead: { ...w.lead, lead_id: real.lead.lead_id, owner_person_id: real.lead.owner_person_id, manager_person_id: real.lead.manager_person_id },
      },
    });
  });
}

async function firstLeadOf(role: Role): Promise<string> {
  const r = await rpcAs<{ rows: { lead_id: string }[] }>(USERS[role], "list_leads", { p_filters: {}, p_sort: "last_call", p_size: 1 });
  expect(r.rows.length, "the seed gives the person a lead").toBeGreaterThan(0);
  return r.rows[0]!.lead_id;
}

for (const role of ["pa", "manager", "leadership"] as const) {
  test(`${role}: the leads file holds every matching lead in the table's order, with the role's columns`, async ({ page }) => {
    test.setTimeout(120_000);
    const want = await rpcAs<{ total: number; rows: { lead_id: string }[] }>(USERS[role], "list_leads", { p_filters: WORKING, p_sort: "last_call", p_size: 10 });
    expect(want.total, "the seed gives the person working leads").toBeGreaterThan(0);
    await signIn(page, USERS[role], WORKING_URL);
    await expect(page.getByTestId("leads-table")).toBeVisible();
    const d = await download(page, "leads");
    expect(d.suggestedFilename()).toMatch(/^Persona Hub leads \d{4}-\d{2}-\d{2} \d{2}-\d{2} IST\.xlsx$/);
    await expect(page.getByTestId("export-leads-status")).toContainText("Downloaded");
    const book = readXlsxFile(await d.path());
    expect(book.sheets.map((s) => s.name)).toEqual(["About this export", "Leads"]);
    const leads = sheetValues(book.sheets[1]!, COLUMNS[role].length + 1);
    expect(leads[0]).toEqual([...COLUMNS[role], null]);
    expect(leads.length - 1).toBe(want.total);
    // the first rows are the list's first rows, in order
    expect(leads.slice(1, 1 + want.rows.length).map((r) => r[0])).toEqual(want.rows.map((r) => r.lead_id));
    const shown = await page.locator("[data-testid=leads-table] a[href^='/leads/']").allInnerTexts();
    expect(leads.slice(1, 1 + Math.min(5, shown.length)).map((r) => r[0])).toEqual(shown.slice(0, 5));
    const about = sheetValues(book.sheets[0]!, 2);
    expect(about).toContainEqual(["Filter", "Lead status: Discovery call done, Follow up, Interested, Not interested"]);
    expect(about).toContainEqual(["Sort", "Latest call first"]);
    expect(about).toContainEqual(["Leads in this file", want.total]);
    // dates are dates, never text: every formatted date in the file is a number cell
    const dates = [...book.sheets[1]!.rows.entries()].filter(([r]) => r > 1).flatMap(([, cells]) => (cells.get("B") ? [cells.get("B")!] : []));
    const listed = await rpcAs<{ rows: { entry_date: string | null }[] }>(USERS[role], "list_leads", { p_filters: WORKING, p_sort: "last_call", p_size: 100 });
    if (listed.rows.some((r) => r.entry_date)) expect(dates.length).toBeGreaterThan(0);
    for (const c of dates) expect(c.type).toBe("n");
  });
}

test("a lead: every sheet, each objection once with the page's result, formula-like text kept as text", async ({ page }) => {
  test.setTimeout(120_000);
  const leadId = await firstLeadOf("pa");
  await worstLeadFor(page, (w) => {
    const pain = w.items.find((i) => i.kind === "pain")!;
    pain.quote = "=1+1 is what the fee feels like";
    const question = w.items.find((i) => i.kind === "question" && i.quote)!;
    question.quote = "@everyone in my team asked the same";
  });
  await signIn(page, USERS.pa, `/leads/${leadId}?tab=objections`);
  await expect(page.getByTestId("objection-row").first()).toBeVisible();
  const pageResults = await page.locator("[data-testid=objection-row] td:first-child").allInnerTexts();
  const d = await download(page, "lead");
  expect(d.suggestedFilename()).toMatch(new RegExp(`^Persona Hub lead ${leadId.replace(/[^A-Za-z0-9]/g, "\\$&")} \\d{4}-\\d{2}-\\d{2}\\.xlsx$`));
  const book = readXlsxFile(await d.path());
  expect(book.sheets.map((s) => s.name)).toEqual(LEAD_SHEETS);
  expect(book.sheets[book.activeTab]!.name).toBe("Lead facts");
  const objections = sheetValues(book.sheets.find((s) => s.name === "Objections")!, 1).slice(1).map((r) => String(r[0]));
  expect(objections).toHaveLength(pageResults.length);
  objections.forEach((r, i) => expect(pageResults[i]).toContain(r));
  for (const text of ["=1+1 is what the fee feels like", "@everyone in my team asked the same"]) {
    const cell = book.sheets.flatMap((s) => [...s.rows.values()].flatMap((r) => [...r.values()])).find((c) => c.text === text);
    expect(cell, text).toBeTruthy();
    expect(cell!.type).toBe("inlineStr");
    expect(book.styles[cell!.style]!.quotePrefix).toBe(true);
  }
  const all = [...book.files.values()].join("\n");
  expect(all).not.toMatch(/<f[ >]|t="str"|sharedStrings|hyperlink|externalLink/);
});

test("Cancel stops the export: no download, and the status says so", async ({ page }) => {
  await signIn(page, USERS.pa, "/leads");
  await expect(page.getByTestId("leads-table")).toBeVisible();
  const release = await hold(page, "export_leads_page");
  let downloads = 0;
  page.on("download", () => (downloads += 1));
  await exportButton(page, "leads").click();
  const cancel = page.getByTestId("export-leads").getByRole("button", { name: "Cancel" });
  await expect(cancel).toBeFocused();
  await expect(page.getByLabel("Export progress")).toBeVisible();
  await cancel.click();
  await expect(page.getByTestId("export-leads-status")).toHaveText("Export cancelled. Nothing was downloaded.");
  await expect(exportButton(page, "leads")).toBeFocused();
  release();
  await page.waitForTimeout(500);
  expect(downloads).toBe(0);
});

test("each export writes one Exported row to the access log", async ({ page }) => {
  type Row = { id: number; filters: { kind?: string; export_id?: string; stage?: string } | null; lead_id: string | null };
  await signIn(page, USERS.pa, "/leads?todo=today");
  await expect(page.getByTestId("match-line")).not.toHaveText("");
  // the run this test starts, by the id its start returned (other tests export as the same person in parallel)
  const started = page.waitForResponse((r) => /\/rest\/v1\/rpc\/export_leads_start$/.test(r.url()) && r.request().method() === "POST");
  await download(page, "leads");
  const start = (await (await started).json()) as { ok: boolean; export_id?: string };
  expect(start.ok).toBe(true);
  expect(start.export_id).toBeTruthy();
  // exactly one start row for this export: its pages write none, and a closing row (it has a
  // stage) is written only when the run ends with a different count than it started with
  const log = await rpcAs<{ rows: Row[] }>(USERS.admin, "admin_access_log", { p_email: USERS.pa, p_action: "export" });
  const mine = log.rows.filter((r) => r.filters?.export_id === start.export_id && !r.filters?.stage);
  expect(mine).toHaveLength(1);
  expect(mine[0]!.filters?.kind).toBe("leads");
  expect(mine[0]!.lead_id).toBeNull();
  // and the admin page names it
  await page.getByTestId("profile").getByRole("button", { name: "Sign out" }).click();
  await signIn(page, USERS.admin, "/admin");
  await page.getByRole("tab", { name: "Access log" }).click();
  await page.getByLabel("Person's email").fill(USERS.pa);
  await page.getByLabel("Action").selectOption({ label: "Exported" });
  await page.getByRole("button", { name: "Apply" }).click();
  await expect(page.getByTestId("log-table").getByText("Exported").first()).toBeVisible();
});

for (const scope of ["leads", "lead"] as const) {
  test(`nothing is clipped while the ${scope} export runs, at every width, in both looks`, async ({ page }) => {
    test.setTimeout(180_000);
    const role: Role = scope === "leads" ? "leadership" : "pa";
    const path = scope === "leads" ? "/leads" : `/leads/${await firstLeadOf("pa")}`;
    await signIn(page, USERS[role], path);
    await expect(page.locator("main h1")).toBeVisible();
    await expect(page.locator(".sk")).toHaveCount(0, { timeout: 30_000 });
    // the leads export waits on its first page; the lead export on its start
    const release = await hold(page, scope === "leads" ? "export_leads_page" : "export_lead_start");
    await exportButton(page, scope).click();
    await expect(page.getByTestId(`export-${scope}`).getByRole("button", { name: "Cancel" })).toBeVisible();
    for (const look of ["Dark", "Bold"] as const) {
      await page.getByRole("radio", { name: look }).click();
      for (const width of [1024, 1280, 1357, 1440, 1920]) {
        await page.setViewportSize({ width, height: 900 });
        await page.waitForTimeout(150);
        expect(await clippedText(page), `${scope} ${look} ${width}`).toEqual([]);
      }
    }
    await page.getByTestId(`export-${scope}`).getByRole("button", { name: "Cancel" }).click();
    release();
  });
}

/** clippedText at the narrow widths, in both looks, for the state on screen now. */
async function noClipping(page: Page, what: string) {
  for (const look of ["Dark", "Bold"] as const) {
    await page.getByRole("radio", { name: look }).click();
    for (const width of [1024, 1357]) {
      await page.setViewportSize({ width, height: 900 });
      await page.waitForTimeout(150);
      expect(await clippedText(page), `${what} ${look} ${width}`).toEqual([]);
    }
  }
}

for (const scope of ["leads", "lead"] as const) {
  test(`nothing is clipped once the ${scope} export has finished, failed${scope === "leads" ? ", been refused at the cap or is unavailable" : ""}`, async ({ page }) => {
    test.setTimeout(180_000);
    const role: Role = scope === "leads" ? "leadership" : "pa";
    const path = scope === "leads" ? "/leads" : `/leads/${await firstLeadOf("pa")}`;
    const startFn = new RegExp(`/rest/v1/rpc/${scope === "leads" ? "export_leads_start" : "export_lead_start"}$`);
    await signIn(page, USERS[role], path);
    await expect(page.locator("main h1")).toBeVisible();
    await expect(page.locator(".sk")).toHaveCount(0, { timeout: 30_000 });
    const status = page.getByTestId(`export-${scope}-status`);

    // finished: "Downloaded Persona Hub ... .xlsx (N leads)" beside the button
    await download(page, scope);
    await expect(status).toContainText("Downloaded");
    await noClipping(page, `${scope} downloaded`);

    // failed: the error words and Try again
    await page.route(startFn, (route) => route.fulfill({ status: 500, contentType: "application/json", json: { code: "XX000", message: "synthetic failure" } }));
    await exportButton(page, scope).click();
    await expect(status).toContainText("This did not load.");
    await expect(page.getByTestId(`export-${scope}`).getByRole("button", { name: "Try again" })).toBeVisible();
    await noClipping(page, `${scope} error`);
    await page.unroute(startFn);

    if (scope === "leads") {
      // refused at the cap: the longest message
      await page.route(startFn, (route) =>
        route.fulfill({ status: 200, contentType: "application/json", json: { ok: false, reason: "too_many_rows", total: 112340, cap: 100000, today: "2026-12-10" } }),
      );
      await page.getByTestId("export-leads").getByRole("button", { name: "Try again" }).click();
      await expect(status).toContainText("An export holds at most 100,000.");
      await noClipping(page, "leads cap");
      await page.unroute(startFn);

      // unavailable: no lead status checked, the reason beside the button
      await page.getByRole("button", { name: /^Lead status/ }).click();
      await page.getByRole("button", { name: "Clear", exact: true }).click();
      await page.keyboard.press("Escape");
      const hint = page.getByTestId("export-leads-hint");
      await expect(hint).toHaveText("Check a lead status first");
      await expect(exportButton(page, "leads")).toHaveAttribute("aria-disabled", "true");
      await noClipping(page, "leads unavailable");
    }
  });
}
