/**
 * Personas (/personas): api.personas(). Every persona with its mark and one-liner, the caller's
 * placed and provisional counts, its figures (the live ones once the nightly job writes them, with
 * the approved analysis under each, else the approved ones), and the groups of leads not placed in
 * a persona. Names and text come only from the database.
 */
import { useMemo, useState, type ReactNode } from "react";
import { usePersonaNames } from "../../api/queries";
import type { Me, PersonaSummary, PersonasResult } from "../../api/types";
import { tipAttr } from "../../components/charts";
import { DataTable, type Column } from "../../components/DataTable";
import { PageHeader } from "../../components/PageHeader";
import { GROUP_SHORT, PersonaChip } from "../../components/PersonaMark";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { fmt } from "../../lib/format";
import { useCurrentUser } from "../../shell/MeContext";
import { approvedLineAll, approvedRow, figuresNote, isLive, ratePct, readStats, underRow, type KnownStats } from "./personaStats";
import "../../styles/lists.css";

type SortKey = "code" | "placed" | "provisional" | "leads" | "rate";
const SORT_DIR: Record<SortKey, "asc" | "desc"> = { code: "asc", placed: "desc", provisional: "desc", leads: "desc", rate: "desc" };

/** Words for the caller's leads: "your leads", "your team's leads", "leads". */
export function scopeWords(role: Me["role"]): { cap: string; low: string } {
  if (role === "pa") return { cap: "Your leads", low: "your leads" };
  if (role === "manager") return { cap: "Team leads", low: "your team's leads" };
  return { cap: "Leads", low: "leads" };
}

export function sortPersonas(list: PersonaSummary[], key: SortKey): PersonaSummary[] {
  const val = (p: PersonaSummary): number | string => {
    const s = readStats(p.stats?.stats);
    switch (key) {
      case "code":
        return p.pid;
      case "placed":
        return p.in_scope.placed;
      case "provisional":
        return p.in_scope.provisional;
      case "leads":
        return s.leads ?? -1;
      case "rate":
        return s.rate ?? -1;
    }
  };
  const dir = SORT_DIR[key] === "asc" ? 1 : -1;
  return [...list].sort((a, b) => {
    const x = val(a);
    const y = val(b);
    return (x < y ? -1 : x > y ? 1 : 0) * dir || a.pid.localeCompare(b.pid);
  });
}

export function PersonasPage() {
  const me = useCurrentUser();
  const q = usePersonaNames();
  return (
    <div data-testid="personas-page">
      <PageHeader title="Personas" sub="Approved personas, with the leads placed in each" />
      {q.isPending ? (
        <div className="card">
          <LoadingBlock rows={8} label="Loading personas" />
        </div>
      ) : q.isError ? (
        <div className="card">
          <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />
        </div>
      ) : (
        <PersonasBody me={me} data={q.data} />
      )}
    </div>
  );
}

export { PersonasPage as Component };

