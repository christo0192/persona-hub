import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it } from "vitest";
import { AppError } from "../../api/errors";
import type { AdvisorFactor, GapItem, LeadCard, LeadItem, NotEnrolled, NotEnrolledAssessment, OpenLead, PersonaPage, SkillGaps } from "../../api/types";
import { writeGate } from "../../state/writeGate";
import { ME, fakeApi, renderApp } from "../../test/fakes";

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

const call = (n: number, day: string) => ({
  call_id: `C-SYN-9-${n}`,
  call_id_kind: "other",
  call_no: n,
  started_at: `${day}T06:00:00+00:00`,
  duration_ms: 600_000,
  connected: true,
  connected_3min: true,
  pa_person_id: ME.person_id,
  pa_name: ME.name,
  analysis_state: "ready" as const,
  state_changed_at: null,
});

function lead(card: LeadCard | null, over: Partial<OpenLead> = {}): OpenLead {
  return {
    today: "2026-12-02",
    lead: {
      lead_id: "SYN-000009",
      sf_record_id: "00Q000000000000009",
      owner_person_id: ME.person_id,
      owner_name: ME.name,
      owner_name_raw: ME.name,
      manager_person_id: 1,
      manager_name: "Synthetic Manager 01",
      pod: "Pod Alpha",
      lead_status: "Follow up",
      status_bucket: "fu",
      stage: "followup",
      entry_date: "2026-10-01",
      sale_date: null,
      enrolled: false,
      prior_customer: false,
      l10x: false,
      calls: 3,
      connected_calls: 3,
      first_call_at: "2026-11-10T06:00:00+00:00",
      last_call_at: "2026-11-28T06:00:00+00:00",
      last_connected_at: "2026-11-28T06:00:00+00:00",
      followup_on: null,
      recontact_on: null,
      role_domain: "Synthetic domain: data",
      experience_band: "3-5 years",
      city: "Sample City North",
      channel: null,
      course: null,
      missing_since: null,
      synced_at: null,
    },
    state: { todo_state: "promise_open", todo_reason: null, promise_due: "2026-12-04" },
    persona: {
      persona_code: "P02",
      persona_suggested: null,
      placement: { anchor: { kind: "pain", category: "PAIN_C02", call_id: "C-SYN-9-2" }, how: "pain_anchor" },
      qualified_at: "2026-11-10T06:00:00+00:00",
      method: "synthetic",
      rules_version: null,
      changed_at: null,
    },
    insight: card
      ? {
          card,
          placement: null,
          prompt_version: null,
          taxonomy_version: null,
          rules_version: null,
          source_calls: null,
          analysed_through: "2026-08-11T20:00:00+00:00",
          analysed_at: null,
          calls_since_analysis: 0,
        }
      : null,
    items: [],
    exchanges: [],
    promises: [
      {
        promise_key: "pk-9",
        made_by: "advisor",
        what: "Send the synthetic brochure",
        quote: "Synthetic quote.",
        call_id: "C-SYN-9-3",
        call_no: 3,
        minute: 5,
        made_on: "2026-11-28",
        due: "2026-12-04",
        due_source: "stated",
        state: "open",
        resolved_by_call_id: null,
        mark: null,
        marked_at: null,
      },
    ],
    calls: [call(3, "2026-11-28"), call(2, "2026-11-20"), call(1, "2026-11-10")],
    activity: { rows: [], next_cursor: null },
    ...over,
  };
}

const PAGE: PersonaPage = {
  persona: {
    pid: "P02",
    name: "Synthetic persona 02",
    one_liner: null,
    portrait: null,
    rule: null,
    discovery_questions: ["Synthetic question"],
    how_to_sell: ["Synthetic selling note"],
    confirm_by_asking: null,
    mix_up_with: null,
    mix_up_with_name: null,
    mix_up_note: null,
    tier: null,
  },
  stats: null,
  approaches_as_of: null,
  approaches: [],
  snippets: [],
  facts: [],
  in_scope: { placed: 1, provisional: 0 },
};

const STORY = {
  text: "Synthetic story text.",
  what_changed: "Synthetic change.",
  as_of_call_id: "C-SYN-9-3",
  as_of_call_at: "2026-11-28T06:00:00+00:00",
  calls_covered: 3,
  model: "synthetic-model",
  stale: false,
};

function open(data: OpenLead, extra: Record<string, (a: object) => unknown> = {}) {
  const api = fakeApi({ open_lead: () => data, persona_page: () => PAGE, ...extra });
  renderApp("/leads/SYN-000009", { api });
  return api;
}

