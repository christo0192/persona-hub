import { fireEvent, screen, within } from "@testing-library/react";
import { beforeAll, describe, expect, it } from "vitest";
import { AppError } from "../../api/errors";
import type { LeadBrief } from "../../api/types";
import { CL_BRIEF, CL_BRIEF_EMPTY, CL_PERSONAS, clList } from "../../test/callListFixtures";
import { fakeApi, renderApp } from "../../test/fakes";
import { LIMITS, WORKED_NOTE, countsLine, expectParts, lastCallLine, promiseLine } from "./BriefPanel";

beforeAll(() => {
  window.matchMedia ??= ((q: string) => ({
    matches: false,
    media: q,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  })) as unknown as typeof window.matchMedia;
  window.scrollTo = () => undefined;
});

const LABELS = new Map([["OBJ_C01", "Fees"]]);

async function openBrief(brief: LeadBrief | (() => LeadBrief), leadId = "SYN-000301") {
  const api = fakeApi({
    personas: () => CL_PERSONAS,
    call_list: () => clList(),
    lead_brief: () => (typeof brief === "function" ? brief() : brief),
  });
  renderApp("/", { api });
  await screen.findByTestId("calls-today-foot");
  fireEvent.click(within(screen.getByTestId("calls-today")).getByRole("button", { name: `Brief for lead ${leadId}` }));
  const panel = await screen.findByTestId("brief-panel");
  return { api, panel };
}

const lines = (panel: HTMLElement) =>
  Array.from(panel.querySelectorAll("dl > div")).map((d) => [d.querySelector("dt")?.textContent, d.querySelector("dd")?.textContent]);

