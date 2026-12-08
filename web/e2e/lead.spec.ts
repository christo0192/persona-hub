/**
 * The lead page against the dev stack, for the owning PA, the manager and leadership. What is
 * on screen is compared with what api.open_lead returns for the same user at that moment.
 * The promise test marks a promise and puts it back (e2e/db.ts), because the other builder's
 * tests count promises in the same database.
 */
import { expect, test, type Page } from "@playwright/test";
import { sql } from "./db";
import { clippedText, signIn } from "./helpers";
import { USERS, fmt, rpcAs } from "./stack";

interface Row {
  lead_id: string;
  owner_person_id: number | null;
  calls: number;
}
interface Promise_ {
  promise_key: string;
  state: string;
  mark: string | null;
}
interface Activity {
  source: string;
  source_id: string;
  occurred_at: string;
  kind?: string;
}
interface Dials {
  complete: boolean;
  listed: number;
  rows: { kind: "call" | "attempt" }[];
}
interface Lead {
  lead: { lead_id: string; lead_status: string | null; calls: number; owner_person_id: number | null; manager_person_id: number | null };
  persona: { persona_code: string | null; persona_suggested: string | null } | null;
  insight: { card: { story?: { stale: boolean } | null; situation?: string | null } } | null;
  items: { kind: string }[];
  skill_gaps: { agreement: string; gaps: unknown[] };
  not_enrolled: { state: string; assessment: unknown; advisor_factors: unknown[] } | null;
  exchanges: unknown[];
  promises: Promise_[];
  activity: { rows: Activity[]; next_cursor: string | null };
  dials?: Dials;
}
interface Me {
  person_id: number | null;
}

const list = (email: string, filters: object = {}, size = 50) =>
  rpcAs<{ rows: Row[] }>(email, "list_leads", { p_filters: filters, p_sort: "last_call", p_size: size }).then((r) => r.rows);

async function personaName(email: string, code: string | null): Promise<string | null> {
  if (!code || !/^P\d\d$/.test(code)) return null;
  const p = await rpcAs<{ personas: { pid: string; name: string }[] }>(email, "personas");
  return p.personas.find((x) => x.pid === code)?.name ?? null;
}

/** The page shows what open_lead returned for this user. */
async function expectLeadPage(page: Page, email: string, leadId: string): Promise<Lead> {
  const d = await rpcAs<Lead>(email, "open_lead", { p_lead_id: leadId });
  await page.goto(`/leads/${leadId}`);
  await expect(page.getByTestId("lead-page")).toBeVisible();
  await expect(page.getByRole("heading", { level: 1, name: `Lead ${leadId}` })).toBeVisible();
  await expect(page.getByTestId("lf-id")).toContainText(leadId);
  if (d.lead.lead_status) await expect(page.getByTestId("lf-status")).toContainText(d.lead.lead_status);
  await expect(page.getByTestId("lf-calls")).toContainText(fmt(d.lead.calls));
  await expect(page.getByTestId("promise")).toHaveCount(d.promises.length);
  // skill gaps have their own section, one entry per gap the server compared
  await expect(page.getByTestId("lead-items").locator("li")).toHaveCount(d.items.filter((i) => i.kind !== "gap").length);
  await expect(page.getByTestId("lead-gaps").getByTestId("gap")).toHaveCount(d.skill_gaps.gaps.length);
  await expect(page.getByTestId("lead-exchanges").locator("tbody tr")).toHaveCount(d.exchanges.length);
  // why the lead has not enrolled: nothing for an enrolled lead (null), else the section and the
  // advisor's side call by call
  if (d.not_enrolled) {
    await expect(page.getByTestId("not-enrolled")).toBeVisible();
    await expect(page.getByTestId("advisor-side").getByTestId("advisor-factor")).toHaveCount(d.not_enrolled.advisor_factors.length);
  } else {
    await expect(page.getByTestId("not-enrolled")).toHaveCount(0);
  }

  const card = d.insight?.card;
  if (card?.story) {
    await expect(page.getByTestId("story")).toBeVisible();
    await expect(page.getByText("AI summary of the calls. The quotes below are the evidence.")).toBeVisible();
    await expect(page.getByText("Not updated after the latest call")).toHaveCount(card.story.stale ? 1 : 0);
  } else if (card?.situation) {
    await expect(page.getByTestId("situation")).toContainText(card.situation);
  } else {
    await expect(page.getByTestId("story")).toHaveCount(0);
  }

  const code = d.persona?.persona_code ?? null;
  const shown = code === "PROV" ? (d.persona?.persona_suggested ?? null) : code;
  const name = await personaName(email, shown);
  if (name) {
    await expect(page.getByTestId("persona-name")).toHaveText(name);
    await expect(page.getByTestId("playbook")).toBeVisible();
    await expect(page.getByTestId("persona-panel").getByRole("link", { name: /Open full persona/ })).toHaveAttribute("href", `/personas/${shown}`);
  }
  if (code === "PROV") await expect(page.getByTestId("persona-panel")).toContainText("Provisional, best fit");

  await page.getByRole("tab", { name: "Activity" }).click();
  await expect(page).toHaveURL(/tab=activity/);
  if (d.activity.rows.length) {
    await expect(page.getByTestId("activity-row")).toHaveCount(d.activity.rows.length);
    for (const [i, r] of d.activity.rows.entries()) {
      await expect(page.getByTestId("activity-row").nth(i)).toHaveAttribute("data-id", r.source_id);
      await expect(page.getByTestId("activity-row").nth(i)).toContainText(r.source === "transcript" ? "From call analysis" : r.source === "salesforce" ? "From the CRM" : "From Persona Hub");
    }
  }
  await page.getByRole("tab", { name: "Overview" }).click();
  return d;
}

