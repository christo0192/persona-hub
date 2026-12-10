/**
 * Invented lead-page data for tests: one busy lead (6 calls among 15 dials, 5 promises,
 * 14 objections, 8 questions, a long story, skill gaps, the advisor's side, 14 activity entries and
 * more to load) and helpers for the quieter states. Every id, name and word is made up.
 */
import type {
  ActivityRow,
  AdvisorFactor,
  LeadCall,
  LeadDial,
  LeadItem,
  LeadPromise,
  NotEnrolledEvidence,
  ObjectionExchange,
  OpenLead,
  PersonaPage,
} from "../api/types";

export const BUSY_ID = "SYN-000301";
export const TODAY = "2026-12-10";

/** Taxonomy labels for the codes below (served by the fake reference API). */
export const LABEL_ROWS: { code: string; kind: string; label: string; description: null; taxonomy_version: null }[] = (
  [
    ["PAIN_C01", "pain", "Unsure of technical footing"],
    ["PAIN_C02", "pain", "Stuck in manual testing"],
    ["PAIN_C03", "pain", "Team layoffs nearby"],
    ["PAIN_C04", "pain", "Pay below experience"],
    ["MOT_C01", "motivation", "Wants a product role"],
    ["MOT_C02", "motivation", "Appraisal cycle in March"],
    ["MOT_C03", "motivation", "Peers moved to automation"],
    ["OUT_C01", "outcome", "Product manager role"],
    ["OUT_C02", "outcome", "One salary band up"],
    ["OUT_C03", "outcome", "Confidence in system design"],
    ["OBJ_C01", "objection", "Fee too high"],
    ["OBJ_C02", "objection", "EMI interest cost"],
    ["OBJ_C03", "objection", "Refund policy in writing"],
    ["OBJ_C04", "objection", "Doubt about placement support"],
    ["OBJ_C05", "objection", "Job market uncertainty"],
    ["OBJ_C06", "objection", "Cheaper option elsewhere"],
    ["OBJ_C07", "objection", "Doubt about the course content"],
    ["OBJ_C08", "objection", "Long work hours"],
    ["OBJ_C09", "objection", "Wants a free trial"],
    ["OBJ_C10", "objection", "Tried online courses before"],
    ["OBJ_C11", "objection", "Needs family approval"],
    ["OBJ_C12", "objection", "Notice period too long"],
    ["OBJ_C13", "objection", "Batch timing clash"],
    ["OBJ_C14", "objection", "Not sure it fits my track"],
    ["Q_C01", "question", "Fee and payment"],
    ["Q_C02", "question", "Offers"],
    ["Q_C03", "question", "Schedule"],
    ["Q_C04", "question", "Placement support"],
    ["GAP_C01", "gap", "Automation frameworks"],
    ["GAP_C02", "gap", "System design"],
    ["GAP_C03", "gap", "Product thinking"],
    ["GAP_C04", "gap", "SQL and data"],
    ["ADV_C01", "advisor", "Pressure or forced urgency"],
    ["ADV_C02", "advisor", "Concern left unanswered"],
    ["ADV_C03", "advisor", "Talked over the lead"],
    ["ADV_C04", "advisor", "Feature pitch over fit"],
    ["ADV_C05", "advisor", "Skipped discovery"],
    ["APP_C01", "approach", "Urgency"],
    ["APP_C02", "approach", "Feature pitch"],
    ["APP_C03", "approach", "Schedule fit"],
    ["APP_C04", "approach", "Alternative offer"],
    ["APP_C05", "approach", "Differentiate from self-paced"],
    ["APP_C06", "approach", "Include the decision maker"],
    ["APP_C07", "approach", "Reframe as return"],
    ["APP_C08", "approach", "Timeline fit"],
    ["APP_C09", "approach", "Social proof"],
  ] as const
).map(([code, kind, label]) => ({ code, kind, label, description: null, taxonomy_version: null }));

/** "2026-12-09T13:12:00+00:00" for 9 Dec, 18:42 IST. */
const at = (day: number, hh: number, mm: number, ss = 0) =>
  new Date(Date.UTC(2026, 11, day, hh, mm, ss) - 330 * 60_000).toISOString().replace(".000Z", "+00:00");

