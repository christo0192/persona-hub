import { describe, expect, it } from "vitest";
import type { AdvisorFactor, GapItem, LeadCall, LeadDial, LeadDials, LeadCard, LeadItem, LeadPromise, LeadStory, NotEnrolledAssessment, SkillGaps } from "../../api/types";
import {
  anchorCallWords,
  canMarkPromises,
  dayEntryView,
  dayTimes,
  dayTitle,
  dialCallWords,
  dialListView,
  dialsComplete,
  dialsNote,
  dialWhen,
  paWords,
  sameMinute,
  duration,
  evidenceWhere,
  factorsByCall,
  NOT_ENROLLED_SIDE,
  notEnrolledView,
  reasonWords,
  speakerWords,
  GAP_SOURCE,
  isOpenPromise,
  itemWhere,
  madeByWords,
  placementAnchor,
  promiseSource,
  promiseView,
  skillGapsView,
  sortPromises,
  storyView,
} from "./logic";

const call = (n: number, day: string): LeadCall => ({
  call_id: `C-SYN-1-${n}`,
  call_id_kind: "other",
  call_no: n,
  started_at: `${day}T06:00:00+00:00`,
  duration_ms: 600_000,
  connected: true,
  connected_3min: true,
  pa_person_id: 7,
  pa_name: "Synthetic Advisor 007",
  analysis_state: "ready",
  state_changed_at: null,
});
// Newest first, as api.open_lead returns them.
const CALLS = [call(3, "2026-11-28"), call(2, "2026-11-20"), call(1, "2026-11-10")];

const story = (over: Partial<LeadStory> = {}): LeadStory => ({
  text: "Synthetic story.",
  what_changed: "Synthetic change.",
  as_of_call_id: "C-SYN-1-3",
  as_of_call_at: "2026-11-28T06:00:00+00:00",
  calls_covered: 3,
  model: "synthetic-model",
  stale: false,
  ...over,
});

describe("storyView: what the overview opens with", () => {
  it("fresh story after the latest call", () => {
    const v = storyView({ story: story(), situation: "Synthetic situation." }, CALLS, "2026-11-28T06:00:00Z");
    expect(v.kind).toBe("story");
    if (v.kind !== "story") return;
    expect(v.story.stale).toBe(false);
    expect(v.latestCallId).toBe("C-SYN-1-3");
    expect(v.story.as_of_call_id).toBe(v.latestCallId);
  });

  it("stale story stays a story, flagged stale", () => {
    const v = storyView({ story: story({ stale: true }) }, CALLS, null);
    expect(v.kind === "story" && v.story.stale).toBe(true);
  });

  it("story written after an earlier call keeps its own call, not the latest", () => {
    const v = storyView({ story: story({ as_of_call_id: "C-SYN-1-2", as_of_call_at: "2026-11-20T06:00:00+00:00", calls_covered: 2 }) }, CALLS, null);
    expect(v.kind).toBe("story");
    if (v.kind !== "story") return;
    expect(v.latestCallId).toBe("C-SYN-1-3");
    expect(v.story.as_of_call_id).not.toBe(v.latestCallId);
  });

  it("no story but a situation: the paragraph with its as-of date (IST)", () => {
    const v = storyView({ situation: "  Synthetic situation.  " }, CALLS, "2026-08-11T20:00:00+00:00");
    expect(v).toEqual({ kind: "situation", text: "Synthetic situation.", asOf: "2026-08-12" });
  });

  it("a story without text is ignored and the situation shows", () => {
    const card = { story: { ...story(), text: "" }, situation: "Synthetic situation." } as LeadCard;
    expect(storyView(card, CALLS, null).kind).toBe("situation");
  });

  it("neither: the per-call one-line timeline, oldest call first", () => {
    const card: LeadCard = {
      situation: null,
      call_summaries: [
        { call_id: "C-SYN-1-2", started_at: "2026-11-20T06:00:00Z", summary: "Synthetic summary two." },
        { call_id: "C-SYN-1-1", started_at: "2026-11-10T06:00:00Z", summary: "Synthetic summary one." },
        { call_id: "C-SYN-1-3", started_at: "2026-11-28T06:00:00Z", summary: "" },
      ],
    };
    const v = storyView(card, CALLS, null);
    expect(v.kind).toBe("timeline");
    if (v.kind !== "timeline") return;
    expect(v.rows.map((r) => r.call_id)).toEqual(["C-SYN-1-1", "C-SYN-1-2"]);
  });

  it("nothing at all, or no card", () => {
    expect(storyView({}, CALLS, null)).toEqual({ kind: "none" });
    expect(storyView(null, [], null)).toEqual({ kind: "none" });
  });
});

