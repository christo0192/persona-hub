/**
 * Home, by role, as in the approved prototype:
 *   PA          "Today": stat band, calls to make today, my persona mix, top objections
 *   manager     "Team overview": stat band, calls to make today (with PA), PAs on the team, mix, objections
 *   leadership  "Overview": stat band, persona mix chart, top objections, leads by status, today's work, pods
 *   and admin
 * Everything comes from api.home_counts, api.home_breakdown, api.call_list and api.call_list_team
 * (today's call list; its total is also the "Calls to make today" figure, so the two never
 * disagree), api.personas (names) and app.taxonomy_label (objection labels). Prototype panels whose numbers
 * the API does not provide (enrolment rate by persona, which call reveals the persona) are left out.
 */
import { Link } from "react-router-dom";
import { useCallList, useCallListTeam } from "../../api/callList";
import { useHomeBreakdown, useHomeCounts, usePersonaNames, useTaxonomyLabels } from "../../api/queries";
import type { HomeBreakdown, HomeCounts, Me } from "../../api/types";
import { Card } from "../../components/Card";
import { RankBars, StackBar } from "../../components/charts";
import { PageHeader } from "../../components/PageHeader";
import { GROUP_SHORT, PersonaMark, personaLabel, personaSlot } from "../../components/PersonaMark";
import { Stat, StatBand, StatBandLoading } from "../../components/StatBand";
import { ErrorBlock } from "../../components/States";
import { fmt, longDay, monthName, pct, pl } from "../../lib/format";
import { BUCKET_LABEL, BUCKET_ORDER } from "../../lib/labels";
import { leadsHref, workingLeadsHref } from "../../lib/leadsLink";
import { useCurrentUser } from "../../shell/MeContext";
import { CALLS_ANCHOR, CallListCard, CallWorkspace } from "./CallList";
import { Loaded, NumLink, ObjectionList, OwnersTable, PersonaMixList, PodsTable } from "./parts";
import { TeamCallList } from "./TeamCallList";

/**
 * The older "to do" count (api.home_counts.calls_today, the Leads page's "today" filter). It is a
 * different definition from the call list's total, so on Home it never carries the list's name.
 */
const OLDER_COUNT = "Leads with something due";

export function HomePage() {
  const me = useCurrentUser();
  if (me.role === "pa") return <PaHome me={me} />;
  if (me.role === "manager") return <TeamHome me={me} />;
  return <OrgHome me={me} />;
}

export { HomePage as Component };

function Band({ counts, children }: { counts: ReturnType<typeof useHomeCounts>; children: (c: HomeCounts) => JSX.Element }) {
  if (counts.isPending) return <StatBandLoading />;
  if (counts.isError || !counts.data) {
    return (
      <div className="card band-err">
        <ErrorBlock error={counts.error} onRetry={() => void counts.refetch()} />
      </div>
    );
  }
  return children(counts.data);
}

/**
 * "Calls to make today": the call list's own total and how many were called so far, so the figure
 * and the list under it agree; it links to the list on this page. Until the list loads the figure
 * is a placeholder. If the list cannot be read at all, the tile shows the older home_counts figure
 * under its own name ("Leads with something due", linking to the Leads filter that counts it), so
 * it is never read as the list's number.
 */
function CallsStat({
  list,
  team,
  fallback,
}: {
  list?: ReturnType<typeof useCallList>;
  team?: ReturnType<typeof useCallListTeam>;
  fallback: HomeCounts;
}) {
  const own = list?.data;
  const t = team?.data?.totals;
  const figure = own ? { n: own.total, called: own.called_today } : t ? { n: t.to_call, called: t.called_today } : null;
  const failed = list ? list.isError : !!team?.isError;
  if (!figure && failed) {
    return (
      <Stat label={OLDER_COUNT} value={fallback.calls_today} sub="From the Leads page" to={leadsHref({ todo: "today" })} testId="stat-calls-today" />
    );
  }
  return (
    <Stat
      label="Calls to make today"
      value={figure ? figure.n : null}
      sub={figure ? `${fmt(figure.called)} called so far` : " "}
      to={`#${CALLS_ANCHOR}`}
      testId="stat-calls-today"
    />
  );
}