describe("the lead page overview", () => {
  it("opens with a fresh story", async () => {
    open(lead({ story: STORY }));
    expect(await screen.findByRole("heading", { name: "Story so far" })).toBeInTheDocument();
    expect(screen.getByText("after call 3 on 28 Nov")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "What changed on that call" })).toBeInTheDocument();
    expect(screen.queryByText("Not updated after the latest call")).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Lead SYN-000009" })).toBeInTheDocument();
  });

  it("marks a stale story", async () => {
    open(lead({ story: { ...STORY, stale: true } }));
    expect(await screen.findByText("Not updated after the latest call")).toBeInTheDocument();
  });

  it("dates what changed when the story is from an earlier call", async () => {
    open(lead({ story: { ...STORY, as_of_call_id: "C-SYN-9-2", as_of_call_at: "2026-11-20T06:00:00+00:00", calls_covered: 2 } }));
    expect(await screen.findByRole("heading", { name: "What changed on call 2, 20 Nov" })).toBeInTheDocument();
    expect(screen.queryByText("What changed on that call")).not.toBeInTheDocument();
  });

  it("shows the situation with its as-of date when there is no story", async () => {
    open(lead({ situation: "Synthetic situation." }));
    const sit = await screen.findByTestId("situation");
    expect(sit).toHaveTextContent("Synthetic situation.");
    expect(sit).toHaveTextContent("as of 12 Aug 2026");
    expect(screen.queryByTestId("story")).not.toBeInTheDocument();
  });

  it("says so when there is neither", async () => {
    open(lead({}));
    expect(await screen.findByTestId("no-story")).toHaveTextContent("No summary of the calls yet");
  });

  it("shows the same plain page for a lead that is missing or out of scope", async () => {
    renderApp("/leads/SYN-999999", { api: fakeApi({ open_lead: () => Promise.reject(new AppError("not_found")) }) });
    expect(await screen.findByTestId("lead-not-found")).toHaveTextContent("Lead not found");
  });

  it("shows the persona and its playbook", async () => {
    open(lead({}));
    const panel = await screen.findByTestId("persona-panel");
    expect(await within(panel).findByText("Synthetic selling note")).toBeInTheDocument();
    expect(within(panel).getByRole("link", { name: /Open full persona/ })).toHaveAttribute("href", "/personas/P02");
  });
});

describe("the lead's calls: conversations listed, dial totals from the lead row", () => {
  it("lists the calls that connected and says where the dial totals come from", async () => {
    const data = lead({});
    open({ ...data, lead: { ...data.lead, calls: 14, connected_calls: 3 } });
    const calls = await screen.findByTestId("lead-calls");
    expect(within(calls).getByRole("heading", { name: "Calls that connected" })).toBeInTheDocument();
    expect(within(calls).getAllByRole("row")).toHaveLength(4); // a header and three calls
    expect(within(calls).getByTestId("calls-note")).toHaveTextContent(
      "Calls that did not connect are not listed. In all, the CRM counts 14 calls dialled, 3 connected.",
    );
    expect(within(calls).queryByText(/The latest .* of 14 calls/)).not.toBeInTheDocument(); // never "3 of 14"
    const facts = screen.getByTestId("lf-calls");
    expect(facts).toHaveTextContent("Calls dialled");
    expect(facts).toHaveTextContent("14");
    expect(facts).toHaveTextContent("3 connected, as the CRM counts them");
  });

  it("says no call has connected when the lead was only dialled", async () => {
    const data = lead({});
    open({ ...data, lead: { ...data.lead, calls: 5, connected_calls: 0 }, calls: [] });
    const calls = await screen.findByTestId("lead-calls");
    expect(calls).toHaveTextContent("No call has connected yet");
    expect(within(calls).getByTestId("calls-note")).toHaveTextContent("the CRM counts 5 calls dialled, 0 connected");
  });

  it("counts connected calls since the last analysis", async () => {
    const data = lead({ situation: "Synthetic situation." });
    open({ ...data, insight: data.insight ? { ...data.insight, calls_since_analysis: 2 } : null });
    expect(await screen.findByTestId("calls-since")).toHaveTextContent("2 connected calls since the last analysis");
  });
});