const promise = (over: Partial<LeadPromise> = {}): LeadPromise => ({
  promise_key: "pk-1",
  made_by: "advisor",
  what: "Send the synthetic brochure",
  quote: "Synthetic quote.",
  call_id: "C-SYN-1-3",
  call_no: 3,
  minute: 24,
  made_on: "2026-11-28",
  due: "2026-12-02",
  due_source: "stated",
  state: "open",
  resolved_by_call_id: null,
  mark: null,
  marked_at: null,
  ...over,
});

describe("promise wording and due dates", () => {
  const TODAY = "2026-12-02";

  it("due today", () => {
    expect(promiseView(promise(), TODAY)).toMatchObject({ label: "Due today", tone: "warn", line: "Due today", open: true });
  });

  it("overdue, with how many days", () => {
    expect(promiseView(promise({ due: "2026-11-30" }), TODAY)).toMatchObject({ label: "Overdue", tone: "bad", line: "Was due 30 Nov, 2 days ago" });
    expect(promiseView(promise({ due: "2026-12-01" }), TODAY).line).toBe("Was due 1 Dec, 1 day ago");
  });

  it("due later: tomorrow, then in N days", () => {
    expect(promiseView(promise({ due: "2026-12-03" }), TODAY)).toMatchObject({ label: "Open", line: "Due tomorrow, 3 Dec" });
    expect(promiseView(promise({ due: "2026-12-07" }), TODAY).line).toBe("Due 7 Dec, in 5 days");
  });

  it("says when the due date is the 2-working-day default", () => {
    expect(promiseView(promise({ due_source: "default_2_working_days", due: "2026-12-04" }), TODAY).line).toBe(
      "Due 4 Dec, in 2 days. No date was given, so it is due 2 working days after the call",
    );
  });

  it("closed: marked sent, marked not needed, kept on a call, replaced", () => {
    expect(promiseView(promise({ mark: "sent", marked_at: "2026-12-01T10:00:00Z" }), TODAY)).toMatchObject({ label: "Sent", line: "Marked as sent on 1 Dec", open: false });
    expect(promiseView(promise({ mark: "not_needed", marked_at: "2026-12-01T20:00:00Z" }), TODAY)).toMatchObject({ label: "Not needed", line: "Marked as not needed on 2 Dec" });
    expect(promiseView(promise({ state: "kept_in_call" }), TODAY)).toMatchObject({ label: "Kept", open: false });
    expect(promiseView(promise({ state: "superseded" }), TODAY)).toMatchObject({ label: "Replaced", open: false });
  });

  it("who made it and where", () => {
    expect(madeByWords(promise())).toBe("The advisor promised");
    expect(madeByWords(promise({ made_by: "lead" }))).toBe("The lead promised");
    expect(promiseSource(promise())).toBe("Call 3, 28 Nov, minute 24");
    expect(promiseSource(promise({ call_no: null, minute: null }))).toBe("On a call, 28 Nov");
  });

  it("open first by due date, then closed newest first", () => {
    const rows = [
      promise({ promise_key: "a", mark: "sent", made_on: "2026-11-01" }),
      promise({ promise_key: "b", due: "2026-12-05" }),
      promise({ promise_key: "c", due: "2026-11-29" }),
      promise({ promise_key: "d", state: "kept_in_call", made_on: "2026-11-20" }),
    ];
    expect(sortPromises(rows).map((p) => p.promise_key)).toEqual(["c", "b", "d", "a"]);
    expect(rows.filter(isOpenPromise).map((p) => p.promise_key)).toEqual(["b", "c"]);
  });

  it("only the owner and the owner's manager may mark", () => {
    const lead = { owner_person_id: 7, manager_person_id: 3 };
    expect(canMarkPromises({ person_id: 7 }, lead)).toBe(true);
    expect(canMarkPromises({ person_id: 3 }, lead)).toBe(true);
    expect(canMarkPromises({ person_id: 9 }, lead)).toBe(false);
    expect(canMarkPromises({ person_id: null }, lead)).toBe(false);
    expect(canMarkPromises({ person_id: null }, { owner_person_id: null, manager_person_id: null })).toBe(false);
  });
});

