/**
 * The Leads screen's URL. Its search params mirror api.list_leads filter keys one to one, so a
 * link from Home opens exactly the leads its figure counts:
 *   /leads?todo=today   /leads?todo=promise&pa=7   /leads?stages=going_quiet   /leads?pod=Pod%20North
 * Lists repeat the key (buckets=dcd&buckets=fu), so values may hold commas. The Leads screen reads
 * them with parseLeadsSearch.
 */
import type { LeadFilters, LeadSort, StatusBucket, TodoState } from "../api/types";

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
  const sortParam = p.get("sort") as LeadSort | null;
  return { filters, sort: sortParam && SORTS.includes(sortParam) ? sortParam : "priority" };
}
