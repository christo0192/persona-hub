/** Cards shared by the three Home variants. */
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import type { AppError } from "../../api/errors";
import { useListLeads, usePersonaNames, useTaxonomyLabels } from "../../api/queries";
import type { HomeBreakdown, LeadRow, OwnerRow, PodRow } from "../../api/types";
import { Card } from "../../components/Card";
import { DataTable, type Column } from "../../components/DataTable";
import { GROUP_NAMES, PersonaChip, PersonaMark, personaLabel, personaSlot } from "../../components/PersonaMark";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { StatusDot } from "../../components/StatusDot";
import { fmt, monthName, shortDay, shortDayOf } from "../../lib/format";
import { TODO_REASON, TODO_STATE } from "../../lib/labels";
import { leadsHref } from "../../lib/leadsLink";

export const QUEUE_SIZE = 25;

/** Loading and error handling around a card body. */
export function Loaded<T>({
  q,
  rows = 4,
  children,
}: {
  q: { data: T | undefined; isPending: boolean; isError: boolean; error: AppError | null; refetch: () => unknown };
  rows?: number;
  children: (data: T) => ReactNode;
}) {
  if (q.isPending) return <LoadingBlock rows={rows} />;
  if (q.isError || q.data === undefined) return <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />;
  return <>{children(q.data)}</>;
}

/** A figure that links to the leads it counts; a plain muted 0 when there are none. */
export function NumLink({ n, to, label }: { n: number; to?: string; label: string }) {
  if (!n) return <span className="zero num">0</span>;
  if (!to) return <span className="num">{fmt(n)}</span>;
  return (
    <Link className="lk num" to={to} aria-label={label}>
      {fmt(n)}
    </Link>
  );
}

// ---------------------------------------------------------------------------
// Calls to make today
// ---------------------------------------------------------------------------

function PersonaCell({ row, names }: { row: LeadRow; names: Map<string, string> }) {
  const code = row.persona_code;
  if (!code) return <span className="muted">Not analysed yet</span>;
  if (code === "PROV" && row.persona_suggested) {
    return <PersonaChip code={row.persona_suggested} name={personaLabel(row.persona_suggested, names)} low="Provisional" />;
  }
  if (!personaSlot(code)) return <span className="muted">{GROUP_NAMES[code] ?? code}</span>;
  return <PersonaChip code={code} name={personaLabel(code, names)} href={`/personas/${code}`} />;
}

function stageSub(row: LeadRow): string {
  if (row.promise_due && (row.todo_state === "overdue" || row.todo_state === "due_today" || row.todo_state === "promise_open")) {
    return `Promise due ${shortDay(row.promise_due)}`;
  }
  return row.last_call_at ? `Last call ${shortDayOf(row.last_call_at)}` : "No call yet";
}