const cid = (n: number) => `C-SYN-301-${n}`;

/** The six stored calls: number, IST day/time, minutes, PA, connected. */
const CALL_SPEC: [number, number, number, number, number, string, boolean][] = [
  [6, 9, 18, 42, 41, "Advisor 12", true],
  [5, 8, 18, 30, 27, "Advisor 12", true],
  [4, 7, 19, 2, 22, "Advisor 12", true],
  [3, 5, 12, 15, 34, "Advisor 7", true],
  [2, 3, 16, 40, 3, "Advisor 7", false],
  [1, 2, 11, 5, 18, "Advisor 7", true],
];

export const BUSY_CALLS: LeadCall[] = CALL_SPEC.map(([n, d, hh, mm, min, pa, conn]) => ({
  call_id: cid(n),
  call_id_kind: "other",
  call_no: n,
  started_at: at(d, hh, mm),
  duration_ms: min * 60_000,
  connected: conn,
  connected_3min: conn,
  pa_person_id: pa === "Advisor 12" ? 13 : 7,
  pa_name: pa,
  analysis_state: n === 6 ? "analysing" : "ready",
  state_changed_at: null,
}));

const attempt = (d: number, hh: number, mm: number, ms: number | null, pa: string | null = "Advisor 12", ss = 0): LeadDial => ({
  kind: "attempt",
  call_id: null,
  call_no: null,
  started_at: at(d, hh, mm, ss),
  duration_ms: ms,
  connected: false,
  pa_person_id: pa ? 13 : null,
  pa_name: pa,
  analysis_state: null,
});

export const BUSY_DIALS: LeadDial[] = [
  ...BUSY_CALLS.map<LeadDial>((c) => ({
    kind: "call",
    call_id: c.call_id,
    call_no: c.call_no,
    started_at: c.started_at,
    duration_ms: c.duration_ms,
    connected: c.connected,
    pa_person_id: c.pa_person_id,
    pa_name: c.pa_name,
    analysis_state: c.analysis_state,
  })),
  attempt(9, 11, 30, 0),
  attempt(8, 12, 0, 5_000),
  attempt(6, 10, 5, 9_000, "Advisor 12", 40),
  attempt(6, 10, 5, 0, "Advisor 12", 2),
  attempt(4, 17, 20, 21_000, "Advisor 7"),
  attempt(4, 11, 0, 0, null),
  attempt(2, 10, 30, 8_000),
  attempt(1, 18, 40, 0),
  attempt(1, 18, 10, 12_000),
].sort((a, b) => b.started_at.localeCompare(a.started_at));

const callAt = (n: number) => BUSY_CALLS.find((c) => c.call_no === n)!.started_at;

let itemSeq = 0;
function item(kind: LeadItem["kind"], category: string | null, call: number | null, minute: number | null, quote: string, over: Partial<LeadItem> = {}): LeadItem {
  itemSeq += 1;
  return {
    item_id: `I-SYN-301-${String(itemSeq).padStart(3, "0")}`,
    call_id: call ? cid(call) : null,
    call_started_at: call ? callAt(call) : null,
    kind,
    category,
    quote,
    minute,
    is_primary: false,
    method: "synthetic",
    provisional: false,
    what: null,
    source: "stated",
    detail: null,
    ...over,
  };
}

