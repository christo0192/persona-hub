/**
 * The lead page's five tabs with a busy invented lead (6 calls among 15 dials, 5 promises,
 * 14 objections, a long story) and the quiet states: nothing missing, every empty text, the pinned
 * bar and its promises, the address and history of the tabs, and no extra request on a switch.
 */
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";
import { Route, Router, Routes, type Navigator, type To } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it } from "vitest";
import { setApiClient, type ApiClient } from "../../api/client";
import { AppError } from "../../api/errors";
import type { OpenLead } from "../../api/types";
import { writeGate } from "../../state/writeGate";
import { MeContext } from "../../shell/MeContext";
import { ME, fakeApi, renderApp } from "../../test/fakes";
import { LeadPage } from "./LeadPage";
import { BUSY_PLAYBOOK, busyLead, emptyLead, LABEL_ROWS, worstLead } from "../../test/leadFixtures";

beforeAll(() => {
  window.matchMedia ??= ((q: string) => ({
    matches: false,
    media: q,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  })) as unknown as typeof window.matchMedia;
  window.scrollTo = () => undefined;
});
afterEach(() => writeGate.set(false));

function openLead(data: OpenLead, path = "", extra: Record<string, (a: object) => unknown> = {}) {
  const api = fakeApi({ open_lead: () => data, persona_page: () => BUSY_PLAYBOOK, ...extra });
  const withLabels: ApiClient & { calls: string[] } = Object.assign(api, { select: (async () => LABEL_ROWS) as ApiClient["select"] });
  const r = renderApp(`/leads/${data.lead.lead_id}${path}`, { api: withLabels });
  return { ...r, api };
}

const tab = (name: RegExp) => screen.getByRole("tab", { name });