describe("small words", () => {
  it("durations", () => {
    expect(duration(45_000)).toBe("45 s");
    expect(duration(1_272_000)).toBe("21 min");
    expect(duration(null)).toBe("");
  });

  it("where an item was said", () => {
    const nos = new Map([["C-SYN-1-2", 2]]);
    expect(itemWhere({ call_id: "C-SYN-1-2", call_started_at: "2026-11-20T06:00:00Z", minute: 7 }, nos)).toBe("Call 2, 20 Nov, minute 7");
    expect(itemWhere({ call_id: "C-OLD", call_started_at: null, minute: null }, nos)).toBe("On a call");
  });
});

describe("placementAnchor", () => {
  it("reads the object the worker and the importer write", () => {
    expect(placementAnchor({ anchor: { kind: "pain", category: "PAIN_C02", call_id: "C-SYN-1-2" } })).toEqual({
      category: "PAIN_C02",
      kind: "pain",
      callId: "C-SYN-1-2",
    });
    expect(placementAnchor({ anchor: { kind: "motivation", category: "MOT_C04", call_id: null } })).toEqual({
      category: "MOT_C04",
      kind: "motivation",
      callId: null,
    });
  });

  it("still accepts a category given as plain text", () => {
    expect(placementAnchor({ anchor: " PAIN_C02 " })).toEqual({ category: "PAIN_C02", kind: null, callId: null });
  });

  it("is null when there is no usable anchor", () => {
    expect(placementAnchor(null)).toBeNull();
    expect(placementAnchor({})).toBeNull();
    expect(placementAnchor({ anchor: null })).toBeNull();
    expect(placementAnchor({ anchor: "  " })).toBeNull();
    expect(placementAnchor({ anchor: { kind: "pain", category: "", call_id: "C-SYN-1-2" } })).toBeNull();
    expect(placementAnchor({ anchor: ["PAIN_C02"] } as never)).toBeNull();
  });
});

const gapItem = (item_id: string, source: GapItem["source"], category: string | null = "GAP_C01"): GapItem => ({
  item_id,
  source,
  call_id: "C-SYN-1-2",
  call_started_at: "2026-11-20T06:00:00+00:00",
  minute: 4,
  category,
  what: `Synthetic gap ${item_id}`,
  quote: `Synthetic quote ${item_id}`,
  is_primary: false,
});

const leadItem = (item_id: string, source: LeadItem["source"], detail: LeadItem["detail"]): LeadItem => ({
  item_id,
  call_id: "C-SYN-1-2",
  call_started_at: "2026-11-20T06:00:00+00:00",
  kind: "gap",
  category: "GAP_C01",
  quote: `Synthetic quote ${item_id}`,
  minute: 4,
  is_primary: false,
  method: "synthetic",
  provisional: false,
  what: null,
  source,
  detail,
});

