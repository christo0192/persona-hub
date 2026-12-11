import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setApiClient } from "../api/client";
import { AppError } from "../api/errors";
import type { AppRole, ExportLeadRow, ExportLeadsPage, ExportLeadsStart, LeadFilterOptions, LeadFilters, Me } from "../api/types";
import { exportErrorText } from "../components/ExportButton";
import { ME, fakeApi } from "../test/fakes";
import { blobBytes, readXlsx, sheetValues } from "../test/xlsxRead";
import { saveFile } from "./download";
import { buildLeadsExport, capMessage, countNotes, entryWords, exportLeads, filterLines, leadsColumns, leadsRow, sortExportRows } from "./leadsExport";

vi.mock("./download", () => ({ saveFile: vi.fn() }));

const TODAY = "2026-12-10";
const GENERATED = "2026-12-10T09:02:00Z"; // 14:32 IST
const NAMES = new Map([
  ["P03", "Synthetic persona 03"],
  ["P07", "Synthetic persona 07"],
]);

function row(id: string, over: Partial<ExportLeadRow> = {}): ExportLeadRow {
  return {
    lead_id: id,
    entry_date: "2026-11-15",
    role_domain: "QA Engineer",
    experience_band: "5-8 yrs",
    city: "Sample City",
    persona_code: "P03",
    persona_suggested: null,
    lead_status: "Interested - call back",
    status_bucket: "int",
    enrolled: false,
    prior_customer: false,
    todo_state: "on_track",
    promise_due: null,
    followup_on: null,
    last_call_at: "2026-12-08T05:30:00Z",
    calls: 4,
    connected_calls: 2,
    owner_name: "Advisor 12",
    pod: "Pod North",
    sort_key: 0,
    ...over,
  };
}

const meAs = (role: AppRole): Me => ({ ...ME, role, scope: role === "pa" ? "own" : role === "manager" ? "team" : "all" });

/**
 * A fake run: start, then pages of `size` in lead-id order, as the server sends them (`asGiven`:
 * in the order given, as a database with another collation would). `lastExtra` is added to the
 * last page (what a server says about leads that matched later).
 */
function serve(
  rows: ExportLeadRow[],
  opts: { size?: number; start?: Partial<ExportLeadsStart>; failAt?: number; error?: AppError; planned?: number; asGiven?: boolean; lastExtra?: Record<string, unknown> } = {},
) {
  const size = opts.size ?? 2;
  const ordered = opts.asGiven ? [...rows] : [...rows].sort((a, b) => (a.lead_id < b.lead_id ? -1 : 1));
  const calls: { fn: string; args: Record<string, unknown> }[] = [];
  let pages = 0;
  const api = fakeApi({
    export_leads_start: (args) => {
      calls.push({ fn: "start", args: args as Record<string, unknown> });
      return { ok: true, export_id: "00000000-0000-4000-8000-0000000000e1", total: opts.planned ?? rows.length, cap: 100000, today: TODAY, generated_at: GENERATED, page_size: size, ...opts.start };
    },
    export_leads_page: (args) => {
      const a = args as { p_after: string | null };
      calls.push({ fn: "page", args: a });
      pages += 1;
      if (opts.failAt === pages) throw opts.error ?? new AppError("server");
      const from = a.p_after == null ? 0 : ordered.findIndex((r) => r.lead_id === a.p_after) + 1;
      const chunk = ordered.slice(from, from + size);
      const last = chunk[chunk.length - 1];
      const done = from + size >= ordered.length;
      const page: ExportLeadsPage = { rows: chunk, next_after: done ? null : (last?.lead_id ?? null), sent: from + chunk.length, planned: opts.planned ?? rows.length, cap: 100000, more_exist: false, repeated: false };
      return done ? { ...page, ...opts.lastExtra } : page;
    },
  });
  setApiClient(api);
  return { calls };
}

async function bookOf(blob: Blob) {
  return readXlsx(await blobBytes(blob));
}

beforeEach(() => {
  vi.mocked(saveFile).mockClear();
});

afterEach(() => {
  setApiClient(null);
  vi.useRealTimers();
});