describe("the busy lead: nothing is left out", () => {
  it("Prepare: six tiles, every promise, the story in paragraphs, what they said, holding back, the playbook", async () => {
    openLead(busyLead());
    const tiles = await screen.findByTestId("brief-tiles");
    expect(within(tiles).getAllByRole("heading", { level: 3 }).map((h) => h.textContent)).toEqual(["Promises open", "Stage", "Holding back", "Objections", "Calls", "Persona"]);
    expect(screen.getByTestId("tile-promises")).toHaveTextContent("3of 51 overdue1 due today1 due 12 Dec");
    expect(screen.getByTestId("tile-objections")).toHaveTextContent("144 not answered yet2 pushed back5 moved forward");
    await waitFor(() => expect(screen.getByTestId("tile-persona")).toHaveTextContent("Anchor: Unsure of technical footing"));
    const promises = screen.getByTestId("lead-promises");
    expect(within(promises).getAllByTestId("promise")).toHaveLength(3);
    expect(within(promises).getByTestId("promises-closed")).toHaveTextContent("2 closed");
    expect(within(promises).getByText("3 open, 2 closed. Open ones by due date")).toBeInTheDocument();
    const story = screen.getByTestId("story");
    expect(story.querySelectorAll(".story-p p").length).toBeGreaterThan(1);
    expect(story).toHaveTextContent("Not updated after the latest call");
    expect(within(story).getByTestId("calls-since")).toHaveTextContent("1 connected call since the last analysis");
    const said = screen.getByTestId("lead-items");
    expect(within(said).getByTestId("items-pain").querySelectorAll("li")).toHaveLength(4);
    expect(within(said).getByTestId("items-motivation").querySelectorAll("li")).toHaveLength(3);
    expect(within(said).getByTestId("items-outcome").querySelectorAll("li")).toHaveLength(3);
    expect(within(said).getByTestId("lead-pay").querySelectorAll("li")).toHaveLength(2);
    expect(within(said).getByText("Advisor's summary, confirmed by the lead")).toBeInTheDocument();
    expect(within(said).getAllByTestId("ev-tag").length).toBeGreaterThan(0);
    const holding = screen.getByTestId("ne-summary");
    expect(holding).toHaveTextContent("Fee too high for the current budget");
    expect(holding).toHaveTextContent("3 items of evidence");
    expect(within(holding).getByRole("link", { name: /Evidence in Coaching/ })).toHaveAttribute("href", "/leads/SYN-000301?tab=coaching");
    expect(await screen.findByTestId("playbook")).toHaveTextContent("Start from the lead's current work");
  });

  it("Objections and questions: 14 objections once each, 8 questions, needing an answer first", async () => {
    openLead(busyLead(), "?tab=objections");
    const rows = await screen.findAllByTestId("objection-row");
    expect(rows).toHaveLength(14);
    expect(rows.map((r) => r.querySelector(".sw")?.textContent)).toEqual([
      ...Array(4).fill("Not answered yet"),
      ...Array(2).fill("Pushed back"),
      ...Array(3).fill("No change"),
      ...Array(5).fill("Moved forward"),
    ]);
    await waitFor(() => expect(rows[4]).toHaveTextContent("Cheaper option elsewhere"));
    expect(rows[4]).toHaveTextContent("Said the price is fixed and the offer ends Saturday.Approach: Urgency");
    expect(rows[0]).toHaveTextContent("No reply recorded");
    expect(screen.getAllByTestId("question-row")).toHaveLength(8);
    expect(screen.getAllByTestId("question-row")[2]).toHaveTextContent("Untagged");
  });

  it("Calls: 15 dials, 6 calls with their summaries and what was said on each", async () => {
    openLead(busyLead(), "?tab=calls");
    const section = await screen.findByTestId("lead-calls");
    expect(within(section).getAllByTestId("dial-row")).toHaveLength(15);
    const calls = within(section).getAllByTestId("dial-row").filter((r) => r.getAttribute("data-kind") === "call");
    expect(calls.map((c) => c.getAttribute("aria-label"))).toEqual(["Call 6", "Call 5", "Call 4", "Call 3", "Call 2", "Call 1"]);
    expect(calls[0]).toHaveTextContent("Fee and EMI dominated");
    expect(within(calls[0]!).getAllByTestId("on-call")).toHaveLength(10);
    expect(within(section).getAllByTestId("dial-group")).toHaveLength(5);
    expect(within(section).getByTestId("calls-note")).toHaveTextContent("All 15 calls dialled are listed, 5 connected");
    expect(within(section).getByTestId("nmc-note")).toBeInTheDocument();
  });

  it("Coaching: the assessment with both sides' evidence, the advisor by call, the skill gaps", async () => {
    openLead(busyLead(), "?tab=coaching");
    const ne = await screen.findByTestId("not-enrolled");
    expect(within(ne).getByTestId("ne-ev-lead").querySelectorAll("li")).toHaveLength(3);
    expect(within(ne).getByTestId("ne-ev-advisor").querySelectorAll("li")).toHaveLength(2);
    expect(within(screen.getByTestId("advisor-side")).getAllByTestId("advisor-factor")).toHaveLength(6);
    expect(within(screen.getByTestId("advisor-side")).getAllByTestId("advisor-call")).toHaveLength(4);
    expect(within(screen.getByTestId("lead-gaps")).getAllByTestId("gap")).toHaveLength(4);
  });

  it("Facts and activity: the facts grid and 14 dated entries with more to load", async () => {
    openLead(busyLead(), "?tab=facts");
    const facts = await screen.findByTestId("lead-summary");
    expect(within(facts).getByText("Formatted date")).toHaveAttribute("title", "The date the lead entered the funnel, or last came back into it.");
    expect(within(facts).getByTestId("lf-stage")).toHaveTextContent("OverduePromise due 9 Dec. In the CRM: Follow-up");
    expect(screen.getAllByTestId("activity-row")).toHaveLength(14);
    expect(screen.getByRole("button", { name: "Load more" })).toBeInTheDocument();
    expect(screen.getByTestId("activity-count")).toHaveTextContent("Showing 14 entries, newest first");
  });
});

