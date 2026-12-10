/** Invented call-list, team and brief payloads in the shapes of api.call_list, api.call_list_team and api.lead_brief. */
import type { CallList, CallListRow, CallListTeam, LeadBrief, PersonasResult } from "../api/types";

export const CL_TODAY = "2026-12-09";

type RowSpec = Pick<CallListRow, "lead_id" | "group" | "reason"> & Partial<CallListRow>;

function row(rank: number, spec: RowSpec): CallListRow {
  return {
    rank,
    facts: {},
    persona_code: null,
    persona_suggested: null,
    status_bucket: "fu",
    last_connected_at: null,
    owner_person_id: 13,
    ...spec,
  };
}

/** Fifteen leads in rank order: three promises, one callback, two buying signals, two new, seven going cold. */
export const CL_ROWS: CallListRow[] = [
  row(1, { lead_id: "SYN-000301", group: "promise", reason: "promise_mine_overdue", facts: { what: "Send the fee breakup", due: "2026-12-07", made_by: "advisor", days: 2 }, persona_code: "P04", last_connected_at: "2026-12-03T10:20:00+05:30" }),
  row(2, { lead_id: "SYN-000302", group: "promise", reason: "promise_theirs_due", facts: { what: "decide", due: "2026-12-07", made_by: "lead", days: 2 }, persona_code: "P02", last_connected_at: "2026-12-02T15:10:00+05:30" }),
  row(3, { lead_id: "SYN-000303", group: "promise", reason: "promise_mine_today", facts: { what: "share batch dates", due: CL_TODAY, made_by: "advisor", days: 0 }, persona_code: "P01", last_connected_at: "2026-12-08T11:00:00+05:30" }),
  row(4, { lead_id: "SYN-000304", group: "callback", reason: "callback_asked", facts: { on: CL_TODAY }, persona_code: "P06", last_connected_at: "2026-12-07T17:45:00+05:30" }),
  row(5, { lead_id: "SYN-000305", group: "signal", reason: "discount_asked", persona_code: "P03", status_bucket: "int", last_connected_at: "2026-12-08T12:30:00+05:30" }),
  row(6, { lead_id: "SYN-000306", group: "signal", reason: "ready_to_enrol", facts: { on: "2026-12-04" }, persona_code: "P07", status_bucket: "int", last_connected_at: "2026-12-04T09:40:00+05:30" }),
  row(7, { lead_id: "SYN-000307", group: "new", reason: "new_lead", facts: { on: "2026-12-08" }, status_bucket: "dcd" }),
  row(8, { lead_id: "SYN-000308", group: "new", reason: "new_lead", facts: { on: "2026-12-07" }, status_bucket: "dcd" }),
  row(9, { lead_id: "SYN-000309", group: "cold", reason: "cold", facts: { days: 4 }, persona_code: "P02", status_bucket: "int", last_connected_at: "2026-12-05T16:00:00+05:30" }),
  row(10, { lead_id: "SYN-000310", group: "cold", reason: "cold", facts: { days: 8 }, persona_code: "PROV", persona_suggested: "P04", status_bucket: "fu", last_connected_at: "2026-12-01T13:00:00+05:30" }),
  row(11, { lead_id: "SYN-000311", group: "cold", reason: "cold", facts: { days: 6 }, persona_code: "P05", status_bucket: "fu", last_connected_at: "2026-12-03T14:00:00+05:30" }),
  row(12, { lead_id: "SYN-000312", group: "cold", reason: "cold", facts: { days: 5, tried_at: "2026-12-09T11:40:00+05:30" }, persona_code: "P01", status_bucket: "dcd", last_connected_at: "2026-12-04T10:00:00+05:30" }),
  row(13, { lead_id: "SYN-000313", group: "cold", reason: "cold", facts: { days: 7 }, persona_code: "P03", status_bucket: "dcd", last_connected_at: "2026-12-02T10:00:00+05:30" }),
  row(14, { lead_id: "SYN-000314", group: "cold", reason: "cold", facts: { days: 9 }, persona_code: "NCP", status_bucket: "dcd", last_connected_at: "2026-11-30T10:00:00+05:30" }),
  row(15, { lead_id: "SYN-000315", group: "cold", reason: "cold", facts: { days: 12 }, persona_code: "P06", status_bucket: "dcd", last_connected_at: "2026-11-27T10:00:00+05:30" }),
];

export function clList(rows: CallListRow[] = CL_ROWS, over: Partial<CallList> = {}): CallList {
  const cap = 12;
  return { today: CL_TODAY, cap, total: rows.length, shown: Math.min(cap, rows.length), called_today: 4, next_refresh_at: "2026-12-09T13:00:00+05:30", rows: rows.slice(0, cap), ...over };
}