describe("the pre-call brief", () => {
  it("shows the five labelled lines in the fixed order", async () => {
    const { panel } = await openBrief(CL_BRIEF);
    await within(panel).findByTestId("brief-lines");
    expect(lines(panel)).toEqual([
      ["Last call", "3 Dec, 18 minutes. Went through fees and the weekend batch; asked for the fee breakup in writing."],
      ["Open promise", "You promised to send the fee breakup in writing by 7 Dec. It is 2 days overdue."],
      ["Their words", "“Four years in the same pay band, I can't do a fifth.” “Weekends are the only time I have.”"],
      ["Expect", "Fees. Last time: “It is a big amount to pay at one go.”"],
      ["What worked", `Show the monthly plan beside the raise they are aiming for.${WORKED_NOTE.playbook}`],
    ]);
    expect(within(panel).getByRole("heading", { level: 2 })).toHaveTextContent("Before you call SYN-000301");
    expect(panel).toHaveTextContent("Pay-gap climber, Follow up - call back");
  });

  it("puts the accent on 'Open lead' only, which goes to the lead page", async () => {
    const { panel } = await openBrief(CL_BRIEF);
    const open = within(panel).getByRole("link", { name: "Open lead" });
    expect(open).toHaveAttribute("href", "/leads/SYN-000301");
    expect(open).toHaveClass("btn-p");
    expect(panel.querySelectorAll(".btn-p")).toHaveLength(1);
    expect(within(panel).getByRole("button", { name: "Next lead" })).not.toHaveClass("btn-p");
  });

  it("falls back on every line when nothing is known yet", async () => {
    const { panel } = await openBrief(CL_BRIEF_EMPTY, "SYN-000307");
    await within(panel).findByTestId("brief-lines");
    expect(lines(panel)).toEqual([
      ["Last call", "No connected call yet."],
      ["Open promise", "No open promise."],
      ["Their words", "Not analysed yet."],
      ["Expect", "No objection raised yet."],
      ["What worked", "Not enough enrolled leads like this one yet."],
    ]);
    expect(panel).toHaveTextContent("Not analysed yet, Discovery call done");
  });

  it("says when an analysed lead has no words of their own yet", async () => {
    const { panel } = await openBrief({ ...CL_BRIEF, words: [] });
    expect(await within(panel).findByText("Nothing in their own words yet.")).toBeInTheDocument();
  });

  it("shows one advisor reply summary under the playbook line, labelled", async () => {
    const { panel } = await openBrief({
      ...CL_BRIEF,
      worked: { ...CL_BRIEF.worked, summary: "Walked through the monthly plan and tied it to the raise they want." },
    });
    await within(panel).findByTestId("brief-lines");
    const dd = panel.querySelectorAll("dd")[4]!;
    expect(dd).toHaveTextContent(WORKED_NOTE.playbook);
    expect(dd).toHaveTextContent(`Walked through the monthly plan and tied it to the raise they want.${WORKED_NOTE.summary}`);
  });

  it("shows counts when there is no playbook line and no summary", async () => {
    const { panel } = await openBrief({ ...CL_BRIEF, worked: { theme: "OBJ_C01", playbook: null, counts: { raised: 31, enrolled: 74 } } });
    await within(panel).findByTestId("brief-lines");
    expect(panel.querySelectorAll("dd")[4]).toHaveTextContent(`31 of 74 enrolled leads like this one raised`);
    expect(panel.querySelectorAll("dd")[4]).toHaveTextContent(WORKED_NOTE.counts);
  });

  it.each([
    ["only the playbook line", { playbook: "Show the monthly plan.", counts: null }, [`Show the monthly plan.${WORKED_NOTE.playbook}`]],
    ["only the counts", { playbook: null, counts: { raised: 31, enrolled: 74 } }, [`31 of 74 enrolled leads like this one raised synthetic objection 03 too.${WORKED_NOTE.counts}`]],
    [
      "the playbook line and the counts",
      { playbook: "Show the monthly plan.", counts: { raised: 31, enrolled: 74 } },
      [`Show the monthly plan.${WORKED_NOTE.playbook}`, `31 of 74 enrolled leads like this one raised synthetic objection 03 too.${WORKED_NOTE.counts}`],
    ],
    ["neither", { playbook: null, counts: null }, []],
  ] as const)("'What worked' reads well with %s (no summary key)", async (_name, worked, parts) => {
    const { panel } = await openBrief({ ...CL_BRIEF, worked: { theme: "OBJ_C03", ...worked } });
    await within(panel).findByTestId("brief-lines");
    const dd = panel.querySelectorAll("dd")[4]!;
    if (!parts.length) expect(dd.textContent).toBe("Not enough enrolled leads like this one yet.");
    else expect(Array.from(dd.children).map((c) => c.textContent)).toEqual(parts);
    expect(dd).not.toHaveTextContent(WORKED_NOTE.summary);
  });

  it("cuts long text at a word behind 'more', and never cuts a quote", async () => {
    const long =
      "Went through fees, the weekend batch, the mentor sessions and the mock interviews in detail; asked for the fee breakup in writing and a call with a past learner before deciding.";
    const { panel } = await openBrief({ ...CL_BRIEF, last_call: { ...CL_BRIEF.last_call!, summary: long } });
    await within(panel).findByTestId("brief-lines");
    const dd = panel.querySelectorAll("dd")[0]!;
    const more = within(dd).getByRole("button", { name: "more" });
    expect(more).toHaveAttribute("aria-expanded", "false");
    expect(dd.textContent!.replace(/more$/, "").length).toBeLessThanOrEqual(LIMITS.last_call + 1);
    expect(dd.textContent).toContain("…");
    fireEvent.click(more);
    expect(dd).toHaveTextContent(long);
    expect(within(dd).getByRole("button", { name: "less" })).toHaveAttribute("aria-expanded", "true");
    // quotes are shown whole
    expect(panel.querySelectorAll("dd")[2]).not.toHaveTextContent("…");
  });

  it("renders stored text as text, never as markup", async () => {
    const { panel } = await openBrief({ ...CL_BRIEF, words: ["<img src=x onerror=alert(1)> fees are high"] });
    await within(panel).findByTestId("brief-lines");
    expect(panel.querySelector("img")).toBeNull();
    expect(panel).toHaveTextContent("<img src=x onerror=alert(1)> fees are high");
  });

  it("shows 'Lead not found' outside the caller's scope", async () => {
    const { panel } = await openBrief(() => {
      throw new AppError("not_found");
    });
    expect(await within(panel).findByText("Lead not found")).toBeInTheDocument();
  });

  it("shows an error with a retry", async () => {
    let fail = true;
    const { panel } = await openBrief(() => {
      if (fail) throw new AppError("server");
      return CL_BRIEF;
    });
    const retry = await within(panel).findByRole("button", { name: "Try again" });
    fail = false;
    fireEvent.click(retry);
    expect(await within(panel).findByTestId("brief-lines")).toBeInTheDocument();
  });

  it("shows a placeholder while the brief loads", async () => {
    const { panel } = await openBrief(() => new Promise(() => undefined) as unknown as LeadBrief);
    expect(within(panel).getByRole("status")).toHaveTextContent("Loading the brief");
  });
});

