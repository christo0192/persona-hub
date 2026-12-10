/**
 * Admin and Ops against the dev stack. Leadership sees only its sections, admins see all;
 * PAs and managers are refused in the shell. Figures are compared with what the API returns
 * for the same user. Tests that write clean up after themselves (leadership access through the
 * API; the program fact, which stays retired "for the record", through e2e/db.ts).
 */
import { expect, test, type Page } from "@playwright/test";
import { sql } from "./db";
import { clippedText, signIn } from "./helpers";
import { USERS, fmt, rpcAs } from "./stack";

const tabNames = (page: Page) => page.getByRole("tablist", { name: "Admin sections" }).getByRole("tab").allTextContents();

test.describe("Admin", () => {
  test("leadership sees only leadership access, program facts, playbook snippets and the access log", async ({ page }) => {
    const allow = await rpcAs<unknown[]>(USERS.leadership, "admin_list_leadership");
    await signIn(page, USERS.leadership, "/admin");
    await expect(page.getByTestId("admin-page")).toBeVisible();
    expect(await tabNames(page)).toEqual(["Leadership access", "Program facts", "Playbook snippets", "Access log"]);
    await expect(page.getByTestId("leadership-table").locator("tbody tr")).toHaveCount(allow.length);

    // An admin-only section by address falls back to an allowed one.
    await page.goto("/admin?tab=people");
    await expect(page.getByTestId("admin-leadership")).toBeVisible();
    await expect(page.getByTestId("admin-people")).toHaveCount(0);
    await expect(page.getByRole("tab", { name: "Working days" })).toHaveCount(0);

    const facts = await rpcAs<unknown[]>(USERS.leadership, "admin_list_program_facts", { p_include_retired: false });
    await page.getByRole("tab", { name: "Program facts" }).click();
    await expect(page.getByTestId("facts-table").locator("tbody tr")).toHaveCount(facts.length);

    await page.getByRole("tab", { name: "Access log" }).click();
    await expect(page.getByTestId("log-table")).toBeVisible();
  });

  test("leadership gives and removes leadership access, asking first", async ({ page }) => {
    const email = `synthetic.e2e-${Date.now()}@example.test`;
    try {
      await signIn(page, USERS.leadership, "/admin");
      await expect(page.getByTestId("leadership-table")).toBeVisible();
      await page.getByLabel("Work email").fill(email);
      await page.getByRole("button", { name: "Add", exact: true }).click();
      const confirm = page.getByTestId("confirm");
      await expect(confirm).toContainText(`Give ${email} leadership access?`);
      expect((await rpcAs<{ email: string }[]>(USERS.leadership, "admin_list_leadership")).some((r) => r.email === email)).toBe(false);
      await confirm.getByRole("button", { name: "Give access" }).click();
      await expect(page.getByTestId("write-result")).toContainText(`${email} now has leadership access.`);
      await expect(page.getByTestId("leadership-table")).toContainText(email);

      await page.getByRole("button", { name: `Remove ${email}` }).click();
      await page.getByTestId("confirm").getByRole("button", { name: "Remove access" }).click();
      await expect(page.getByTestId("write-result")).toContainText(`${email} no longer has leadership access.`);
      await expect(page.getByTestId("leadership-table")).not.toContainText(email);
    } finally {
      const rows = await rpcAs<{ email: string }[]>(USERS.leadership, "admin_list_leadership");
      if (rows.some((r) => r.email === email)) await rpcAs(USERS.leadership, "admin_remove_leadership", { p_email: email });
    }
  });

  test("admins see every section with the API's figures", async ({ page }) => {
    await signIn(page, USERS.admin, "/admin");
    await expect(page.getByTestId("admin-page")).toBeVisible();
    expect(await tabNames(page)).toEqual([
      "Leadership access",
      "People and access",
      "Teams and pods",
      "Owners without a match",
      "Working days",
      "Program facts",
      "Playbook snippets",
      "Access log",
    ]);

    const users = await rpcAs<{ rows: { email: string }[] }>(USERS.admin, "admin_list_users", {});
    await page.getByRole("tab", { name: "People and access" }).click();
    await expect(page.getByTestId("users-table").locator("tbody tr")).toHaveCount(users.rows.length);
    // The admin cannot disable their own account; everyone else has a button.
    await expect(page.getByTestId("users-table")).toContainText("This is you");
    await expect(page.getByTestId("users-table").getByRole("button", { name: /^(Disable|Enable) / })).toHaveCount(users.rows.length - 1);

    const owners = await rpcAs<{ unmatched: unknown[]; no_manager: unknown[] }>(USERS.admin, "admin_unmatched_owners");
    await page.getByRole("tab", { name: "Owners without a match" }).click();
    if (owners.unmatched.length) await expect(page.getByTestId("unmatched-table").locator("tbody tr")).toHaveCount(owners.unmatched.length);
    if (owners.no_manager.length) await expect(page.getByTestId("no-manager-table").locator("tbody tr")).toHaveCount(owners.no_manager.length);

    const days = await rpcAs<{ days: unknown[] }>(USERS.admin, "admin_list_work_days", {});
    await page.getByRole("tab", { name: "Working days" }).click();
    if (days.days.length) await expect(page.getByTestId("days-table").locator("tbody tr")).toHaveCount(days.days.length);
    else await expect(page.getByTestId("admin-days")).toContainText("Every day is as usual");
  });

  test("a program fact through draft, approve and retire, then cleaned up", async ({ page }) => {
    const topic = `e2e_fact_${Date.now()}`;
    const row = () => page.getByTestId("facts-table").locator("tbody tr").filter({ hasText: topic });
    try {
      await signIn(page, USERS.leadership, "/admin?tab=facts");
      await expect(page.getByTestId("admin-facts")).toBeVisible();
      await page.getByLabel("Topic").fill(topic);
      await page.getByLabel("Text").fill("Synthetic end-to-end fact.");
      await page.getByRole("button", { name: "Save as draft" }).click();
      await page.getByTestId("confirm").getByRole("button", { name: "Save draft" }).click();
      await expect(page.getByTestId("write-result").first()).toContainText(`Saved ${topic} version 1 as a draft.`);
      await expect(row()).toContainText("Draft");

      await row().getByRole("button", { name: "Approve" }).click();
      await page.getByTestId("confirm").getByRole("button", { name: "Approve" }).click();
      await expect(row()).toContainText("Current");
      const current = await rpcAs<{ topic: string; state: string }[]>(USERS.leadership, "admin_list_program_facts", { p_topic: topic });
      expect(current.map((f) => f.state)).toEqual(["current"]);

      await row().getByRole("button", { name: "Retire" }).click();
      await page.getByTestId("confirm").getByRole("button", { name: "Retire" }).click();
      await expect(row()).toHaveCount(0);
      await page.getByLabel("Show retired").check();
      await expect(row()).toContainText("Retired");
      const retired = await rpcAs<{ state: string }[]>(USERS.leadership, "admin_list_program_facts", { p_topic: topic, p_include_retired: true });
      expect(retired.map((f) => f.state)).toEqual(["retired"]);
    } finally {
      sql("delete from app.program_fact where topic = %s", [topic]);
    }
    expect(await rpcAs<unknown[]>(USERS.leadership, "admin_list_program_facts", { p_topic: topic, p_include_retired: true })).toEqual([]);
  });
});

