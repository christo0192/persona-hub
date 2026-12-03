/**
 * Filter state of the Leads and My leads screens, kept in the URL. The URL format is the one Home
 * links with (lib/leadsLink.ts: the keys mirror api.list_leads filters); this module adds what the
 * screens need on top:
 *  - which filters a role may use (a PA has no people filters, a manager no pod filter),
 *  - the "Lead status" checkbox tree built from api.lead_filter_options, and the translation
 *    between a set of checked boxes and the `buckets` / `statuses` filters,
 *  - the My leads rule (the API's default buckets),
 *  - dropping a chosen PA that the chosen pod no longer offers.
 * Everything here is pure, so it is unit tested without a browser.
 */
import type { AppRole, LeadFilterOptions, LeadFilters, LeadSort, StatusBucket } from "../../api/types";
import type { TreeGroup } from "../../components/FilterBar";
import { BUCKET_LABEL } from "../../lib/labels";
import { leadsSearch, parseLeadsSearch } from "../../lib/leadsLink";

export type ListMode = "all" | "mine";

/** The My leads buckets when the options have not loaded yet; the API's default_buckets win once they have. */
export const MY_LEADS_BUCKETS: StatusBucket[] = ["dcd", "fu", "int", "ni"];

export const BASE_PATH: Record<ListMode, string> = { all: "/leads", mine: "/my-leads" };

/** The sorts the table headers offer; each has one direction on the server. */
export const SORT_DIR: Record<LeadSort, "asc" | "desc"> = {
  priority: "asc",
  lead_id: "asc",
  last_call: "desc",
  entry_date: "desc",
};

/** Drops the filters a role has no control for, so nothing invisible narrows the list. */
export function filtersForRole(filters: LeadFilters, role: AppRole): LeadFilters {
  const out: LeadFilters = { ...filters };
  if (role === "pa") {
    delete out.pa;
    delete out.pod;
  } else if (role === "manager") {
    delete out.pod;
  }
  return out;
}

/** Reads the screen's state from location.search. */
export function readListState(search: string, role: AppRole): { filters: LeadFilters; sort: LeadSort } {
  const { filters, sort } = parseLeadsSearch(search);
  return { filters: filtersForRole(filters, role), sort };
}

/** The URL for a state: /leads?... or /my-leads?... */
export function listHref(mode: ListMode, filters: LeadFilters, sort: LeadSort): string {
  return `${BASE_PATH[mode]}${leadsSearch(filters, sort)}`;
}

/** True when anything narrows the list beyond the screen's default. */
export function hasActiveFilters(filters: LeadFilters): boolean {
  return Object.values(filters).some((v) => (Array.isArray(v) ? v.length > 0 : v != null && v !== ""));
}

// ---------------------------------------------------------------------------
// The "Lead status" tree
// ---------------------------------------------------------------------------

/** Leaf ids: a bucket shown as one box ("b:dcd") or one status inside a bucket ("s:int:Interested - x"). */
export const bucketLeaf = (b: StatusBucket) => `b:${b}`;
export const statusLeaf = (b: StatusBucket, status: string) => `s:${b}:${status}`;

interface LeafInfo {
  bucket: StatusBucket;
  /** The statuses this leaf stands for (a bucket leaf stands for its only status, or none). */
  statuses: string[];
}

export interface StatusTree {
  groups: TreeGroup[];
  leaves: Map<string, LeafInfo>;
  /** Every leaf id of each bucket in the tree. */
  byBucket: Map<StatusBucket, string[]>;
}

/**
 * The tree for the checkbox panel. A bucket with two or more statuses shows them as children;
 * a bucket with one status (or none) is a single box. On My leads only the default buckets appear.
 */
export function buildStatusTree(buckets: LeadFilterOptions["buckets"], only?: StatusBucket[]): StatusTree {
  const groups: TreeGroup[] = [];
  const leaves = new Map<string, LeafInfo>();
  const byBucket = new Map<StatusBucket, string[]>();
  for (const b of buckets) {
    if (only && !only.includes(b.bucket)) continue;
    const statuses = b.statuses.map((s) => s.status);
    if (b.statuses.length > 1) {
      const children = b.statuses.map((s) => ({ id: statusLeaf(b.bucket, s.status), label: s.status, count: s.leads }));
      children.forEach((c, i) => leaves.set(c.id, { bucket: b.bucket, statuses: [statuses[i] as string] }));
      byBucket.set(b.bucket, children.map((c) => c.id));
      groups.push({ id: bucketLeaf(b.bucket), label: BUCKET_LABEL[b.bucket], count: b.leads, children });
    } else {
      const id = bucketLeaf(b.bucket);
      leaves.set(id, { bucket: b.bucket, statuses });
      byBucket.set(b.bucket, [id]);
      groups.push({ id, label: BUCKET_LABEL[b.bucket], count: b.leads });
    }
  }
  return { groups, leaves, byBucket };
}