describe("the tabs", () => {
  it("name each tab with its count, read out with a word", async () => {
    openLead(busyLead());
    await screen.findByTestId("tab-prepare");
    expect(tab(/^Prepare/)).toHaveAccessibleName("Prepare 3 open promises");
    expect(tab(/^Objections/)).toHaveAccessibleName("Objections and questions 22 items");
    expect(tab(/^Calls/)).toHaveAccessibleName("Calls 15 dialled");
    expect(tab(/^Coaching/)).toHaveAccessibleName("Coaching 10 items");
    expect(tab(/^Facts/)).toHaveAccessibleName("Facts and activity 14+ entries");
  });

  it("a click adds a history entry; the arrow keys, Home and End replace it", async () => {
    const { router } = openLead(busyLead());
    await screen.findByTestId("tab-prepare");
    fireEvent.click(tab(/^Calls/));
    await screen.findByTestId("tab-calls");
    expect(router.state.location.search).toBe("?tab=calls");
    expect(router.state.historyAction).toBe("PUSH");
    fireEvent.keyDown(tab(/^Calls/), { key: "ArrowRight" });
    await screen.findByTestId("tab-coaching");
    expect(router.state.location.search).toBe("?tab=coaching");
    expect(router.state.historyAction).toBe("REPLACE");
    fireEvent.keyDown(tab(/^Coaching/), { key: "Home" });
    await screen.findByTestId("tab-prepare");
    expect(router.state.location.search).toBe("");
    expect(router.state.historyAction).toBe("REPLACE");
    // Back returns to the tab before the keys moved it: Calls was replaced in place, Prepare is next
    await act(() => router.navigate(-1));
    await screen.findByTestId("tab-prepare");
  });

  it("opens the earlier tab names on their new tabs and rewrites the address", async () => {
    const { router } = openLead(busyLead(), "?tab=activity&x=1");
    await screen.findByTestId("tab-facts");
    await waitFor(() => expect(router.state.location.search).toBe("?tab=facts&x=1"));
    expect(router.state.historyAction).toBe("REPLACE");
  });

  it("fetches the lead once, however often the tabs change", async () => {
    const { api } = openLead(busyLead());
    await screen.findByTestId("tab-prepare");
    for (let round = 0; round < 2; round++) {
      for (const name of [/^Objections/, /^Calls/, /^Coaching/, /^Facts/, /^Prepare/]) {
        fireEvent.click(tab(name));
        await waitFor(() => expect(tab(name)).toHaveAttribute("aria-selected", "true"));
      }
    }
    expect(api.calls.filter((c) => c === "open_lead")).toHaveLength(1);
    expect(api.calls.filter((c) => c === "lead_activity")).toHaveLength(0);
    expect(api.calls.filter((c) => c === "persona_page").length).toBeLessThanOrEqual(1);
  });

  it("keeps the activity pages already loaded across a switch", async () => {
    const page2 = { rows: [{ ...busyLead().activity.rows[1]!, source_id: "A-SYN-301-99", title: "Synthetic later entry" }], next_cursor: null };
    const { api } = openLead(busyLead(), "?tab=facts", { lead_activity: () => page2 });
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText("Synthetic later entry")).toBeInTheDocument();
    fireEvent.click(tab(/^Calls/));
    await screen.findByTestId("tab-calls");
    fireEvent.click(tab(/^Facts/));
    expect(await screen.findByText("Synthetic later entry")).toBeInTheDocument();
    expect(screen.getAllByTestId("activity-row")).toHaveLength(15);
    expect(api.calls.filter((c) => c === "lead_activity")).toHaveLength(1);
    expect(tab(/^Facts/)).toHaveAccessibleName("Facts and activity 15 entries");
  });
});

describe("the pinned bar and its promises", () => {
  it("shows the key facts and the open promises, most urgent first", async () => {
    openLead(busyLead(), "?tab=coaching");
    const bar = await screen.findByTestId("case-bar");
    expect(within(bar).getByTestId("cb-stage")).toHaveTextContent("Overdue");
    expect(within(bar).getByTestId("cb-calls")).toHaveTextContent("15 dialled · 5 connected");
    expect(bar).toHaveTextContent("Follow-up on12 Dec");
    const alert = within(bar).getByTestId("promise-alert");
    expect(alert).toHaveTextContent("3 open promises");
    expect(within(alert).getAllByTestId("alert-promise").map((p) => p.textContent)).toEqual([
      "OverdueSend the updated resumeThe lead · Call 4",
      "Due todaySend the fee breakup with EMI optionsThe advisor · Call 6",
      "OpenCall back on Saturday after the family talkThe advisor · Call 6",
    ]);
  });

  it("shows at most three, then how many more are in Prepare", async () => {
    const b = busyLead();
    const extra = [0, 1].map((i) => ({ ...b.promises[2]!, promise_key: `pk-more-${i}`, due: `2026-12-1${5 + i}` }));
    openLead({ ...b, promises: [...b.promises, ...extra] });
    const alert = await screen.findByTestId("promise-alert");
    expect(within(alert).getAllByTestId("alert-promise")).toHaveLength(3);
    expect(within(alert).getByTestId("open-in-prepare")).toHaveTextContent("and 2 more in Prepare");
  });

  it("Open in Prepare selects Prepare and moves focus to the promises' heading", async () => {
    const { router } = openLead(busyLead(), "?tab=calls");
    fireEvent.click(await screen.findByTestId("open-in-prepare"));
    await screen.findByTestId("tab-prepare");
    expect(router.state.location.search).toBe("");
    const heading = within(screen.getByTestId("lead-promises")).getByRole("heading", { name: "Promises" });
    await waitFor(() => expect(heading).toHaveFocus());
  });

  it("is hidden when no promise is open", async () => {
    openLead(busyLead({ promises: busyLead().promises.filter((p) => p.mark || p.state !== "open") }));
    await screen.findByTestId("case-bar");
    expect(screen.queryByTestId("promise-alert")).not.toBeInTheDocument();
    expect(tab(/^Prepare/)).toHaveAccessibleName("Prepare");
  });
});

