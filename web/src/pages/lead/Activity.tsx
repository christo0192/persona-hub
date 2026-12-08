/**
 * The Activity tab: one timeline merging the call analysis with the lead's CRM activity
 * (PRODUCTION-NOTES "Activity tab"), newest first. Each entry says where it came from. The
 * first page arrives with api.open_lead; "Load more" fetches the next pages with
 * api.lead_activity and its keyset cursor. A refused cursor reloads the lead from the top.
 * The server adds one entry per IST day on which the lead was dialled (kind attempts_day: how many
 * calls were dialled and connected, from when to when, by which PAs); its sort time is never shown.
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

const KIND_ICON: Record<string, IconName> = {
  call_logged: "phone",
  task: "clip",
  email: "msg",
  status_change: "arrowR",
  owner_change: "users",
  attempts_day: "phone",
  persona_change: "contact",
};

export function LeadActivity({ data }: { data: OpenLead }) {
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
  const loading = started && (more.isFetching || more.isPending) && !more.isError;
  const badCursor = more.error?.kind === "invalid_input" && more.error.code === "invalid_cursor";

  const loadMore = () => {
    if (!started) setStarted(true);
    else void more.fetchNextPage();
  };

  if (!rows.length) return <p className="muted">No activity on this lead yet</p>;

  return (
    <div data-testid="lead-activity">
      <ol className="tl act">
        {rows.map((r) => (
          <ActivityEntry key={`${r.source}:${r.source_id}`} row={r} />
        ))}
      </ol>
      {more.isError ? (
        badCursor ? (
          <div className="mt16">
            <ErrorBlock
              error={more.error}
              title="The list changed"
              onRetry={() => {
                setStarted(false);
                void qc.invalidateQueries({ queryKey: ["open_lead", leadId] });
              }}
            />
          </div>
        ) : (
          <div className="mt16">
            <ErrorBlock error={more.error} onRetry={() => void more.refetch()} />
          </div>
        )
      ) : null}
      <div className="tfoot act-f">
        <p data-testid="activity-count">Showing {fmt(rows.length)} entries</p>
        {hasMore && !more.isError ? (
          <button type="button" className="btn btn-sm" onClick={loadMore} disabled={loading} aria-busy={loading}>
            {loading ? "Loading" : "Load more"}
          </button>
        ) : null}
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
  if (day) {
    return (
      <li data-testid="activity-row" data-source={row.source} data-id={row.source_id} data-kind="day">
        <span className="tl-i">
          <Icon name="phone" size={16} />
        </span>
        <div>
          <div className="tl-h">
            <b>{day.title}</b>
            <span className="tl-m">{day.meta}</span>
          </div>
          <p className="act-s">
            <span className="act-src">{ACTIVITY_SOURCE[row.source] ?? row.source}</span>
            <span data-testid="day-pa">{day.pa}</span>
          </p>
        </div>
      </li>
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
  const meta = [`${shortDayOf(row.occurred_at)}, ${timeIst(row.occurred_at)}`, row.actor_name].filter(Boolean).join(", ");
  return (
    <li data-testid="activity-row" data-source={row.source} data-id={row.source_id}>
      <span className={`tl-i${row.kind === "persona_change" ? " pr" : ""}`}>
        <Icon name={KIND_ICON[row.kind] ?? "info"} size={16} />
      </span>
      <div>
        <div className="tl-h">
          <b>{title}</b>
          <span className="tl-m">{meta}</span>
        </div>
        <p className="act-s">
          <span className="act-src">{ACTIVITY_SOURCE[row.source] ?? row.source}</span>
          {row.title && row.title !== kindLabel && row.kind !== "persona_change" ? <span>{kindLabel}</span> : null}
          {connected != null ? <span>{connected ? "Connected" : "Not connected"}</span> : null}
        </p>
      </div>
    </li>
  );
}
