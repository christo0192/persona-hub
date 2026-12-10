/**
 * The leads table with its filters, on Leads (/leads). Filtering, sorting and paging all happen on
 * the server (api.list_leads, keyset "Load more"); the choices and their counts come from
 * api.lead_filter_options. Every filter lives in the URL (lib/leadsLink.ts format). The working
 * leads Home counts are this list with the four working statuses checked ("Working statuses").
 */
import { useEffect, useMemo, useState } from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import type { AppError } from "../../api/errors";
import { api } from "../../api/functions";
import { useKeysetList } from "../../api/keyset";
import { usePersonaNames } from "../../api/queries";
import type { IsoDate, LeadFilterOptions, LeadFilters, LeadRow, LeadSort, Me, TodoState } from "../../api/types";
import { Card } from "../../components/Card";
import { DataTable, type Column } from "../../components/DataTable";
import { DateRangeFilter, type EntryFilter } from "../../components/DateRangeFilter";
import { CheckboxTreeFilter, FilterBar, SelectFilter, type SelectOption, type TreePreset } from "../../components/FilterBar";
import { GROUP_NAMES } from "../../components/PersonaMark";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { fmt, pl } from "../../lib/format";
import { ENTRY_HELP } from "../../lib/entryDate";
import { TODO_STATE } from "../../lib/labels";
import { WORKING_BUCKETS } from "../../lib/leadsLink";
import { EntryDateCell, LastCallCell, LeadLink, PersonaCell, RoleCell, StageCell, StatusCell, leadHref } from "./cells";
import {
  SORT_DIR,
  bucketLeaves,
  buildStatusTree,
  filtersFromSelection,
  hasActiveFilters,
  listHref,
  provisionalPas,
  readListState,
  reconcilePa,
  selectionFromFilters,
  statusWords,
  withEntryFilter,
  withStatusSelection,
} from "./leadsFilters";

export const PAGE_SIZE = 50;
const MULTI = "__several";

export function useFilterOptions(pod: string | undefined, enabled = true) {
  return useQuery<LeadFilterOptions, AppError>({
    queryKey: ["lead_filter_options", pod ?? null],
    queryFn: ({ signal }) => api.lead_filter_options(pod ? { p_pod: pod } : {}, { signal }),
    placeholderData: keepPreviousData,
    enabled,
  });
}

const SORT_WORDS: Record<LeadSort, string> = {
  priority: "most urgent first",
  last_call: "latest call first",
  entry_date: "newest formatted date first",
  lead_id: "by lead ID",
};

export function sortWords(sort: LeadSort): string {
  return SORT_WORDS[sort];
}

export function LeadsList({ me }: { me: Me }) {
  const location = useLocation();
  const navigate = useNavigate();
  const parsed = useMemo(() => readListState(location.search, me.role), [location.search, me.role]);
  const { sort } = parsed;
  const options = useFilterOptions(parsed.filters.pod);
  const opts = options.data;
  const defaults = opts?.default_buckets ?? WORKING_BUCKETS;
  // An older server has no formatted-date options and refuses the keys: the filter is then left out.
  const filters = useMemo<LeadFilters>(
    () => (opts && !opts.entry_months ? withEntryFilter(parsed.filters, {}) : parsed.filters),
    [opts, parsed.filters],
  );

  const go = (next: LeadFilters, nextSort: LeadSort = sort) => navigate(listHref(next, nextSort), { replace: true });

  // A PA the chosen pod does not offer is dropped once the narrowed options arrive.
  const loaded = options.isPlaceholderData ? undefined : opts;
  useEffect(() => {
    const next = reconcilePa(filters, loaded);
    if (next !== filters) navigate(listHref(next, sort), { replace: true });
  }, [filters, loaded, sort, navigate]);

  const tree = useMemo(() => (opts ? buildStatusTree(opts.buckets) : null), [opts]);
  const presets = useMemo<TreePreset[]>(
    () => (tree ? [{ label: "Working statuses", ids: bucketLeaves(tree, defaults) }] : []),
    [tree, defaults],
  );
  // "Clear" in the Lead status panel checks nothing; the API cannot list "no status", so that
  // state stays on this page (for this URL) and the screen says so instead of calling the API.
  const [noneFor, setNoneFor] = useState<string | null>(null);
  const noneChecked = noneFor === location.search;
  const selected = useMemo(
    () => (noneChecked || !tree ? new Set<string>() : selectionFromFilters(tree, filters)),
    [noneChecked, tree, filters],
  );

  const list = useKeysetList<LeadRow>(
    ["list_leads", "pages", filters, sort],
    (cursor, signal) => api.list_leads({ p_filters: filters, p_sort: sort, p_cursor: cursor, p_size: PAGE_SIZE }, { signal }),
    { enabled: !noneChecked },
  );

  const active = hasActiveFilters(filters) || noneChecked;
  const clear = () => {
    setNoneFor(null);
    navigate(listHref({}, sort), { replace: true });
  };

  const scopeCount = opts ? opts.total : null;

  return (
    <Card
      title={scopeCount != null ? `${fmt(scopeCount)} ${pl(scopeCount, "lead")}` : "Leads"}
      flush
      className="leads"
      testId="leads-card"
    >
      <Toolbar
        me={me}
        options={options}
        filters={filters}
        tree={tree}
        presets={presets}
        selected={selected}
        active={active}
        onStatus={(sel) => {
          if (!tree) return;
          const status = filtersFromSelection(tree, sel);
          if (status === "none") {
            setNoneFor(location.search);
            return;
          }
          setNoneFor(null);
          go(withStatusSelection(filters, status));
        }}
        onChange={(next) => {
          setNoneFor(null);
          go(next);
        }}
        onClear={clear}
      />
      <MatchLine list={list} noneChecked={noneChecked} active={active} />
      <Results
        me={me}
        list={list}
        sort={sort}
        today={list.today ?? me.today}
        noneChecked={noneChecked}
        status={statusWords(filters)}
        othersActive={hasActiveFilters(withStatusSelection(filters, {}))}
        onSort={(k) => go(filters, k)}
        onClear={clear}
        onCheckAll={() => {
          setNoneFor(null);
          go(withStatusSelection(filters, {}));
        }}
      />
    </Card>
  );
}

