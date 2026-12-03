/**
 * Recent calls (/calls, and /calls/:callId with the call panel open): api.recent_calls, newest
 * first, 50 a page with keyset "Load more". Each call shows its analysis state in the design's
 * words (11.5). The list re-reads every 30 seconds while any call in view is still waiting or being
 * analysed, and not while the browser tab is hidden. The panel reads api.call_card. Only calls
 * that connected (or ran long enough) are stored by the worker, so the copy says so.
 */
import { useMemo } from "react";
import { useInfiniteQuery, type InfiniteData } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import type { AppError } from "../../api/errors";
import { api } from "../../api/functions";
import type { Me, Paged, RecentCallRow } from "../../api/types";
import { Card } from "../../components/Card";
import { DataTable, type Column } from "../../components/DataTable";
import { PageHeader } from "../../components/PageHeader";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { StatusDot } from "../../components/StatusDot";
import { useCurrentUser } from "../../shell/MeContext";
import { LeadLink } from "../leads/cells";
import { CallPanel } from "./CallPanel";
import { POLL_MS, callHref, callStateText, isSettled, minutes, when } from "./callState";
import "../../styles/lists.css";

type Pages = InfiniteData<Paged<RecentCallRow>, string | null>;

/** Re-read while any call in view can still change by itself. */
export function pollInterval(data: Pages | undefined): number | false {
  return data?.pages.some((p) => p.rows.some((r) => !isSettled(r))) ? POLL_MS : false;
}

export function useRecentCalls() {
  return useInfiniteQuery<Paged<RecentCallRow>, AppError, Pages, readonly string[], string | null>({
    queryKey: ["recent_calls"],
    queryFn: ({ pageParam, signal }) => api.recent_calls({ p_cursor: pageParam }, { signal }),
    initialPageParam: null,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    refetchInterval: (query) => pollInterval(query.state.data),
    refetchIntervalInBackground: false,
  });
}

export function RecentCallsPage() {
  const me = useCurrentUser();
  const { callId } = useParams();
  const whose = me.role === "pa" ? "your leads" : me.role === "manager" ? "your team's leads" : "every lead";
  return (
    <div data-testid="calls-page">
      <PageHeader
        title="Recent calls"
        sub={`Calls that connected on ${whose}, newest first. Calls that did not connect are not listed.`}
        crumbs={callId ? [{ label: "Recent calls", to: "/calls" }, { label: "Call" }] : undefined}
      />
      <div className={callId ? "calls-grid open" : "calls-grid"}>
        <CallsCard me={me} />
        {callId ? <CallPanel key={callId} callId={callId} /> : null}
      </div>
    </div>
  );
}

export { RecentCallsPage as Component };

function CallsCard({ me }: { me: Me }) {
  const q = useRecentCalls();
  const rows = useMemo(() => q.data?.pages.flatMap((p) => p.rows) ?? [], [q.data]);
  const waiting = rows.filter((r) => !isSettled(r)).length;

  const columns = useMemo<Column<RecentCallRow>[]>(() => {
    const cols: Column<RecentCallRow>[] = [
      {
        id: "call",
        header: "Call",
        className: "nw",
        cell: (r) => (
          <>
            <Link className="lk" to={callHref(r.call_id)} aria-label={`Call ${r.call_no ?? ""} on lead ${r.lead_id}, ${when(r.started_at)}`.replace("  ", " ")}>
              {when(r.started_at)}
            </Link>
            {r.call_no != null ? <span className="cs">Call {r.call_no}</span> : null}
          </>
        ),
      },
      { id: "lead", header: "Lead", cell: (r) => <LeadLink id={r.lead_id} /> },
    ];
    if (me.role !== "pa") cols.push({ id: "pa", header: "PA", cell: (r) => r.pa_name ?? <span className="muted">Not matched</span> });
    cols.push(
      {
        id: "len",
        header: "Length",
        cell: (r) => (
          <>
            {minutes(r.duration_ms) || <span className="muted">Not recorded</span>}
            <span className="cs">{r.connected ? "Connected" : "Not connected"}</span>
          </>
        ),
      },
      {
        id: "state",
        header: "Analysis",
        cell: (r) => {
          const s = callStateText(r);
          return <StatusDot label={s.label} tone={s.tone} sub={s.detail} />;
        },
      },
      {
        id: "sum",
        header: "Summary",
        cell: (r) => (r.summary ? <span className="call-sum">{r.summary}</span> : <span className="muted">No summary yet</span>),
      },
    );
    return cols;
  }, [me.role]);

  let body;
  if (q.isPending) body = <LoadingBlock rows={6} label="Loading calls" />;
  else if (q.isError && !rows.length) body = <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />;
  else if (!rows.length) body = <EmptyState icon="phone" title="No connected calls yet" body="Calls that connected on your leads appear here after the next data refresh. Unanswered dials are not listed." />;
  else {
    body = (
      <>
        <DataTable
          caption="Recent calls"
          columns={columns}
          rows={rows}
          getRowId={(r) => r.call_id}
          rowHref={(r) => callHref(r.call_id)}
          testId="calls-table"
          footer={{
            shown: rows.length,
            hasMore: !!q.hasNextPage,
            loadingMore: q.isFetchingNextPage,
            onLoadMore: () => void q.fetchNextPage(),
            noun: rows.length === 1 ? "call" : "calls",
          }}
        />
        {q.isError ? (
          <div className="card-f">
            <ErrorBlock error={q.error} onRetry={() => void q.refetch()} title="The latest calls did not load" />
          </div>
        ) : null}
      </>
    );
  }

  return (
    <Card
      title="Calls"
      sub={
        waiting
          ? `${waiting} ${waiting === 1 ? "call is" : "calls are"} waiting or being analysed. This list updates every 30 seconds.`
          : "No call in view is waiting for analysis."
      }
      flush
      testId="calls-card"
      actions={
        q.data ? (
          <button type="button" className="btn btn-sm" onClick={() => void q.refetch()} disabled={q.isFetching}>
            {q.isFetching && !q.isFetchingNextPage ? "Updating" : "Update now"}
          </button>
        ) : null
      }
    >
      {body}
    </Card>
  );
}
