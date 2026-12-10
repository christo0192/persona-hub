/**
 * Ask Luna on the lead page, against the dev stack for everything but chat itself: no worker
 * answers locally, so the four chat functions are intercepted and answered with invented
 * fixtures. Checks the launcher, the popover and its states, phone width, both finishes,
 * reduced motion, and that no text is clipped. With SCREENS=1 it also saves screenshots
 * (SCREEN_DIR, default test-results/screens/chat).
 */
import { expect, test, type Page, type Route } from "@playwright/test";
import { clippedText, signIn } from "./helpers";
import { USERS, rpcAs } from "./stack";

const SHOTS = !!process.env.SCREENS;
const DIR = process.env.SCREEN_DIR ?? "test-results/screens/chat";

const STATUS = {
  available: true,
  reason: null as string | null,
  until: null as string | null,
  opens_at: null as string | null,
  user_left_today: 18,
  user_day_max: 20,
  typical_wait_s: null,
  pending_lead_id: null as string | null,
};

const ANSWER = {
  text:
    "On call 3 the advisor said the fee plan would follow by Thursday. It has not been sent.\n- The lead asked twice about paying in parts\n- The next call is due tomorrow",
  not_in_record: false,
  citations: [
    { ref: "P1", kind: "promise", label: "Promise: send the fee plan", call_id: "C-SYN-E2E-3", call_no: 3, call_started_at: "2026-12-02T04:32:00+00:00", why: "the promise and its due date" },
    { ref: "C3", kind: "call", label: "Call 3, 2 Dec", call_id: "C-SYN-E2E-3", call_no: 3, call_started_at: "2026-12-02T04:32:00+00:00", why: "where it was made" },
    { ref: "F", kind: "facts", label: null, call_id: null, call_no: null, call_started_at: null, why: "the lead's status" },
  ],
  what_worked: {
    text: "Sending the fee plan before the next call, and walking through it on that call, came up often.",
    basis: { kind: "persona_experience", persona_code: "P03", experience_band: "3-5 years", role_domain: null, leads: 46 },
    refs: ["W1"],
    playbook_snippet_ids: [],
  },
  next_steps: ["Send the fee plan today.", "Open the next call with the plan."],
  coverage: "full",
  confidence: "medium",
  written_at: "2026-12-09T04:40:40+00:00",
};

function turn(id: number, over: Record<string, unknown> = {}) {
  return {
    request_id: id,
    asked_at: "2026-12-09T04:40:12+00:00",
    question: "What did we promise this lead, and is anything overdue?",
    state: "done",
    progress: "finished",
    progress_at: "2026-12-09T04:40:40+00:00",
    progress_detail: {},
    answer: ANSWER,
    fail_reason: null,
    finished_at: "2026-12-09T04:40:40+00:00",
    waited_s: 28,
    ...over,
  };
}

type Json = Record<string, unknown>;
type Script = Partial<Record<"chat_open" | "chat_ask" | "chat_poll" | "chat_clear", (args: Json) => Json | Promise<Json>>>;

/** Answer the chat functions from the script; everything else goes to the dev stack. */
async function mockChat(page: Page, script: Script): Promise<{ calls: { fn: string; args: Json }[] }> {
  const calls: { fn: string; args: Json }[] = [];
  await page.route(/\/rest\/v1\/rpc\/chat_(open|ask|poll|clear)$/, async (route: Route) => {
    const fn = `chat_${/chat_(\w+)$/.exec(route.request().url())?.[1]}` as keyof Script;
    const args = (route.request().postDataJSON() ?? {}) as Json;
    calls.push({ fn, args });
    const h = script[fn];
    if (!h) return route.fulfill({ status: 404, contentType: "application/json", body: JSON.stringify({ code: "P0002", message: "not_found" }) });
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(await h(args)) });
  });
  return { calls };
}

const opened = (over: Json = {}) => ({ status: STATUS, keep_days: 30, turns: [], more: false, pending: null, ...over });