type ListQuery = ReturnType<typeof useKeysetList<LeadRow>>;

function MatchLine({ list, noneChecked, active }: { list: ListQuery; noneChecked: boolean; active: boolean }) {
  let text = "";
  if (noneChecked) text = "No lead status is checked";
  else if (list.total != null) {
    text = active ? `${fmt(list.total)} ${pl(list.total, "lead")} ${list.total === 1 ? "matches" : "match"} these filters` : `No filters: all ${fmt(list.total)} ${pl(list.total, "lead")}`;
  } else if (list.isPending) text = "Counting leads";
  return (
    <p className="matchline" aria-live="polite" data-testid="match-line">
      {text}
    </p>
  );
}

// ---------------------------------------------------------------------------
// Filters
// ---------------------------------------------------------------------------

function Toolbar({
  me,
  options,
  filters,
  tree,
  presets,
  selected,
  active,
  onStatus,
  onChange,
  onClear,
}: {
  me: Me;
  options: ReturnType<typeof useFilterOptions>;
  filters: LeadFilters;
  tree: ReturnType<typeof buildStatusTree> | null;
  presets: TreePreset[];
  selected: Set<string>;
  active: boolean;
  onStatus: (sel: Set<string>) => void;
  onChange: (next: LeadFilters) => void;
  onClear: () => void;
}) {
  const o = options.data;
  const set = <K extends keyof LeadFilters>(k: K, v: LeadFilters[K] | undefined) => {
    const next = { ...filters };
    if (v == null || (Array.isArray(v) && !v.length)) delete next[k];
    else next[k] = v;
    onChange(next);
  };

  if (options.isError && !o) {
    return (
      <div className="toolbar">
        <ErrorBlock error={options.error} onRetry={() => void options.refetch()} title="The filters did not load" />
      </div>
    );
  }

  const stageOpts: SelectOption[] = (o?.stages ?? []).map((s) => ({ value: s.stage, label: TODO_STATE[s.stage].label, count: s.leads }));
  const personaOpts: SelectOption[] = (o?.personas ?? []).map((p) => ({
    value: p.code,
    label: p.kind === "persona" ? `${p.code} ${p.name ?? ""}`.trim() : (GROUP_NAMES[p.code] ?? p.code),
    count: p.leads,
  }));
  const todoOpts: SelectOption[] = (o?.todo ?? []).map((t) => ({
    value: t.todo,
    label: t.todo === "today" ? "Calls to make today" : "Promises due",
    count: t.leads,
  }));
  const pasShown = provisionalPas(o?.pas ?? null, o?.pod ?? null, filters.pod);
  const paOpts: SelectOption[] = pasShown.map((p) => ({
    value: String(p.person_id),
    label: `${p.name ?? `Person ${p.person_id}`}${p.person_id === me.person_id ? " (you)" : ""}`,
    count: p.leads,
  }));
  if (filters.pa != null && !paOpts.some((x) => x.value === String(filters.pa))) {
    paOpts.push({ value: String(filters.pa), label: "Chosen PA" });
  }
  const podOpts: SelectOption[] = (o?.pods ?? []).map((p) => ({ value: p.pod, label: p.pod, count: p.leads }));
  if (filters.pod && !podOpts.some((x) => x.value === filters.pod)) podOpts.push({ value: filters.pod, label: filters.pod });

  const multi = (values: string[] | undefined, opts: SelectOption[], label: string): string => {
    if (!values?.length) return "";
    if (values.length === 1) return values[0] as string;
    opts.unshift({ value: MULTI, label });
    return MULTI;
  };
  const stageValue = multi(filters.stages, stageOpts, `${fmt(filters.stages?.length ?? 0)} stages`);
  const personaValue = multi(filters.personas, personaOpts, `${fmt(filters.personas?.length ?? 0)} personas`);
  const people = o?.people_filters ?? (me.role === "pa" ? "none" : me.role === "manager" ? "pa" : "pod_and_pa");

  return (
    <FilterBar label="Filter leads">
      {tree ? (
        <CheckboxTreeFilter label="Lead status" groups={tree.groups} selected={selected} onChange={onStatus} presets={presets} />
      ) : (
        <button type="button" className="btn lsb" disabled aria-busy="true">
          Lead status
        </button>
      )}
      {o?.entry_months ? (
        <DateRangeFilter
          options={o.entry_months}
          dates={o.entry_dates}
          value={entryOf(filters)}
          onChange={(next) => onChange(withEntryFilter(filters, next))}
        />
      ) : null}
      <SelectFilter
        label="Stage"
        allLabel="All stages"
        value={stageValue}
        options={stageOpts}
        onChange={(v) => v !== MULTI && set("stages", v ? [v as TodoState] : undefined)}
      />
      <SelectFilter
        label="Persona"
        allLabel="All personas"
        value={personaValue}
        options={personaOpts}
        onChange={(v) => v !== MULTI && set("personas", v ? [v] : undefined)}
      />
      <SelectFilter
        label="Show"
        allLabel="All leads"
        value={filters.todo ?? ""}
        options={todoOpts}
        onChange={(v) => set("todo", v === "today" || v === "promise" ? v : undefined)}
      />
      <SelectFilter
        label="Enrolled"
        allLabel="Enrolled or not"
        value={filters.enrolled == null ? "" : String(filters.enrolled)}
        options={[
          { value: "true", label: "Enrolled", count: o?.enrolled.yes },
          { value: "false", label: "Not enrolled", count: o?.enrolled.no },
        ]}
        onChange={(v) => set("enrolled", v ? v === "true" : undefined)}
      />
      {filters.prior_customer != null ? (
        <SelectFilter
          label="Prior customer"
          allLabel="Prior customer or not"
          value={String(filters.prior_customer)}
          options={[
            { value: "true", label: "Prior customer", count: o?.prior_customer.yes },
            { value: "false", label: "Not a prior customer", count: o?.prior_customer.no },
          ]}
          onChange={(v) => set("prior_customer", v ? v === "true" : undefined)}
        />
      ) : null}
      {people === "pod_and_pa" ? (
        <SelectFilter
          label="Pod"
          allLabel="All pods"
          value={filters.pod ?? ""}
          options={podOpts}
          onChange={(v) => {
            const next = { ...filters };
            if (v) next.pod = v;
            else delete next.pod;
            onChange(next);
          }}
        />
      ) : null}
      {people !== "none" ? (
        <SelectFilter
          label="PA"
          allLabel="All PAs"
          value={filters.pa == null ? "" : String(filters.pa)}
          options={paOpts}
          onChange={(v) => set("pa", v ? Number(v) : undefined)}
        />
      ) : null}
      {active ? (
        <button type="button" className="btn btn-sm btn-ghost" onClick={onClear}>
          Clear filters
        </button>
      ) : null}
    </FilterBar>
  );
}

