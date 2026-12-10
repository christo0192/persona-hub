import { describe, expect, it } from "vitest";
import type { LeadDial, LeadItem, ObjectionExchange, OpenLead } from "../../api/types";
import { BUSY_CALLS, busyLead, emptyLead, LABEL_ROWS, worstLead } from "../../test/leadFixtures";
import {
  briefTiles,
  callGroups,
  callNumbers,
  evidenceIds,
  filterObjections,
  filterQuestions,
  objectionCounts,
  onCallLines,
  pairObjections,
  parseLeadTab,
  questionRows,
  storyParagraphs,
  tabCounts,
  tabSearch,
  unlistedCalls,
  unlistedNote,
  type BriefTile,
} from "./tabsLogic";

const LABELS = new Map(LABEL_ROWS.map((r) => [r.code, r.label]));
const NAMES = new Map([["P09", "Synthetic persona 09"]]);

const objItem = (id: string, over: Partial<LeadItem> = {}): LeadItem => ({
  item_id: id,
  call_id: "C-1",
  call_started_at: "2026-12-01T06:00:00+00:00",
  kind: "objection",
  category: "OBJ_C01",
  quote: `quote ${id}`,
  minute: 5,
  is_primary: false,
  method: null,
  provisional: false,
  what: null,
  source: "stated",
  detail: null,
  ...over,
});

const exch = (id: string, over: Partial<ObjectionExchange> = {}): ObjectionExchange => ({
  exchange_id: id,
  call_id: "C-1",
  call_no: 1,
  call_started_at: "2026-12-01T06:00:00+00:00",
  persona_code: null,
  objection_theme: "OBJ_C09",
  lead_quote: `exchange quote ${id}`,
  advisor_reply_summary: `reply ${id}`,
  advisor_turn: null,
  outcome: "neutral",
  approach_code: "APP_C01",
  before_sale: true,
  ...over,
});

const callNo = new Map<string, number | null>([
  ["C-1", 1],
  ["C-2", 2],
]);

describe("parseLeadTab and tabSearch", () => {
  it("opens Prepare by default and for an unknown name", () => {
    expect(parseLeadTab("")).toEqual({ tab: "prepare", rewrite: false });
    expect(parseLeadTab("?tab=nonsense")).toEqual({ tab: "prepare", rewrite: true });
    expect(parseLeadTab("?tab=prepare")).toEqual({ tab: "prepare", rewrite: true });
  });
  it("reads each tab", () => {
    for (const t of ["objections", "calls", "coaching", "facts"] as const) expect(parseLeadTab(`?tab=${t}`)).toEqual({ tab: t, rewrite: false });
  });
  it("maps the earlier tab names and asks for the address to be rewritten", () => {
    expect(parseLeadTab("?tab=activity")).toEqual({ tab: "facts", rewrite: true });
    expect(parseLeadTab(new URLSearchParams("x=1&tab=overview"))).toEqual({ tab: "prepare", rewrite: true });
  });
  it("keeps other parameters and drops the parameter for Prepare", () => {
    expect(tabSearch("x=1&tab=calls", "facts").toString()).toBe("x=1&tab=facts");
    expect(tabSearch("x=1&tab=calls", "prepare").toString()).toBe("x=1");
  });
});