let leadId = "";
test.beforeAll(async () => {
  const r = await rpcAs<{ rows: { lead_id: string }[] }>(USERS.pa, "list_leads", { p_filters: { todo: "promise" }, p_size: 1 });
  leadId = r.rows[0]?.lead_id ?? "SYN-000001";
});

async function openLead(page: Page) {
  await signIn(page, USERS.pa, `/leads/${leadId}`);
  await expect(page.getByTestId("lead-page")).toBeVisible();
  await expect(page.locator(".sk")).toHaveCount(0, { timeout: 30_000 });
}

const launcher = (page: Page) => page.getByTestId("chat-launcher");
const panel = (page: Page) => page.getByRole("dialog", { name: "Ask Luna" });

async function noClipping(page: Page, widths = [1440, 1024, 390]) {
  for (const w of widths) {
    await page.setViewportSize({ width: w, height: 900 });
    await page.waitForTimeout(150);
    expect(await clippedText(page), `width ${w}`).toEqual([]);
    const box = await panel(page).boundingBox();
    if (box) {
      expect(box.x).toBeGreaterThanOrEqual(0);
      expect(box.y).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width).toBeLessThanOrEqual(w + 0.5);
      expect(box.y + box.height).toBeLessThanOrEqual(900.5);
    }
  }
  await page.setViewportSize({ width: 1440, height: 900 });
}

async function shot(page: Page, name: string) {
  if (!SHOTS) return;
  await page.mouse.move(700, 450);
  await page.waitForTimeout(400);
  await page.screenshot({ path: `${DIR}/${name}.png` });
}

test("nothing of chat shows when it is off for the person", async ({ page }) => {
  await mockChat(page, { chat_open: () => opened({ status: { ...STATUS, available: false, reason: "role" } }) });
  await openLead(page);
  await page.waitForLoadState("networkidle");
  await expect(launcher(page)).toHaveCount(0);
});

test("the launcher opens the popover with suggested questions; Escape closes it", async ({ page }) => {
  await mockChat(page, { chat_open: () => opened() });
  await openLead(page);
  await expect(launcher(page)).toBeVisible();
  await expect(launcher(page)).toHaveAccessibleName("Ask Luna about this lead");
  await shot(page, "01-launcher-idle");

  // her eyes follow the mouse (a CSS property set through the CSSOM, allowed by the CSP)
  const box = (await launcher(page).boundingBox())!;
  await page.mouse.move(box.x - 400, box.y - 300);
  await expect.poll(() => launcher(page).locator("svg.luna").evaluate((s) => (s as SVGElement).style.getPropertyValue("--lx"))).not.toBe("");

  await launcher(page).click();
  await expect(panel(page)).toBeVisible();
  await expect(panel(page).getByText(`About Lead ${leadId} only`)).toBeVisible();
  await expect(panel(page).getByRole("textbox")).toBeFocused();
  await expect(panel(page).getByRole("list", { name: "Suggested questions" }).getByRole("button")).not.toHaveCount(0);
  await expect(panel(page).getByText(/18 of 20 questions left today/)).toBeVisible();
  await shot(page, "02-popover-empty");
  await noClipping(page);

  // on desktop it is not modal: the page stays usable behind it
  await expect(panel(page)).toHaveAttribute("aria-modal", "false");
  await expect(page.locator("#root")).not.toHaveAttribute("inert", "");
  await page.getByRole("tab", { name: /^Facts and activity/ }).click();
  await expect(panel(page)).toBeVisible();

  await panel(page).getByRole("textbox").focus();
  await page.keyboard.press("Escape");
  await expect(panel(page)).toHaveCount(0);
  await expect(launcher(page)).toBeFocused();
});