describe("how the persona was placed", () => {
  it("shows the anchor object: the category's label, its kind and the call it came from", async () => {
    open(lead({}));
    const anchor = await screen.findByTestId("placement-anchor");
    await waitFor(() => expect(anchor).toHaveTextContent("Anchor: Synthetic pain 02 (a pain)"));
    expect(screen.getByTestId("placement-call")).toHaveTextContent("From call 2, 20 Nov");
  });

  it("still shows an anchor given as plain text, without a call", async () => {
    const data = lead({});
    data.persona = { ...data.persona!, placement: { anchor: "OBJ_C03" } };
    open(data);
    const anchor = await screen.findByTestId("placement-anchor");
    await waitFor(() => expect(anchor).toHaveTextContent("Anchor: Synthetic objection 03"));
    expect(anchor).not.toHaveTextContent("(a ");
    expect(screen.queryByTestId("placement-call")).not.toBeInTheDocument();
  });

  it("shows no anchor when the placement has none", async () => {
    const data = lead({});
    data.persona = { ...data.persona!, placement: { anchor: null, reason: "Synthetic reason" } };
    open(data);
    expect(await screen.findByTestId("placement")).toHaveTextContent("Synthetic reason");
    expect(screen.queryByTestId("placement-anchor")).not.toBeInTheDocument();
  });
});

const gapItem = (item_id: string, source: GapItem["source"], category: string | null, call = 2): GapItem => ({
  item_id,
  source,
  call_id: `C-SYN-9-${call}`,
  call_started_at: call === 2 ? "2026-11-20T06:00:00+00:00" : "2026-11-28T06:00:00+00:00",
  minute: 12,
  category,
  what: `Synthetic gap ${item_id}`,
  quote: `Synthetic quote ${item_id}`,
  is_primary: false,
});

function withGaps(skill_gaps: SkillGaps | undefined, items: LeadItem[] = []): OpenLead {
  return lead({ situation: "Synthetic situation." }, { skill_gaps, items });
}

describe("skill gaps on the lead page", () => {
  it("shows a match with the advisor's gap and the lead side's beside it, each labelled with quote and call", async () => {
    open(
      withGaps({
        agreement: "match",
        lead_gaps: 1,
        advisor_gaps: 1,
        gaps: [{ category: "GAP_C01", status: "match", item: gapItem("a1", "advisor_diagnosed", "GAP_C01", 3), lead_item: gapItem("g1", "ai_assessed", "GAP_C01") }],
      }),
    );
    const section = await screen.findByTestId("lead-gaps");
    expect(within(section).getByRole("heading", { name: "Skill gaps" })).toBeInTheDocument();
    expect(within(section).getByTestId("gaps-state")).toHaveTextContent("Matches");
    const sides = within(section).getAllByTestId("gap-side");
    expect(sides.map((s) => s.textContent)).toEqual([
      expect.stringMatching(/^Advisor named“Synthetic quote a1”Call 3, 28 Nov, minute 12$/),
      expect.stringMatching(/^AI assessed“Synthetic quote g1”Call 2, 20 Nov, minute 12The lead did not say this outright/),
    ]);
    expect(within(section).getByTestId("gap-status")).toHaveTextContent("Matches");
    expect(within(section).getByText("GAP_C01")).toBeInTheDocument(); // a code without a label shows as is
  });

  it("marks a mismatch in words and shows both sides in full", async () => {
    open(
      withGaps({
        agreement: "does_not_match",
        lead_gaps: 2,
        advisor_gaps: 1,
        gaps: [
          { category: "GAP_C01", status: "ai_only", item: gapItem("g1", "ai_assessed", "GAP_C01"), lead_item: null },
          { category: null, status: "ai_only", item: gapItem("g2", "self_stated", null), lead_item: null },
          { category: "GAP_C02", status: "advisor_only", item: gapItem("a1", "advisor_diagnosed", "GAP_C02"), lead_item: null },
        ],
      }),
    );
    const section = await screen.findByTestId("lead-gaps");
    const state = within(section).getByTestId("gaps-state");
    expect(state).toHaveTextContent("Does not match");
    expect(state).toHaveTextContent("Both are shown.");
    expect(within(section).getAllByTestId("gap-status").map((s) => s.textContent)).toEqual([
      "Lead's side only",
      "Lead's side only",
      "Advisor only",
    ]);
    expect(within(section).getAllByTestId("gap-side").map((s) => s.querySelector(".gp-t")?.textContent)).toEqual([
      "AI assessed",
      "Lead said",
      "Advisor named",
    ]);
    expect(within(section).getByText("Not tagged")).toBeInTheDocument(); // the uncoded gap
  });

  it("says when the advisor named none, and when only the advisor named one", async () => {
    open(
      withGaps({
        agreement: "ai_only",
        lead_gaps: 1,
        advisor_gaps: 0,
        gaps: [{ category: "GAP_C01", status: "ai_only", item: gapItem("g1", "self_stated", "GAP_C01"), lead_item: null }],
      }),
    );
    expect(await screen.findByTestId("gaps-state")).toHaveTextContent("Advisor named none");
  });

  it("labels a gap only the advisor named", async () => {
    open(
      withGaps({
        agreement: "advisor_only",
        lead_gaps: 0,
        advisor_gaps: 1,
        gaps: [{ category: "GAP_C02", status: "advisor_only", item: gapItem("a1", "advisor_diagnosed", "GAP_C02"), lead_item: null }],
      }),
    );
    const section = await screen.findByTestId("lead-gaps");
    expect(within(section).getByTestId("gaps-state")).toHaveTextContent("Advisor only");
    expect(within(section).getByTestId("gap-side")).toHaveTextContent("Advisor named");
  });

  it("has a plain empty state", async () => {
    open(withGaps({ agreement: "none", lead_gaps: 0, advisor_gaps: 0, gaps: [] }));
    const section = await screen.findByTestId("lead-gaps");
    expect(within(section).getByTestId("gaps-empty")).toHaveTextContent("No skill gap found on the calls yet");
    expect(within(section).queryByTestId("gaps-state")).not.toBeInTheDocument();
  });

  it("keeps gaps out of what the lead said, and lists stored gaps when the server has no comparison", async () => {
    const items: LeadItem[] = [
      {
        item_id: "x1",
        call_id: "C-SYN-9-2",
        call_started_at: "2026-11-20T06:00:00+00:00",
        kind: "gap",
        category: "GAP_C01",
        quote: "Synthetic assessed line",
        minute: 3,
        is_primary: false,
        method: "synthetic",
        provisional: false,
        what: null,
        source: "ai_assessed",
        detail: { gap_source: "ai_assessed", confidence: "high" },
      },
    ];
    open(withGaps(undefined, items));
    const section = await screen.findByTestId("lead-gaps");
    expect(within(section).getByTestId("gap-side")).toHaveTextContent("AI assessed");
    expect(within(section).queryByTestId("gaps-state")).not.toBeInTheDocument();
    expect(screen.getByTestId("lead-items")).not.toHaveTextContent("Synthetic assessed line");
    expect(screen.getByTestId("lead-items")).toHaveTextContent("No quoted items yet");
  });
});