describe("the Leads sheet's columns", () => {
  it("follow the table's role rule: no PA or Pod for an advisor, PA for a manager, both above", () => {
    const headers = (r: AppRole) => leadsColumns(r).map((c) => c.header);
    expect(headers("pa")).not.toContain("PA");
    expect(headers("pa")).not.toContain("Pod");
    expect(headers("manager")).toContain("PA");
    expect(headers("manager")).not.toContain("Pod");
    for (const r of ["leadership", "admin"] as const) expect(headers(r).slice(-2)).toEqual(["PA", "Pod"]);
    expect(headers("pa").slice(0, 3)).toEqual(["Lead ID", "Formatted date", "Month"]);
    for (const r of ["pa", "manager", "leadership", "admin"] as const) expect(leadsRow(row("L1"), r, TODAY, NAMES)).toHaveLength(leadsColumns(r).length);
  });

  it("splits each table cell into typed values", () => {
    const r = leadsRow(
      row("L1", { persona_code: "PROV", persona_suggested: "P07", todo_state: "overdue", promise_due: "2026-12-09", followup_on: "2026-12-12", owner_name: null, pod: null, enrolled: true }),
      "admin",
      TODAY,
      NAMES,
    );
    const cols = leadsColumns("admin").map((c) => c.header);
    const at = (h: string) => r[cols.indexOf(h)];
    expect(at("Formatted date")).toEqual({ date: "2026-11-15" });
    expect(at("Month")).toBe("M-1");
    expect(at("Persona")).toBe("P07 Synthetic persona 07");
    expect(at("Persona note")).toBe("Provisional: best fit");
    expect(at("Stage")).toBe("Overdue");
    expect(at("Promise due")).toEqual({ date: "2026-12-09" });
    // the follow-up date only for the follow-up stage, as in the table
    expect(at("Follow-up date")).toEqual({ date: null });
    expect(at("Last call (IST)")).toEqual({ at: "2026-12-08T05:30:00Z" });
    expect(at("Calls dialled")).toBe(4);
    expect(at("Enrolled")).toBe("Yes");
    expect(at("PA")).toBe("Not matched");
    expect(at("Pod")).toBe("No pod");
    const group = leadsRow(row("L2", { persona_code: "NCP", todo_state: "followup_due", followup_on: "2026-12-12" }), "pa", TODAY, NAMES);
    expect(group[6]).toBe("No clear persona");
    expect(group[14]).toEqual({ date: "2026-12-12" });
    expect(leadsRow(row("L3", { persona_code: null }), "pa", TODAY, NAMES)[6]).toBe("Not analysed yet");
  });
});

