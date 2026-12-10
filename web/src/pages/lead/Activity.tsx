/**
 * The lead's activity: one dated table merging the call analysis with the lead's CRM activity
 * (PRODUCTION-NOTES "Activity tab"), newest first. Each entry says where it came from. The first
 * page arrives with api.open_lead; "Load more" fetches the next pages with api.lead_activity and its
 * keyset cursor. A refused cursor reloads the lead from the top. The server adds one entry per IST
 * day on which the lead was dialled (kind attempts_day: how many calls were dialled and connected,
 * from when to when, by which PAs); its sort time is never shown.
 *
 * The pages are held by `useActivityPages`, called by the lead page itself, so the pages already
 * loaded survive a switch to another tab and back without a new request.
 */
import { useState } from "react";
import { useInfiniteQuery, useQueryClient } from "@tanstack/react-query";
import type { AppError } from "../../api/errors";
import { api } from "../../api/functions";
import { usePersonaNames } from "../../api/queries";
import type { ActivityRow, OpenLead, Paged } from "../../api/types";
import { Icon, type IconName } from "../../components/Icon";
import { personaLabel } from "../../components/PersonaMark";
import { ErrorBlock } from "../../components/States";
import { fmt, shortDayOf, timeIst } from "../../lib/format";
import { ACTIVITY_KIND, ACTIVITY_SOURCE, dayEntryView } from "./logic";
import { StateWord } from "./parts/StateWord";

const KIND_ICON: Record<string, IconName> = {
  call_logged: "phone",
  task: "clip",
  email: "msg",
  status_change: "arrowR",
  owner_change: "users",
  attempts_day: "phone",
  persona_change: "contact",
};

export interface ActivityPages {
  rows: ActivityRow[];
  hasMore: boolean;
  loading: boolean;
  error: AppError | null;
  badCursor: boolean;
  loadMore: () => void;
  retry: () => void;
}

export function useActivityPages(data: OpenLead): ActivityPages {
  const qc = useQueryClient();
  const leadId = data.lead.lead_id;
  const first = data.activity;
  const [started, setStarted] = useState(false);

  const more = useInfiniteQuery<Paged<ActivityRow>, AppError, { pages: Paged<ActivityRow>[] }, readonly unknown[], string | null>({
    queryKey: ["lead_activity", leadId, first.next_cursor],
    queryFn: ({ pageParam, signal }) => api.lead_activity({ p_lead_id: leadId, p_cursor: pageParam }, { signal }),
    initialPageParam: first.next_cursor,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    enabled: started && first.next_cursor != null,
  });

  const rows = [...first.rows, ...(more.data?.pages.flatMap((p) => p.rows) ?? [])];
  const hasMore = started ? more.hasNextPage || (more.isPending && first.next_cursor != null) : first.next_cursor != null;
  const badCursor = more.error?.kind === "invalid_input" && more.error.code === "invalid_cursor";
  return {
    rows,
    hasMore,
    loading: started && (more.isFetching || more.isPending) && !more.isError,
    error: more.isError ? more.error : null,
    badCursor,
    loadMore: () => {
      if (!started) setStarted(true);
      else void more.fetchNextPage();
    },
    retry: () => {
      if (badCursor) {
        setStarted(false);
        void qc.invalidateQueries({ queryKey: ["open_lead", leadId] });
      } else void more.refetch();
    },
  };
}

/** "The CRM", "Call analysis", "Persona Hub": the source without its "From". */
function sourceWords(source: ActivityRow["source"]): string {
  const w = (ACTIVITY_SOURCE[source] ?? source).replace(/^From /, "");
  return w.charAt(0).toUpperCase() + w.slice(1);
}