test("a question is followed step by step to an answer with citations and what worked", async ({ page }) => {
  let polls = 0;
  let done = false;
  const { calls } = await mockChat(page, {
    chat_open: () => opened({ turns: done ? [turn(701)] : [] }),
    chat_ask: () => ({ request_id: 701, state: "queued", position: 1, status: STATUS }),
    chat_poll: () => {
      polls += 1;
      const running = (progress: string, detail: Json) => ({
        ...turn(701, { state: "running", progress, progress_detail: detail, answer: null, finished_at: null, asked_at: new Date().toISOString() }),
        position: null,
        status: STATUS,
      });
      if (polls === 1) return running("reading", { calls: 6, items: 14, promises: 2, group_leads: 46 });
      if (polls === 2) return running("asking", {});
      done = true;
      return { ...turn(701), position: null, status: STATUS };
    },
  });
  await openLead(page);
  await launcher(page).click();
  const input = panel(page).getByRole("textbox");
  await input.fill("What did we promise this lead, and is anything overdue?");
  await input.press("Enter");
  const thinking = panel(page).getByTestId("chat-thinking");
  await expect(thinking).toContainText("Waiting to start: 1 question ahead of yours");
  await expect(thinking).toContainText("Reading this lead's record: 6 calls, 14 points, 2 promises", { timeout: 10_000 });
  await shot(page, "03-thinking");
  await noClipping(page, [1440, 390]);
  await expect(panel(page).getByTestId("chat-answer")).toBeVisible({ timeout: 15_000 });
  expect(calls.filter((c) => c.fn === "chat_ask")[0]?.args).toMatchObject({ p_lead_id: leadId });

  const answer = panel(page).getByTestId("chat-answer");
  await expect(answer.getByText("Next steps")).toBeVisible();
  await expect(answer.getByTestId("chat-what-worked")).toContainText("46 enrolled leads: same persona and experience");
  await answer.getByRole("button", { name: "Promise: send the fee plan" }).click();
  await expect(answer.getByTestId("chat-citation")).toContainText("the promise and its due date");
  await expect(answer.getByTestId("chat-citation").getByRole("link", { name: /Open this call/ })).toHaveAttribute("href", "/calls/C-SYN-E2E-3");
  await shot(page, "04-answer");
  await noClipping(page);
});