describe("skillGapsView: the server's comparison in words", () => {
  it("puts each agreement into a label, a tone and a sentence", () => {
    const words = (agreement: SkillGaps["agreement"]) =>
      skillGapsView({ agreement, lead_gaps: 1, advisor_gaps: 1, gaps: [] }, []).state;
    expect(words("match")).toMatchObject({ label: "Matches", tone: "ok" });
    expect(words("does_not_match")).toMatchObject({ label: "Does not match", tone: "warn" });
    expect(words("does_not_match")?.line).toContain("Both are shown");
    expect(words("ai_only")).toMatchObject({ label: "Advisor named none" });
    expect(words("advisor_only")).toMatchObject({ label: "Advisor only" });
    expect(words("none")).toMatchObject({ label: "None found" });
  });

  it("shows the advisor's gap first and the lead side's beside it on a match, in the server's order", () => {
    const v = skillGapsView(
      {
        agreement: "match",
        lead_gaps: 2,
        advisor_gaps: 1,
        gaps: [
          { category: "GAP_C01", status: "match", item: gapItem("a1", "advisor_diagnosed"), lead_item: gapItem("g1", "ai_assessed") },
          { category: null, status: "ai_only", item: gapItem("g2", "self_stated", null), lead_item: null },
        ],
      },
      [],
    );
    expect(v.rows.map((r) => [r.status, r.category, r.sides.map((s) => GAP_SOURCE[s.source])])).toEqual([
      ["Matches", "GAP_C01", ["Advisor named", "AI assessed"]],
      ["Lead's side only", null, ["Lead said"]],
    ]);
  });

  it("lists both sides on a mismatch", () => {
    const v = skillGapsView(
      {
        agreement: "does_not_match",
        lead_gaps: 1,
        advisor_gaps: 1,
        gaps: [
          { category: "GAP_C01", status: "ai_only", item: gapItem("g1", "ai_assessed"), lead_item: null },
          { category: "GAP_C02", status: "advisor_only", item: gapItem("a1", "advisor_diagnosed", "GAP_C02"), lead_item: null },
        ],
      },
      [],
    );
    expect(v.state?.label).toBe("Does not match");
    expect(v.rows.map((r) => [r.status, r.sides[0]?.source])).toEqual([
      ["Lead's side only", "ai_assessed"],
      ["Advisor only", "advisor_diagnosed"],
    ]);
  });

  it("without a comparison from the server, lists the stored gaps by source and nothing else", () => {
    const v = skillGapsView(undefined, [
      leadItem("s1", "stated", { gap_source: "self_stated" }),
      leadItem("s2", "stated", {}),
      leadItem("x1", "ai_assessed", { gap_source: "ai_assessed", confidence: "high" }),
      leadItem("a1", "advisor_turn", { gap_source: "advisor_diagnosed" }),
      leadItem("a2", "stated", { gap_source: "advisor_diagnosed" }),
      leadItem("n1", "advisor_turn", { gap_source: "self_stated" }),
    ]);
    expect(v.state).toBeNull();
    expect(v.rows.map((r) => [r.sides[0]?.item_id, r.sides[0]?.source, r.status])).toEqual([
      ["s1", "self_stated", null],
      ["s2", "self_stated", null],
      ["x1", "ai_assessed", null],
      ["a1", "advisor_diagnosed", null],
      ["a2", "advisor_diagnosed", null],
    ]);
  });
});

describe("anchorCallWords", () => {
  it("names the call on the page it came from", () => {
    expect(anchorCallWords("C-SYN-1-2", CALLS)).toBe("From call 2, 20 Nov");
  });

  it("says an earlier call when the call is older than the calls listed", () => {
    expect(anchorCallWords("C-SYN-1-99", CALLS)).toBe("From an earlier call");
  });

  it("says nothing when the anchor names no call", () => {
    expect(anchorCallWords(null, CALLS)).toBeNull();
  });
});

