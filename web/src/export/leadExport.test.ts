import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setApiClient } from "../api/client";
import { AppError } from "../api/errors";
import { exportErrorText } from "../components/ExportButton";
import type { ActivityRow, OpenLead, Paged } from "../api/types";
import { pairObjections, callNumbers, resultState } from "../pages/lead/tabsLogic";
import { ME, fakeApi } from "../test/fakes";
import { BUSY_ID, LABEL_ROWS, busyLead, emptyLead, worstLead } from "../test/leadFixtures";
import { blobBytes, readXlsx, sheetValues, type ReadBook } from "../test/xlsxRead";
import { saveFile } from "./download";
import { buildLeadExport, exportLead, LEAD_SHEETS, readLeadForExport, type LeadExportArgs } from "./leadExport";

vi.mock("./download", () => ({ saveFile: vi.fn() }));

const LABELS = new Map(LABEL_ROWS.map((l) => [l.code, l.label]));
const NAMES = new Map([["P09", "Synthetic persona 09"]]);
const START = { export_id: "00000000-0000-4000-8000-0000000000e2", today: "2026-12-10", generated_at: "2026-12-10T09:02:00Z" };

function serve(opts: { lead?: OpenLead; activity?: (cursor: string) => Paged<ActivityRow> } = {}) {
  const calls: { fn: string; args: Record<string, unknown> }[] = [];
  const api = fakeApi({
    export_lead_start: (a) => {
      calls.push({ fn: "export_lead_start", args: a as Record<string, unknown> });
      return START;
    },
    open_lead: (a) => {
      calls.push({ fn: "open_lead", args: a as Record<string, unknown> });
      return opts.lead ?? busyLead();
    },
    lead_activity: (a) => {
      calls.push({ fn: "lead_activity", args: a as Record<string, unknown> });
      const cursor = (a as { p_cursor: string }).p_cursor;
      return opts.activity ? opts.activity(cursor) : { rows: [], next_cursor: null };
    },
  });
  setApiClient(api);
  return { calls, api };
}

const args = (over: Partial<LeadExportArgs> = {}): LeadExportArgs => ({ me: ME, leadId: BUSY_ID, labels: LABELS, names: NAMES, ...over });

/** A lead already read (as the page's query would give it), at 14:00 IST on 10 Dec. */
const READ_AT = "2026-12-10T08:30:00.000Z";
const loaded = (data: OpenLead) => async () => ({ data, readAt: READ_AT });

async function bookOf(a: LeadExportArgs): Promise<ReadBook> {
  return readXlsx(await blobBytes((await buildLeadExport(a)).blob));
}

function values(book: ReadBook, name: string): (string | number | null)[][] {
  const s = book.sheets.find((x) => x.name === name);
  if (!s) throw new Error(`no sheet ${name}`);
  const header = s.rows.get(1)!;
  return sheetValues(s, header.size);
}

beforeEach(() => vi.mocked(saveFile).mockClear());
afterEach(() => setApiClient(null));

