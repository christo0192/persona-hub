/**
 * Today's calls by advisor (managers and leadership): one row per advisor with the
 * number to call, overdue promises, buying signals, leads called today and the reason at the top
 * of that advisor's list (api.call_list_team). Opening a row shows that advisor's list exactly as
 * the advisor sees it (api.call_list with p_pa); "Called" shows only on the viewer's own leads; a
 * lead in it opens the brief. Leadership picks a pod first (the whole organisation in one table would
 * be too slow). The chosen pod and advisor live in the address (?pod=, ?pa=), so Back works.
 * Like the list, the table is read on open, on "Refresh" and on a pod change, never on a timer, and a
 * failed re-read keeps the table on screen.
 */
import type { ReactNode } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useCallListTeam } from "../../api/callList";
import type { CallListTeam, CallListTeamRow, Me } from "../../api/types";
import { Card } from "../../components/Card";
import { DataTable, type Column } from "../../components/DataTable";
import { Icon } from "../../components/Icon";
import { EmptyState, LoadingBlock } from "../../components/States";
import { reasonText } from "../../lib/callReasons";
import { fmt, pl } from "../../lib/format";
import { CallListCard, CallListUnavailable, CallsAnchor, RefreshButton, StaleLine, type BriefLink } from "./CallList";
import { NumLink } from "./parts";

/**
 * "Team: 67 to call today, 4 overdue promises, 37 called so far." For a pod (leadership) the
 * figures count only that pod's leads, so the line says "In Pod A" and never reads as an advisor's
 * whole list.
 */
export function teamLine(t: CallListTeam["totals"], pod: string | null = null): string {
  const who = pod ? `In ${pod}` : "Team";
  return `${who}: ${fmt(t.to_call)} to call today, ${fmt(t.overdue_promises)} overdue ${pl(t.overdue_promises, "promise")}, ${fmt(t.called_today)} called so far.`;
}

function hrefWith(params: URLSearchParams, patch: Record<string, string | null>): string {
  const next = new URLSearchParams(params);
  for (const [k, v] of Object.entries(patch)) {
    if (v == null) next.delete(k);
    else next.set(k, v);
  }
  const s = next.toString();
  return s ? `?${s}` : "?";
}

export function TeamCallList({ link, me, pods }: { link: BriefLink; me: Me; pods: string[] | null }) {
  const [params, setParams] = useSearchParams();
  const needsPod = pods != null;
  const pod = needsPod ? params.get("pod") : null;
  const paRaw = params.get("pa");
  const pa = paRaw && /^\d+$/.test(paRaw) ? Number(paRaw) : null;
  const team = useCallListTeam(pod, !needsPod || !!pod);

  const podPicker = needsPod ? (
    <span className="fsel ctm-pod">
      <select
        aria-label="Pod"
        value={pod ?? ""}
        onChange={(e) => {
          link.dismiss();
          setParams(e.target.value ? { pod: e.target.value } : {}, { replace: true });
        }}
      >
        <option value="">Choose a pod</option>
        {pods.map((p) => (
          <option key={p} value={p}>
            {p}
          </option>
        ))}
      </select>
    </span>
  ) : null;

  // one advisor's list, as they see it
  if (pa != null && (!needsPod || pod)) {
    const row = team.data?.rows.find((r) => r.person_id === pa);
    const own = pa === me.person_id;
    const name = own ? "Your" : row?.name ? `${row.name}'s` : "This advisor's";
    return (
      <CallListCard
        link={link}
        pa={pa}
        myPersonId={me.person_id}
        title={`${name} calls to make today`}
        readOnlyNote={
          own
            ? undefined
            : needsPod
              ? "Their whole list as they see it, every pod. Only the lead's owner can mark it as called."
              : "As they see it, in order. Only the lead's owner can mark it as called."
        }
        actions={
          <Link className="btn btn-sm" to={hrefWith(params, { pa: null })} onClick={() => link.dismiss()}>
            <Icon name="chevLeft" size={16} />
            <span>All advisors</span>
          </Link>
        }
      />
    );
  }

  let body;
  if (needsPod && !pod) {
    body = <EmptyState icon="users" title="Choose a pod" body="Pick a pod to see each advisor's calls for today." />;
  } else if (team.isPending) body = <LoadingBlock rows={6} label="Loading the team's calls" />;
  else if (!team.data) body = <CallListUnavailable onRetry={() => void team.refetch()} busy={team.isFetching} />;
  else if (!team.data.rows.length) body = <EmptyState icon="users" title="No advisors here yet" body="Advisors with leads appear here." />;
  else {
    body = (
      <TeamTable
        data={team.data}
        params={params}
        myPersonId={me.person_id}
        pod={pod}
        refresh={<RefreshButton onClick={() => void team.refetch()} busy={team.isFetching} />}
        failed={team.isError}
      />
    );
  }

  return (
    <CallsAnchor>
      <Card
        title="Today's calls by advisor"
        sub="Each advisor's list as they see it. Open a row to see that list."
        flush
        className="ctm"
        testId="calls-team"
        actions={podPicker}
      >
        {body}
      </Card>
    </CallsAnchor>
  );
}

function TeamTable({
  data,
  params,
  myPersonId,
  pod,
  refresh,
  failed,
}: {
  data: CallListTeam;
  params: URLSearchParams;
  myPersonId: number | null;
  /** leadership's chosen pod: the figures count only its leads */
  pod: string | null;
  refresh: ReactNode;
  failed: boolean;
}) {
  const href = (r: CallListTeamRow) => hrefWith(params, { pa: String(r.person_id) });
  const who = (r: CallListTeamRow) => r.name ?? `Advisor ${r.person_id}`;
  const columns: Column<CallListTeamRow>[] = [
    {
      id: "pa",
      header: "Advisor",
      className: "nw",
      cell: (r) => (
        <Link className="lk" to={href(r)}>
          {r.person_id === myPersonId ? `${who(r)} (you)` : who(r)}
        </Link>
      ),
    },
    { id: "to", header: pod ? "To call in pod" : "To call", num: true, cell: (r) => <NumLink n={r.to_call} label="" /> },
    { id: "over", header: "Overdue promises", num: true, cell: (r) => <NumLink n={r.overdue_promises} label="" /> },
    { id: "sig", header: "Buying signals", num: true, cell: (r) => <NumLink n={r.buying_signals} label="" /> },
    { id: "called", header: "Called today", num: true, cell: (r) => <NumLink n={r.called_today} label="" /> },
    {
      id: "top",
      header: "First on their list",
      className: "ctm-top",
      cell: (r) =>
        r.top ? reasonText(r.top.reason, r.top.facts, data.today, r.top.status_bucket, r.top.group) : <span className="muted">Nothing due today</span>,
    },
  ];
  return (
    <>
      <DataTable caption="Today's calls by advisor" columns={columns} rows={data.rows} getRowId={(r) => String(r.person_id)} rowHref={href} testId="calls-team-table" />
      <div className="tfoot">
        <p data-testid="calls-team-foot">
          {teamLine(data.totals, pod)}
          <StaleLine failed={failed} />
        </p>
        <div className="acts">{refresh}</div>
      </div>
    </>
  );
}