test.describe("Teams and pods", () => {
  type Teams = {
    team_source: "hr" | "pod";
    pods: { pod: string; decision: string }[];
    warnings: { pods_undecided: number };
    preview: { leads_changing: number };
  };

  test("the section shows the API's pods and preview, at desktop and 375 px, both looks, nothing clipped", async ({ page }) => {
    const t = await rpcAs<Teams>(USERS.admin, "admin_teams");
    await signIn(page, USERS.admin, "/admin?tab=teams");
    await expect(page.getByTestId("admin-teams")).toBeVisible();
    await expect(page.getByTestId("teams-source-line")).toContainText(t.team_source === "pod" ? "pod mapping" : "HR reporting lines");
    if (t.pods.length) await expect(page.getByTestId("pods-table").locator("tbody tr")).toHaveCount(t.pods.length);
    await expect(page.getByTestId("teams-preview")).toContainText(t.preview.leads_changing ? fmt(t.preview.leads_changing) : "No lead would change manager.");
    if (t.team_source === "hr" && t.warnings.pods_undecided) await expect(page.getByTestId("flip-blocked")).toBeVisible();
    for (const look of ["Dark", "Bold"] as const) {
      await page.getByRole("radio", { name: look }).click();
      for (const width of [375, 1024, 1440]) {
        await page.setViewportSize({ width, height: 900 });
        await page.waitForTimeout(150);
        expect(await clippedText(page), `teams ${look} ${width}`).toEqual([]);
      }
    }
  });

  test("keyboard through the decide form and its question; cancelling writes nothing", async ({ page }) => {
    const before = await rpcAs<Teams>(USERS.admin, "admin_teams");
    test.skip(!before.pods.length, "no pod in the seed");
    const first = before.pods[0]!;
    await signIn(page, USERS.admin, "/admin?tab=teams");
    const decide = page.getByRole("button", { name: `Decide the leader of ${first.pod}` });
    await decide.focus();
    await page.keyboard.press("Enter");
    const form = page.getByTestId("pod-form");
    await expect(form).toBeVisible();
    await expect(form.getByRole("group", { name: "Who sees this pod’s leads" })).toBeVisible();
    await form.getByRole("radio", { name: "No leader: leadership and admin only" }).focus();
    await page.keyboard.press("Space");
    await form.getByRole("button", { name: "Save" }).focus();
    await page.keyboard.press("Enter");
    const confirm = page.getByTestId("pod-confirm");
    await expect(confirm).toContainText(`Give ${first.pod} no leader?`);
    await expect(confirm.getByRole("button", { name: "Save" })).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(confirm.getByRole("button", { name: "Cancel" })).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(confirm).toHaveCount(0);
    const after = await rpcAs<Teams>(USERS.admin, "admin_teams");
    expect(after.pods.map((p) => [p.pod, p.decision])).toEqual(before.pods.map((p) => [p.pod, p.decision]));
  });

  test("leadership cannot open it", async ({ page }) => {
    await signIn(page, USERS.leadership, "/admin?tab=teams");
    await expect(page.getByTestId("admin-leadership")).toBeVisible();
    await expect(page.getByRole("tab", { name: "Teams and pods" })).toHaveCount(0);
  });
});