describe("promises on the lead page", () => {
  it("marks a promise as sent at once", async () => {
    let calls = 0;
    const data = lead({});
    open(data, {
      mark_promise: (a) => {
        calls += 1;
        // The server keeps the mark, so the reload after the write shows it too.
        data.promises = data.promises.map((p) => ({ ...p, mark: "sent", marked_at: "2026-12-02T06:00:00Z" }));
        expect(a).toEqual({ p_lead_id: "SYN-000009", p_promise_key: "pk-9", p_mark: "sent" });
        return { ok: true, lead_id: "SYN-000009", promise_key: "pk-9", mark: "sent" };
      },
    });
    const card = await screen.findByTestId("lead-promises");
    fireEvent.click(within(card).getByRole("button", { name: "Mark as sent" }));
    expect(await within(card).findByText("Sent")).toBeInTheDocument();
    expect(calls).toBe(1);
  });

  it("puts the promise back when the call fails", async () => {
    open(lead({}), { mark_promise: () => Promise.reject(new AppError("rate_limited")) });
    const card = await screen.findByTestId("lead-promises");
    fireEvent.click(within(card).getByRole("button", { name: "Not needed" }));
    expect(await within(card).findByRole("alert")).toHaveTextContent("Not saved.");
    expect(within(card).getByRole("button", { name: "Mark as sent" })).toBeEnabled();
    expect(within(card).getByTestId("promise-line")).toHaveTextContent("Due 4 Dec, in 2 days");
  });

  it("is read only for someone who is neither owner nor manager", async () => {
    open(lead({}), { me: () => ({ ...ME, person_id: 99, role: "leadership", scope: "all" }) });
    expect(await screen.findByTestId("lead-read-only")).toHaveTextContent("Read only");
    const card = screen.getByTestId("lead-promises");
    expect(within(card).queryByRole("button", { name: "Mark as sent" })).not.toBeInTheDocument();
  });

  it("disables marking while writes are paused", async () => {
    open(lead({}), { me: () => ({ ...ME, maintenance: true }) });
    const card = await screen.findByTestId("lead-promises");
    await waitFor(() => expect(within(card).getByRole("button", { name: "Mark as sent" })).toBeDisabled());
  });
});