describe("the lead workbook", () => {
  it("has every sheet, About first, opening on the lead's facts, from the page's data", async () => {
    const { calls } = serve();
    const book = await bookOf(args({ load: loaded(busyLead()) }));
    expect(book.sheets.map((s) => s.name)).toEqual(["About this export", ...LEAD_SHEETS]);
    for (const s of book.sheets) expect(s.name.length).toBeLessThanOrEqual(31);
    expect(book.sheets[book.activeTab]!.name).toBe("Lead facts");
    // the start is logged first; the lead read is the given one; activity pages follow
    expect(calls.map((c) => c.fn)).toEqual(["export_lead_start", "lead_activity"]);
    expect(calls[0]!.args).toEqual({ p_lead_id: BUSY_ID });
    expect(calls[1]!.args).toEqual({ p_lead_id: BUSY_ID, p_cursor: "cursor-synthetic-2" });
  });

  it("fails with words for the status, and saves nothing, when an activity page is refused", async () => {
    serve({
      activity: () => {
        throw new AppError("invalid_input", { code: "invalid_cursor" });
      },
    });
    const run = exportLead(args({ load: loaded(busyLead()) }));
    await expect(run).rejects.toMatchObject({ kind: "invalid_input", code: "invalid_cursor" });
    expect(saveFile).not.toHaveBeenCalled();
    const said = exportErrorText(await run.catch((e: unknown) => e));
    expect(said.text).toMatch(/^This did not load\. \S/);
    expect(said.retry).toBe(true);
  });

  it("says on the About sheet when the lead's data was read", async () => {
    serve();
    const about = values(await bookOf(args({ load: loaded(busyLead()) })), "About this export");
    const row = about.find((r) => r[0] === "Lead data read at (IST)");
    expect(row?.[1]).toBeCloseTo(46366 + 14 / 24, 6);
  });

  it("uses the page's copy when under a minute old, else reads again without touching the page's cache", async () => {
    const { calls } = serve();
    const qc = new QueryClient();
    const key = ["open_lead", BUSY_ID];
    // the page read it just now: no second read
    const at = Date.now() - 5_000;
    qc.setQueryData(key, busyLead(), { updatedAt: at });
    const fresh = await readLeadForExport(qc, BUSY_ID);
    expect(calls.filter((c) => c.fn === "open_lead")).toHaveLength(0);
    expect(fresh.readAt).toBe(new Date(at).toISOString());
    // the page has had it open for an hour: read again, and the time is the new read's
    const old = emptyLead({ lead: { ...emptyLead().lead, lead_id: BUSY_ID } });
    qc.setQueryData(key, old, { updatedAt: Date.now() - 3_600_000 });
    const updatedAt = qc.getQueryState(key)!.dataUpdatedAt;
    const stored = qc.getQueryData(key);
    const events: string[] = [];
    const stop = qc.getQueryCache().subscribe((e) => events.push(e.type));
    const before = Date.now();
    const again = await readLeadForExport(qc, BUSY_ID);
    stop();
    expect(calls.filter((c) => c.fn === "open_lead")).toHaveLength(1);
    expect(again.data.items.length).toBeGreaterThan(0);
    expect(Date.parse(again.readAt)).toBeGreaterThanOrEqual(before - 1);
    // the page's query is untouched: same data, same time, no event a page would re-render on
    expect(qc.getQueryData(key)).toBe(stored);
    expect(qc.getQueryState(key)!.dataUpdatedAt).toBe(updatedAt);
    expect(events).toEqual([]);
    // a copy marked out of date is read again too
    qc.setQueryData(key, busyLead(), { updatedAt: Date.now() });
    await qc.invalidateQueries({ queryKey: key, refetchType: "none" });
    await readLeadForExport(qc, BUSY_ID);
    expect(calls.filter((c) => c.fn === "open_lead")).toHaveLength(2);
    // a fresh copy while a change is still being saved (its unconfirmed state is in the copy): read again
    qc.setQueryData(key, busyLead(), { updatedAt: Date.now() });
    let saved: () => void = () => undefined;
    const saving = qc
      .getMutationCache()
      .build(qc, { mutationFn: () => new Promise<void>((resolve) => (saved = resolve)) })
      .execute(undefined);
    await vi.waitFor(() => expect(qc.isMutating()).toBe(1));
    await readLeadForExport(qc, BUSY_ID);
    expect(calls.filter((c) => c.fn === "open_lead")).toHaveLength(3);
    saved();
    await saving;
    // once it is saved, the fresh copy is used again
    qc.setQueryData(key, busyLead(), { updatedAt: Date.now() });
    await readLeadForExport(qc, BUSY_ID);
    expect(calls.filter((c) => c.fn === "open_lead")).toHaveLength(3);
  });

  it("is not stopped by the page refreshing its query (a promise marked meanwhile), only by Cancel", async () => {
    let release: (v: OpenLead) => void = () => undefined;
    const signals: (AbortSignal | undefined)[] = [];
    setApiClient({
      async rpc<T>(fn: string, _args: object = {}, opts: { signal?: AbortSignal } = {}) {
        if (fn === "export_lead_start") return START as T;
        if (fn === "lead_activity") return { rows: [], next_cursor: null } as T;
        if (fn === "open_lead") {
          signals.push(opts.signal);
          return new Promise<T>((resolve, reject) => {
            release = (v) => resolve(v as T);
            opts.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
          });
        }
        throw new Error(fn);
      },
      async select<T>() {
        return [] as T[];
      },
    });
    const qc = new QueryClient();
    const key = ["open_lead", BUSY_ID];
    qc.setQueryData(key, busyLead(), { updatedAt: Date.now() - 3_600_000 });
    // a promise mark: the page's mutation cancels and refreshes the lead's query while the export reads
    const own = new AbortController();
    const run = buildLeadExport(args({ signal: own.signal, load: (s) => readLeadForExport(qc, BUSY_ID, s) }));
    await vi.waitFor(() => expect(signals).toHaveLength(1));
    await qc.cancelQueries({ queryKey: key });
    qc.setQueryData(key, emptyLead(), { updatedAt: Date.now() });
    await qc.invalidateQueries({ queryKey: key, refetchType: "none" });
    expect(signals[0]!.aborted).toBe(false);
    release(busyLead());
    const book = await readXlsx(await blobBytes((await run).blob));
    expect(values(book, "Objections").slice(1)).toHaveLength(14);
    // the export's Cancel does stop its read
    const c = new AbortController();
    qc.setQueryData(key, busyLead(), { updatedAt: Date.now() - 3_600_000 });
    const cancelled = buildLeadExport(args({ signal: c.signal, load: (s) => readLeadForExport(qc, BUSY_ID, s) }));
    await vi.waitFor(() => expect(signals).toHaveLength(2));
    c.abort();
    expect(signals[1]!.aborted).toBe(true);
    await expect(cancelled).rejects.toMatchObject({ name: "AbortError" });
  });

  it("reads the lead fresh when no reader is given", async () => {
    const { calls } = serve();
    await bookOf(args());
    expect(calls.map((c) => c.fn)).toEqual(["export_lead_start", "open_lead", "lead_activity"]);
  });

  it("writes each sheet's header row", async () => {
    serve();
    const book = await bookOf(args({ load: loaded(busyLead()) }));
    expect(values(book, "Objections")[0]).toEqual([
      "Result",
      "Objection",
      "Objection code",
      "What was said",
      "Whose words",
      "In short",
      "Advisor's reply (summary)",
      "Advisor's words",
      "Approach",
      "Call no.",
      "Call date (IST)",
      "Minute",
      "Before the sale",
      "Main",
      "Provisional",
    ]);
    expect(values(book, "Questions")[0]).toEqual(["Question", "In short", "Topic", "Topic code", "Answered", "Call no.", "Call date (IST)", "Minute"]);
    expect(values(book, "Calls")[0]).toEqual(["Date and time (IST)", "Kind", "Call no.", "Minutes", "Connected", "PA", "Analysis"]);
    expect(values(book, "Activity")[0]).toEqual(["Date and time (IST)", "Source", "Kind", "Who", "Title", "Details"]);
    expect(values(book, "Lead facts")[0]).toEqual(["Field", "Value"]);
  });

  it("lists each objection once, paired as on the Objections tab, with the tab's words", async () => {
    serve();
    const data = busyLead();
    const book = await bookOf(args({ load: loaded(data) }));
    const rows = values(book, "Objections").slice(1);
    const paired = pairObjections(data.items, data.exchanges, callNumbers(data));
    expect(rows).toHaveLength(paired.length);
    expect(rows).toHaveLength(14);
    expect(rows.map((r) => r[0])).toEqual(paired.map((p) => resultState(p.result).label));
    expect(rows.map((r) => r[2])).toEqual(paired.map((p) => p.topic));
    // every objection quote appears exactly once
    const quotes = rows.map((r) => r[3]).filter(Boolean);
    expect(new Set(quotes).size).toBe(quotes.length);
    // labels from the taxonomy, the advisor's reply beside the lead's words
    const fee = rows.find((r) => r[2] === "OBJ_C01")!;
    expect(fee[1]).toBe("Fee too high");
    expect(fee[6]).toBe("Broke the fee into monthly EMI and set it against one band's raise.");
    expect(fee[8]).toBe("Reframe as return");
    expect(fee[12]).toBe("Yes");
  });

  it("says Yes, No or Not known for whether a question was answered", async () => {
    serve();
    const data = busyLead();
    const firstQ = data.items.findIndex((i) => i.kind === "question");
    data.items[firstQ] = { ...data.items[firstQ]!, detail: null };
    const book = await bookOf(args({ load: loaded(data) }));
    const answered = values(book, "Questions").slice(1).map((r) => r[4]);
    expect(answered).toHaveLength(8);
    expect(new Set(answered)).toEqual(new Set(["Yes", "No", "Not known"]));
    expect(answered.filter((a) => a === "Not known")).toHaveLength(1);
  });

  it("writes typed facts: days as dates, counts as numbers", async () => {
    serve();
    const book = await bookOf(args({ load: loaded(busyLead()) }));
    const facts = new Map(values(book, "Lead facts").slice(1).map((r) => [r[0], r[1]]));
    expect(facts.get("Lead ID")).toBe(BUSY_ID);
    expect(facts.get("Formatted date")).toBe(46357); // 1 Dec 2026
    expect(facts.get("Month")).toBe("M0");
    expect(facts.get("Calls dialled")).toBe(15);
    expect(facts.get("Persona")).toBe("P09 Synthetic persona 09");
    expect(facts.get("Placed on")).toBe("Unsure of technical footing");
    expect(facts.get("Stage")).toBe("Overdue");
  });

  it("gives an empty section one row: None for this lead", async () => {
    serve({ lead: emptyLead() });
    const book = await bookOf(args());
    for (const name of ["Call summaries", "What they said", "Objections", "Questions", "Skill gaps", "Advisor by call", "Promises", "Calls", "Activity", "Story and summary"]) {
      expect([name, values(book, name).slice(1)]).toEqual([name, [["None for this lead", ...Array(values(book, name)[0]!.length - 1).fill(null)]]]);
    }
  });

  it("reads activity pages up to the cap and says so on the About sheet", async () => {
    let n = 0;
    const { calls } = serve({
      activity: () => {
        n += 1;
        return {
          rows: Array.from({ length: 30 }, (_, i) => ({
            source: "salesforce" as const,
            source_id: `A-${n}-${i}`,
            occurred_at: "2026-12-01T05:30:00Z",
            kind: "task",
            actor_person_id: null,
            actor_name: "Advisor 12",
            title: `=HYPERLINK("http://example.test") ${n}-${i}`,
            detail: { outcome: "done", count: 2 },
          })),
          next_cursor: `c${n}`,
        };
      },
    });
    const book = await bookOf(args({ load: loaded(busyLead()) }));
    // the first page came with the lead: 19 more pages make 20
    expect(calls.filter((c) => c.fn === "lead_activity")).toHaveLength(19);
    const activity = values(book, "Activity").slice(1);
    expect(activity).toHaveLength(busyLead().activity.rows.length + 19 * 30);
    expect(activity.find((r) => String(r[4]).startsWith("=HYPERLINK"))![5]).toBe("outcome: done; count: 2");
    // a title that looks like a formula is text with the quote prefix
    const s = book.sheets.find((x) => x.name === "Activity")!;
    const cell = [...s.rows.values()].flatMap((r) => [...r.values()]).find((c) => c.text?.startsWith("=HYPERLINK"))!;
    expect(cell.type).toBe("inlineStr");
    expect(book.styles[cell.style]!.quotePrefix).toBe(true);
    const notes = values(book, "About this export").filter((r) => r[0] === "Note").map((r) => r[1]);
    expect(notes.some((t) => String(t).startsWith("Activity: the newest"))).toBe(true);
  });

  it("states the server's caps on the sections that reach them", async () => {
    serve();
    const w = worstLead();
    const data: OpenLead = { ...w, dials: { ...w.dials!, listed: 650 }, items: Array.from({ length: 500 }, (_, i) => ({ ...w.items[0]!, item_id: `I-${i}` })) };
    const book = await bookOf(args({ load: loaded(data) }));
    const notes = values(book, "About this export").filter((r) => r[0] === "Note").map((r) => String(r[1]));
    expect(notes.some((t) => t.startsWith("What they said, Objections, Questions: the first 500 items"))).toBe(true);
    expect(notes.some((t) => t.startsWith("Calls: the newest"))).toBe(true);
  });

  it("holds nothing from the chat and no transcript, and asks for neither", async () => {
    const { api } = serve();
    const book = await bookOf(args({ load: loaded(busyLead()) }));
    expect(api.calls.some((c) => c.startsWith("chat_"))).toBe(false);
    const notes = values(book, "About this export").map((r) => String(r[1]));
    expect(notes).toContain("Not included: the chat about this lead and call transcripts.");
  });

  it("saves the file under the lead's id and the day", async () => {
    serve();
    const out = await exportLead(args({ load: loaded(busyLead()) }));
    expect(out).toEqual({ kind: "saved", text: `Downloaded Persona Hub lead ${BUSY_ID} 2026-12-10.xlsx` });
    expect(vi.mocked(saveFile).mock.calls[0]![1]).toBe(`Persona Hub lead ${BUSY_ID} 2026-12-10.xlsx`);
  });

  it("saves nothing when cancelled", async () => {
    serve();
    const c = new AbortController();
    c.abort();
    await expect(exportLead(args({ load: loaded(busyLead()), signal: c.signal }))).rejects.toBeTruthy();
    expect(saveFile).not.toHaveBeenCalled();
  });
});