describe("why the lead has not enrolled", () => {
  const A: NotEnrolledAssessment = {
    side: "advisor",
    lead_reason: null,
    advisor_reason: { code: "ADV_C02", label: null },
    reasoning: "Synthetic reasoning.",
    confidence: "low",
    stale: false,
    call_id: "C-SYN-1-2",
    call_no: 2,
    call_started_at: "2026-11-20T06:00:00+00:00",
    written_at: null,
    model: null,
    evidence: { lead: [], advisor: [] },
  };
  const open = { enrolled: false, stage: "followup" as const };

  it("is nothing for an enrolled lead, by flag or by stage, and for an older server", () => {
    const n = { state: "open" as const, assessment: A, advisor_factors: [] };
    expect(notEnrolledView(n, { enrolled: true, stage: "followup" })).toBeNull();
    expect(notEnrolledView(n, { enrolled: false, stage: "enrolled" })).toBeNull();
    expect(notEnrolledView(null, open)).toBeNull();
    expect(notEnrolledView(undefined, open)).toBeNull();
  });

  it("heads by state and has an empty state", () => {
    expect(notEnrolledView({ state: "lost", assessment: null, advisor_factors: [] }, open)).toEqual({ heading: "Why this lead was lost", assessment: null });
    expect(notEnrolledView({ state: "open", assessment: null, advisor_factors: [] }, open)?.heading).toBe("What is holding this lead back");
  });

  it("puts every side, reason and the note into words", () => {
    const v = notEnrolledView({ state: "open", assessment: A, advisor_factors: [] }, open)?.assessment;
    expect(v?.side).toEqual(NOT_ENROLLED_SIDE.advisor);
    expect(v?.side.label).toBe("From the advisor's side");
    expect([v?.leadReason, v?.advisorReason]).toEqual(["Nothing named", "ADV_C02"]);
    expect(v?.note).toBe("AI assessment, low confidence. Written after call 2.");
    expect(Object.values(NOT_ENROLLED_SIDE).map((x) => x.label)).toEqual(["From the lead's side", "From the advisor's side", "Both sides", "Not clear from the calls"]);
    expect(reasonWords({ code: "none", label: null })).toBe("A reason that fits no category");
    expect(reasonWords({ code: "OBJ_C01", label: "Synthetic label" })).toBe("Synthetic label");
    const dated = notEnrolledView({ state: "open", assessment: { ...A, written_at: "2026-11-28T20:00:00+00:00", call_no: null }, advisor_factors: [] }, open);
    expect(dated?.assessment?.note).toBe("AI assessment, low confidence. Written on 29 Nov."); // IST date
  });

  it("names whose words a quote is", () => {
    expect(speakerWords("advisor", true)).toBe("The advisor said");
    expect(speakerWords("lead", true)).toBe("The lead said, and got no answer");
    expect(speakerWords("lead", false)).toBe("The lead said");
    expect(evidenceWhere({ call_no: null, call_started_at: null, minute: 3 })).toBe("On a call, minute 3");
  });

  it("groups the advisor's side by call in the server's order", () => {
    const f = (id: string, n: number | null, call: string): AdvisorFactor => ({
      factor_id: id,
      call_id: call,
      call_no: n,
      call_started_at: "2026-11-20T06:00:00+00:00",
      minute: null,
      category: null,
      label: null,
      what: id,
      quote: id,
      quote_speaker: "advisor",
      is_primary: false,
    });
    const groups = factorsByCall([f("a", 3, "c3"), f("b", 3, "c3"), f("c", null, "old")]);
    expect(groups.map((g) => [g.title, g.rows.map((r) => r.factor_id)])).toEqual([
      ["Call 3, 20 Nov", ["a", "b"]],
      ["A call, 20 Nov", ["c"]],
    ]);
    expect(factorsByCall(undefined)).toEqual([]);
  });
});

// ---------------------------------------------------------------------------
// Every dialled call
// ---------------------------------------------------------------------------

const dialRow = (n: number, over: Partial<LeadDial> = {}): LeadDial => ({
  kind: "attempt",
  call_id: null,
  call_no: null,
  started_at: new Date(Date.UTC(2026, 11, 2, 4, 0) - n * 3_600_000).toISOString(),
  duration_ms: 0,
  connected: false,
  pa_person_id: null,
  pa_name: null,
  analysis_state: null,
  ...over,
});

const dialsOf = (rows: LeadDial[], listed = rows.length): LeadDials => ({ complete: true, kept_from: "2026-06-08", listed, rows });