describe("pairObjections", () => {
  it("pairs an objection item with the exchange that has its id, into one row", () => {
    const rows = pairObjections([objItem("o1", { detail: { outcome: "pushback" } })], [exch("o1", { outcome: "advanced" })], callNo);
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({
      itemId: "o1",
      topic: "OBJ_C01",
      quote: "quote o1",
      what: null,
      callNo: 1,
      minute: 5,
      paired: true,
      reply: "reply o1",
      approach: "APP_C01",
      result: "advanced", // the exchange's outcome wins over the item's
    });
  });

  it("keeps an item with no exchange, with the item's own outcome or none", () => {
    const rows = pairObjections([objItem("a", { detail: { outcome: "unanswered" } }), objItem("b")], [], callNo);
    expect(rows.map((r) => [r.itemId, r.paired, r.result])).toEqual([
      ["a", false, "unanswered"],
      ["b", false, null],
    ]);
    expect(rows[1]!.reply).toBeNull();
  });

  it("keeps an exchange with no item: no minute, no tags, its own call number", () => {
    const rows = pairObjections([], [exch("x9", { call_id: "C-OLD", call_no: 7, outcome: null })], callNo);
    expect(rows).toEqual([
      expect.objectContaining({ itemId: null, topic: "OBJ_C09", quote: "exchange quote x9", what: null, callNo: 7, minute: null, paired: true, result: null, main: false, provisional: false, evidence: false }),
    ]);
  });

  it("falls back to the exchange's theme and quote when the item has neither", () => {
    const rows = pairObjections([objItem("o1", { category: null, quote: null, what: null })], [exch("o1")], callNo);
    expect(rows[0]).toMatchObject({ topic: "OBJ_C09", quote: "exchange quote o1", what: null });
    // the analysis words stay apart from the words said
    const said = pairObjections([objItem("o2", { quote: null, what: "Worried about the fee" })], [exch("o2")], callNo);
    expect(said[0]).toMatchObject({ quote: "exchange quote o2", what: "Worried about the fee" });
    const unsaid = pairObjections([objItem("o3", { quote: null, what: "Worried about the fee", source: "advisor_turn" })], [], callNo);
    expect(unsaid[0]).toMatchObject({ quote: null, what: "Worried about the fee", source: "advisor_turn" });
  });

  it("pairs each exchange once when ids repeat, and keeps every row", () => {
    const rows = pairObjections([objItem("d"), objItem("d")], [exch("d"), exch("d", { outcome: "pushback" })], callNo);
    expect(rows).toHaveLength(3);
    expect(new Set(rows.map((r) => r.key)).size).toBe(3);
    expect(rows.filter((r) => r.itemId === "d" && r.paired)).toHaveLength(1);
  });

  it("labels words by the item's source only when they are the item's; the exchange's quote is the lead's", () => {
    const own = pairObjections([objItem("a1", { source: "advisor_turn" })], [exch("a1")], callNo);
    expect(own[0]).toMatchObject({ quote: "quote a1", source: "advisor_turn" });
    const borrowed = pairObjections([objItem("a2", { quote: null, source: "advisor_turn" })], [exch("a2")], callNo);
    expect(borrowed[0]).toMatchObject({ quote: "exchange quote a2", source: "stated" });
    const none = pairObjections([objItem("a3", { quote: null, what: "Worried about the fee", source: "confirmed_summary" })], [], callNo);
    expect(none[0]).toMatchObject({ quote: null, what: "Worried about the fee", source: "confirmed_summary" });
  });

  it("keeps an exchange whose id names a question, not an objection, as its own row", () => {
    const rows = pairObjections([objItem("q1", { kind: "question" })], [exch("q1")], callNo);
    expect(rows).toEqual([expect.objectContaining({ itemId: null, topic: "OBJ_C09", paired: true })]);
  });

  it("sorts by result, then the newest call, then the earlier minute", () => {
    const rows = pairObjections(
      [
        objItem("adv", { detail: { outcome: "advanced" } }),
        objItem("neu", { detail: { outcome: "neutral" } }),
        objItem("unk"),
        objItem("push", { detail: { outcome: "pushback" } }),
        objItem("un-old", { detail: { outcome: "unanswered" } }),
        objItem("un-new-late", { detail: { outcome: "unanswered" }, call_id: "C-2", call_started_at: "2026-12-05T06:00:00+00:00", minute: 30 }),
        objItem("un-new-early", { detail: { outcome: "unanswered" }, call_id: "C-2", call_started_at: "2026-12-05T06:00:00+00:00", minute: 3 }),
      ],
      [],
      callNo,
    );
    expect(rows.map((r) => r.itemId)).toEqual(["un-new-early", "un-new-late", "un-old", "push", "unk", "neu", "adv"]);
  });

  it("carries the item's tags and marks the evidence by item id only", () => {
    const rows = pairObjections([objItem("o1", { is_primary: true, provisional: true, source: "advisor_turn" }), objItem("o2", { quote: "quote o1" })], [], callNo, new Set(["o1"]));
    expect(rows.find((r) => r.itemId === "o1")).toMatchObject({ main: true, provisional: true, source: "advisor_turn", evidence: true });
    expect(rows.find((r) => r.itemId === "o2")!.evidence).toBe(false); // same words, other id
  });

  it("counts and filters by result", () => {
    const data = busyLead();
    const rows = pairObjections(data.items, data.exchanges, callNumbers(data));
    expect(rows).toHaveLength(14);
    expect(objectionCounts(rows)).toEqual({ all: 14, unanswered: 4, pushback: 2, neutral: 3, advanced: 5, unknown: 0 });
    expect(filterObjections(rows, "pushback").map((r) => r.result)).toEqual(["pushback", "pushback"]);
    expect(filterObjections(rows, "all")).toHaveLength(14);
  });
});

