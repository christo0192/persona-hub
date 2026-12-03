/**
 * One persona (/personas/:pid): api.persona_page. Definition, how to recognise and confirm it,
 * what it gets mixed up with, how to sell, the reply approaches with real counts where the
 * statistics gate passed ("Not enough evidence yet (n = N)" otherwise), example exchanges
 * labelled as examples, playbook snippets with the program facts they cite, and the caller's
 * leads on the persona (api.list_leads). The prototype's lead quotes ("What they sound like") and
 * "Spot the persona" are left out: the API does not serve them.
 */
import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router-dom";
import type { AppError } from "../../api/errors";
import { api } from "../../api/functions";
import { useListLeads, usePersonaNames, useTaxonomyLabels } from "../../api/queries";
import type { Me, PersonaPage as PersonaPageData } from "../../api/types";
import { DataTable } from "../../components/DataTable";
import { Icon } from "../../components/Icon";
import { PageHeader } from "../../components/PageHeader";
import { PersonaMark } from "../../components/PersonaMark";
import { Stat, StatBand } from "../../components/StatBand";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { TabPanel, Tabs } from "../../components/Tabs";
import { fmt, pl, shortDay } from "../../lib/format";
import { leadsHref } from "../../lib/leadsLink";
import { useCurrentUser } from "../../shell/MeContext";
import { leadHref } from "../leads/cells";
import { leadColumns } from "../leads/LeadsList";
import {
  allLeadsSub,
  approvedEnrolledLine,
  approvedLeadsLine,
  approvedLine,
  approvedRow,
  isLive,
  ratePct,
  readStats,
  underRow,
} from "./personaStats";
import { scopeWords } from "./PersonasPage";
import "../../styles/lists.css";

const TABS = [
  { id: "overview", label: "Overview" },
  { id: "replies", label: "Objections and replies" },
  { id: "spot", label: "How to spot" },
  { id: "leads", label: "Leads" },
];

const OUTCOME: Record<string, string> = {
  advanced: "Moved forward",
  pushback: "Pushed back",
  neutral: "No change",
  unanswered: "Not answered yet",
};

const TRIGGER: Record<string, string> = { objection: "When they raise", pain: "When the pain is", motivation: "When the reason is" };

export function PersonaPage() {
  const me = useCurrentUser();
  const pid = (useParams().pid ?? "").toUpperCase();
  const valid = /^P\d{2}$/.test(pid);
  const q = useQuery<PersonaPageData, AppError>({
    queryKey: ["persona_page", pid],
    queryFn: ({ signal }) => api.persona_page({ p_pid: pid }, { signal }),
    enabled: valid,
  });

  if (!valid || q.error?.kind === "not_found" || q.error?.kind === "invalid_input") {
    return (
      <div data-testid="persona-not-found">
        <EmptyState
          page
          icon="search"
          title="Persona not found"
          body={`There is no persona ${pid || "with this code"}.`}
          actions={
            <Link className="btn btn-p" to="/personas">
              See all personas
            </Link>
          }
        />
      </div>
    );
  }
  if (q.isPending) {
    return (
      <div data-testid="persona-page">
        <PageHeader title={pid} crumbs={[{ label: "Personas", to: "/personas" }, { label: pid }]} />
        <div className="card">
          <LoadingBlock rows={8} label="Loading the persona" />
        </div>
      </div>
    );
  }
  if (q.isError) {
    return (
      <div data-testid="persona-page">
        <PageHeader title={pid} crumbs={[{ label: "Personas", to: "/personas" }, { label: pid }]} />
        <div className="card">
          <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />
        </div>
      </div>
    );
  }
  return <PersonaBody me={me} data={q.data} />;
}

export { PersonaPage as Component };