test.describe("lead page", () => {
  test("the owning PA sees the lead and can mark its promises", async ({ page }) => {
    const rows = await list(USERS.pa, { todo: "promise" }, 5);
    const leadId = (rows[0] ?? (await list(USERS.pa, {}, 1))[0])!.lead_id;
    await signIn(page, USERS.pa);
    await expect(page.getByTestId("home-pa")).toBeVisible();
    const d = await expectLeadPage(page, USERS.pa, leadId);
    await expect(page.getByTestId("lead-read-only")).toHaveCount(0);
    const open = d.promises.filter((p) => p.state === "open" && p.mark == null).length;
    await expect(page.getByRole("button", { name: "Mark as sent" })).toHaveCount(open);
  });

  test("the manager sees a team lead and can mark its promises", async ({ page }) => {
    const me = await rpcAs<Me>(USERS.manager, "me");
    const rows = await list(USERS.manager);
    const row = rows.find((r) => r.owner_person_id != null && r.owner_person_id !== me.person_id);
    test.skip(!row, "the seed gives this manager no team leads");
    await signIn(page, USERS.manager);
    await expect(page.getByTestId("home-manager")).toBeVisible();
    const d = await expectLeadPage(page, USERS.manager, row!.lead_id);
    expect(d.lead.manager_person_id).toBe(me.person_id);
    await expect(page.getByTestId("lead-read-only")).toHaveCount(0);
  });

  test("leadership sees any lead, read only", async ({ page }) => {
    const rows = await list(USERS.leadership, { todo: "promise" }, 5);
    const leadId = rows[0]!.lead_id;
    await signIn(page, USERS.leadership);
    await expect(page.getByTestId("home-org")).toBeVisible();
    await expectLeadPage(page, USERS.leadership, leadId);
    await expect(page.getByTestId("lead-read-only")).toBeVisible();
    await expect(page.getByRole("button", { name: "Mark as sent" })).toHaveCount(0);
  });

  test("a PA opening another PA's lead gets the plain not-found page", async ({ page }) => {
    const pa = await rpcAs<Me>(USERS.pa, "me");
    const other = (await list(USERS.leadership)).find((r) => r.owner_person_id != null && r.owner_person_id !== pa.person_id)!;
    await signIn(page, USERS.pa);
    await expect(page.getByTestId("home-pa")).toBeVisible();
    await page.goto(`/leads/${other.lead_id}`);
    await expect(page.getByTestId("lead-not-found")).toContainText("Lead not found");
    await page.goto("/leads/SYN-999999");
    await expect(page.getByTestId("lead-not-found")).toContainText("Lead not found");
  });

  test("marking a promise as sent, then putting it back", async ({ page }) => {
    let target: { lead: string; key: string } | null = null;
    for (const r of await list(USERS.pa, { todo: "promise" }, 10)) {
      const d = await rpcAs<Lead>(USERS.pa, "open_lead", { p_lead_id: r.lead_id });
      const p = d.promises.find((x) => x.state === "open" && x.mark == null);
      if (p) {
        target = { lead: r.lead_id, key: p.promise_key };
        break;
      }
    }
    test.skip(!target, "no open promise on the PA's leads");
    const { lead, key } = target!;
    try {
      await signIn(page, USERS.pa);
      await expect(page.getByTestId("home-pa")).toBeVisible();
      await page.goto(`/leads/${lead}`);
      const row = page.locator(`[data-testid="promise"][data-key="${key}"]`);
      await row.getByRole("button", { name: "Mark as sent" }).click();
      await expect(row).toContainText("Sent");
      await expect(row.getByTestId("promise-line")).toContainText("Marked as sent on");
      await expect(row.getByRole("button", { name: "Mark as sent" })).toHaveCount(0);
      await expect
        .poll(async () => (await rpcAs<Lead>(USERS.pa, "open_lead", { p_lead_id: lead })).promises.find((p) => p.promise_key === key)?.mark)
        .toBe("sent");
    } finally {
      sql("delete from private.promise_mark where lead_id = %s and promise_key = %s", [lead, key]);
    }
    const after = await rpcAs<Lead>(USERS.pa, "open_lead", { p_lead_id: lead });
    expect(after.promises.find((p) => p.promise_key === key)?.mark).toBeNull();
    await page.reload();
    await expect(page.locator(`[data-testid="promise"][data-key="${key}"]`).getByRole("button", { name: "Mark as sent" })).toBeVisible();
  });

  test("activity pages with Load more", async ({ page }) => {
    // The seed gives no lead more than one page (50) of activity, so the first page is cut to
    // two rows with a cursor after the second, in the format the database writes
    // (private.encode_cursor). "Load more" then fetches the rest from api.lead_activity.
    const row = (await list(USERS.pa)).find((r) => r.calls >= 2)!;
    const full = await rpcAs<Lead>(USERS.pa, "open_lead", { p_lead_id: row.lead_id });
    const all = full.activity.rows;
    expect(all.length).toBeGreaterThanOrEqual(3);
    const cut = all[1]!;
    const cursor = Buffer.from(JSON.stringify({ kind: "activity", lead: row.lead_id, t: cut.occurred_at, s: cut.source, i: cut.source_id })).toString("base64");
    await page.route("**/rest/v1/rpc/open_lead", async (route) => {
      const response = await route.fetch();
      const body = (await response.json()) as Lead;
      body.activity = { rows: body.activity.rows.slice(0, 2), next_cursor: cursor };
      await route.fulfill({ response, json: body });
    });

    await signIn(page, USERS.pa);
    await expect(page.getByTestId("home-pa")).toBeVisible();
    await page.goto(`/leads/${row.lead_id}?tab=activity`);
    await expect(page.getByTestId("activity-row")).toHaveCount(2);
    await expect(page.getByTestId("activity-count")).toHaveText("Showing 2 entries");
    const next = page.waitForRequest("**/rest/v1/rpc/lead_activity");
    await page.getByRole("button", { name: "Load more" }).click();
    expect((await next).postDataJSON()).toEqual({ p_lead_id: row.lead_id, p_cursor: cursor });
    await expect(page.getByTestId("activity-row")).toHaveCount(all.length);
    await expect(page.getByTestId("activity-count")).toHaveText(`Showing ${all.length} entries`);
    const ids = await page.getByTestId("activity-row").evaluateAll((els) => els.map((e) => e.getAttribute("data-id")));
    expect(ids).toEqual(all.map((r) => r.source_id));
    await expect(page.getByRole("button", { name: "Load more" })).toHaveCount(0);
  });
});