describe("questionRows", () => {
  it("puts the ones not answered first, then the newest call", () => {
    const data = busyLead();
    const rows = questionRows(data.items, callNumbers(data));
    expect(rows).toHaveLength(8);
    expect(rows.map((r) => r.answered)).toEqual([false, false, false, true, true, true, true, true]);
    expect(rows.slice(0, 3).map((r) => r.callNo)).toEqual([6, 6, 1]);
    expect(filterQuestions(rows, "no")).toHaveLength(3);
    expect(filterQuestions(rows, "yes")).toHaveLength(5);
    expect(filterQuestions(rows, "unknown")).toHaveLength(0);
  });
});

function tile(tiles: BriefTile[], key: BriefTile["key"]): BriefTile {
  const t = tiles.find((x) => x.key === key);
  if (!t) throw new Error(key);
  return t;
}

const lineWords = (t: BriefTile) => t.lines.map((l) => `${l.text}${l.strong ?? ""}${l.after ?? ""}`);

describe("briefTiles", () => {
  const tiles = briefTiles(busyLead(), LABELS, NAMES);

  it("has the six tiles in order", () => {
    expect(tiles.map((t) => t.key)).toEqual(["promises", "stage", "holding", "objections", "calls", "persona"]);
  });

  it("promises: open of all, counted by state", () => {
    const t = tile(tiles, "promises");
    expect([t.big, t.small]).toEqual(["3", "of 5"]);
    expect(lineWords(t)).toEqual(["1 overdue", "1 due today", "1 due 12 Dec"]);
    expect(t.lines.map((l) => l.tone)).toEqual(["bad", "warn", "warn"]);
  });

  it("promises: none, only closed, several later and undated", () => {
    expect(lineWords(tile(briefTiles(busyLead({ promises: [] }), LABELS, NAMES), "promises"))).toEqual(["No promise made on the calls yet"]);
    const closed = busyLead().promises.filter((p) => p.mark || p.state !== "open");
    const c = tile(briefTiles(busyLead({ promises: closed }), LABELS, NAMES), "promises");
    expect([c.big, c.small, ...lineWords(c)]).toEqual(["0", "of 2", "2 closed, none open"]);
    const base = busyLead().promises[2]!;
    const later = [
      { ...base, promise_key: "l1", due: "2026-12-14" },
      { ...base, promise_key: "l2", due: "2026-12-12" },
      { ...base, promise_key: "u1", due: null },
    ];
    expect(lineWords(tile(briefTiles(busyLead({ promises: later }), LABELS, NAMES), "promises"))).toEqual(["2 due later, first 12 Dec", "1 with no due date"]);
  });

  it("stage: the state, the reason or promise date, the follow-up (repeats the bar: muted), the CRM stage", () => {
    const t = tile(tiles, "stage");
    expect(t.state).toEqual({ label: "Overdue", tone: "bad", tagged: true });
    expect(t.lines).toEqual([
      { text: "Promise due ", strong: "9 Dec" },
      { text: "Follow-up on 12 Dec", muted: true },
      { text: "In the CRM: ", strong: "Follow-up" },
    ]);
  });

  it("holding back: the side and both reasons; enrolled; no assessment; side not clear", () => {
    const t = tile(tiles, "holding");
    expect(t.state).toEqual({ label: "Both sides", tone: "warn", tagged: false });
    expect(lineWords(t)).toEqual(["Lead: Fee too high for the current budget", "Advisor: Pushed urgency before the value was clear"]);
    const b = busyLead();
    const enrolled = tile(briefTiles({ ...b, lead: { ...b.lead, enrolled: true, sale_date: "2026-12-09" }, not_enrolled: null }, LABELS, NAMES), "holding");
    expect([enrolled.state?.label, enrolled.state?.tone, ...lineWords(enrolled)]).toEqual(["Enrolled", "ok", "on 9 Dec"]);
    const none = tile(briefTiles({ ...b, not_enrolled: { state: "open", assessment: null, advisor_factors: [] } }, LABELS, NAMES), "holding");
    expect([none.state?.label, none.state?.tone, none.lines.length]).toEqual(["No assessment yet", "neu", 0]);
    const a = b.not_enrolled!.assessment!;
    const unclear = tile(briefTiles({ ...b, not_enrolled: { ...b.not_enrolled!, assessment: { ...a, side: "unclear", lead_reason: null, advisor_reason: null } } }, LABELS, NAMES), "holding");
    expect([unclear.state?.label, unclear.state?.tone, ...lineWords(unclear)]).toEqual(["Not clear from the calls", "neu", "Lead: Nothing named", "Advisor: Nothing named"]);
  });

  it("objections: the count and the lines that are not zero", () => {
    const t = tile(tiles, "objections");
    expect(t.big).toBe("14");
    expect(lineWords(t)).toEqual(["4 not answered yet", "2 pushed back", "5 moved forward"]);
    const none = tile(briefTiles(busyLead({ items: [], exchanges: [] }), LABELS, NAMES), "objections");
    expect([none.big, ...lineWords(none)]).toEqual(["0", "No objection raised yet"]);
  });

  it("calls: dialled, the bar's numbers muted, the calls since the analysis in bold", () => {
    const t = tile(tiles, "calls");
    expect([t.big, t.small]).toEqual(["15", "dialled"]);
    expect(t.lines).toEqual([
      { text: "5 connected, as the CRM counts them", muted: true },
      { text: "Last connected 9 Dec", muted: true },
      { text: "", strong: "1 call", after: " since the last analysis" },
    ]);
    const none = tile(briefTiles(emptyLead(), LABELS, NAMES), "calls");
    expect([none.big, ...lineWords(none)]).toEqual(["0", "0 connected, as the CRM counts them", "No call connected yet"]);
  });

  it("persona: the anchor and its call; provisional; a group; none", () => {
    const t = tile(tiles, "persona");
    expect(t.persona).toEqual({ code: "P09", name: "Synthetic persona 09", provisional: false, group: false });
    expect(lineWords(t)).toEqual(["Anchor: Unsure of technical footing", "From call 3, 5 Dec"]);
    const b = busyLead();
    const prov = tile(briefTiles({ ...b, persona: { ...b.persona!, persona_code: "PROV", persona_suggested: "P09" } }, LABELS, NAMES), "persona");
    expect(prov.persona).toEqual({ code: "P09", name: "Synthetic persona 09", provisional: true, group: false });
    expect(prov.lines.at(-1)).toEqual({ text: "Provisional, best fit", muted: true });
    const group = tile(briefTiles({ ...b, persona: { ...b.persona!, persona_code: "NCP" } }, LABELS, NAMES), "persona");
    expect([group.persona?.name, group.persona?.group, ...lineWords(group)]).toEqual(["No clear persona", true, "The calls do not point to one persona."]);
    const prov2 = tile(briefTiles({ ...b, persona: { ...b.persona!, persona_code: "PROV", persona_suggested: null } }, LABELS, NAMES), "persona");
    expect([prov2.persona?.name, ...lineWords(prov2)]).toEqual(["Provisional, best fit", "The calls so far point to a persona but the evidence is not strong enough to count it."]);
    expect(tile(briefTiles(emptyLead(), LABELS, NAMES), "persona").persona?.name).toBe("Not analysed yet");
  });

  it("never draws a value the bar repeats in bold", () => {
    for (const t of tiles) for (const l of t.lines) if (l.muted) expect(l.strong).toBeUndefined();
  });
});