const PAINS = [
  item("pain", "PAIN_C01", 3, 14.2, "Honestly I don't know if my skills still count for anything outside manual testing.", { is_primary: true }),
  item("pain", "PAIN_C02", 1, 6.5, "Eight years and I'm still writing test cases by hand; nobody lets me touch the framework."),
  item("pain", "PAIN_C03", 4, 3.1, "Two people from my floor were let go last month, so I keep wondering who is next."),
  item("pain", "PAIN_C04", 5, 9, "Juniors who joined after me are already earning more than I do.", { provisional: true }),
];
const MOTIVATIONS = [
  item("motivation", "MOT_C01", 1, 10.2, "I want to be the person who decides what gets built, not only the one who checks it.", { is_primary: true }),
  item("motivation", "MOT_C02", 4, 15.7, "If I can show something new by March, I can argue for a better band."),
  item("motivation", "MOT_C03", 3, 20.4, "So your batchmates have all moved on to automation roles, right?", { source: "confirmed_summary" }),
];
const OUTCOMES = [
  item("outcome", "OUT_C01", 1, 11, "In two years I see myself running a product area, even a small one."),
  // no quote: only the analysis' own words
  item("outcome", "OUT_C02", 5, 10.3, "", { quote: null, what: "Wants to reach the next salary band and would count that as worth it" }),
  item("outcome", "OUT_C03", 3, 18.8, "I just want to walk into a design round and not freeze."),
];

/** 14 objections: [category, call, minute, quote, reply, approach, outcome, extra item fields]. */
const OBJ_SPEC: [string, number, number, string, string | null, string | null, ObjectionExchange["outcome"], Partial<LeadItem>][] = [
  ["OBJ_C02", 6, 33, "How much extra do I end up paying with the EMI?", null, null, "unanswered", {}],
  ["OBJ_C03", 6, 35.1, "Can you send me the refund policy in writing?", null, null, "unanswered", {}],
  ["OBJ_C04", 5, 24.6, "What happens if I finish and still don't get calls?", null, null, "unanswered", {}],
  ["OBJ_C05", 4, 5, "Even product people are getting laid off now, no?", null, null, "unanswered", { quote: null, what: "Worried that even product roles are being cut" }],
  ["OBJ_C06", 6, 29.4, "Another institute quoted me half of this.", "Said the price is fixed and the offer ends Saturday.", "APP_C01", "pushback", {}],
  ["OBJ_C07", 3, 28.7, "Everyone is selling new content now, how is this different?", "Talked about the new module in general terms.", "APP_C02", "pushback", { provisional: true }],
  ["OBJ_C08", 4, 8.8, "I leave office at nine most days, when will I study?", "Explained weekend batches and recorded sessions.", "APP_C03", "neutral", {}],
  ["OBJ_C09", 2, 2.1, "Can I sit in one class first before paying?", "Invited the lead to the free webinar instead.", "APP_C04", "neutral", { source: "advisor_turn" }],
  ["OBJ_C10", 1, 14.9, "I've bought three courses already and finished none of them.", "Pointed to live mentoring and weekly checkpoints.", "APP_C05", "neutral", {}],
  ["OBJ_C11", 6, 37.5, "I'll have to talk to my wife before I commit to anything.", "Offered a joint call on Saturday.", "APP_C06", "advanced", {}],
  ["OBJ_C01", 5, 22.1, "The fee is close to what I save in a whole year.", "Broke the fee into monthly EMI and set it against one band's raise.", "APP_C07", "advanced", { is_primary: true }],
  ["OBJ_C12", 5, 30.2, "I have a ninety-day notice, so switching fast won't happen anyway.", "Explained the program runs alongside the notice period.", "APP_C08", "advanced", { source: "confirmed_summary" }],
  ["OBJ_C13", 4, 19.2, "Your Saturday slot is exactly when I have my kid's classes.", "Offered the Sunday cohort.", "APP_C03", "advanced", {}],
  ["OBJ_C14", 3, 25, "Is this even meant for testers, or only for developers?", "Shared two alumni paths from testing into product.", "APP_C09", "advanced", {}],
];
const OBJECTIONS = OBJ_SPEC.map(([cat, call, min, quote, , , outcome, over]) => item("objection", cat, call, min, quote, { detail: { outcome }, ...over }));

const BUSY_EXCHANGES: ObjectionExchange[] = OBJ_SPEC.flatMap(([cat, call, , quote, reply, approach, outcome], i) => {
  const it = OBJECTIONS[i]!;
  // the four not answered yet have no exchange: the worker wrote none
  if (!reply) return [];
  return [
    {
      exchange_id: it.item_id,
      call_id: cid(call),
      call_no: call,
      call_started_at: callAt(call),
      persona_code: "P09",
      objection_theme: cat,
      lead_quote: quote,
      advisor_reply_summary: reply,
      advisor_turn: null,
      outcome,
      approach_code: approach,
      before_sale: true,
    },
  ];
});