describe("dialsNote: what is listed against the CRM's count", () => {
  it("says every call is listed when the counts agree", () => {
    expect(dialsNote(29, 3, 29, "2026-06-08")).toBe("All 29 calls dialled are listed, 3 connected, as the CRM counts them. Times are IST.");
    expect(dialsNote(1, 1, 1, "2026-06-08")).toBe("The 1 call dialled is listed, connected, as the CRM counts it. Times are IST.");
    expect(dialsNote(1, 0, 1, "2026-06-08")).toBe("The 1 call dialled is listed, not connected, as the CRM counts it. Times are IST.");
  });

  it("names the kept-from date when fewer are listed", () => {
    expect(dialsNote(29, 3, 27, "2026-06-08")).toBe(
      "27 of the 29 calls the CRM counts as dialled are listed, 3 connected. Calls that did not connect are kept from 8 Jun 2026; any others the CRM counts are not in its call log. Times are IST.",
    );
  });

  it("gives the CRM's own count when more are listed, and nothing when there is nothing", () => {
    expect(dialsNote(29, 3, 31, "2026-06-08")).toBe("31 calls are listed. The CRM's own count is 29 dialled, 3 connected. Times are IST.");
    expect(dialsNote(0, 0, 1, null)).toBe("1 call is listed. The CRM's own count is 0 dialled, 0 connected. Times are IST.");
    expect(dialsNote(0, 0, 0, null)).toBeNull();
  });

  it("uses no em dash or double hyphen", () => {
    for (const n of [dialsNote(29, 3, 27, "2026-06-08"), dialsNote(29, 3, 31, null), dialsNote(2, 1, 2, null)]) {
      expect(n).not.toMatch(/\u2014|--/);
    }
  });
});

describe("dialCallWords", () => {
  it("words a stored call that connected, and one not marked connected", () => {
    expect(dialCallWords({ kind: "call", call_no: 3, connected: true, duration_ms: 720_000 })).toEqual({ main: "Call 3", second: "Connected, 12 min", notMarked: false });
    expect(dialCallWords({ kind: "call", call_no: null, connected: true, duration_ms: null })).toEqual({ main: "Call", second: "Connected", notMarked: false });
    expect(dialCallWords({ kind: "call", call_no: 4, connected: false, duration_ms: 61_000 })).toEqual({
      main: "Call 4",
      second: "Not marked connected, 1 min",
      notMarked: true,
    });
  });

  it("words a dial that did not connect, with and without a duration", () => {
    expect(dialCallWords({ kind: "attempt", call_no: null, connected: false, duration_ms: 20_000 })).toEqual({ main: "Not connected", second: "Lasted 20 s", notMarked: false });
    expect(dialCallWords({ kind: "attempt", call_no: null, connected: false, duration_ms: 0 }).second).toBeNull();
    expect(dialCallWords({ kind: "attempt", call_no: null, connected: false, duration_ms: null }).second).toBeNull();
  });

  it("never words a dial under a minute as a minute: seconds are rounded down", () => {
    // a minute or more makes a stored call, so 59.5 s must not read "1 min"
    expect(dialCallWords({ kind: "attempt", call_no: null, connected: false, duration_ms: 59_500 }).second).toBe("Lasted 59 s");
    expect(dialCallWords({ kind: "attempt", call_no: null, connected: false, duration_ms: 20_900 }).second).toBe("Lasted 20 s");
    expect(dialCallWords({ kind: "attempt", call_no: null, connected: false, duration_ms: 600 }).second).toBeNull();
  });
});

describe("sameMinute", () => {
  it("shows seconds only for rows that share an IST minute", () => {
    const rows = [{ started_at: "2026-12-02T04:32:05Z" }, { started_at: "2026-12-02T04:32:50Z" }, { started_at: "2026-12-02T04:33:00Z" }];
    expect(sameMinute(rows)).toEqual([true, true, false]);
    expect(dialWhen(rows[0]!.started_at, true)).toBe("2 Dec, 10:02:05");
    expect(dialWhen(rows[2]!.started_at, false)).toBe("2 Dec, 10:03");
  });
});