describe("callGroups", () => {
  const data = busyLead();
  const objections = pairObjections(data.items, data.exchanges, callNumbers(data), evidenceIds(data.not_enrolled));

  it("lists every call with its summary and what was said on it, by minute; dials in a row collapse", () => {
    const v = callGroups(data, "all", false, objections, evidenceIds(data.not_enrolled));
    expect(v.complete).toBe(true);
    expect(v.shown).toBe(15);
    expect(v.groups.map((g) => (g.kind === "call" ? `Call ${g.callNo}` : `dials ${g.rows.length}`))).toEqual([
      "Call 6",
      "dials 1",
      "Call 5",
      "dials 1",
      "Call 4",
      "dials 2",
      "Call 3",
      "dials 2",
      "Call 2",
      "Call 1",
      "dials 3",
    ]);
    const six = v.groups[0];
    if (six?.kind !== "call") throw new Error("call");
    expect(six.summary).toMatch(/^Fee and EMI dominated/);
    expect(six.analysis?.label).toBe("Analysing");
    expect(six.lines.map((l) => [l.kind, l.minute])).toEqual([
      ["objection", 29.4],
      ["advisor", 29.8],
      ["promise", 31],
      ["objection", 33],
      ["advisor", 33],
      ["question", 33.4],
      ["question", 34.2],
      ["objection", 35.1],
      ["objection", 37.5],
      ["promise", 38.2],
    ]);
    expect(six.lines.find((l) => l.kind === "promise")?.state).toEqual({ label: "Due today", tone: "warn", tagged: true });
    expect(six.lines.find((l) => l.kind === "advisor")).toMatchObject({ main: true, evidence: true });
    // every kind appears somewhere
    const kinds = new Set(v.groups.flatMap((g) => (g.kind === "call" ? g.lines.map((l) => l.kind) : [])));
    expect([...kinds].sort()).toEqual(["advisor", "gap", "motivation", "objection", "outcome", "pain", "promise", "question"]);
    const dials = v.groups[5];
    if (dials?.kind !== "attempts") throw new Error("attempts");
    // two dials in the same minute show seconds
    expect(dials.rows.map((r) => [r.when, r.length])).toEqual([
      ["6 Dec, 10:05:40", "9 s"],
      ["6 Dec, 10:05:02", null],
    ]);
    expect(v.orphan).toEqual([]);
  });

  it("keeps a stored call the dial rows leave out, with everything said on it", () => {
    const w = worstLead();
    const objs = pairObjections(w.items, w.exchanges, callNumbers(w), evidenceIds(w.not_enrolled));
    const v = callGroups(w, "all", false, objs, evidenceIds(w.not_enrolled));
    expect(v.groups.some((g) => g.kind === "call" && g.callNo === 123)).toBe(false);
    expect(v.unlisted.map((r) => [r.callNo, r.summary?.slice(0, 20), r.lines.length])).toEqual([[123, "Fee and EMI dominate", 8]]);
    expect(v.unlisted[0]!.lines.find((l) => l.kind === "objection" && l.minute === 121.25)).toBeTruthy();
    expect(v.orphan).toEqual([]);
    // every line said on a call is shown once, in a call block, the left-out call or the last group
    const shown = [...v.groups.flatMap((g) => (g.kind === "call" ? g.lines : [])), ...v.unlisted.flatMap((r) => r.lines), ...v.orphan];
    expect(shown).toHaveLength(onCallLines(w, objs, evidenceIds(w.not_enrolled)).length);
  });

  it("puts what was said on an unlisted call, or on no call, in a last group", () => {
    const items = [...data.items, { ...data.items[0]!, item_id: "old", call_id: "C-OLD", minute: 4 }, { ...data.items[0]!, item_id: "none", call_id: null, minute: null }];
    const v = callGroups({ ...data, items }, "all", false, objections);
    expect(v.orphan.map((l) => l.key)).toEqual(["i:old", "i:none"]);
  });

  it("shows 20 rows first, then all, and narrows to the calls with talk time", () => {
    const rows: LeadDial[] = [...data.dials!.rows];
    for (let i = 0; i < 14; i++) rows.push({ ...rows[6]!, started_at: `2026-11-${String(28 - i).padStart(2, "0")}T05:00:00+00:00` });
    const many: OpenLead = { ...data, dials: { ...data.dials!, listed: rows.length, rows } };
    const first = callGroups(many, "all", false, objections);
    expect(first.shown).toBe(20);
    expect(first.more).toBe("Show all 29 calls");
    expect(callGroups(many, "all", true, objections).shown).toBe(29);
    const talk = callGroups(many, "talk", false, objections);
    expect(talk.groups.every((g) => g.kind === "call")).toBe(true);
    expect(talk.shown).toBe(6);
    expect(first.filter).toEqual({ all: "All calls (29)", talk: "With talk time (6)" });
  });

  it("says nothing when a call has no summary, and uses the stored calls without the dials", () => {
    const card = { ...data.insight!.card, call_summaries: [] };
    const v = callGroups({ ...data, dials: undefined, insight: { ...data.insight!, card } }, "all", false, objections);
    expect(v.complete).toBe(false);
    expect(v.groups).toHaveLength(6);
    expect(v.groups.every((g) => g.kind === "call" && g.summary === null)).toBe(true);
    expect(v.filter).toBeNull();
  });
});