test("the closed launcher thinks, then shows an unread dot when the answer arrives", async ({ page }) => {
  let polls = 0;
  await mockChat(page, {
    chat_open: () => opened({ turns: polls >= 2 ? [turn(702)] : [] }),
    chat_ask: () => ({ request_id: 702, state: "queued", position: 0, status: STATUS }),
    chat_poll: () => {
      polls += 1;
      return polls < 2
        ? { ...turn(702, { state: "running", progress: "checking", answer: null, finished_at: null }), position: null, status: STATUS }
        : { ...turn(702), position: null, status: STATUS };
    },
  });
  await openLead(page);
  await launcher(page).click();
  await panel(page).getByRole("button", { name: "How should I open the next call?" }).click();
  await expect(panel(page).getByTestId("chat-thinking")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(launcher(page).locator("svg.luna")).toHaveAttribute("data-state", "thinking");
  await expect(page.getByTestId("chat-unread")).toBeVisible({ timeout: 15_000 });
  await expect(launcher(page)).toHaveAccessibleName(/new answer/);
  await shot(page, "05-launcher-unread");
  await launcher(page).click();
  await expect(page.getByTestId("chat-unread")).toHaveCount(0);
  await expect(panel(page).getByTestId("chat-answer")).toBeVisible();
});

test("outside working hours Luna sleeps and the composer is off; history stays", async ({ page }) => {
  await mockChat(page, {
    chat_open: () =>
      opened({ status: { ...STATUS, available: false, reason: "hours", opens_at: "2026-12-10T02:30:00+00:00" }, turns: [turn(703)] }),
  });
  await openLead(page);
  await expect(launcher(page).locator("svg.luna")).toHaveAttribute("data-state", "asleep");
  await launcher(page).click();
  await expect(panel(page).getByTestId("chat-unavailable")).toContainText("It opens again at Thu 10 Dec, 08:00.");
  await expect(panel(page).getByRole("textbox")).toBeDisabled();
  await expect(panel(page).getByTestId("chat-answer")).toBeVisible();
  await shot(page, "06-unavailable-asleep");
  await noClipping(page);
});

test("a failed turn says why and can be asked again", async ({ page }) => {
  const { calls } = await mockChat(page, {
    chat_open: () => opened({ turns: [turn(704, { state: "failed", fail_reason: "timeout", answer: null, finished_at: "2026-12-09T04:43:12+00:00" })] }),
    chat_ask: () => ({ request_id: 705, state: "queued", position: 0, status: STATUS }),
    chat_poll: () => new Promise<Json>(() => undefined),
  });
  await openLead(page);
  await launcher(page).click();
  const failed = panel(page).getByTestId("chat-failed");
  await expect(failed).toContainText("No answer this time: The AI took too long.");
  await shot(page, "07-failed");
  await failed.getByRole("button", { name: "Ask again" }).click();
  await expect.poll(() => calls.filter((c) => c.fn === "chat_ask").length).toBe(1);
});

test("clear conversation asks in the panel first, then empties the thread", async ({ page }) => {
  let cleared = false;
  const { calls } = await mockChat(page, {
    chat_open: () => opened({ turns: cleared ? [] : [turn(707), turn(706, { question: "What is holding this lead back from enrolling?" })] }),
    chat_clear: () => {
      cleared = true;
      return { ok: true, deleted: 2 };
    },
  });
  page.on("dialog", () => {
    throw new Error("the app must not open a browser dialog");
  });
  await openLead(page);
  await launcher(page).click();
  await panel(page).getByRole("button", { name: "Clear conversation" }).click();
  const confirm = panel(page).getByTestId("chat-confirm");
  await expect(confirm).toContainText("Delete this conversation?");
  await expect(confirm.getByRole("button", { name: "Keep" })).toBeFocused();
  await shot(page, "08-clear-confirm");
  await confirm.getByRole("button", { name: "Delete" }).click();
  await expect(panel(page).getByTestId("chat-empty")).toBeVisible();
  expect(calls.filter((c) => c.fn === "chat_clear")).toHaveLength(1);
});

test("on a phone the popover is a full-screen sheet", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockChat(page, { chat_open: () => opened({ turns: [turn(708)] }) });
  await openLead(page);
  await launcher(page).click();
  const box = (await panel(page).boundingBox())!;
  expect(box.x).toBe(0);
  expect(box.width).toBe(390);
  expect(Math.round(box.height)).toBe(844);
  await expect(launcher(page)).toBeHidden();
  // full screen: a modal dialog, the page behind it out of reach
  await expect(panel(page)).toHaveAttribute("aria-modal", "true");
  await expect(page.locator("#root")).toHaveAttribute("inert", "");
  await shot(page, "09-phone-sheet");
  expect(await clippedText(page)).toEqual([]);
  await panel(page).getByRole("button", { name: "Close" }).click();
  await expect(launcher(page)).toBeVisible();
  await expect(launcher(page)).toBeFocused();
  await expect(page.locator("#root")).not.toHaveAttribute("inert", "");

  // Escape closes it too, and focus comes back the same way
  await launcher(page).click();
  await expect(panel(page)).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(panel(page)).toHaveCount(0);
  await expect(launcher(page)).toBeFocused();
});

test("the Bold finish and reduced motion", async ({ page }) => {
  await mockChat(page, {
    chat_open: () => opened({ turns: [turn(709)], pending: null }),
  });
  await openLead(page);
  await page.getByRole("radio", { name: "Bold" }).click();
  await launcher(page).click();
  await expect(panel(page).getByTestId("chat-answer")).toBeVisible();
  await shot(page, "10-bold-answer");
  await noClipping(page, [1440, 390]);
  await page.getByRole("radio", { name: "Dark" }).click();

  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.reload();
  await expect(launcher(page)).toBeVisible();
  const anim = await launcher(page).locator(".lu-eye").first().evaluate((e) => getComputedStyle(e).animationName);
  expect(anim).toBe("none");
  await expect(launcher(page).locator("svg.luna")).toHaveAttribute("data-still", "");
});