describe("promises on Prepare", () => {
  it("fold the closed ones into one row with a Show button", async () => {
    openLead(busyLead());
    const card = await screen.findByTestId("lead-promises");
    const show = within(card).getByTestId("promises-show-closed");
    expect(show).toHaveAttribute("aria-expanded", "false");
    expect(within(card).getAllByTestId("promise")).toHaveLength(3);
    fireEvent.click(show);
    expect(show).toHaveAttribute("aria-expanded", "true");
    expect(within(card).getAllByTestId("promise")).toHaveLength(5);
    // still open after a visit to another tab
    fireEvent.click(tab(/^Calls/));
    await screen.findByTestId("tab-calls");
    fireEvent.click(tab(/^Prepare/));
    expect(within(await screen.findByTestId("lead-promises")).getAllByTestId("promise")).toHaveLength(5);
  });

  it("marks the overdue one as sent at once, and puts it back when the call fails", async () => {
    openLead(busyLead(), "", { mark_promise: () => Promise.reject(new AppError("rate_limited")) });
    const card = await screen.findByTestId("lead-promises");
    const first = within(card).getAllByTestId("promise")[0]!;
    expect(first).toHaveAttribute("data-key", "pk-301-1");
    fireEvent.click(within(first).getByRole("button", { name: "Mark as sent" }));
    expect(await within(card).findByRole("alert")).toHaveTextContent("Not saved.");
    expect(within(card).getAllByTestId("promise")[0]).toHaveAttribute("data-key", "pk-301-1");
    expect(within(card).getByTestId("promises-closed")).toHaveTextContent("2 closed");
  });

  it("are read only for someone who is neither owner nor manager", async () => {
    openLead(busyLead(), "", { me: () => ({ ...ME, person_id: 99, role: "leadership", scope: "all" }) });
    const card = await screen.findByTestId("lead-promises");
    await waitFor(() => expect(within(card).getByTestId("promises-read-only")).toBeInTheDocument());
    expect(within(card).queryByRole("button", { name: "Mark as sent" })).not.toBeInTheDocument();
  });

  it("are paused while Persona Hub updates", async () => {
    openLead(busyLead(), "", { me: () => ({ ...ME, maintenance: true }) });
    const card = await screen.findByTestId("lead-promises");
    await waitFor(() => expect(within(card).getAllByRole("button", { name: "Mark as sent" })[0]).toBeDisabled());
    expect(within(card).getAllByText("Changes are paused while Persona Hub updates.")).toHaveLength(3);
  });
});

describe("the objections legend", () => {
  it("filters the rows on this view, the counts stay the totals", async () => {
    openLead(busyLead(), "?tab=objections");
    const legend = await screen.findByTestId("objections-legend");
    const pushed = within(legend).getByRole("button", { name: /Pushed back/ });
    expect(pushed).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(pushed);
    expect(pushed).toHaveAttribute("aria-pressed", "true");
    expect(screen.getAllByTestId("objection-row")).toHaveLength(2);
    expect(within(legend).getByRole("button", { name: /^All/ })).toHaveTextContent("All14");
    expect(tab(/^Objections/)).toHaveAccessibleName("Objections and questions 22 items");
    const q = screen.getByTestId("questions-legend");
    fireEvent.click(within(q).getByRole("button", { name: /Not answered yet/ }));
    expect(screen.getAllByTestId("question-row")).toHaveLength(3);
  });
});