describe("brief lines", () => {
  const at = "2026-12-03T10:20:00+05:30";
  it("last call: analysed, an earlier call's summary, not analysed, no duration", () => {
    expect(lastCallLine({ at, duration_ms: 60_000, summary: "Short chat", summary_at: at })).toBe("3 Dec, 1 minute. Short chat.");
    expect(lastCallLine({ at, duration_ms: 18 * 60_000, summary: "Fees.", summary_at: "2026-11-28T10:00:00+05:30" })).toBe(
      "3 Dec, 18 minutes. Last analysed call 28 Nov: Fees.",
    );
    expect(lastCallLine({ at, duration_ms: 18 * 60_000, summary: null, summary_at: null })).toBe("3 Dec, 18 minutes. Not analysed yet.");
    expect(lastCallLine({ at, duration_ms: null, summary: null, summary_at: null })).toBe("3 Dec. Not analysed yet.");
  });
  it("open promise: theirs, due today, not yet due, more than one", () => {
    expect(promiseLine({ made_by: "lead", what: "Decide after the appraisal.", due: "2026-12-09", days_overdue: 0, more: 0 })).toBe(
      "They said they would decide after the appraisal by 9 Dec. It is due today.",
    );
    expect(promiseLine({ made_by: "advisor", what: "share batch dates", due: "2026-12-12", days_overdue: -3, more: 1 })).toBe(
      "You promised to share batch dates by 12 Dec. +1 more",
    );
    expect(promiseLine({ made_by: "advisor", what: "call back", due: "2026-12-08", days_overdue: 1, more: 0 })).toBe(
      "You promised to call back by 8 Dec. It is 1 day overdue.",
    );
  });
  it("expect: by basis, without a quote, unknown label", () => {
    expect(expectParts({ theme: "OBJ_C01", label: null, quote: "Too much", basis: "not_enrolled" }, LABELS)).toEqual({ lead: "Fees. They said:", quote: "Too much" });
    expect(expectParts({ theme: "OBJ_C09", label: "Time to study", quote: null, basis: "most_raised" }, LABELS)).toEqual({ lead: "Time to study.", quote: null });
    expect(expectParts({ theme: "OBJ_C09", label: null, quote: null, basis: "no_answer" }, new Map())).toEqual({ lead: "OBJ_C09.", quote: null });
  });
  it("counts: only with enrolled leads to count", () => {
    expect(countsLine({ theme: "OBJ_C01", playbook: null, summary: null, counts: { raised: 31, enrolled: 74 } }, LABELS)).toBe(
      "31 of 74 enrolled leads like this one raised fees too.",
    );
    expect(countsLine({ theme: null, playbook: null, summary: null, counts: { raised: 0, enrolled: 0 } }, LABELS)).toBeNull();
  });
});