/** api.call_list with p_all: every row. */
export function clListAll(rows: CallListRow[] = CL_ROWS, over: Partial<CallList> = {}): CallList {
  return { ...clList(rows), shown: rows.length, rows, ...over };
}

export const CL_TWO = clList([CL_ROWS[2]!, { ...CL_ROWS[8]!, rank: 2 }], { called_today: 9 });
export const CL_NONE = clList([], { called_today: 11 });

export const CL_TEAM: CallListTeam = {
  today: CL_TODAY,
  pod: "Pod A",
  totals: { to_call: 67, overdue_promises: 4, buying_signals: 9, connected_today: 35, called_today: 37 },
  rows: [
    { person_id: 12, name: "Advisor 12", to_call: 15, overdue_promises: 1, buying_signals: 2, connected_today: 4, called_today: 4, top: { group: "promise", reason: "promise_mine_overdue", facts: { what: "send the fee breakup" }, status_bucket: "fu" } },
    { person_id: 19, name: "Advisor 19", to_call: 14, overdue_promises: 2, buying_signals: 1, connected_today: 2, called_today: 3, top: { group: "promise", reason: "promise_mine_overdue", facts: { what: "share the course plan" }, status_bucket: "fu" } },
    { person_id: 7, name: "Advisor 7", to_call: 12, overdue_promises: 0, buying_signals: 3, connected_today: 6, called_today: 6, top: { group: "signal", reason: "discount_asked", facts: {}, status_bucket: "fu" } },
    { person_id: 23, name: "Advisor 23", to_call: 11, overdue_promises: 1, buying_signals: 1, connected_today: 3, called_today: 3, top: { group: "promise", reason: "promise_theirs_due", facts: { what: "decide", due: "2026-12-07" }, status_bucket: "fu" } },
    { person_id: 4, name: "Advisor 4", to_call: 9, overdue_promises: 0, buying_signals: 0, connected_today: 7, called_today: 7, top: { group: "new", reason: "new_lead", facts: { on: "2026-12-07" }, status_bucket: "fu" } },
    { person_id: 31, name: "Advisor 31", to_call: 6, overdue_promises: 0, buying_signals: 2, connected_today: 5, called_today: 6, top: { group: "signal", reason: "ready_to_enrol", facts: { on: "2026-12-02" }, status_bucket: "fu" } },
    { person_id: 15, name: "Advisor 15", to_call: 0, overdue_promises: 0, buying_signals: 0, connected_today: 8, called_today: 8, top: null },
  ],
};

export const CL_BRIEF: LeadBrief = {
  today: CL_TODAY,
  lead_id: "SYN-000301",
  persona_code: "P04",
  persona_suggested: null,
  status_bucket: "fu",
  lead_status: "Follow up - call back",
  analysed: true,
  last_call: {
    at: "2026-12-03T10:20:00+05:30",
    duration_ms: 18 * 60_000,
    summary: "Went through fees and the weekend batch; asked for the fee breakup in writing.",
    summary_at: "2026-12-03T10:20:00+05:30",
  },
  promise: { made_by: "advisor", what: "send the fee breakup in writing", due: "2026-12-07", days_overdue: 2, more: 0 },
  words: ["Four years in the same pay band, I can't do a fifth.", "Weekends are the only time I have."],
  expect: { theme: "OBJ_C01", label: "Fees", quote: "It is a big amount to pay at one go.", basis: "pushback" },
  // the peer reply summary is absent while that is switched off (the default)
  worked: { theme: "OBJ_C01", playbook: "Show the monthly plan beside the raise they are aiming for.", counts: null },
};

/** Nothing known yet: every line falls back. */
export const CL_BRIEF_EMPTY: LeadBrief = {
  ...CL_BRIEF,
  lead_id: "SYN-000307",
  persona_code: null,
  lead_status: null,
  status_bucket: "dcd",
  analysed: false,
  last_call: null,
  promise: null,
  words: [],
  expect: null,
  worked: { theme: null, playbook: null, counts: null },
};

export const CL_PERSONAS: PersonasResult = {
  today: CL_TODAY,
  personas: (
    [
      ["P01", "Steady switcher"],
      ["P02", "Late starter"],
      ["P03", "Weekend learner"],
      ["P04", "Pay-gap climber"],
      ["P05", "Curious explorer"],
      ["P06", "Second-offer weigher"],
      ["P07", "Team-mandate learner"],
    ] as const
  ).map(([pid, name]) => ({ pid, name, one_liner: null, portrait: null, tier: null, stats: null, in_scope: { placed: 1, provisional: 0 } })),
  groups: [],
};