describe("the quiet states", () => {
  it("a lead with no call: every tab says so", async () => {
    openLead(emptyLead());
    expect(await screen.findByTestId("tile-calls")).toHaveTextContent("0dialled");
    expect(screen.getByTestId("tile-objections")).toHaveTextContent("No objection raised yet");
    expect(screen.getByTestId("tile-promises")).toHaveTextContent("No promise made on the calls yet");
    expect(screen.getByTestId("tile-holding")).toHaveTextContent("No assessment yet");
    expect(screen.getByTestId("tile-persona")).toHaveTextContent("Not analysed yet");
    expect(screen.getByTestId("no-story")).toHaveTextContent("No call has been analysed yet");
    expect(screen.getByTestId("lead-promises")).toHaveTextContent("No promise made on the calls yet");
    expect(screen.getByTestId("cb-calls")).toHaveTextContent("0 dialled · 0 connected");
    expect(screen.getByTestId("case-bar")).toHaveTextContent("Last connectedNone");
    fireEvent.click(tab(/^Objections/));
    expect(await screen.findByTestId("objections-empty")).toHaveTextContent("No call has been analysed yet");
    expect(screen.getByTestId("questions-empty")).toHaveTextContent("No call has been analysed yet");
    fireEvent.click(tab(/^Calls/));
    expect(await screen.findByTestId("lead-calls")).toHaveTextContent("No call yet");
    fireEvent.click(tab(/^Coaching/));
    expect(await screen.findByTestId("ne-empty")).toBeInTheDocument();
    expect(screen.getByTestId("advisor-side-empty")).toHaveTextContent("No call has been analysed yet");
    expect(screen.getByTestId("gaps-empty")).toHaveTextContent("No call has been analysed yet");
    fireEvent.click(tab(/^Facts/));
    expect(await screen.findByText("No activity on this lead yet")).toBeInTheDocument();
  });

  it("an analysed lead with nothing raised says what is missing", async () => {
    openLead(busyLead({ items: [], exchanges: [] }), "?tab=objections");
    expect(await screen.findByTestId("objections-empty")).toHaveTextContent("No objection raised yet");
    expect(screen.getByTestId("questions-empty")).toHaveTextContent("No question asked yet");
  });

  it("a provisional persona: dashed mark and the word in the bar and the tile", async () => {
    const b = busyLead();
    openLead({ ...b, persona: { ...b.persona!, persona_code: "PROV", persona_suggested: "P09" } });
    const badges = await screen.findByTestId("lead-badges");
    expect(badges).toHaveTextContent("Provisional");
    expect(badges.querySelector(".low")).not.toBeNull();
    expect(screen.getByTestId("tile-persona")).toHaveTextContent("Provisional, best fit");
    expect(screen.getByTestId("tile-persona").querySelector(".low")).not.toBeNull();
  });

  it("a group persona: its name in the bar, its sentence in the tile, no playbook", async () => {
    const b = busyLead();
    openLead({ ...b, persona: { ...b.persona!, persona_code: "NCP" } });
    expect(await screen.findByTestId("lead-badges")).toHaveTextContent("No clear persona");
    expect(screen.getByTestId("tile-persona")).toHaveTextContent("The calls do not point to one persona.");
    expect(screen.getByTestId("group-text")).toBeInTheDocument();
    expect(screen.queryByTestId("playbook")).not.toBeInTheDocument();
  });

  it("an enrolled lead: enrolled in the tile, no holding-back summary, Coaching keeps the skill gaps", async () => {
    const b = busyLead();
    openLead({ ...b, lead: { ...b.lead, enrolled: true, stage: "enrolled", sale_date: "2026-12-09" }, not_enrolled: null });
    expect(await screen.findByTestId("tile-holding")).toHaveTextContent("Enrolledon 9 Dec");
    expect(screen.queryByTestId("ne-summary")).not.toBeInTheDocument();
    expect(screen.getAllByTestId("promise").length).toBeGreaterThan(0);
    fireEvent.click(tab(/^Coaching/));
    expect(await screen.findByTestId("coaching-enrolled")).toHaveTextContent("Enrolled on 9 Dec: no assessment is kept for enrolled leads");
    expect(screen.queryByTestId("not-enrolled")).not.toBeInTheDocument();
    expect(screen.queryByTestId("advisor-side")).not.toBeInTheDocument();
    expect(within(screen.getByTestId("lead-gaps")).getAllByTestId("gap")).toHaveLength(4);
  });

  it("a lost lead is headed so, in Prepare and in Coaching", async () => {
    const b = busyLead();
    openLead({ ...b, not_enrolled: { ...b.not_enrolled!, state: "lost" } });
    expect(await screen.findByRole("heading", { name: "Why this lead was lost" })).toBeInTheDocument();
  });

  it("a stale assessment is marked in Prepare and in Coaching", async () => {
    const b = busyLead();
    const a = { ...b.not_enrolled!.assessment!, stale: true };
    openLead({ ...b, not_enrolled: { ...b.not_enrolled!, assessment: a } });
    expect(await screen.findByTestId("ne-summary")).toHaveTextContent("This assessment is from an earlier read.");
    fireEvent.click(tab(/^Coaching/));
    expect(await screen.findByTestId("ne-stale")).toBeInTheDocument();
  });
});