describe("the order", () => {
  // rows arrive in the database's lead-id order; each sort's key is the one the list orders by (smaller first)
  const epoch = (iso: string) => Date.parse(iso) / 1000;
  const days = (iso: string) => Date.parse(`${iso}T00:00:00Z`) / 86_400_000;
  const leads = [
    { id: "L0000001", rank: 3, call: "2026-12-01T10:00:00Z", entry: "2026-10-02" },
    { id: "L0000002", rank: 1, call: null, entry: null },
    { id: "L0000009", rank: 2, call: "2026-12-09T10:00:00Z", entry: "2026-11-20" },
    { id: "L0000010", rank: 1, call: "2026-12-09T10:00:00Z", entry: "2026-12-01" },
  ];
  const withKey = (sort: string) =>
    leads.map((l) =>
      row(l.id, {
        sort_key:
          sort === "priority" ? l.rank : sort === "last_call" ? -(l.call ? epoch(l.call) : 0) : sort === "entry_date" ? -(l.entry ? days(l.entry) : 0) : 0,
      }),
    );

  it("is most urgent first, ties by lead id", () => {
    expect(sortExportRows(withKey("priority")).map((r) => r.lead_id)).toEqual(["L0000002", "L0000010", "L0000009", "L0000001"]);
  });
  it("is the latest call first, no call last, ties by lead id", () => {
    expect(sortExportRows(withKey("last_call")).map((r) => r.lead_id)).toEqual(["L0000009", "L0000010", "L0000001", "L0000002"]);
  });
  it("is the newest formatted date first, no date last", () => {
    expect(sortExportRows(withKey("entry_date")).map((r) => r.lead_id)).toEqual(["L0000010", "L0000009", "L0000001", "L0000002"]);
  });
  // the order a database with a language-aware collation gives (not the browser's string order)
  const COLLATED = ["a-1", "A_1", "a1", "A-2", "b_1", "B-1", "x_y", "x-y"];

  it("keeps ties in the order the rows arrived, never comparing ids in the browser", () => {
    expect([...COLLATED].sort()).not.toEqual(COLLATED); // a plain string sort would reorder them
    const lead_id = sortExportRows(COLLATED.map((id) => row(id, { sort_key: 0 }))).map((r) => r.lead_id);
    expect(lead_id).toEqual(COLLATED);
    // with keys: ascending by key, each key's leads in arrival order
    const keyed = COLLATED.map((id, i) => row(id, { sort_key: i % 2 }));
    expect(sortExportRows(keyed).map((r) => r.lead_id)).toEqual(["a-1", "a1", "b_1", "x_y", "A_1", "A-2", "B-1", "x-y"]);
  });

  it("writes the file in the database's order for the lead ID sort", async () => {
    serve(
      COLLATED.map((id) => row(id)),
      { size: 3, asGiven: true },
    );
    const r = await buildLeadsExport({ me: meAs("pa"), filters: {}, sort: "lead_id", names: NAMES });
    if (r.kind !== "file") throw new Error("no file");
    const values = sheetValues((await bookOf(r.blob)).sheets[1]!, 1).slice(1).map((v) => v[0]);
    expect(values).toEqual(COLLATED);
  });

  it("puts the file in the table's order whatever order the pages came in", async () => {
    serve(withKey("last_call"), { size: 3 });
    const r = await buildLeadsExport({ me: meAs("leadership"), filters: {}, sort: "last_call", names: NAMES });
    if (r.kind !== "file") throw new Error("no file");
    const book = await bookOf(r.blob);
    const leadsSheet = book.sheets.find((s) => s.name === "Leads")!;
    const values = sheetValues(leadsSheet, 1).slice(1).map((v) => v[0]);
    expect(values).toEqual(["L0000009", "L0000010", "L0000001", "L0000002"]);
  });
});