// ---------------------------------------------------------------------------
// PA
// ---------------------------------------------------------------------------

function PaHome({ me }: { me: Me }) {
  const counts = useHomeCounts();
  const breakdown = useHomeBreakdown();
  const calls = useCallList(null);
  const l = calls.data;
  return (
    <div data-testid="home-pa">
      <PageHeader title="Today" sub={`${longDay(me.today)}${l ? `, ${fmt(l.total)} ${pl(l.total, "call")} to make` : ""}`} />
      <Band counts={counts}>
        {(c) => (
          <StatBand label="Today in figures">
            <Stat label="My leads" value={c.my_leads} sub={`${fmt(c.ready_to_enrol)} ready to enrol`} to={workingLeadsHref()} testId="stat-my-leads" />
            <CallsStat list={calls} fallback={c} />
            <Stat label="Promises due" value={c.promises_due} sub={`${fmt(c.promises_overdue)} overdue`} to={leadsHref({ todo: "promise" })} testId="stat-promises" />
            <Stat label="Ready to enrol" value={c.ready_to_enrol} sub={`${fmt(c.enrolled)} enrolled so far`} testId="stat-rte" />
          </StatBand>
        )}
      </Band>
      <CallWorkspace
        side={
          <>
            <Card title="My persona mix" sub="Your leads by persona">
              <Loaded q={breakdown}>{(b) => <PersonaMixList breakdown={b} />}</Loaded>
            </Card>
            <Card title="Top objections on my leads" sub="Leads that raised each one">
              <Loaded q={breakdown}>{(b) => <ObjectionList breakdown={b} />}</Loaded>
            </Card>
          </>
        }
      >
        {(link) => <CallListCard link={link} pa={null} myPersonId={me.person_id} />}
      </CallWorkspace>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Manager
// ---------------------------------------------------------------------------

function TeamHome({ me }: { me: Me }) {
  const counts = useHomeCounts();
  const breakdown = useHomeBreakdown();
  const teamCalls = useCallListTeam(null);
  const owners = breakdown.data?.by_owner ?? [];
  const month = monthName(breakdown.data?.month_start ?? me.today);
  const enrolledMonth = owners.reduce((a, r) => a + r.enrolled_this_month, 0);
  const pas = owners.filter((r) => r.person_id != null && r.person_id !== me.person_id).length;
  return (
    <div data-testid="home-manager">
      <PageHeader title="Team overview" sub={`${longDay(me.today)}, ${me.name ? `${me.name}'s team` : "your team"}`} />
      <Band counts={counts}>
        {(c) => (
          <StatBand label="The team in figures">
            <Stat
              label="Team leads"
              value={c.my_leads}
              sub={breakdown.data ? `${fmt(pas)} ${pl(pas, "PA")}, ${fmt(c.in_scope)} leads in all statuses` : `${fmt(c.in_scope)} leads in all statuses`}
              to={workingLeadsHref()}
              testId="stat-my-leads"
            />
            <CallsStat team={teamCalls} fallback={c} />
            <Stat label="Promises due" value={c.promises_due} sub={`${fmt(c.promises_overdue)} overdue`} to={leadsHref({ todo: "promise" })} testId="stat-promises" />
            <Stat
              label="Ready to enrol"
              value={c.ready_to_enrol}
              sub={breakdown.data ? `${fmt(enrolledMonth)} enrolled in ${month}` : `${fmt(c.enrolled)} enrolled so far`}
              testId="stat-rte"
            />
          </StatBand>
        )}
      </Band>
      <CallWorkspace
        after={
          <Card title="PAs on the team" sub="Your own leads are included as a row" flush testId="owners">
            <Loaded q={breakdown}>
              {(b) =>
                b.by_owner?.length ? (
                  <OwnersTable rows={b.by_owner} monthStart={b.month_start} myPersonId={me.person_id} />
                ) : (
                  <p className="muted card-b">No PAs with leads yet</p>
                )
              }
            </Loaded>
          </Card>
        }
        side={
          <>
            <Card title="Team persona mix" sub="The team's leads by persona">
              <Loaded q={breakdown}>{(b) => <PersonaMixList breakdown={b} />}</Loaded>
            </Card>
            <Card title="Top objections on the team" sub="Leads that raised each one">
              <Loaded q={breakdown}>{(b) => <ObjectionList breakdown={b} />}</Loaded>
            </Card>
          </>
        }
      >
        {(link) => <TeamCallList link={link} me={me} pods={null} />}
      </CallWorkspace>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Leadership and admin
// ---------------------------------------------------------------------------

function placedOf(b: HomeBreakdown | undefined): number {
  return (b?.persona_mix ?? []).filter((r) => personaSlot(r.code)).reduce((a, r) => a + r.leads, 0);
}

function OrgHome({ me }: { me: Me }) {
  const counts = useHomeCounts();
  const breakdown = useHomeBreakdown();
  const placed = placedOf(breakdown.data);
  const provisional = breakdown.data?.persona_mix.find((r) => r.code === "PROV")?.leads ?? 0;
  const pods = (breakdown.data?.by_pod ?? []).flatMap((r) => (r.pod ? [r.pod] : []));
  return (
    <div data-testid="home-org">
      <PageHeader title="Overview" sub={`${longDay(me.today)}, all pods`} />
      <Band counts={counts}>
        {(c) => (
          <StatBand label="All pods in figures">
            <Stat label="Leads" value={c.in_scope} sub={`${fmt(c.my_leads)} in working statuses`} to={leadsHref()} testId="stat-leads" />
            <Stat label="Enrolled" value={c.enrolled} sub={`${pct(c.enrolled, c.in_scope)} of leads in the dashboard`} to={leadsHref({ enrolled: true })} testId="stat-enrolled" />
            <Stat
              label="Placed in a persona"
              value={breakdown.data ? placed : " "}
              sub={breakdown.data ? `${pct(placed, c.in_scope)} of leads in the dashboard, on evidence` : "On evidence"}
              to="/personas"
              testId="stat-placed"
            />
            <Stat label="Provisional" value={breakdown.data ? provisional : " "} sub="Best fit, not counted" testId="stat-provisional" />
          </StatBand>
        )}
      </Band>
      <div className="stack">
        <PersonaMixCard breakdown={breakdown} total={counts.data?.in_scope ?? null} />
        <div className="grid-lead">
          <Card title="Top objections" sub="Leads that raised each one, all pods">
            <Loaded q={breakdown}>{(b) => <ObjectionBars breakdown={b} />}</Loaded>
          </Card>
          <div className="stack">
            <Card title="Leads by status" sub="All pods, today">
              <Loaded q={counts} rows={2}>
                {(c) => (
                  <StackBar
                    label="Leads by status"
                    items={BUCKET_ORDER.map((k) => ({ key: k, label: BUCKET_LABEL[k], value: c.by_bucket[k], to: leadsHref({ buckets: [k] }) }))}
                  />
                )}
              </Loaded>
            </Card>
            <Card title="Today's work" sub="All pods">
              <Loaded q={counts} rows={4}>
                {(c) => (
                  <ul className="plist" data-testid="todays-work">
                    <li>
                      <Link to={leadsHref({ todo: "today" })}>{OLDER_COUNT}</Link>
                      <NumLink n={c.calls_today} label="" />
                    </li>
                    <li>
                      <Link to={leadsHref({ todo: "promise" })}>Promises due, {fmt(c.promises_overdue)} overdue</Link>
                      <NumLink n={c.promises_due} label="" />
                    </li>
                    <li>
                      <Link to={leadsHref({ stages: ["going_quiet"] })}>Going quiet</Link>
                      <NumLink n={c.going_quiet} label="" />
                    </li>
                    <li>
                      <span>Ready to enrol</span>
                      <NumLink n={c.ready_to_enrol} label="" />
                    </li>
                  </ul>
                )}
              </Loaded>
            </Card>
          </div>
        </div>
        <Card title="Pods" sub="Today's work by pod" flush testId="pods">
          <Loaded q={breakdown}>
            {(b) =>
              b.by_pod?.length ? <PodsTable rows={b.by_pod} monthStart={b.month_start} /> : <p className="muted card-b">No pods yet</p>
            }
          </Loaded>
        </Card>
        <CallWorkspace
          wide
          side={
            <Card title="Before you call" sub="The brief of a lead opens here">
              <p className="muted">Choose a pod, open an advisor&apos;s list, then a lead.</p>
            </Card>
          }
        >
          {(link) => <TeamCallList link={link} me={me} pods={pods} />}
        </CallWorkspace>
      </div>
    </div>
  );
}

function PersonaMixCard({ breakdown, total }: { breakdown: ReturnType<typeof useHomeBreakdown>; total: number | null }) {
  const { names } = usePersonaNames();
  return (
    <Card title="Persona mix" sub="Leads per persona, placed on evidence" className="hero" testId="persona-mix-card">
      <Loaded q={breakdown} rows={6}>
        {(b) => {
          const placedRows = b.persona_mix.filter((r) => personaSlot(r.code)).sort((x, y) => y.leads - x.leads || String(x.code).localeCompare(String(y.code)));
          const placed = placedRows.reduce((a, r) => a + r.leads, 0);
          const all = total ?? b.persona_mix.reduce((a, r) => a + r.leads, 0);
          const notPlaced = b.persona_mix.filter((r) => !personaSlot(r.code));
          const parts = notPlaced
            .sort((x, y) => y.leads - x.leads)
            .map((r) => `${fmt(r.leads)} ${r.code ? (GROUP_SHORT[r.code] ?? r.code) : "not analysed yet"}`);
          if (!placedRows.length) return <p className="muted">No leads are placed in a persona yet.</p>;
          return (
            <>
              <p className="hero-sum">
                <b className="num">{fmt(placed)}</b> of <b className="num">{fmt(all)}</b> leads are placed in a persona on evidence.{" "}
                {parts.length ? <span className="muted">{`${fmt(all - placed)} are not placed: ${parts.join(", ")}.`}</span> : null}
              </p>
              <RankBars
                large
                personaColour
                axis
                label="Leads per persona"
                items={placedRows.map((r) => {
                  const name = personaLabel(r.code, names);
                  return {
                    key: r.code ?? "none",
                    code: r.code,
                    label: (
                      <>
                        <PersonaMark code={r.code} />
                        <span className="pn">{name}</span>
                      </>
                    ),
                    value: r.leads,
                    sub: pct(r.leads, placed),
                    href: `/personas/${r.code}`,
                    tip: [`${r.code} ${name}`, `${fmt(r.leads)} leads`, `${pct(r.leads, placed)} of placed leads`],
                  };
                })}
              />
            </>
          );
        }}
      </Loaded>
    </Card>
  );
}

function ObjectionBars({ breakdown }: { breakdown: HomeBreakdown }) {
  const { labels } = useTaxonomyLabels();
  if (!breakdown.top_objections.length) return <p className="muted">No objections raised yet</p>;
  return (
    <RankBars
      label="Leads that raised each objection"
      axis
      items={breakdown.top_objections.map((r) => {
        const label = labels.get(r.theme) ?? r.theme;
        return { key: r.theme, label, value: r.leads, tip: [label, `${fmt(r.leads)} leads raised it`] };
      })}
    />
  );
}