function PrevNext({ pid }: { pid: string }) {
  const { data } = usePersonaNames();
  const list = data?.personas ?? [];
  const i = list.findIndex((p) => p.pid === pid);
  if (i < 0 || list.length < 2) return null;
  const prev = list[(i + list.length - 1) % list.length];
  const next = list[(i + 1) % list.length];
  if (!prev || !next) return null;
  return (
    <div className="ph-nav">
      <Link className="btn btn-sm" to={`/personas/${prev.pid}`} aria-label={`Previous persona: ${prev.pid} ${prev.name}`}>
        <Icon name="chevLeft" size={16} />
        {prev.pid}
      </Link>
      <Link className="btn btn-sm" to={`/personas/${next.pid}`} aria-label={`Next persona: ${next.pid} ${next.name}`}>
        {next.pid}
        <Icon name="chevRight" size={16} />
      </Link>
    </div>
  );
}


function PersonaBody({ me, data }: { me: Me; data: PersonaPageData }) {
  const p = data.persona;
  const [params, setParams] = useSearchParams();
  const tab = TABS.some((t) => t.id === params.get("tab")) ? (params.get("tab") as string) : "overview";
  const words = scopeWords(me.role);
  const f = data.stats;
  const live = isLive(f);
  const s = readStats(f?.stats);
  // once live figures exist: the approved analysis, one quiet line under each live figure
  const under = underRow(f);
  const underLeads = under ? approvedLeadsLine(under) : null;
  const underRate = under ? approvedEnrolledLine(under) : null;
  // the approved analysis's row (wherever it is): say so when fewer of its leads are in the lead list
  const appr = approvedRow(f);
  const approved = appr ? approvedLine(appr.as_of, readStats(appr.stats)) : null;

  return (
    <div data-testid="persona-page">
      <PageHeader
        title={p.name}
        tile={<PersonaMark code={p.pid} size="xl" />}
        crumbs={[{ label: "Personas", to: "/personas" }, { label: `${p.pid} ${p.name}` }]}
        extra={
          <>
            {p.one_liner ? <p className="pone">{p.one_liner}</p> : null}
            <div className="ph-meta">
              <span className="metas mono">{p.pid}</span>
              {p.tier ? <span className="metas">{p.tier.charAt(0).toUpperCase() + p.tier.slice(1)}</span> : null}
            </div>
          </>
        }
        actions={<PrevNext pid={p.pid} />}
      />
      <StatBand label={`${p.name} in figures`}>
        <Stat label={words.cap} value={data.in_scope.placed} sub="Placed on evidence" testId="stat-placed" />
        <Stat label="Provisional" value={data.in_scope.provisional} sub="Best fit, not counted" testId="stat-provisional" />
        <Stat
          label="All leads"
          value={s.leads ?? "None yet"}
          sub={
            f ? (
              <>
                {allLeadsSub(f.as_of, s.newMethod, live)}
                {underLeads ? (
                  <span className="cs" data-testid="stat-all-approved">
                    {underLeads}
                  </span>
                ) : null}
              </>
            ) : (
              "After the nightly statistics run"
            )
          }
          testId="stat-all"
        />
        <Stat
          label="Enrolment rate"
          value={s.rate == null ? "No rate" : ratePct(s.rate)}
          sub={
            s.enrolled != null && s.leads != null ? (
              <>
                {`${live ? "Live: " : ""}${fmt(s.enrolled)} of ${fmt(s.leads)} enrolled`}
                {underRate ? (
                  <span className="cs" data-testid="stat-rate-approved">
                    {underRate}
                  </span>
                ) : null}
              </>
            ) : (
              "Not computed yet"
            )
          }
          testId="stat-rate"
        />
      </StatBand>
      <section className="card pcard" aria-label="Persona details">
        <Tabs
          label="Persona details"
          tabs={TABS}
          selected={tab}
          onSelect={(t) => {
            const next = new URLSearchParams(params);
            if (t === "overview") next.delete("tab");
            else next.set("tab", t);
            setParams(next, { replace: true });
          }}
        />
        <TabPanel id="overview" selected={tab}>
          <Overview data={data} />
        </TabPanel>
        <TabPanel id="replies" selected={tab}>
          <Replies data={data} />
        </TabPanel>
        <TabPanel id="spot" selected={tab}>
          <Spot data={data} />
        </TabPanel>
        <TabPanel id="leads" selected={tab}>
          {approved ? (
            <p className="sm muted mb8" data-testid="approved-note">
              {approved}
            </p>
          ) : null}
          <PersonaLeads me={me} pid={p.pid} />
        </TabPanel>
      </section>
    </div>
  );
}