describe("dialListView", () => {
  const calls = [dialRow(1, { kind: "call", call_id: "C-1", call_no: 2, connected: true, analysis_state: "ready" }), dialRow(40, { kind: "call", call_id: "C-2", call_no: 1, connected: false, duration_ms: 70_000, analysis_state: "logged" })];
  const rows = [...Array.from({ length: 27 }, (_, i) => dialRow(i + 2)), ...calls].sort((a, b) => b.started_at.localeCompare(a.started_at));

  it("shows 20, then every row sent, with the filter counts", () => {
    const d = dialsOf(rows);
    const v = dialListView(d, "all", false);
    expect(v.rows).toHaveLength(20);
    expect(v.more).toBe("Show all 29 calls");
    expect(v.filter).toEqual({ all: "All calls (29)", talk: "With talk time (2)" });
    expect(v.latestNote).toBeNull();
    const open = dialListView(d, "all", true);
    expect(open.rows).toHaveLength(29);
    expect(open.more).toBe("Show the latest 20");
    expect(open.notMarkedShown).toBe(true);
  });

  it("says the latest are shown when the server holds more than it sent", () => {
    const d = dialsOf(rows, 437);
    expect(dialListView(d, "all", false).more).toBe("Show the latest 29 calls");
    expect(dialListView(d, "all", false).filter?.all).toBe("All calls (29 of 437)");
    expect(dialListView(d, "all", true).latestNote).toBe("The latest 29 are shown.");
  });

  it("lists only the calls with talk time when asked, and has no filter with one kind only", () => {
    const v = dialListView(dialsOf(rows), "talk", false);
    expect(v.rows.map((r) => r.call_id)).toEqual(["C-1", "C-2"]);
    expect(v.more).toBeNull();
    expect(dialListView(dialsOf(calls), "all", false).filter).toBeNull();
    expect(dialListView(dialsOf(rows.filter((r) => r.kind === "attempt")), "all", false).filter).toBeNull();
    // Not marked connected is explained only when such a row is shown
    expect(dialListView(dialsOf(rows), "all", false).notMarkedShown).toBe(false);
  });

  it("knows complete dials from absent or incomplete ones", () => {
    expect(dialsComplete(dialsOf(rows))).toBe(true);
    expect(dialsComplete({ ...dialsOf(rows), complete: false })).toBe(false);
    expect(dialsComplete(undefined)).toBe(false);
  });
});

describe("the Activity tab's day entries", () => {
  it("titles the day by calls dialled and connected", () => {
    expect(dayTitle(1, 1)).toBe("1 call dialled, connected");
    expect(dayTitle(1, 0)).toBe("1 call dialled, not connected");
    expect(dayTitle(3, 0)).toBe("3 calls dialled, none connected");
    expect(dayTitle(4, 1)).toBe("4 calls dialled, 1 connected");
  });

  it("gives the first and last time, once when they share a minute", () => {
    expect(dayTimes("2026-12-02T04:11:00Z", "2026-12-02T12:15:00Z")).toBe("2 Dec, 09:41 to 17:45");
    expect(dayTimes("2026-12-02T04:11:05Z", "2026-12-02T04:11:40Z")).toBe("2 Dec, 09:41");
  });

  it("names the PAs: none, one, two, three, more, and an unknown one", () => {
    expect(paWords([], 0, true)).toBe("PA not known");
    expect(paWords(["Asha R"], 1, false)).toBe("By Asha R");
    expect(paWords(["Asha R", "Vikram S"], 2, false)).toBe("By Asha R and Vikram S");
    expect(paWords(["Asha R", "Meera K", "Vikram S"], 3, false)).toBe("By Asha R, Meera K and Vikram S");
    expect(paWords(["Asha R", "Meera K", "Vikram S"], 5, false)).toBe("By Asha R, Meera K, Vikram S and 2 more");
    expect(paWords(["Asha R"], 1, true)).toBe("By Asha R, plus a PA not known");
  });

  it("reads the detail defensively", () => {
    const good = { dialled: 4, connected: 1, first_at: "2026-12-02T04:11:00Z", last_at: "2026-12-02T12:15:00Z", pa_count: 1, pa_unknown: false, pa_names: ["Asha R"] };
    expect(dayEntryView(good)).toEqual({ title: "4 calls dialled, 1 connected", meta: "2 Dec, 09:41 to 17:45", pa: "By Asha R" });
    expect(dayEntryView(null)).toBeNull();
    expect(dayEntryView({ ...good, dialled: "4" })).toBeNull();
    expect(dayEntryView({ ...good, first_at: "not a time" })).toBeNull();
    expect(dayEntryView({ ...good, pa_names: [3, "Asha R"] })?.pa).toBe("By Asha R");
  });
});