// ---------------------------------------------------------------------------
// The table
// ---------------------------------------------------------------------------

/** The date part of the filters, for the "Formatted date" control. */
function entryOf(f: LeadFilters): EntryFilter {
  const out: EntryFilter = {};
  if (f.entry_month) out.entry_month = f.entry_month;
  if (f.entry_from) out.entry_from = f.entry_from;
  if (f.entry_to) out.entry_to = f.entry_to;
  return out;
}

/**
 * The leads table's columns. `today` is the server's IST date the month bucket under the formatted
 * date is counted from (list_leads.today; the person's `me.today` when not given).
 */
export function leadColumns(me: Me, names: Map<string, string>, opts: { sortable?: boolean; today?: IsoDate } = {}): Column<LeadRow>[] {
  const s = opts.sortable ?? true;
  const today = opts.today ?? me.today;
  const cols: Column<LeadRow>[] = [
    { id: "lead", header: "Lead ID", cell: (r) => <LeadLink id={r.lead_id} />, sortKey: s ? "lead_id" : undefined },
    { id: "role", header: "Role", cell: (r) => <RoleCell row={r} /> },
    { id: "persona", header: "Persona", cell: (r) => <PersonaCell code={r.persona_code} suggested={r.persona_suggested} names={names} /> },
    {
      id: "status",
      header: "Lead status",
      cell: (r) => <StatusCell status={r.lead_status} bucket={r.status_bucket} enrolled={r.enrolled} prior={r.prior_customer} />,
    },
    { id: "stage", header: "Stage", cell: (r) => <StageCell row={r} />, sortKey: s ? "priority" : undefined },
    {
      id: "entry",
      header: "Formatted date",
      title: ENTRY_HELP,
      // the header may take two lines on narrow desktops (lists.css), so the table fits at 1024px
      className: "c-entry",
      cell: (r) => <EntryDateCell date={r.entry_date} today={today} />,
      sortKey: s ? "entry_date" : undefined,
    },
    { id: "last", header: "Last call", cell: (r) => <LastCallCell row={r} />, sortKey: s ? "last_call" : undefined },
  ];
  if (me.role !== "pa") cols.push({ id: "pa", header: "PA", cell: (r) => r.owner_name ?? <span className="muted">Not matched</span> });
  if (me.role === "leadership" || me.role === "admin") {
    cols.push({ id: "pod", header: "Pod", cell: (r) => r.pod ?? <span className="muted">No pod</span> });
  }
  return cols;
}