function TextList({ items }: { items: string[] | null }) {
  const list = (items ?? []).filter(Boolean);
  if (!list.length) return <p className="muted">Not written yet</p>;
  if (list.length === 1) return <p>{list[0]}</p>;
  return (
    <ul className="bul">
      {list.map((x, i) => (
        <li key={i}>{x}</li>
      ))}
    </ul>
  );
}

function Overview({ data }: { data: PersonaPageData }) {
  const p = data.persona;
  const { labels } = useTaxonomyLabels();
  const facts = new Map(data.facts.map((f) => [f.fact_id, f]));
  return (
    <div data-testid="persona-overview">
      {p.portrait ? (
        <div className="sect pitch">
          <h3>Who they are</h3>
          <p>{p.portrait}</p>
        </div>
      ) : null}
      <div className="sect pitch">
        <h3>How to sell</h3>
        <TextList items={p.how_to_sell} />
      </div>
      <div className="sect">
        <h3>Playbook</h3>
        {data.snippets.length ? (
          <ul className="snips" data-testid="snippets">
            {data.snippets.map((sn) => {
              const cited = sn.fact_ids.map((id) => facts.get(id)).filter((f): f is NonNullable<typeof f> => !!f);
              return (
                <li key={sn.snippet_id}>
                  <span className="cp-k">
                    {TRIGGER[sn.trigger_kind] ?? "When"} {labels.get(sn.trigger_code) ?? sn.trigger_code}
                    {sn.pid ? "" : ", for any persona"}
                  </span>
                  <p>{sn.text}</p>
                  <p className="sm muted">
                    {sn.evidence_n
                      ? `Based on ${fmt(sn.evidence_n)} ${pl(sn.evidence_n, "exchange")}, ${fmt(sn.evidence_enrolled)} of those leads enrolled`
                      : "No exchanges counted for this snippet yet"}
                  </p>
                  {cited.length ? (
                    <ul className="cites" aria-label="Program facts it cites">
                      {cited.map((f) => (
                        <li key={f.fact_id}>
                          <span className="cp-k">Program fact</span>
                          {f.text}
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="muted">No approved playbook snippets for this persona yet</p>
        )}
      </div>
    </div>
  );
}

function Replies({ data }: { data: PersonaPageData }) {
  const { labels } = useTaxonomyLabels();
  const byTheme = useMemo(() => {
    const m = new Map<string, PersonaPageData["approaches"]>();
    for (const a of data.approaches) m.set(a.objection_theme, [...(m.get(a.objection_theme) ?? []), a]);
    return [...m.entries()];
  }, [data.approaches]);

  if (!byTheme.length) {
    return <EmptyState icon="info" title="No reply statistics yet" body="Approaches appear here after the statistics job has grouped this persona's replies." />;
  }
  return (
    <div data-testid="persona-replies">
      {byTheme.map(([theme, list]) => (
        <div className="sect" key={theme}>
          <h3>{labels.get(theme) ?? theme}</h3>
          <ul className="appr">
            {list.map((a) => (
              <li key={a.approach_code} data-testid="approach">
                <div className="appr-h">
                  <b>{labels.get(a.approach_code) ?? a.approach_code}</b>
                  {a.gate_passed ? (
                    <span className="num">
                      Linked to more enrolment: {ratePct(a.rate)} enrolled ({ratePct(a.rate_low)} to {ratePct(a.rate_high)}), {fmt(a.enrolled)} of{" "}
                      {fmt(a.leads)} leads
                    </span>
                  ) : (
                    <span className="muted">Not enough evidence yet (n = {fmt(a.leads)})</span>
                  )}
                </div>
                {a.examples.map((x, i) => (
                  <div className="ex" key={i}>
                    <span className="ex-l">
                      Example from a call{x.outcome && OUTCOME[x.outcome] ? `, ${OUTCOME[x.outcome]?.toLowerCase()}` : ""}
                    </span>
                    {x.advisor_reply_summary ? <p>{x.advisor_reply_summary}</p> : null}
                    {x.advisor_turn ? (
                      <p>
                        Advisor: <q>{x.advisor_turn}</q>
                      </p>
                    ) : null}
                  </div>
                ))}
              </li>
            ))}
          </ul>
        </div>
      ))}
      <p className="sm muted sect">
        Leads who raised the objection, by the reply they got{data.approaches_as_of ? `, as of ${shortDay(data.approaches_as_of)}` : ""}. A
        rate shows only where the evidence passes the statistics check; it means linked to more enrolment, not proven. Examples are real
        advisor replies, masked.
      </p>
    </div>
  );
}

function Spot({ data }: { data: PersonaPageData }) {
  const p = data.persona;
  return (
    <div className="grid-2" data-testid="persona-spot">
      <div>
        <h3 className="mb8">Discovery questions</h3>
        {p.discovery_questions?.length ? (
          <ol className="dq">
            {p.discovery_questions.map((x, i) => (
              <li key={i}>{x}</li>
            ))}
          </ol>
        ) : (
          <p className="muted">Not written yet</p>
        )}
      </div>
      <div>
        <h3 className="mb8">The rule</h3>
        <dl className="kv wide">
          <div>
            <dt>Placed when</dt>
            <dd>{p.rule ?? <span className="muted">Not written yet</span>}</dd>
          </div>
          <div>
            <dt>Confirm by asking</dt>
            <dd>{p.confirm_by_asking ?? <span className="muted">Not written yet</span>}</dd>
          </div>
          <div>
            <dt>Easy to mix up with</dt>
            <dd>
              {p.mix_up_with ? (
                <Link to={`/personas/${p.mix_up_with}`}>
                  {p.mix_up_with} {p.mix_up_with_name ?? ""}
                </Link>
              ) : (
                <span className="muted">None named</span>
              )}
              {p.mix_up_note ? <span className="cs">{p.mix_up_note}</span> : null}
            </dd>
          </div>
        </dl>
      </div>
    </div>
  );
}

const LEADS_SHOWN = 25;

function PersonaLeads({ me, pid }: { me: Me; pid: string }) {
  const { names } = usePersonaNames();
  const q = useListLeads({ p_filters: { personas: [pid] }, p_sort: "priority", p_size: LEADS_SHOWN });
  const columns = useMemo(() => leadColumns(me, names, { sortable: false }).filter((c) => c.id !== "persona"), [me, names]);
  if (q.isPending) return <LoadingBlock rows={5} label="Loading leads" />;
  if (q.isError) return <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />;
  const words = scopeWords(me.role);
  if (!q.data.rows.length) {
    return <EmptyState icon="users" title="No leads on this persona" body={`None of ${words.low} is placed on ${pid} on evidence.`} />;
  }
  return (
    <div data-testid="persona-leads">
      <div className="flat">
        <DataTable
          caption={`Leads on ${pid}`}
          columns={columns}
          rows={q.data.rows}
          getRowId={(r) => r.lead_id}
          rowHref={(r) => leadHref(r.lead_id)}
        />
      </div>
      <p className="sm muted sect">
        {q.data.total > q.data.rows.length ? `Showing the ${fmt(q.data.rows.length)} most urgent of ${fmt(q.data.total)}. ` : ""}
        <Link to={leadsHref({ personas: [pid] })}>
          See {q.data.total > q.data.rows.length ? `all ${fmt(q.data.total)}` : "them"} in Leads
        </Link>
        . Placed on evidence only; provisional leads are in Leads under the persona filter "Provisional, best fit".
      </p>
    </div>
  );
}