// ---------------------------------------------------------------------------
// Why the lead has not enrolled (docs/api.md "Why not enrolled"): every state, and the advisor's
// side call by call, apart from what the lead said
// ---------------------------------------------------------------------------

const factor = (id: string, n: number, day: string, over: Partial<AdvisorFactor> = {}): AdvisorFactor => ({
  factor_id: id,
  call_id: `C-SYN-9-${n}`,
  call_no: n,
  call_started_at: `${day}T06:00:00+00:00`,
  minute: 7,
  category: "ADV_C01",
  label: "Synthetic advisor factor",
  what: `Synthetic factor ${id}`,
  quote: `Synthetic advisor quote ${id}`,
  quote_speaker: "advisor",
  is_primary: false,
  ...over,
});

const ASSESSMENT: NotEnrolledAssessment = {
  side: "both",
  lead_reason: { code: "OBJ_C01", label: "Synthetic fee objection" },
  advisor_reason: { code: "ADV_C01", label: "Synthetic advisor factor" },
  reasoning: "Synthetic reasoning: the fee weighs on the lead and a question went unanswered.",
  confidence: "medium",
  stale: false,
  call_id: "C-SYN-9-3",
  call_no: 3,
  call_started_at: "2026-11-28T06:00:00+00:00",
  written_at: "2026-11-28T09:00:00+00:00",
  model: "synthetic-model",
  evidence: {
    lead: [
      {
        item_id: "o1",
        call_id: "C-SYN-9-2",
        call_no: 2,
        call_started_at: "2026-11-20T06:00:00+00:00",
        minute: 4,
        speaker: "lead",
        what: "fee too high",
        quote: "Synthetic lead fee quote",
        outcome: "pushback",
      },
    ],
    advisor: [
      {
        factor_id: "f1",
        call_id: "C-SYN-9-3",
        call_no: 3,
        call_started_at: "2026-11-28T06:00:00+00:00",
        minute: 7,
        speaker: "lead",
        what: "question left open",
        quote: "Synthetic unanswered lead question",
      },
    ],
  },
};

function withNote(not_enrolled: NotEnrolled | null | undefined, over: Partial<OpenLead["lead"]> = {}): OpenLead {
  const base = lead({ situation: "Synthetic situation." }, { not_enrolled });
  return { ...base, lead: { ...base.lead, ...over } };
}