const QUESTIONS = [
  item("question", "Q_C01", 6, 33.4, "What is the final number after the discount?", { detail: { answered: false } }),
  item("question", "Q_C02", 6, 34.2, "If there's any offer running, will you tell me?", { detail: { answered: false } }),
  item("question", null, 1, 9.3, "", { quote: null, what: "Asked whether the price can be negotiated", detail: { answered: false } }),
  item("question", "Q_C01", 5, 23.4, "Is there a cheaper plan without the mentoring?", { detail: { answered: true } }),
  item("question", "Q_C03", 4, 19.9, "So you want to know if the sessions are recorded when you miss one?", { source: "confirmed_summary", detail: { answered: true } }),
  item("question", "Q_C04", 3, 26.1, "You'll also ask whether we share your profile with companies directly, right?", { source: "advisor_turn", detail: { answered: true } }),
  item("question", null, 1, 8, "How long is the program, end to end?", { detail: { answered: true } }),
  item("question", "Q_C01", 1, 8.4, "And how much do you charge for that?", { detail: { answered: true } }),
];

const GAP_ITEMS = [
  item("gap", "GAP_C01", 3, 16, "You'll need a proper framework, like a page-object setup, to move up.", { source: "stated", detail: { gap_source: "advisor_diagnosed" } }),
  item("gap", "GAP_C01", 1, 6.9, "I've never built a framework end to end.", { detail: { gap_source: "self_stated" } }),
  item("gap", "GAP_C02", 3, 18.5, "", { quote: null, what: "Gets stuck in system design rounds", detail: { gap_source: "self_stated" } }),
  item("gap", "GAP_C03", 1, 10.9, "I mostly do what the ticket says.", { source: "ai_assessed", detail: { gap_source: "ai_assessed" } }),
  item("gap", "GAP_C04", 5, 12.2, "Product roles will expect you to pull your own data.", { detail: { gap_source: "advisor_diagnosed" } }),
];

export const BUSY_ITEMS: LeadItem[] = [...PAINS, ...MOTIVATIONS, ...OUTCOMES, ...OBJECTIONS, ...QUESTIONS, ...GAP_ITEMS];

const gapOf = (i: LeadItem) => ({
  item_id: i.item_id,
  source: i.source === "ai_assessed" ? ("ai_assessed" as const) : i.detail?.gap_source === "advisor_diagnosed" ? ("advisor_diagnosed" as const) : ("self_stated" as const),
  call_id: i.call_id,
  call_started_at: i.call_started_at,
  minute: i.minute,
  category: i.category,
  what: i.what,
  quote: i.quote,
  is_primary: i.is_primary,
});

const factor = (id: string, call: number, minute: number, category: string, what: string, quote: string, speaker: "advisor" | "lead", primary = false): AdvisorFactor => ({
  factor_id: id,
  call_id: cid(call),
  call_no: call,
  call_started_at: callAt(call),
  minute,
  category,
  label: null,
  what,
  quote,
  quote_speaker: speaker,
  is_primary: primary,
});

const FACTORS: AdvisorFactor[] = [
  factor("F-SYN-301-1", 6, 29.8, "ADV_C01", "Pushed a Saturday deadline while the lead was still comparing options", "This price is only till Saturday, after that I can't hold it for you.", "advisor", true),
  factor("F-SYN-301-2", 6, 33, "ADV_C02", "Did not answer the EMI cost question", "How much extra do I end up paying with the EMI?", "lead"),
  factor("F-SYN-301-3", 5, 24.6, "ADV_C02", "Moved on from the placement worry without a reply", "What happens if I finish and still don't get calls?", "lead"),
  factor("F-SYN-301-4", 3, 12, "ADV_C03", "Cut in while the lead described the current role", "Yes yes, I understand, let me tell you about the curriculum.", "advisor"),
  factor("F-SYN-301-5", 3, 28.9, "ADV_C04", "Listed new modules instead of tying them to the lead's goal", "We have five new modules, prompt writing, agents, everything.", "advisor"),
  factor("F-SYN-301-6", 2, 1.5, "ADV_C05", "Pitched the webinar before asking about goals", "First you just join the webinar, then we'll talk.", "advisor"),
];