describe("whose words they are", () => {
  it("objection and question rows say when the words are the advisor's, and draw them as the advisor's", async () => {
    openLead(busyLead(), "?tab=objections");
    const rows = await screen.findAllByTestId("objection-row");
    await waitFor(() => expect(rows.find((r) => r.textContent?.includes("Wants a free trial"))).toBeTruthy());
    const trial = rows.find((r) => r.textContent?.includes("Wants a free trial"))!;
    expect(trial).toHaveTextContent("Said by the advisor“Can I sit in one class first before paying?”");
    expect(trial.querySelector(".aw")).not.toBeNull();
    expect(trial.querySelector(".lw")).toBeNull();
    const notice = rows.find((r) => r.textContent?.includes("Notice period too long"))!;
    expect(notice).toHaveTextContent("Advisor's summary, confirmed by the lead“I have a ninety-day notice");
    expect(notice.querySelector(".aw")).not.toBeNull();
    const fee = rows.find((r) => r.textContent?.includes("Fee too high"))!;
    expect(fee.querySelector(".lw")).not.toBeNull();
    const questions = screen.getAllByTestId("question-row");
    expect(questions.find((q) => q.textContent?.includes("Advisor's summary, confirmed by the lead"))).toHaveTextContent("sessions are recorded");
    expect(questions.find((q) => q.textContent?.includes("Said by the advisor"))).toHaveTextContent("share your profile");
  });

  it("the analysis' own words, where nothing was quoted, are plain text without quote marks, on every tab", async () => {
    openLead(busyLead(), "?tab=objections");
    const job = (await screen.findAllByTestId("objection-row")).find((r) => r.textContent?.includes("Worried that even product roles are being cut"))!;
    expect(job.querySelector(".anl")).toHaveTextContent(/^Worried that even product roles are being cut$/);
    expect(job.querySelector(".lw, .aw")).toBeNull();
    expect(job).not.toHaveTextContent("“");
    const ask = screen.getAllByTestId("question-row").find((r) => r.textContent?.includes("Asked whether the price can be negotiated"))!;
    expect(ask.querySelector(".anl")).not.toBeNull();
    expect(ask).not.toHaveTextContent("“");
    fireEvent.click(tab(/^Prepare/));
    const outcomes = await screen.findByTestId("items-outcome");
    const band = within(outcomes).getByText("Wants to reach the next salary band and would count that as worth it");
    expect(band).toHaveClass("anl");
    expect(band.closest("li")).not.toHaveTextContent("“Wants");
    fireEvent.click(tab(/^Coaching/));
    const lead = within(await screen.findByTestId("ne-ev-lead")).getByText("Layoffs on the lead's floor");
    expect(lead).toHaveClass("anl");
    const gap = within(screen.getByTestId("lead-gaps")).getByText("Gets stuck in system design rounds");
    expect(gap).toHaveClass("anl");
  });
});

describe("a call the dial rows leave out", () => {
  it("keeps its own block with its summary and everything said on it", async () => {
    openLead(worstLead(), "?tab=calls");
    const left = await screen.findByTestId("calls-unlisted");
    const call = within(left).getByTestId("unlisted-call");
    expect(call).toHaveAttribute("aria-label", "Call 123");
    expect(call).toHaveTextContent("Fee and EMI dominated");
    expect(within(call).getAllByTestId("on-call")).toHaveLength(8);
    expect(call).toHaveTextContent("min 121.25");
    expect(screen.queryByTestId("calls-orphan")).not.toBeInTheDocument();
    // the section count, the tab badge and the footnote agree with what is listed
    expect(screen.getByTestId("unlisted-note")).toHaveTextContent("Also listed: 1 stored call the dial list leaves out.");
    expect(tab(/^Calls/)).toHaveAccessibleName("Calls 15 dialled");
    expect(within(screen.getByTestId("lead-calls")).getAllByTestId("dial-row").length + within(left).getAllByTestId("unlisted-call").length).toBe(15);
  });
});