describe("tabCounts", () => {
  it("counts every tab, with a plus while more activity can load", () => {
    const data = busyLead();
    const objections = pairObjections(data.items, data.exchanges, callNumbers(data));
    expect(tabCounts(data, objections, { loaded: 14, more: true })).toEqual({
      prepare: { text: "3 open", words: "promises" },
      objections: { text: "22", words: "items" },
      calls: { text: "15", words: "dialled" },
      coaching: { text: "10", words: "items" },
      facts: { text: "14+", words: "entries" },
    });
  });
  it("counts a stored call the dial list leaves out, as the Calls tab lists it", () => {
    const w = worstLead();
    expect(w.dials!.listed).toBe(14);
    expect(unlistedCalls(w).map((c) => c.call_no)).toEqual([123]);
    expect(tabCounts(w, [], { loaded: 0, more: false }).calls).toEqual({ text: "15", words: "dialled" });
    expect(unlistedNote(1)).toBe("Also listed: 1 stored call the dial list leaves out.");
    expect(unlistedNote(0)).toBeNull();
    expect(unlistedCalls(busyLead())).toEqual([]);
    expect(unlistedCalls({ ...w, dials: undefined })).toEqual([]);
  });

  it("shows zero and hides Prepare's count when nothing is open", () => {
    const data = emptyLead();
    expect(tabCounts(data, [], { loaded: 0, more: false })).toEqual({
      prepare: null,
      objections: { text: "0", words: "items" },
      calls: { text: "0", words: "dialled" },
      coaching: { text: "0", words: "items" },
      facts: { text: "0", words: "entries" },
    });
    // without every dial, the stored calls
    expect(tabCounts({ ...busyLead(), dials: undefined }, [], { loaded: 0, more: false }).calls).toEqual({ text: "6", words: "connected" });
    expect(BUSY_CALLS).toHaveLength(6);
  });
});