test.describe("Ops", () => {
  test("admins see the queue, the model and the lanes as the API returns them", async ({ page }) => {
    await signIn(page, USERS.admin, "/ops");
    await expect(page.getByTestId("ops-page")).toBeVisible();
    const s = await rpcAs<{
      queue: { by_state: Record<string, number>; failed_last_24h: number };
      failed_jobs: unknown[];
      model: { paused: boolean };
      lanes: unknown[];
      runs: unknown[];
    }>(USERS.admin, "admin_ops_status");
    await expect(page.getByTestId("ops-waiting-value")).toHaveText(fmt((s.queue.by_state.queued ?? 0) + (s.queue.by_state.delayed ?? 0)));
    await expect(page.getByTestId("ops-failed-value")).toHaveText(fmt(s.queue.failed_last_24h));
    for (const st of ["queued", "running", "delayed", "done", "failed", "skipped"]) {
      await expect(page.getByTestId(`ops-q-${st}`)).toHaveText(fmt(s.queue.by_state[st] ?? 0));
    }
    await expect(page.getByTestId("ops-model-state")).toContainText(s.model.paused ? "Paused" : "Running");
    await expect(page.getByTestId("ops-lanes").locator("tbody tr")).toHaveCount(s.lanes.length);
    if (s.failed_jobs.length) await expect(page.getByTestId("ops-failed-jobs").locator("tbody tr")).toHaveCount(s.failed_jobs.length);
    if (s.runs.length) await expect(page.getByTestId("ops-runs").locator("tbody tr")).toHaveCount(s.runs.length);

    // Resume asks inside the page; cancelling changes nothing.
    await page.getByRole("button", { name: "Resume queue" }).click();
    const confirm = page.getByTestId("confirm");
    await expect(confirm).toContainText("Resume the queue now?");
    await confirm.getByRole("button", { name: "Cancel" }).click();
    await expect(confirm).toHaveCount(0);
  });
});

test.describe("refused in the shell", () => {
  for (const role of ["pa", "manager"] as const) {
    test(`a ${role} typing /admin or /ops is refused`, async ({ page }) => {
      await signIn(page, USERS[role], "/admin");
      await expect(page.getByTestId("area-denied")).toContainText("Admin is open to leadership and admins only.");
      await expect(page.getByTestId("admin-page")).toHaveCount(0);
      await page.goto("/ops");
      await expect(page.getByTestId("area-denied")).toContainText("Ops is open to admins only.");
      await expect(page.getByTestId("ops-page")).toHaveCount(0);
    });
  }

  test("leadership typing /ops is refused", async ({ page }) => {
    await signIn(page, USERS.leadership, "/ops");
    await expect(page.getByTestId("area-denied")).toContainText("Ops is open to admins only.");
  });
});