/**
 * The checked boxes for the filters in the URL. With no `buckets` and no `statuses` every box is
 * checked (on My leads the tree holds only the default buckets, so that is the My leads rule).
 */
export function selectionFromFilters(tree: StatusTree, filters: Pick<LeadFilters, "buckets" | "statuses">): Set<string> {
  const out = new Set<string>();
  for (const [id, leaf] of tree.leaves) {
    if (filters.buckets?.length && !filters.buckets.includes(leaf.bucket)) continue;
    if (filters.statuses?.length && !leaf.statuses.some((s) => filters.statuses?.includes(s))) continue;
    out.add(id);
  }
  return out;
}

/**
 * The filters for a set of checked boxes, or "none" when no box is checked (the API cannot be
 * asked for "no status", so the screen says so instead of calling it).
 * - every box checked: no status filter (My leads then sends its default buckets, see requestFilters)
 * - only whole buckets: `buckets`
 * - otherwise: `statuses`, the exact lead statuses of every checked box
 */
export function filtersFromSelection(
  tree: StatusTree,
  selected: Set<string>,
): Pick<LeadFilters, "buckets" | "statuses"> | "none" {
  const checked = [...tree.leaves.keys()].filter((id) => selected.has(id));
  if (!checked.length) return "none";
  if (checked.length === tree.leaves.size) return {};
  let partial = false;
  const whole: StatusBucket[] = [];
  for (const [bucket, ids] of tree.byBucket) {
    const on = ids.filter((id) => selected.has(id)).length;
    if (on === ids.length) whole.push(bucket);
    else if (on > 0) partial = true;
  }
  if (!partial) return { buckets: whole };
  const statuses: string[] = [];
  for (const id of checked) for (const s of tree.leaves.get(id)?.statuses ?? []) if (!statuses.includes(s)) statuses.push(s);
  return { statuses };
}

/** "A", "A or B", "A, B or C", "A, B or 3 other statuses". */
function orWords(words: string[]): string {
  if (words.length <= 1) return words[0] ?? "";
  if (words.length > 3) return `${words.slice(0, 2).join(", ")} or ${words.length - 2} other statuses`;
  return `${words.slice(0, -1).join(", ")} or ${words[words.length - 1]}`;
}

/**
 * The chosen lead status in plain words, for the empty state ("Not interested", "Follow up or
 * Interested", or the exact statuses when single boxes are checked); null when no status is chosen.
 */
export function statusWords(filters: Pick<LeadFilters, "buckets" | "statuses">): string | null {
  if (filters.statuses?.length) return orWords(filters.statuses);
  if (filters.buckets?.length) return orWords(filters.buckets.map((b) => BUCKET_LABEL[b]));
  return null;
}

/** Replaces the status part of the filters with what the boxes say. */
export function withStatusSelection(filters: LeadFilters, status: Pick<LeadFilters, "buckets" | "statuses">): LeadFilters {
  const out: LeadFilters = { ...filters };
  delete out.buckets;
  delete out.statuses;
  if (status.buckets?.length) out.buckets = status.buckets;
  if (status.statuses?.length) out.statuses = status.statuses;
  return out;
}

/**
 * The filters sent to api.list_leads. On My leads the buckets are always limited to the default
 * buckets (the owner's rule), whatever the URL says.
 */
export function requestFilters(mode: ListMode, filters: LeadFilters, defaultBuckets: StatusBucket[]): LeadFilters {
  if (mode === "all") return filters;
  const out: LeadFilters = { ...filters };
  const kept = (filters.buckets ?? []).filter((b) => defaultBuckets.includes(b));
  out.buckets = kept.length ? kept : [...defaultBuckets];
  return out;
}

// ---------------------------------------------------------------------------
// People filters
// ---------------------------------------------------------------------------

/**
 * After the pod changes, the PA list is narrowed by the server (lead_filter_options(p_pod)). A PA
 * who is not in the narrowed list is dropped from the filters. Returns the filters unchanged when
 * the options are for another pod (still loading) or the PA is offered.
 */
export function reconcilePa(filters: LeadFilters, options: Pick<LeadFilterOptions, "pod" | "pas"> | undefined): LeadFilters {
  if (filters.pa == null || !options?.pas) return filters;
  if ((options.pod ?? null) !== (filters.pod ?? null)) return filters;
  if (options.pas.some((p) => p.person_id === filters.pa)) return filters;
  const out = { ...filters };
  delete out.pa;
  return out;
}

/**
 * The PA options to show while the narrowed list for a new pod loads: the previous list cut to
 * the PAs whose HR pod is the chosen pod (the server's answer replaces it when it arrives).
 */
export function provisionalPas(
  pas: LeadFilterOptions["pas"],
  optionsPod: string | null,
  pod: string | undefined,
): NonNullable<LeadFilterOptions["pas"]> {
  const list = pas ?? [];
  if ((optionsPod ?? null) === (pod ?? null) || !pod) return list;
  return list.filter((p) => p.pod === pod);
}