const ev = (it: LeadItem, outcome: NotEnrolledEvidence["outcome"] = null): NotEnrolledEvidence => ({
  item_id: it.item_id,
  call_id: it.call_id,
  call_no: Number(it.call_id?.split("-").pop()),
  call_started_at: it.call_started_at,
  minute: it.minute,
  speaker: "lead",
  what: it.what,
  quote: it.quote,
  outcome,
});

const promise = (key: string, made_by: "advisor" | "lead", what: string, quote: string, call: number, minute: number, made_on: string, due: string | null, over: Partial<LeadPromise> = {}): LeadPromise => ({
  promise_key: key,
  made_by,
  what,
  quote,
  call_id: cid(call),
  call_no: call,
  minute,
  made_on,
  due,
  due_source: "stated",
  state: "open",
  resolved_by_call_id: null,
  mark: null,
  marked_at: null,
  ...over,
});

export const BUSY_PROMISES: LeadPromise[] = [
  promise("pk-301-1", "lead", "Send the updated resume", "I'll mail you my updated resume tonight itself.", 4, 12.4, "2026-12-07", "2026-12-09", { due_source: "default_2_working_days" }),
  promise("pk-301-2", "advisor", "Send the fee breakup with EMI options", "Let me send you the full fee breakup with the EMI options today.", 6, 31, "2026-12-09", "2026-12-10"),
  promise("pk-301-3", "advisor", "Call back on Saturday after the family talk", "I'll call you Saturday morning once you've discussed it at home.", 6, 38.2, "2026-12-09", "2026-12-12"),
  promise("pk-301-4", "advisor", "Share a sample practice-interview recording", "I'll share one of our practice interview recordings with you.", 3, 30.5, "2026-12-05", "2026-12-06", { mark: "sent", marked_at: "2026-12-06T05:00:00+00:00" }),
  promise("pk-301-5", "lead", "Attend the free webinar", "I'll join the webinar on Thursday.", 2, 2.6, "2026-12-03", "2026-12-04", { state: "kept_in_call" }),
];

const STORY_TEXT =
  "The lead is a manual tester with about nine years in one services company who wants to move towards product work, but keeps saying they are not sure their skills still count. " +
  "Across five calls the interest has stayed steady while the doubts have shifted: first it was whether the program suits testers at all, then whether there is time to study around long office hours, and on the last call it was money, with the fee compared against a full year of savings. " +
  "They responded well to alumni stories and to the Sunday batch. Family approval and placement support are still open, and the lead has asked twice for a cheaper plan.";

const SUMMARIES = [
  [6, "Fee and EMI dominated. The lead asked for the refund policy in writing and wants to involve the spouse; a Saturday call was agreed."],
  [5, "Fee compared to a year of savings. Placement support raised for the first time; notice period discussed and settled."],
  [4, "Time was the worry: long office hours and a clash with the Saturday batch. Sunday cohort offered and accepted in principle."],
  [3, "Deep discovery on the current role. The lead doubts their skills still count; alumni stories from testing landed well."],
  [2, "Short call. The lead asked for a trial class and was invited to the free webinar instead."],
  [1, "First call. Eight years in manual testing, wants to move towards product work; asked about length and fee."],
] as const;

let actSeq = 0;
const act = (occurred_at: string, kind: string, title: string | null, over: Partial<ActivityRow> = {}): ActivityRow => {
  actSeq += 1;
  return { source: "salesforce", source_id: `A-SYN-301-${actSeq}`, occurred_at, kind, actor_person_id: 13, actor_name: "Advisor 12", title, detail: null, ...over };
};
const day = (d: number, dialled: number, connected: number, first: string, last: string, names: string[], unknown = false): ActivityRow =>
  act(at(d, 23, 59), "attempts_day", null, {
    source_id: `dials:2026-12-${String(d).padStart(2, "0")}`,
    actor_person_id: null,
    actor_name: null,
    detail: { dialled, connected, first_at: first, last_at: last, pa_count: names.length, pa_unknown: unknown, pa_names: names },
  });