describe("why the lead has not enrolled", () => {
  it("shows a lost lead's assessment: side in words, reasons, reasoning, AI marking, evidence with links", async () => {
    open(
      withNote(
        { state: "lost", assessment: ASSESSMENT, advisor_factors: [factor("f1", 3, "2026-11-28", { quote_speaker: "lead", is_primary: true })] },
        { status_bucket: "ni", stage: "lost" },
      ),
    );
    const section = await screen.findByTestId("not-enrolled");
    expect(within(section).getByRole("heading", { name: "Why this lead was lost" })).toBeInTheDocument();
    expect(within(section).getByTestId("ne-side")).toHaveTextContent("Both");
    const reasons = within(section).getByTestId("ne-reasons");
    expect(reasons).toHaveTextContent("On the lead's sideSynthetic fee objection");
    expect(reasons).toHaveTextContent("On the advisor's sideSynthetic advisor factor");
    expect(within(section).getByTestId("ne-reasoning")).toHaveTextContent("Synthetic reasoning: the fee weighs");
    expect(within(section).getByTestId("ne-ai")).toHaveTextContent("AI assessment, medium confidence. Written on 28 Nov, after call 3.");
    expect(within(section).queryByTestId("ne-stale")).not.toBeInTheDocument();
    const leadEv = within(section).getByTestId("ne-ev-lead");
    expect(leadEv).toHaveTextContent("The lead said“Synthetic lead fee quote”Call 2, 20 Nov, minute 4. Advisor's reply: Pushed back");
    expect(within(leadEv).getByRole("link", { name: "Call 2, 20 Nov, minute 4" })).toHaveAttribute("href", "/calls/C-SYN-9-2");
    const adv = within(section).getByTestId("ne-ev-advisor");
    expect(adv).toHaveTextContent("The lead said, and got no answer“Synthetic unanswered lead question”Call 3, 28 Nov, minute 7");
    expect(within(adv).getByRole("link", { name: "Call 3, 28 Nov, minute 7" })).toHaveAttribute("href", "/calls/C-SYN-9-3");
  });

  it("heads an open lead differently and has a plain empty state before the first assessment", async () => {
    open(withNote({ state: "open", assessment: null, advisor_factors: [] }));
    const section = await screen.findByTestId("not-enrolled");
    expect(within(section).getByRole("heading", { name: "What is holding this lead back" })).toBeInTheDocument();
    expect(within(section).getByTestId("ne-empty")).toHaveTextContent("No assessment yet. It is written when the next call is analysed.");
    expect(screen.getByTestId("advisor-side-empty")).toHaveTextContent("Nothing found on the advisor's side on the calls so far");
  });

  it("says when the calls do not make it clear (the model named no reason) and marks a stale assessment", async () => {
    const unclear = { ...ASSESSMENT, side: "unclear" as const, lead_reason: null, advisor_reason: null, stale: true, evidence: { lead: [], advisor: [] } };
    open(withNote({ state: "open", assessment: unclear, advisor_factors: [] }));
    const section = await screen.findByTestId("not-enrolled");
    expect(within(section).getByTestId("ne-side")).toHaveTextContent("Not clear from the calls");
    expect(within(section).getByTestId("ne-reasons")).toHaveTextContent("On the lead's sideNothing named");
    expect(within(section).getByTestId("ne-reasons")).toHaveTextContent("On the advisor's sideNothing named");
    expect(within(section).getByTestId("ne-stale")).toHaveTextContent("Not updated after the latest call");
    expect(within(section).queryByTestId("ne-ev-lead")).not.toBeInTheDocument();
    expect(within(section).queryByTestId("ne-ev-advisor")).not.toBeInTheDocument();
  });

  it("shows nothing about not enrolling for an enrolled lead", async () => {
    open(withNote(null, { enrolled: true, stage: "enrolled" }));
    await screen.findByTestId("lead-overview");
    expect(screen.queryByTestId("not-enrolled")).not.toBeInTheDocument();
    expect(screen.queryByTestId("advisor-side")).not.toBeInTheDocument();
    expect(screen.queryByText(/holding this lead back|was lost/)).not.toBeInTheDocument();
  });

  it("shows nothing for an enrolled lead even if a note arrives", async () => {
    open(withNote({ state: "open", assessment: ASSESSMENT, advisor_factors: [factor("f1", 3, "2026-11-28")] }, { enrolled: true }));
    await screen.findByTestId("lead-overview");
    expect(screen.queryByTestId("not-enrolled")).not.toBeInTheDocument();
    expect(screen.queryByTestId("advisor-side")).not.toBeInTheDocument();
  });

  it("shows nothing when the server is older than the note", async () => {
    open(lead({ situation: "Synthetic situation." }));
    await screen.findByTestId("lead-overview");
    expect(screen.queryByTestId("not-enrolled")).not.toBeInTheDocument();
    expect(screen.queryByTestId("advisor-side")).not.toBeInTheDocument();
  });

  it("lists the advisor's side call by call under its own heading, never under what the lead said", async () => {
    const factors = [
      factor("f3", 3, "2026-11-28", { is_primary: true }),
      factor("f4", 3, "2026-11-28", { quote_speaker: "lead", category: null, label: null, minute: null }),
      factor("f2", 2, "2026-11-20"),
    ];
    open(withNote({ state: "open", assessment: null, advisor_factors: factors }));
    const section = await screen.findByTestId("advisor-side");
    expect(within(section).getByRole("heading", { name: "What the advisor said or did not do, by call" })).toBeInTheDocument();
    const calls = within(section).getAllByTestId("advisor-call");
    expect(calls.map((c) => within(c).getByRole("heading").textContent)).toEqual(["Call 3, 28 Nov", "Call 2, 20 Nov"]);
    const rows = within(calls[0] as HTMLElement).getAllByTestId("advisor-factor");
    expect(rows[0]).toHaveTextContent("Synthetic advisor factorSynthetic factor f3The advisor said“Synthetic advisor quote f3”Minute 7. Main one");
    expect(rows[1]).toHaveTextContent("Not taggedSynthetic factor f4The lead said, and got no answer“Synthetic advisor quote f4”");
    expect(within(section).getByText("AI assessment of each call, not something the lead said.")).toBeInTheDocument();
    // what the lead said holds none of them
    expect(within(screen.getByTestId("lead-items")).queryByText(/Synthetic advisor quote/)).not.toBeInTheDocument();
  });
});