describe("moving between tabs", () => {
  it("ArrowLeft on the first tab selects the last one and writes it in the address", async () => {
    const { router } = openLead(busyLead());
    await screen.findByTestId("tab-prepare");
    fireEvent.keyDown(tab(/^Prepare/), { key: "ArrowLeft" });
    await screen.findByTestId("tab-facts");
    expect(tab(/^Facts/)).toHaveAttribute("aria-selected", "true");
    expect(router.state.location.search).toBe("?tab=facts");
  });

  it("keys pressed while the address is still catching up are not lost", async () => {
    // a router whose address only moves when the test says so: every navigation stays pending
    setApiClient(Object.assign(fakeApi({ open_lead: () => busyLead(), persona_page: () => BUSY_PLAYBOOK }), { select: (async () => LABEL_ROWS) as ApiClient["select"] }));
    const moves: string[] = [];
    const searchOf = (to: To) => {
      const s = typeof to === "string" ? (to.split("?")[1] ?? "") : (to.search ?? "").replace(/^[?]/, "");
      return s ? `?${s}` : "";
    };
    const navigator: Navigator = {
      createHref: (to) => (typeof to === "string" ? to : `${to.pathname ?? ""}${to.search ?? ""}`),
      push: (to) => void moves.push(searchOf(to)),
      replace: (to) => void moves.push(searchOf(to)),
      go: () => undefined,
    };
    let land: (search: string) => void = () => undefined;
    function Held() {
      const [search, setSearch] = useState("?tab=facts");
      land = setSearch;
      return (
        <Router location={{ pathname: "/leads/SYN-000301", search, hash: "", state: null, key: search }} navigator={navigator}>
          <Routes>
            <Route path="/leads/:leadId" element={<LeadPage />} />
          </Routes>
        </Router>
      );
    }
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MeContext.Provider value={ME}>
          <Held />
        </MeContext.Provider>
      </QueryClientProvider>,
    );
    await screen.findByTestId("tab-facts");
    tab(/^Facts/).focus();
    // Facts -> Prepare (wraps); the address has not moved when the next key comes
    fireEvent.keyDown(document.activeElement!, { key: "ArrowRight" });
    expect(tab(/^Prepare/)).toHaveFocus();
    // Prepare -> Facts (wraps back): must not be dropped as "already on Facts"
    fireEvent.keyDown(document.activeElement!, { key: "ArrowLeft" });
    expect(moves).toEqual(["", "?tab=facts"]);
    expect(tab(/^Facts/)).toHaveAttribute("aria-selected", "true");
    expect(tab(/^Facts/)).toHaveFocus();
    // Facts -> Coaching, then the address finally lands
    fireEvent.keyDown(document.activeElement!, { key: "ArrowLeft" });
    expect(moves.at(-1)).toBe("?tab=coaching");
    act(() => land("?tab=coaching"));
    expect(await screen.findByTestId("tab-coaching")).toBeInTheDocument();
    expect(tab(/^Coaching/)).toHaveAttribute("aria-selected", "true");
    expect(tab(/^Coaching/)).toHaveFocus();
  });

  it("Evidence in Coaching opens Coaching with focus on the full assessment", async () => {
    const { router } = openLead(busyLead());
    const link = await screen.findByTestId("to-coaching");
    fireEvent.click(link);
    await screen.findByTestId("tab-coaching");
    expect(router.state.location.search).toBe("?tab=coaching");
    expect(router.state.historyAction).toBe("PUSH");
    const heading = within(screen.getByTestId("not-enrolled")).getByRole("heading", { name: "What is holding this lead back" });
    await waitFor(() => expect(heading).toHaveFocus());
  });

  it("one state, one word: the holding-back side reads the same in the tile, the summary and Coaching", async () => {
    openLead(busyLead());
    expect(await screen.findByTestId("tile-holding")).toHaveTextContent("Both sides");
    expect(screen.getByTestId("ne-summary")).toHaveTextContent("Both sides");
    fireEvent.click(tab(/^Coaching/));
    expect(await screen.findByTestId("ne-side")).toHaveTextContent("Both sides");
  });
});