export const BUSY_ACTIVITY: ActivityRow[] = [
  day(9, 3, 1, at(9, 11, 30), at(9, 18, 42), ["Advisor 12"]),
  act(at(9, 19, 30), "email", "Fee breakup draft saved"),
  act(at(9, 19, 25), "task", "Call back on Saturday"),
  act(at(8, 19, 0), "status_change", "Status changed to Follow-up call booked"),
  day(8, 2, 1, at(8, 12, 0), at(8, 18, 30), ["Advisor 12"]),
  day(7, 1, 1, at(7, 19, 2), at(7, 19, 2), ["Advisor 12"]),
  act(at(6, 9, 12), "persona_change", null, { source: "persona_hub", actor_person_id: null, actor_name: null, detail: { from: "P04", to: "P09", call_no: 3 } }),
  day(6, 2, 0, at(6, 10, 5), at(6, 10, 5), ["Advisor 12"]),
  act(at(5, 12, 15), "call_logged", "Call logged", { source: "transcript", actor_name: "Advisor 7", detail: { connected: true } }),
  day(4, 2, 0, at(4, 11, 0), at(4, 17, 20), ["Advisor 12", "Advisor 7"]),
  act(at(3, 17, 2), "owner_change", "Owner changed to Advisor 12", { actor_name: "Advisor 7" }),
  day(2, 2, 1, at(2, 10, 30), at(2, 11, 5), ["Advisor 7"]),
  day(1, 2, 0, at(1, 18, 10), at(1, 18, 40), [], true),
  act(at(1, 17, 55), "task", "New lead from webinar sign-up", { actor_name: null, actor_person_id: null }),
];