export function LeadActivity({ pages }: { pages: ActivityPages }) {
  const { rows, hasMore, loading, error, badCursor } = pages;
  if (!rows.length && !hasMore) return <p className="muted lx-pad">No activity on this lead yet</p>;
  return (
    <div data-testid="lead-activity">
      <div className="lt-w">
        <table className="dt lt lt-act">
          <caption className="vh">What happened on this lead, newest first. Times are IST.</caption>
          <thead>
            <tr>
              <th scope="col">Date</th>
              <th scope="col">Time (IST)</th>
              <th scope="col">What happened</th>
              <th scope="col">Who</th>
              <th scope="col">Source</th>
              <th scope="col">Detail</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <ActivityEntry key={`${r.source}:${r.source_id}`} row={r} />
            ))}
          </tbody>
        </table>
      </div>
      {error ? (
        <div className="lx-pad">
          <ErrorBlock error={error} title={badCursor ? "The list changed" : undefined} onRetry={pages.retry} />
        </div>
      ) : null}
      <div className="lx-foot">
        {hasMore && !error ? (
          <button type="button" className="btn btn-sm" onClick={pages.loadMore} disabled={loading} aria-busy={loading}>
            {loading ? "Loading" : "Load more"}
          </button>
        ) : null}
        <p className="sm muted" data-testid="activity-count">
          Showing {fmt(rows.length)} entries, newest first
        </p>
      </div>
    </div>
  );
}

function str(v: unknown): string | null {
  return typeof v === "string" && v ? v : null;
}

function ActivityEntry({ row }: { row: ActivityRow }) {
  const { names } = usePersonaNames();
  const day = row.kind === "attempts_day" ? dayEntryView(row.detail) : null;
  const source = sourceWords(row.source);
  if (day) {
    // "2 Dec, 09:41 to 17:45": the day in its own column, the times in theirs
    const cut = day.meta.indexOf(", ");
    return (
      <tr data-testid="activity-row" data-source={row.source} data-id={row.source_id} data-kind="day">
        <td className="w1 lt-date" data-l="Date">
          {cut > 0 ? day.meta.slice(0, cut) : day.meta}
        </td>
        <td className="w1 lt-time" data-l="Time (IST)">
          {cut > 0 ? day.meta.slice(cut + 2) : ""}
        </td>
        <th scope="row" data-l="What happened">
          <span className="act-w">
            <Icon name="phone" size={16} />
            <b>{day.title}</b>
          </span>
        </th>
        <td data-l="Who" data-testid="day-pa">
          {day.pa}
        </td>
        <td className="w1" data-l="Source">
          <span className="tg tg-plain">{source}</span>
        </td>
        <td data-l="Detail" />
      </tr>
    );
  }
  const kindLabel = ACTIVITY_KIND[row.kind] ?? row.kind;
  let title = row.title ?? kindLabel;
  if (row.kind === "persona_change" && row.detail) {
    const from = str(row.detail.from);
    const to = str(row.detail.to);
    const n = typeof row.detail.call_no === "number" ? row.detail.call_no : null;
    if (to) title = `Persona changed ${from ? `from ${personaLabel(from, names)} ` : ""}to ${personaLabel(to, names)}${n != null ? ` after call ${n}` : ""}`;
  }
  const connected = row.kind === "call_logged" && row.detail && typeof row.detail.connected === "boolean" ? row.detail.connected : null;
  const showKind = !!row.title && row.title !== kindLabel && row.kind !== "persona_change";
  return (
    <tr data-testid="activity-row" data-source={row.source} data-id={row.source_id} className={row.kind === "persona_change" ? "act-pc" : undefined}>
      <td className="w1 lt-date" data-l="Date">
        {shortDayOf(row.occurred_at)}
      </td>
      <td className="w1 lt-time" data-l="Time (IST)">
        {timeIst(row.occurred_at)}
      </td>
      <th scope="row" data-l="What happened">
        <span className="act-w">
          <Icon name={KIND_ICON[row.kind] ?? "info"} size={16} />
          <b>{title}</b>
        </span>
      </th>
      <td data-l="Who">{row.actor_name ?? ""}</td>
      <td className="w1" data-l="Source">
        <span className="tg tg-plain">{source}</span>
      </td>
      <td data-l="Detail">
        {connected != null ? <StateWord label={connected ? "Connected" : "Not connected"} tone={connected ? "ok" : "neu"} /> : showKind ? kindLabel : ""}
      </td>
    </tr>
  );
}