describe("storyParagraphs", () => {
  const S1 = "The lead works in testing and wants a product role within two years.";
  const S2 = "Money is the open question, and the family has not agreed yet either.";
  const S3 = "Placement support came up on the last call and got no clear answer.";

  it("keeps one sentence as one paragraph", () => {
    expect(storyParagraphs(S1)).toEqual([S1]);
  });

  it("puts at most two sentences in a paragraph and never changes a character", () => {
    const text = `${S1} ${S2} ${S3}`;
    const p = storyParagraphs(text);
    expect(p).toEqual([`${S1} ${S2}`, S3]);
    expect(p.join(" ")).toBe(text);
  });

  it("does not split after an abbreviation or inside a number", () => {
    const text = `The lead earns about 4.5 lakh more than Dr. Rao's team expected, e.g. Within the band. ${S2} ${S3}`;
    const p = storyParagraphs(text);
    expect(p[0]).toBe(`The lead earns about 4.5 lakh more than Dr. Rao's team expected, e.g. Within the band. ${S2}`);
    expect(p[1]).toBe(S3);
  });

  it("splits before a quote mark and keeps the quote whole", () => {
    const text = `The lead said the fee is high for now. “I need to ask at home first,” they said on the last call. ${S3}`;
    const p = storyParagraphs(text);
    expect(p).toEqual([`The lead said the fee is high for now. “I need to ask at home first,” they said on the last call.`, S3]);
  });

  it("starts a new paragraph rather than pass about 320 characters", () => {
    const long = `${"The lead keeps coming back to the same worry about skills and time, ".repeat(4).trim()}.`;
    const text = `${long} ${S2}`;
    expect(long.length).toBeGreaterThan(250);
    expect(storyParagraphs(text)).toEqual([long, S2]);
  });

  it("stays one paragraph when a split would leave a very short one, or nothing is recognised", () => {
    const text = `${S1} ${S2} Fee is the issue.`;
    expect(storyParagraphs(text)).toEqual([text]);
    expect(storyParagraphs("no sentence end here at all")).toEqual(["no sentence end here at all"]);
    expect(storyParagraphs("   ")).toEqual([]);
  });
});