/** The busy lead, owned by the fake signed-in person (person 13). */
export function busyLead(over: Partial<OpenLead> = {}): OpenLead {
  const assessmentLead = [ev(OBJECTIONS[10]!, "advanced"), ev(OBJECTIONS[9]!, "advanced"), { ...ev(PAINS[2]!), quote: null, what: "Layoffs on the lead's floor" }];
  return {
    today: TODAY,
    lead: {
      lead_id: BUSY_ID,
      sf_record_id: "SYN0R00000AbCdE",
      owner_person_id: 13,
      owner_name: "Advisor 12",
      owner_name_raw: "Advisor 12",
      manager_person_id: 3,
      manager_name: "Manager 3",
      pod: "Pod North",
      lead_status: "Follow-up call booked",
      status_bucket: "fu",
      stage: "followup",
      entry_date: "2026-12-01",
      sale_date: null,
      enrolled: false,
      prior_customer: false,
      l10x: false,
      calls: 15,
      connected_calls: 5,
      first_call_at: at(1, 18, 10),
      last_call_at: callAt(6),
      last_connected_at: callAt(6),
      followup_on: "2026-12-12",
      recontact_on: null,
      role_domain: "QA Engineer / SDET",
      experience_band: "8-10 yrs",
      city: "Sample City North",
      channel: "Webinar sign-up",
      course: "Product Management program",
      missing_since: null,
      synced_at: null,
    },
    state: { todo_state: "overdue", todo_reason: "overdue_promise", promise_due: "2026-12-09" },
    persona: {
      persona_code: "P09",
      persona_suggested: null,
      placement: { anchor: { kind: "pain", category: "PAIN_C01", call_id: cid(3) }, how: "pain_anchor", reason: "Most frequent pain across 3 calls; the main pain on call 3." },
      qualified_at: callAt(3),
      method: "synthetic",
      rules_version: null,
      changed_at: null,
    },
    insight: {
      card: {
        story: { text: STORY_TEXT, what_changed: "The fee became the main concern. The lead raised placement support for the first time and asked about the notice period; the advisor answered the notice question but not the placement one.", as_of_call_id: cid(5), as_of_call_at: callAt(5), calls_covered: 5, model: "synthetic-model", stale: true },
        call_summaries: SUMMARIES.map(([n, summary]) => ({ call_id: cid(n), started_at: callAt(n), summary })),
        pay_quotes: [
          { category: "Current pay", quote: "Right now I'm at around eleven, a little less actually." },
          { category: "Expected pay", quote: "Anything near eighteen would be a real change for me." },
        ],
      },
      placement: null,
      prompt_version: null,
      taxonomy_version: null,
      rules_version: null,
      source_calls: null,
      analysed_through: callAt(5),
      analysed_at: null,
      calls_since_analysis: 1,
    },
    items: BUSY_ITEMS,
    skill_gaps: {
      agreement: "match",
      lead_gaps: 3,
      advisor_gaps: 2,
      gaps: [
        { category: "GAP_C01", status: "match", item: gapOf(GAP_ITEMS[0]!), lead_item: gapOf(GAP_ITEMS[1]!) },
        { category: "GAP_C02", status: "ai_only", item: gapOf(GAP_ITEMS[2]!), lead_item: null },
        { category: "GAP_C03", status: "ai_only", item: gapOf(GAP_ITEMS[3]!), lead_item: null },
        { category: "GAP_C04", status: "advisor_only", item: gapOf(GAP_ITEMS[4]!), lead_item: null },
      ],
    },
    not_enrolled: {
      state: "open",
      assessment: {
        side: "both",
        lead_reason: { code: "OBJ_C01", label: "Fee too high for the current budget" },
        advisor_reason: { code: "ADV_C01", label: "Pushed urgency before the value was clear" },
        reasoning:
          "The lead's interest is real and repeated, but the fee is now the deciding issue and the household has not agreed yet. On the advisor's side, a Saturday deadline was pushed before the value was clear, and two concerns, placement and EMI cost, were left without an answer, which makes the deadline read as pressure.",
        confidence: "medium",
        stale: false,
        call_id: cid(5),
        call_no: 5,
        call_started_at: callAt(5),
        written_at: at(8, 21, 0),
        model: "synthetic-model",
        evidence: {
          lead: assessmentLead,
          advisor: [
            { factor_id: "F-SYN-301-1", call_id: cid(6), call_no: 6, call_started_at: callAt(6), minute: 29.8, speaker: "advisor", what: null, quote: FACTORS[0]!.quote, outcome: null },
            { factor_id: "F-SYN-301-3", call_id: cid(5), call_no: 5, call_started_at: callAt(5), minute: 24.6, speaker: "lead", what: null, quote: FACTORS[2]!.quote, outcome: "unanswered" },
          ],
        },
      },
      advisor_factors: FACTORS,
    },
    dials: { complete: true, kept_from: "2026-06-08", listed: BUSY_DIALS.length, rows: BUSY_DIALS },
    exchanges: BUSY_EXCHANGES,
    promises: BUSY_PROMISES,
    calls: BUSY_CALLS,
    activity: { rows: BUSY_ACTIVITY, next_cursor: "cursor-synthetic-2" },
    ...over,
  };
}

/** A lead nobody has called yet: no calls, no analysis, nothing said. */
export function emptyLead(over: Partial<OpenLead> = {}): OpenLead {
  const b = busyLead();
  return {
    ...b,
    lead: { ...b.lead, lead_id: "SYN-000302", calls: 0, connected_calls: 0, first_call_at: null, last_call_at: null, last_connected_at: null, followup_on: null, lead_status: "New", stage: "new", channel: null, course: null },
    state: { todo_state: "first_call", todo_reason: "new_no_call", promise_due: null },
    persona: null,
    insight: null,
    items: [],
    skill_gaps: { agreement: "none", lead_gaps: 0, advisor_gaps: 0, gaps: [] },
    not_enrolled: { state: "open", assessment: null, advisor_factors: [] },
    dials: { complete: true, kept_from: "2026-06-08", listed: 0, rows: [] },
    exchanges: [],
    promises: [],
    calls: [],
    activity: { rows: [], next_cursor: null },
    ...over,
  };
}