function PersonasBody({ me, data }: { me: Me; data: PersonasResult }) {
  const [sort, setSort] = useState<SortKey>("placed");
  const words = scopeWords(me.role);
  const rows = useMemo(() => sortPersonas(data.personas, sort), [data.personas, sort]);
  const placed = data.personas.reduce((a, p) => a + p.in_scope.placed, 0);
  const groups = data.groups ?? [];
  const provisional = groups.find((g) => g.code === "PROV")?.leads ?? 0;
  const notPlaced = groups.reduce((a, g) => a + g.leads, 0);
  const withStats = data.personas.some((p) => p.stats);
  const anyLive = data.personas.some((p) => isLive(p.stats));
  const note = figuresNote(data.personas.map((p) => p.stats));
  const maxPlaced = Math.max(1, ...data.personas.map((p) => p.in_scope.placed));
  // the approved analysis's rows (under a live figure or the main one): say so when fewer of their
  // leads are in the lead list
  const approved = approvedLineAll(data.personas.map((p) => approvedRow(p.stats)));

  if (!data.personas.length) {
    return <EmptyState page icon="info" title="No personas yet" body="Personas appear here once they are approved and loaded." />;
  }

  const columns: Column<PersonaSummary>[] = [
    { id: "code", header: "Code", cell: (p) => <span className="mono">{p.pid}</span>, sortKey: "code" },
    {
      id: "persona",
      header: "Persona",
      cell: (p) => (
        <div className="pp">
          <PersonaChip code={p.pid} name={p.name} href={`/personas/${p.pid}`} />
          {p.one_liner ? <p className="pp-1">{p.one_liner}</p> : null}
        </div>
      ),
    },
    {
      id: "placed",
      header: words.cap,
      num: true,
      sortKey: "placed",
      cell: (p) => (
        <span className="ib" tabIndex={0} {...tipAttr(`${p.pid} ${p.name}`, `${fmt(p.in_scope.placed)} ${words.low} placed on evidence`)}>
          <span className="ib-t" aria-hidden="true">
            <i className="gb" style={{ width: `${((100 * p.in_scope.placed) / maxPlaced).toFixed(1)}%` }} />
          </span>
          <span className="num">{fmt(p.in_scope.placed)}</span>
        </span>
      ),
    },
    { id: "prov", header: "Provisional", num: true, sortKey: "provisional", cell: (p) => <span className="num">{fmt(p.in_scope.provisional)}</span> },
  ];
  if (withStats) {
    columns.push(
      {
        id: "leads",
        header: "All leads",
        num: true,
        sortKey: "leads",
        cell: (p) => (
          <Figure p={p} anyLive={anyLive} pick={(s) => s.leads} show={(v) => <StatNum v={v} />} testId={`leads-${p.pid}`} />
        ),
      },
      {
        id: "enr",
        header: "Enrolled",
        num: true,
        cell: (p) => <Figure p={p} anyLive={anyLive} pick={(s) => s.enrolled} show={(v) => <StatNum v={v} />} />,
      },
      {
        id: "rate",
        header: "Enrolment rate",
        num: true,
        sortKey: "rate",
        cell: (p) => (
          <Figure
            p={p}
            anyLive={anyLive}
            pick={(s) => s.rate}
            show={(r) => (r == null ? <span className="muted">No rate</span> : <span className="num">{ratePct(r)}</span>)}
            words={(r) => (r == null ? "no rate" : ratePct(r))}
          />
        ),
      },
    );
  }

  const groupWords = groups
    .filter((g) => g.leads > 0)
    .map((g) => `${fmt(g.leads)} ${GROUP_SHORT[g.code] ?? g.code}`)
    .join(", ");

  return (
    <>
      <p className="sumline" data-testid="personas-summary">
        <b className="num">{fmt(placed)}</b> {words.low === "leads" ? "" : "of "}
        {words.low} {placed === 1 ? "is" : "are"} placed in a persona on evidence and <b className="num">{fmt(provisional)}</b>{" "}
        {provisional === 1 ? "is" : "are"} provisional
      </p>
      <section className="card hero" aria-labelledby="all-personas-h" data-testid="personas-card">
        <div className="card-h">
          <div className="card-ht">
            <h2 id="all-personas-h">All personas</h2>
            <p className="card-s">
              {words.cap} placed on evidence, and provisional: best fit, not counted.
              {withStats && note ? ` ${note}` : " Figures for every lead appear after the nightly statistics run."}
            </p>
          </div>
        </div>
        <DataTable
          caption="All personas"
          className="pt"
          columns={columns}
          rows={rows}
          getRowId={(p) => p.pid}
          rowHref={(p) => `/personas/${p.pid}`}
          sort={{ key: sort, dir: SORT_DIR[sort] }}
          onSort={(k) => setSort(k as SortKey)}
          testId="personas-table"
        />
        {approved ? (
          <p className="note" data-testid="approved-note">
            {approved}
          </p>
        ) : null}
        <p className="note" data-testid="personas-groups">
          {notPlaced ? `Not placed in a persona: ${groupWords}.` : "No lead with a reading is left outside a persona."}
        </p>
      </section>
    </>
  );
}

function StatNum({ v }: { v: number | null }) {
  return v == null ? <span className="muted">None</span> : <span className="num">{fmt(v)}</span>;
}

/**
 * One figure cell: the main figure, and once live figures exist, one quiet line under it that
 * says in words what the approved analysis had ("Approved: 1,200"), or that the main figure is
 * still the approved one when this persona has no live row yet. Without live figures the cell is
 * the figure alone, as before.
 */
function Figure({
  p,
  anyLive,
  pick,
  show,
  words = (v) => (v == null ? "none" : fmt(v)),
  testId,
}: {
  p: PersonaSummary;
  anyLive: boolean;
  pick: (s: KnownStats) => number | null;
  show: (v: number | null) => ReactNode;
  words?: (v: number | null) => string;
  testId?: string;
}) {
  const main = show(pick(readStats(p.stats?.stats)));
  if (!anyLive || !p.stats) return <>{main}</>;
  const under = underRow(p.stats);
  const line = isLive(p.stats) ? (under ? `Approved: ${words(pick(readStats(under.stats)))}` : null) : "Approved analysis, no live figure yet";
  return (
    <>
      {main}
      {line ? (
        <span className="cs" data-testid={testId ? `${testId}-approved` : undefined}>
          {line}
        </span>
      ) : null}
    </>
  );
}