export function CallsTodayCard({ withPa, total, sub }: { withPa?: boolean; total: number | null; sub: string }) {
  const q = useListLeads({ p_filters: { todo: "today" }, p_sort: "priority", p_size: QUEUE_SIZE });
  const { names } = usePersonaNames();

  const columns: Column<LeadRow>[] = [
    {
      id: "lead",
      header: "Lead",
      cell: (r) => (
        <>
          <Link className="lk mono" to={`/leads/${encodeURIComponent(r.lead_id)}`}>
            {r.lead_id}
          </Link>
          {r.role_domain ? <span className="cs">{r.role_domain}</span> : null}
        </>
      ),
    },
    { id: "persona", header: "Persona", cell: (r) => <PersonaCell row={r} names={names} /> },
    ...(withPa
      ? [{ id: "pa", header: "PA", cell: (r: LeadRow) => r.owner_name ?? <span className="muted">Not matched</span> }]
      : []),
    {
      id: "stage",
      header: "Stage",
      cell: (r) => <StatusDot label={TODO_STATE[r.todo_state].label} tone={TODO_STATE[r.todo_state].tone} sub={stageSub(r)} />,
    },
    { id: "why", header: "Why today", cell: (r) => (r.todo_reason ? TODO_REASON[r.todo_reason] : "") },
  ];

  return (
    <Card title="Calls to make today" sub={sub} flush className="hero" testId="calls-today">
      <Loaded q={q} rows={5}>
        {(data) =>
          data.rows.length ? (
            <>
              <DataTable
                caption="Calls to make today"
                className="q"
                columns={columns}
                rows={data.rows}
                getRowId={(r) => r.lead_id}
                rowHref={(r) => `/leads/${encodeURIComponent(r.lead_id)}`}
              />
              <div className="tfoot">
                <p>
                  {data.total > data.rows.length
                    ? `Showing the first ${fmt(data.rows.length)} of ${fmt(total ?? data.total)}.`
                    : `All ${fmt(data.rows.length)} shown.`}{" "}
                  <Link to={leadsHref({ todo: "today" })}>See them in Leads</Link>
                </p>
              </div>
            </>
          ) : (
            <EmptyState icon="checkc" title="No calls due today" body="New work arrives with the next data refresh." />
          )
        }
      </Loaded>
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Persona mix and objections as plain lists (PA and manager homes)
// ---------------------------------------------------------------------------

export function PersonaMixList({ breakdown }: { breakdown: HomeBreakdown }) {
  const { names } = usePersonaNames();
  const rows = breakdown.persona_mix;
  if (!rows.length) return <p className="muted">No leads yet</p>;
  return (
    <ul className="plist" data-testid="persona-mix">
      {rows.map((r) => {
        const label = personaLabel(r.code, names);
        const slot = personaSlot(r.code);
        return (
          <li key={r.code ?? "none"}>
            {slot && r.code ? (
              <PersonaChip code={r.code} name={label} href={`/personas/${r.code}`} />
            ) : (
              <span className="pchip muted-chip">
                <PersonaMark code={r.code} />
                <span className="pn">{label}</span>
              </span>
            )}
            <span className="num" aria-label={`${fmt(r.leads)} leads`}>
              {fmt(r.leads)}
            </span>
          </li>
        );
      })}
    </ul>
  );
}

export function ObjectionList({ breakdown }: { breakdown: HomeBreakdown }) {
  const { labels } = useTaxonomyLabels();
  const rows = breakdown.top_objections;
  if (!rows.length) return <p className="muted">No objections raised yet</p>;
  return (
    <ul className="plist" data-testid="objections">
      {rows.map((r) => (
        <li key={r.theme}>
          <span>{labels.get(r.theme) ?? r.theme}</span>
          <span className="num" aria-label={`Raised on ${fmt(r.leads)} leads`}>
            {fmt(r.leads)}
          </span>
        </li>
      ))}
    </ul>
  );
}

// ---------------------------------------------------------------------------
// Work tables: PAs (manager) and pods (leadership and admin)
// ---------------------------------------------------------------------------

export function OwnersTable({ rows, monthStart, myPersonId }: { rows: OwnerRow[]; monthStart: string; myPersonId: number | null }) {
  const month = monthName(monthStart);
  const f = (r: OwnerRow) => (r.person_id != null ? { pa: r.person_id } : null);
  const columns: Column<OwnerRow>[] = [
    {
      id: "pa",
      header: "PA",
      cell: (r) => {
        const name = r.name ?? "Owner not matched";
        const shown = r.person_id != null && r.person_id === myPersonId ? `${name} (you)` : name;
        return r.person_id != null ? (
          <Link className="lk" to={leadsHref({ pa: r.person_id })}>
            {shown}
          </Link>
        ) : (
          <span className="muted">{shown}</span>
        );
      },
    },
    { id: "leads", header: "Leads", num: true, cell: (r) => <NumLink n={r.leads} to={f(r) ? leadsHref(f(r)!) : undefined} label={`${r.leads} leads for ${r.name ?? "this owner"}`} /> },
    {
      id: "my",
      header: "My leads",
      num: true,
      cell: (r) => <NumLink n={r.my_leads} to={f(r) ? leadsHref({ ...f(r)!, buckets: ["dcd", "fu", "int", "ni"] }) : undefined} label={`${r.my_leads} working leads for ${r.name ?? "this owner"}`} />,
    },
    {
      id: "today",
      header: "Calls today",
      num: true,
      cell: (r) => <NumLink n={r.calls_today} to={f(r) ? leadsHref({ ...f(r)!, todo: "today" }) : undefined} label={`${r.calls_today} calls today for ${r.name ?? "this owner"}`} />,
    },
    {
      id: "due",
      header: "Promises due",
      num: true,
      cell: (r) => <NumLink n={r.promises_due} to={f(r) ? leadsHref({ ...f(r)!, todo: "promise" }) : undefined} label={`${r.promises_due} promises due for ${r.name ?? "this owner"}`} />,
    },
    {
      id: "quiet",
      header: "Going quiet",
      num: true,
      cell: (r) => <NumLink n={r.going_quiet} to={f(r) ? leadsHref({ ...f(r)!, stages: ["going_quiet"] }) : undefined} label={`${r.going_quiet} going quiet for ${r.name ?? "this owner"}`} />,
    },
    { id: "rte", header: "Ready to enrol", num: true, cell: (r) => <NumLink n={r.ready_to_enrol} label="" /> },
    { id: "enr", header: `Enrolled in ${month}`, num: true, cell: (r) => <NumLink n={r.enrolled_this_month} label="" /> },
  ];
  return <DataTable caption="PAs on the team" columns={columns} rows={rows} getRowId={(r) => String(r.person_id ?? "unmatched")} testId="owners-table" />;
}

export function PodsTable({ rows, monthStart }: { rows: PodRow[]; monthStart: string }) {
  const month = monthName(monthStart);
  const link = (r: PodRow, extra: Parameters<typeof leadsHref>[0] = {}) => (r.pod ? leadsHref({ pod: r.pod, ...extra }) : undefined);
  const columns: Column<PodRow>[] = [
    {
      id: "pod",
      header: "Pod",
      cell: (r) =>
        r.pod ? (
          <Link className="lk" to={link(r)!}>
            {r.pod}
          </Link>
        ) : (
          <span className="muted">No pod</span>
        ),
    },
    { id: "owners", header: "PAs", num: true, cell: (r) => <span className="num">{fmt(r.owners)}</span> },
    { id: "leads", header: "Leads", num: true, cell: (r) => <NumLink n={r.leads} to={link(r)} label={`${r.leads} leads in ${r.pod ?? "no pod"}`} /> },
    { id: "my", header: "My leads", num: true, cell: (r) => <NumLink n={r.my_leads} to={link(r, { buckets: ["dcd", "fu", "int", "ni"] })} label={`${r.my_leads} working leads in ${r.pod ?? "no pod"}`} /> },
    { id: "today", header: "Calls today", num: true, cell: (r) => <NumLink n={r.calls_today} to={link(r, { todo: "today" })} label={`${r.calls_today} calls today in ${r.pod ?? "no pod"}`} /> },
    { id: "due", header: "Promises due", num: true, cell: (r) => <NumLink n={r.promises_due} to={link(r, { todo: "promise" })} label={`${r.promises_due} promises due in ${r.pod ?? "no pod"}`} /> },
    { id: "quiet", header: "Going quiet", num: true, cell: (r) => <NumLink n={r.going_quiet} to={link(r, { stages: ["going_quiet"] })} label={`${r.going_quiet} going quiet in ${r.pod ?? "no pod"}`} /> },
    { id: "rte", header: "Ready to enrol", num: true, cell: (r) => <NumLink n={r.ready_to_enrol} label="" /> },
    { id: "enr", header: `Enrolled in ${month}`, num: true, cell: (r) => <NumLink n={r.enrolled_this_month} label="" /> },
  ];
  return <DataTable caption="Pods" columns={columns} rows={rows} getRowId={(r) => r.pod ?? "none"} testId="pods-table" />;
}