function Results({
  me,
  list,
  sort,
  today,
  noneChecked,
  status,
  othersActive,
  onSort,
  onClear,
  onCheckAll,
}: {
  me: Me;
  list: ListQuery;
  sort: LeadSort;
  /** The server's IST date of the list (list_leads.today). */
  today: IsoDate;
  noneChecked: boolean;
  /** The chosen lead status in words, null when every status is shown. */
  status: string | null;
  /** Filters other than the lead status are on. */
  othersActive: boolean;
  onSort: (k: LeadSort) => void;
  onClear: () => void;
  onCheckAll: () => void;
}) {
  const { names } = usePersonaNames();
  const columns = useMemo(() => leadColumns(me, names, { today }), [me, names, today]);

  if (noneChecked) {
    return (
      <EmptyState
        icon="info"
        title="No lead status is checked"
        body="Check at least one lead status to see leads."
        actions={
          <button type="button" className="btn" onClick={onCheckAll}>
            Check all
          </button>
        }
      />
    );
  }
  if (list.isPending) return <LoadingBlock rows={6} label="Loading leads" />;
  if (list.isError && !list.rows.length) return <ErrorBlock error={list.error} onRetry={() => void list.refetch()} />;
  if (!list.rows.length) {
    // the empty state names the chosen status, so "none here" is never read as "no leads at all"
    return status ? (
      <EmptyState
        icon="search"
        title={`No leads with the status ${status}`}
        body={
          othersActive
            ? "Other filters are on too. Show every status, or clear the filters, to see more leads."
            : "Choose another status, or show every status, to see more leads."
        }
        actions={
          <>
            <button type="button" className="btn" onClick={onCheckAll}>
              Show every status
            </button>
            {othersActive ? (
              <button type="button" className="btn" onClick={onClear}>
                Clear filters
              </button>
            ) : null}
          </>
        }
      />
    ) : (
      <EmptyState
        icon="search"
        title="No leads match these filters"
        body="Change or clear the filters to see more leads."
        actions={
          <button type="button" className="btn" onClick={onClear}>
            Clear filters
          </button>
        }
      />
    );
  }
  return (
    <>
      <DataTable
        caption="Leads"
        columns={columns}
        rows={list.rows}
        getRowId={(r) => r.lead_id}
        rowHref={(r) => leadHref(r.lead_id)}
        sort={{ key: sort, dir: SORT_DIR[sort] }}
        onSort={(k) => onSort(k as LeadSort)}
        virtual={{ maxHeight: 720, estimateRowHeight: 72 }}
        testId="leads-table"
        footer={{
          shown: list.rows.length,
          total: list.total,
          hasMore: !!list.hasNextPage,
          loadingMore: list.isFetchingNextPage,
          onLoadMore: () => void list.fetchNextPage(),
          noun: "leads",
        }}
      />
      {list.isError ? (
        <div className="card-f">
          <ErrorBlock error={list.error} onRetry={() => void list.refetch()} title="More leads did not load" />
        </div>
      ) : null}
    </>
  );
}