describe("the run", () => {
  it("reads every page in turn, then writes About and Leads, opening on Leads", async () => {
    const rows = Array.from({ length: 5 }, (_, i) => row(`L000000${i + 1}`, { sort_key: 5 - i }));
    const { calls } = serve(rows, { size: 2 });
    const progress: unknown[] = [];
    const filters: LeadFilters = { buckets: ["fu", "int"], entry_month: "m1" };
    const r = await buildLeadsExport({ me: meAs("manager"), filters, sort: "priority", names: NAMES, onProgress: (p) => progress.push(p) });
    expect(calls.map((c) => c.fn)).toEqual(["start", "page", "page", "page"]);
    expect(calls[0]!.args).toEqual({ p_filters: filters, p_sort: "priority" });
    expect(calls.slice(1).map((c) => c.args.p_after)).toEqual([null, "L0000002", "L0000004"]);
    expect(progress).toContainEqual({ phase: "loading", sent: 5, total: 5 });
    expect(progress[progress.length - 1]).toEqual({ phase: "building" });
    if (r.kind !== "file") throw new Error("no file");
    expect(r.fileName).toBe("Persona Hub leads 2026-12-10 14-32 IST.xlsx");
    expect(r.written).toBe(5);
    const book = await bookOf(r.blob);
    expect(book.sheets.map((s) => s.name)).toEqual(["About this export", "Leads"]);
    expect(book.activeTab).toBe(1);
    const leads = book.sheets[1]!;
    expect(sheetValues(leads, leadsColumns("manager").length)[0]).toEqual(leadsColumns("manager").map((c) => c.header));
    expect(leads.rows.size).toBe(6);
    expect(leads.xml).toContain("<autoFilter");
  });

  it("counts the month from the run's day, not the browser's clock", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2027-03-02T12:00:00Z"));
    serve([row("L1", { entry_date: "2026-12-01" }), row("L2", { entry_date: "2026-10-31" }), row("L3", { entry_date: null })]);
    const r = await buildLeadsExport({ me: meAs("pa"), filters: {}, sort: "lead_id", names: NAMES });
    if (r.kind !== "file") throw new Error("no file");
    const leads = (await bookOf(r.blob)).sheets[1]!;
    expect(sheetValues(leads, 3).slice(1)).toEqual([
      ["L1", 46357, "M0"],
      ["L2", 46326, "M-2"],
      ["L3", null, "No formatted date"],
    ]);
  });

  it("writes the About sheet: who, when, scope, every filter in words, sort, both counts", async () => {
    serve([row("L1"), row("L2")], { planned: 3 });
    const options = { pas: [{ person_id: 7, name: "Advisor 07", pod: "Pod North", leads: 3 }] } as unknown as LeadFilterOptions;
    const filters: LeadFilters = {
      statuses: ["Interested - call back", "Follow-up booked"],
      entry_from: "2026-11-01",
      entry_to: "2026-11-15",
      stages: ["overdue", "going_quiet"],
      personas: ["P03", "NCP"],
      todo: "promise",
      enrolled: false,
      prior_customer: true,
      pod: "Pod North",
      pa: 7,
    };
    const r = await buildLeadsExport({ me: { ...meAs("leadership"), name: "Synthetic Leader 01" }, filters, sort: "entry_date", options, names: NAMES });
    if (r.kind !== "file") throw new Error("no file");
    const about = sheetValues((await bookOf(r.blob)).sheets[0]!, 2);
    expect(about[0]).toEqual(["Field", "Value"]);
    const lines = about.slice(1);
    expect(lines).toContainEqual(["Export", "Leads"]);
    expect(lines).toContainEqual(["Exported by", "Synthetic Leader 01 (Leadership)"]);
    // the start's server time, as an IST date-time: 10 Dec 2026 14:32
    expect(lines.find((l) => l[0] === "Exported at (IST)")![1]).toBeCloseTo(46366 + (14 * 60 + 32) / 1440, 6);
    expect(lines).toContainEqual(["Scope", "Every lead"]);
    expect(lines.filter((l) => l[0] === "Filter").map((l) => l[1])).toEqual([
      "Lead status: Interested - call back, Follow-up booked",
      "Formatted date: 1 to 15 Nov 2026",
      "Stage: Overdue, Going quiet",
      "Persona: P03 Synthetic persona 03, No clear persona",
      "Show: Promises due",
      "Enrolled: Not enrolled",
      "Prior customer: Prior customer",
      "Pod: Pod North",
      "PA: Advisor 07",
    ]);
    expect(lines).toContainEqual(["Sort", "Newest formatted date first"]);
    expect(lines).toContainEqual(["Leads counted at the start", 3]);
    expect(lines).toContainEqual(["Leads in this file", 2]);
    expect(lines.some((l) => String(l[1]).startsWith("Fewer leads than counted"))).toBe(true);
    expect(lines).toContainEqual(["Note", "For internal use. Do not share outside the team."]);
  });

  it("says None when no filter is on", async () => {
    serve([row("L1")]);
    const r = await buildLeadsExport({ me: meAs("pa"), filters: {}, sort: "priority", names: NAMES });
    if (r.kind !== "file") throw new Error("no file");
    const about = sheetValues((await bookOf(r.blob)).sheets[0]!, 2);
    expect(about).toContainEqual(["Filters", "None"]);
    expect(about).toContainEqual(["Scope", "Your leads"]);
    expect(about).toContainEqual(["Sort", "Most urgent first"]);
    expect(about.some((l) => String(l[1]).startsWith("Fewer leads"))).toBe(false);
  });

  it("puts the formatted-date buckets into days from the run's day", () => {
    expect(entryWords({ entry_month: "m0" }, TODAY)).toBe("M0, from 1 Dec 2026");
    expect(entryWords({ entry_month: "m1" }, TODAY)).toBe("M-1, 1 to 30 Nov 2026");
    expect(entryWords({ entry_month: "m2" }, TODAY)).toBe("M-2, 1 to 31 Oct 2026");
    expect(entryWords({ entry_month: "m3_older" }, TODAY)).toBe("M-3 and older, up to 30 Sep 2026");
    expect(entryWords({ entry_month: "none" }, TODAY)).toBe("No formatted date");
    expect(entryWords({ entry_month: "m1" }, "2027-01-05")).toBe("M-1, 1 to 31 Dec 2026");
    expect(entryWords({ entry_month: "m1" }, "2028-03-31")).toBe("M-1, 1 to 29 Feb 2028");
    expect(entryWords({ entry_from: "2026-11-01" }, TODAY)).toBe("From 1 Nov 2026");
    expect(entryWords({ entry_to: "2026-11-15" }, TODAY)).toBe("Up to 15 Nov 2026");
    expect(filterLines({ buckets: ["dcd", "ni"] }, TODAY, null, NAMES)).toEqual(["Lead status: Discovery call done, Not interested"]);
    expect(filterLines({ pa: 99 }, TODAY, null, NAMES)).toEqual(["PA: Person 99"]);
  });

  it("refuses above the cap with the count and the cap, reads no page and saves no file", async () => {
    const { calls } = serve([row("L1")], { start: { ok: false, reason: "too_many_rows", total: 112340, cap: 100000 } as unknown as Partial<ExportLeadsStart> });
    const out = await exportLeads({ me: meAs("leadership"), filters: {}, sort: "priority", names: NAMES });
    expect(out).toEqual({ kind: "refused", text: "This list has 112,340 leads. An export holds at most 100,000. Narrow the filters, for example one pod or one formatted-date month, and export again." });
    expect(capMessage(112340, 100000)).toBe(out.text);
    expect(calls.map((c) => c.fn)).toEqual(["start"]);
    expect(saveFile).not.toHaveBeenCalled();
  });

  it("saves the file and says how many leads it holds", async () => {
    serve([row("L1"), row("L2")]);
    const out = await exportLeads({ me: meAs("pa"), filters: {}, sort: "priority", names: NAMES });
    expect(out).toEqual({ kind: "saved", text: "Downloaded Persona Hub leads 2026-12-10 14-32 IST.xlsx (2 leads)" });
    expect(saveFile).toHaveBeenCalledTimes(1);
    expect(vi.mocked(saveFile).mock.calls[0]![1]).toBe("Persona Hub leads 2026-12-10 14-32 IST.xlsx");
  });

  it("stops when cancelled between pages and saves nothing", async () => {
    const c = new AbortController();
    const rows = Array.from({ length: 6 }, (_, i) => row(`L${i}`));
    const { calls } = serve(rows, { size: 2 });
    const run = exportLeads({
      me: meAs("pa"),
      filters: {},
      sort: "priority",
      names: NAMES,
      signal: c.signal,
      onProgress: (p) => {
        if (p.phase === "loading" && p.sent >= 2) c.abort();
      },
    });
    await expect(run).rejects.toMatchObject({ name: "AbortError" });
    expect(calls.filter((x) => x.fn === "page")).toHaveLength(1);
    expect(saveFile).not.toHaveBeenCalled();
  });

  it("stops at a page error with the app's words, and saves nothing", async () => {
    serve([row("L1"), row("L2"), row("L3")], { size: 1, failAt: 2, error: new AppError("rate_limited", { code: "rate_limited" }) });
    const run = exportLeads({ me: meAs("pa"), filters: {}, sort: "priority", names: NAMES });
    await expect(run).rejects.toBeInstanceOf(AppError);
    // a page counts against the hourly limit on lists, so it does not blame exporting
    await run.catch((e) => expect(exportErrorText(e)).toEqual({ text: "Too many requests in the last hour. Try again later.", retry: false }));
    expect(saveFile).not.toHaveBeenCalled();
  });

  it("blames exporting when the start itself is over the hourly limit", async () => {
    setApiClient(
      fakeApi({
        export_leads_start: () => {
          throw new AppError("rate_limited", { code: "rate_limited" });
        },
      }),
    );
    const run = exportLeads({ me: meAs("pa"), filters: {}, sort: "priority", names: NAMES });
    await run.catch((e) => expect(exportErrorText(e)).toEqual({ text: "You have exported a lot in the last hour. Try again later.", retry: false }));
    await expect(run).rejects.toBeInstanceOf(AppError);
  });

  it("says when more leads matched after the start than the file holds", async () => {
    serve([row("L1"), row("L2")], { lastExtra: { more_exist: true, cap: 2 } });
    const r1 = await buildLeadsExport({ me: meAs("pa"), filters: {}, sort: "priority", names: NAMES });
    if (r1.kind !== "file") throw new Error("no file");
    const notes1 = sheetValues((await bookOf(r1.blob)).sheets[0]!, 2).map((l) => String(l[1]));
    const capped =
      "More leads matched after the export started than an export holds (at most 2): the last ones by lead ID are not in this file. Narrow the filters and export again for a complete file.";
    expect(notes1).toContain(capped);
    expect(notes1.some((t) => t.startsWith("Fewer leads"))).toBe(false);
    expect(countNotes(2, 2, true, 2)).toEqual([capped]);
    expect(countNotes(2, 2, false, 2)).toEqual([]);
    expect(countNotes(1, 2, false, 100)).toEqual(["Fewer leads than counted at the start: some leads left your scope or the filters while the export ran."]);
    // only the last page's flag counts
    serve([row("L1"), row("L2"), row("L3")], { size: 1 });
    const r2 = await buildLeadsExport({ me: meAs("pa"), filters: {}, sort: "priority", names: NAMES });
    if (r2.kind !== "file") throw new Error("no file");
    expect(sheetValues((await bookOf(r2.blob)).sheets[0]!, 2).some((l) => String(l[1]).startsWith("More leads"))).toBe(false);
  });

  it("holds more leads than counted at the start, says so, and keeps the bar within its maximum", async () => {
    const progress: { sent: number; total: number }[] = [];
    serve([row("L1"), row("L2"), row("L3")], { planned: 2, size: 2 });
    const r = await buildLeadsExport({
      me: meAs("pa"),
      filters: {},
      sort: "priority",
      names: NAMES,
      onProgress: (p) => {
        if (p.phase === "loading") progress.push({ sent: p.sent, total: p.total });
      },
    });
    if (r.kind !== "file") throw new Error("no file");
    expect(r.written).toBe(3);
    for (const p of progress) expect(p.sent).toBeLessThanOrEqual(p.total);
    const about = sheetValues((await bookOf(r.blob)).sheets[0]!, 2);
    expect(about).toContainEqual(["Leads counted at the start", 2]);
    expect(about).toContainEqual(["Leads in this file", 3]);
    expect(about).toContainEqual(["Note", "More leads matched while the export ran: this file holds 3, 2 were counted at the start."]);
  });

  it("asks once more for a page whose answer was lost", async () => {
    let failed = false;
    const rows = [row("L1"), row("L2"), row("L3")];
    const { calls } = serve(rows, { size: 2 });
    const base = fakeApi();
    const pages = calls;
    setApiClient({
      ...base,
      async rpc<T>(fn: string, args: object = {}) {
        if (fn === "export_leads_page" && !failed && (args as { p_after: string | null }).p_after === "L2") {
          failed = true;
          throw new AppError("network", { code: "fetch_failed" });
        }
        if (fn === "export_leads_start") return { ok: true, export_id: "e", total: 3, cap: 10, today: TODAY, generated_at: GENERATED, page_size: 2 } as T;
        const a = args as { p_after: string | null };
        pages.push({ fn: "page", args: a });
        const from = a.p_after == null ? 0 : rows.findIndex((r) => r.lead_id === a.p_after) + 1;
        const chunk = rows.slice(from, from + 2);
        return { rows: chunk, next_after: from + 2 >= rows.length ? null : chunk[chunk.length - 1]!.lead_id, sent: from + chunk.length, planned: 3, repeated: false } as T;
      },
    });
    const r = await buildLeadsExport({ me: meAs("pa"), filters: {}, sort: "lead_id", names: NAMES });
    expect(r.kind === "file" && r.written).toBe(3);
    expect(failed).toBe(true);
  });
});

describe("error words", () => {
  it("say what happened in plain words", () => {
    expect(exportErrorText(new AppError("invalid_state", { code: "invalid_state", detail: "export_expired" }))).toEqual({
      text: "The export took too long and stopped. Export again.",
      retry: true,
    });
    expect(exportErrorText(new AppError("not_authorised", { code: "not_authorised" })).text).toBe("Export to Excel is not available for your account.");
    expect(exportErrorText(new RangeError("Array buffer allocation failed")).text).toBe("The file was too large for this browser. Narrow the filters and export again.");
    expect(exportErrorText(new AppError("server"))).toEqual({ text: "This did not load. Something went wrong on our side. Try again in a moment.", retry: true });
  });
});
