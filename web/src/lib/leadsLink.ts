/**
 * The Leads screen's URL. Its search params mirror api.list_leads filter keys one to one, so a
 * link from Home opens exactly the leads its figure counts:
 *   /leads?todo=today   /leads?todo=promise&pa=7   /leads?stages=going_quiet   /leads?pod=Pod%20North
 * Lists repeat the key (buckets=dcd&buckets=fu), so values may hold commas. The Leads screen reads
 * them with parseLeadsSearch. The formatted date is a bucket code or dates, never computed here:
 *   /leads?entry_month=m1   /leads?entry_from=2026-11-01&entry_to=2026-11-15
 */
import type { LeadFilters, LeadSort, StatusBucket, TodoState } from "../api/types";
import { cleanEntryFilters } from "./entryDate";

/**
 * The four working statuses (Discovery call done, Follow up, Interested, Not interested): the
 * figure Home calls "My leads" / "Team leads" / "in working statuses". The API's
 * lead_filter_options.default_buckets holds the same list; this is the value before options load.
 */
export const WORKING_BUCKETS: StatusBucket[] = ["dcd", "fu", "int", "ni"];

const LIST_KEYS = ["buckets", "statuses", "stages", "personas"] as const;
const SORTS: LeadSort[] = ["priority", "last_call", "entry_date", "lead_id"];

export function leadsSearch(filters: LeadFilters, sort?: LeadSort): string {
  const p = new URLSearchParams();
  for (const k of LIST_KEYS) {
    const v = filters[k];
    for (const x of v ?? []) p.append(k, x);
  }
  if (filters.todo) p.set("todo", filters.todo);
  if (filters.enrolled != null) p.set("enrolled", String(filters.enrolled));
  if (filters.prior_customer != null) p.set("prior_customer", String(filters.prior_customer));
  if (filters.pa != null) p.set("pa", String(filters.pa));
  if (filters.pod) p.set("pod", filters.pod);
  const entry = cleanEntryFilters(filters);
  if (entry.entry_month) p.set("entry_month", entry.entry_month);
  if (entry.entry_from) p.set("entry_from", entry.entry_from);
  if (entry.entry_to) p.set("entry_to", entry.entry_to);
  if (sort && sort !== "priority") p.set("sort", sort);
  const s = p.toString();
  return s ? `?${s}` : "";
}

export function leadsHref(filters: LeadFilters = {}, sort?: LeadSort): string {
  return `/leads${leadsSearch(filters, sort)}`;
}

export function parseLeadsSearch(search: string): { filters: LeadFilters; sort: LeadSort } {
  const p = new URLSearchParams(search);
  const filters: LeadFilters = {};
  const list = (k: string) => p.getAll(k).map((x) => x.trim()).filter(Boolean);
  const buckets = list("buckets");
  if (buckets.length) filters.buckets = buckets as StatusBucket[];
  const statuses = list("statuses");
  if (statuses.length) filters.statuses = statuses;
  const stages = list("stages");
  if (stages.length) filters.stages = stages as TodoState[];
  const personas = list("personas");
  if (personas.length) filters.personas = personas;
  const todo = p.get("todo");
  if (todo === "today" || todo === "promise") filters.todo = todo;
  for (const k of ["enrolled", "prior_customer"] as const) {
    const v = p.get(k);
    if (v === "true" || v === "false") filters[k] = v === "true";
  }
  const pa = p.get("pa");
  if (pa && /^\d{1,18}$/.test(pa)) filters.pa = Number(pa);
  const pod = p.get("pod");
  if (pod) filters.pod = pod;
  Object.assign(filters, cleanEntryFilters({ entry_month: p.get("entry_month"), entry_from: p.get("entry_from"), entry_to: p.get("entry_to") }));
  const sortParam = p.get("sort") as LeadSort | null;
  return { filters, sort: sortParam && SORTS.includes(sortParam) ? sortParam : "priority" };
}

/** The working leads in Leads, for Home's figures: /leads?buckets=dcd&buckets=fu&buckets=int&buckets=ni. */
export function workingLeadsHref(filters: LeadFilters = {}): string {
  return leadsHref({ ...filters, buckets: [...WORKING_BUCKETS] });
}

/**
 * Where an old /my-leads link goes now: Leads with the same filters and sort, the buckets limited to
 * the working ones (all four when the link names none of them), as My leads used to ask for.
 */
export function myLeadsTarget(search: string): string {
  const { filters, sort } = parseLeadsSearch(search);
  const kept = (filters.buckets ?? []).filter((b) => WORKING_BUCKETS.includes(b));
  return leadsHref({ ...filters, buckets: kept.length ? kept : [...WORKING_BUCKETS] }, sort);
}