// Every dialled call (migration 20261212001900). The seed writes synthetic dials and marks them
// loaded, so the Overview lists every dial and the Activity tab has one entry per day dialled.
async function dialledLead(email: string, minRows = 21): Promise<{ id: string; d: Lead }> {
  for (const r of await list(email, {}, 50)) {
    const d = await rpcAs<Lead>(email, "open_lead", { p_lead_id: r.lead_id });
    if (d.dials?.complete && d.dials.rows.length >= minRows && d.dials.rows.some((x) => x.kind === "call")) return { id: r.lead_id, d };
  }
  throw new Error("the seed gives this user no lead with enough dials");
}

test.describe("every dialled call", () => {
  for (const width of [1280, 375]) {
    test(`the calls table and the day entries at ${width} px, in both looks, nothing cut`, async ({ page }) => {
      const { id, d } = await dialledLead(USERS.pa);
      await page.setViewportSize({ width, height: 900 });
      await signIn(page, USERS.pa);
      await expect(page.getByTestId("home-pa")).toBeVisible();
      await page.goto(`/leads/${id}`);
      const section = page.getByTestId("lead-calls");
      await expect(section.getByRole("heading", { name: "Calls dialled" })).toBeVisible();
      await expect(section.getByTestId("dial-row")).toHaveCount(Math.min(20, d.dials!.rows.length));
      await expect(section.getByTestId("calls-note")).toContainText("Times are IST.");
      for (const look of ["Dark", "Bold"]) {
        await page.getByRole("radio", { name: look }).click();
        await section.getByTestId("dials-more").click();
        await expect(section.getByTestId("dial-row")).toHaveCount(d.dials!.rows.length);
        expect(await clippedText(page)).toEqual([]);
        await section.getByTestId("dials-more").click();
      }
      if (width < 640) {
        // a dial that did not connect hides its empty Analysis line at phone width
        const attempt = section.locator('tr[data-kind="attempt"]').first();
        await expect(attempt.locator('td[data-l="Analysis"]')).toBeHidden();
      }
      await page.getByRole("tab", { name: "Activity" }).click();
      const days = d.activity.rows.filter((r) => r.kind === "attempts_day").length;
      expect(days).toBeGreaterThan(0);
      await expect(page.locator('[data-testid="activity-row"][data-kind="day"]')).toHaveCount(days);
      await expect(page.locator('[data-testid="activity-row"][data-kind="day"]').first()).toContainText("dialled");
      for (const look of ["Dark", "Bold"]) {
        await page.getByRole("radio", { name: look }).click();
        expect(await clippedText(page)).toEqual([]);
      }
    });
  }

  test("keyboard: Tab reaches Show all, Enter expands, focus stays", async ({ page }) => {
    const { id, d } = await dialledLead(USERS.pa);
    await signIn(page, USERS.pa);
    await expect(page.getByTestId("home-pa")).toBeVisible();
    await page.goto(`/leads/${id}`);
    const more = page.getByTestId("dials-more");
    await expect(more).toBeVisible();
    for (let i = 0; i < 200; i++) {
      if (await more.evaluate((el) => el === document.activeElement)) break;
      await page.keyboard.press("Tab");
    }
    await expect(more).toBeFocused();
    await expect(more).toHaveAttribute("aria-expanded", "false");
    await page.keyboard.press("Enter");
    await expect(more).toHaveAttribute("aria-expanded", "true");
    await expect(more).toBeFocused();
    await expect(page.getByTestId("dial-row")).toHaveCount(d.dials!.rows.length);
  });

  test("activity: Load more across day entries", async ({ page }) => {
    const { id, d } = await dialledLead(USERS.pa, 1);
    const all = d.activity.rows;
    const at = all.findIndex((r) => r.kind === "attempts_day");
    test.skip(all.length < 3 || at < 0, "no lead with day entries and a few other entries");
    const cut = all[Math.max(1, at)]!;
    const keep = all.indexOf(cut) + 1;
    const cursor = Buffer.from(JSON.stringify({ kind: "activity", lead: id, t: cut.occurred_at, s: cut.source, i: cut.source_id })).toString("base64");
    await page.route("**/rest/v1/rpc/open_lead", async (route) => {
      const response = await route.fetch();
      const body = (await response.json()) as Lead;
      body.activity = { rows: body.activity.rows.slice(0, keep), next_cursor: cursor };
      await route.fulfill({ response, json: body });
    });
    await signIn(page, USERS.pa);
    await expect(page.getByTestId("home-pa")).toBeVisible();
    await page.goto(`/leads/${id}?tab=activity`);
    await expect(page.getByTestId("activity-row")).toHaveCount(keep);
    await page.getByRole("button", { name: "Load more" }).click();
    await expect(page.getByTestId("activity-row")).toHaveCount(all.length);
    const ids = await page.getByTestId("activity-row").evaluateAll((els) => els.map((e) => e.getAttribute("data-id")));
    expect(ids).toEqual(all.map((r) => r.source_id));
  });
});