export const BUSY_PLAYBOOK: PersonaPage = {
  persona: {
    pid: "P09",
    name: "Synthetic persona 09",
    one_liner: "A lead whose main pain is doubt about whether their current skills still matter, and who wants a clear direction more than a list of features.",
    portrait: null,
    rule: null,
    discovery_questions: [
      "Which parts of your current work do you enjoy most?",
      "What have you tried so far to move, and what got in the way?",
      "Who else needs to agree before you start?",
      "What would make the next three months feel like progress?",
    ],
    how_to_sell: [
      "Start from the lead's current work and show one concrete path from it to the target role, with the first three steps named.",
      "Use alumni who made the same switch from a similar background; specific stories beat general placement numbers.",
      "Keep the pitch on fit and confidence; bring in price only after the lead agrees the path makes sense.",
    ],
    confirm_by_asking: "If you had to pick one role to be in two years from now, which would it be, and what stops you today?",
    mix_up_with: "P07",
    mix_up_with_name: "Synthetic persona 07",
    mix_up_note: "Both talk about upskilling. The other one is told to learn by the employer; this one is choosing to move.",
    tier: null,
  },
  stats: null,
  approaches_as_of: null,
  approaches: [],
  snippets: [],
  facts: [],
  in_scope: { placed: 1, provisional: 0 },
};

/**
 * The busy lead pushed further, for the layout checks: five open promises with long words, long
 * names, three-digit call numbers, a minute past 120, and the newest call missing from the dial rows
 * (the server caps the dial rows).
 */
export function worstLead(): OpenLead {
  const b = busyLead();
  const n = (x: number | null) => (x == null ? x : x + 117);
  const words = [
    "Send the updated fee breakup with every EMI option, the refund policy in writing and the batch calendar",
    "Call back on Saturday morning after the family has talked it over at home",
    "Share two alumni stories from testing into product roles, with their first ninety days",
    "Send the sample practice-interview recording and the schedule of the Sunday cohort",
    "Confirm whether the notice period overlaps the first module",
  ];
  const day = (d: number) => `2026-12-${String(d).padStart(2, "0")}`;
  const newest = b.calls[0]!.call_id;
  const rows = b.dials!.rows.filter((r) => r.call_id !== newest).map((r) => ({ ...r, call_no: n(r.call_no) }));
  return {
    ...b,
    lead: { ...b.lead, lead_status: "Follow-up call booked after the family discussion", owner_name: "Advisor 12 of Pod North East", owner_name_raw: "Advisor 12 of Pod North East" },
    calls: b.calls.map((c) => ({ ...c, call_no: n(c.call_no) })),
    dials: { ...b.dials!, listed: rows.length, rows },
    items: b.items.map((i) => (i.kind === "question" && i.minute === 23.4 ? { ...i, minute: 120.5 } : i.kind === "objection" && i.minute === 37.5 ? { ...i, minute: 121.25 } : i)),
    exchanges: b.exchanges.map((x) => ({ ...x, call_no: n(x.call_no) })),
    promises: words.map((what, i) => ({
      ...b.promises[0]!,
      promise_key: `pk-worst-${i}`,
      made_by: i % 2 ? ("lead" as const) : ("advisor" as const),
      what,
      quote: `${what}, as said on the call.`,
      call_no: n(i + 1),
      minute: 10 + i,
      made_on: day(7),
      due: day(9 + i),
      due_source: "stated" as const,
      state: "open" as const,
      mark: null,
      marked_at: null,
    })),
    not_enrolled: {
      ...b.not_enrolled!,
      advisor_factors: b.not_enrolled!.advisor_factors.map((f) => ({ ...f, call_no: n(f.call_no) })),
      assessment: {
        ...b.not_enrolled!.assessment!,
        call_no: n(b.not_enrolled!.assessment!.call_no),
        evidence: {
          lead: b.not_enrolled!.assessment!.evidence.lead.map((e) => ({ ...e, call_no: n(e.call_no) })),
          advisor: b.not_enrolled!.assessment!.evidence.advisor.map((e) => ({ ...e, call_no: n(e.call_no) })),
        },
      },
    },
  };
}
