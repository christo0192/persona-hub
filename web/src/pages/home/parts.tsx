/** Cards shared by the three Home variants. */
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import type { AppError } from "../../api/errors";
import { usePersonaNames, useTaxonomyLabels } from "../../api/queries";
import type { HomeBreakdown, OwnerRow, PodRow } from "../../api/types";
import { DataTable, type Column } from "../../components/DataTable";
import { PersonaChip, PersonaMark, personaLabel, personaSlot } from "../../components/PersonaMark";
import { ErrorBlock, LoadingBlock } from "../../components/States";
import { fmt, monthName } from "../../lib/format";
import { leadsHref, workingLeadsHref } from "../../lib/leadsLink";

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

/** Headers of two or more words may take two lines in a narrow card (app.css), so the tables fit. */
const WRAP = "c-wrap";

/** The DCD column's name in full: the status bucket dcd. */
export const DCD_TITLE = "Discovery call done";

/**
 * A figure an older server may leave out (WorkCounts.dcd before 20261220002700): "Not known" in
 * the muted colour, as the app shows other figures it does not have, never 0 and never a link.
 */
export function MaybeNumLink({ n, to, label }: { n: number | undefined; to?: string; label: string }) {
  if (typeof n !== "number") return <span className="muted">Not known</span>;
  return <NumLink n={n} to={to} label={label} />;
}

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
      header: "Working leads", className: WRAP,
      num: true,
      cell: (r) => <NumLink n={r.my_leads} to={f(r) ? workingLeadsHref(f(r)!) : undefined} label={`${r.my_leads} working leads for ${r.name ?? "this owner"}`} />,
    },
    {
      id: "today",
      header: "Calls today", className: WRAP,
      num: true,
      cell: (r) => <NumLink n={r.calls_today} to={f(r) ? leadsHref({ ...f(r)!, todo: "today" }) : undefined} label={`${r.calls_today} calls today for ${r.name ?? "this owner"}`} />,
    },
    {
      id: "due",
      header: "Promises due", className: WRAP,
      num: true,
      cell: (r) => <NumLink n={r.promises_due} to={f(r) ? leadsHref({ ...f(r)!, todo: "promise" }) : undefined} label={`${r.promises_due} promises due for ${r.name ?? "this owner"}`} />,
    },
    {
      id: "quiet",
      header: "Going quiet", className: WRAP,
      num: true,
      cell: (r) => <NumLink n={r.going_quiet} to={f(r) ? leadsHref({ ...f(r)!, stages: ["going_quiet"] }) : undefined} label={`${r.going_quiet} going quiet for ${r.name ?? "this owner"}`} />,
    },
    {
      id: "dcd",
      header: "DCD",
      title: DCD_TITLE,
      ariaLabel: DCD_TITLE,
      num: true,
      cell: (r) => (
        <MaybeNumLink
          n={r.dcd}
          to={f(r) ? leadsHref({ ...f(r)!, buckets: ["dcd"] }) : undefined}
          label={`${r.dcd} leads in ${DCD_TITLE} for ${r.name ?? "this owner"}`}
        />
      ),
    },
    { id: "rte", header: "Ready to enrol", className: WRAP, num: true, cell: (r) => <NumLink n={r.ready_to_enrol} label="" /> },
    { id: "enr", header: `Enrolled in ${month}`, className: WRAP, num: true, cell: (r) => <NumLink n={r.enrolled_this_month} label="" /> },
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
    { id: "my", header: "Working leads", className: WRAP, num: true, cell: (r) => <NumLink n={r.my_leads} to={r.pod ? workingLeadsHref({ pod: r.pod }) : undefined} label={`${r.my_leads} working leads in ${r.pod ?? "no pod"}`} /> },
    { id: "today", header: "Calls today", className: WRAP, num: true, cell: (r) => <NumLink n={r.calls_today} to={link(r, { todo: "today" })} label={`${r.calls_today} calls today in ${r.pod ?? "no pod"}`} /> },
    { id: "due", header: "Promises due", className: WRAP, num: true, cell: (r) => <NumLink n={r.promises_due} to={link(r, { todo: "promise" })} label={`${r.promises_due} promises due in ${r.pod ?? "no pod"}`} /> },
    { id: "quiet", header: "Going quiet", className: WRAP, num: true, cell: (r) => <NumLink n={r.going_quiet} to={link(r, { stages: ["going_quiet"] })} label={`${r.going_quiet} going quiet in ${r.pod ?? "no pod"}`} /> },
    {
      id: "dcd",
      header: "DCD",
      title: DCD_TITLE,
      ariaLabel: DCD_TITLE,
      num: true,
      cell: (r) => <MaybeNumLink n={r.dcd} to={link(r, { buckets: ["dcd"] })} label={`${r.dcd} leads in ${DCD_TITLE} in ${r.pod ?? "no pod"}`} />,
    },
    { id: "rte", header: "Ready to enrol", className: WRAP, num: true, cell: (r) => <NumLink n={r.ready_to_enrol} label="" /> },
    { id: "enr", header: `Enrolled in ${month}`, className: WRAP, num: true, cell: (r) => <NumLink n={r.enrolled_this_month} label="" /> },
  ];
  return <DataTable caption="Pods" columns={columns} rows={rows} getRowId={(r) => r.pod ?? "none"} testId="pods-table" />;
}
