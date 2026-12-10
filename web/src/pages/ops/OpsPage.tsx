/**
 * Ops (/ops, admins only) on api.admin_ops_status: data age per lane, the model pause and its
 * health record, the analysis queue by state and priority, the last 7 days' throughput and
 * timing, failed jobs, transcript and call states, the database size against the hosted plan's
 * limit (the worker's last measurement), the model's weekly limit floor (the worker's newest
 * reading), where teams come from with their warnings (api.admin_teams; changes are made in Admin,
 * Teams and pods), and the latest sync runs. "Resume queue" (api.admin_resume_queue, design 7.9) asks
 * inside the page first; it clears the usage-limit pause only, never the weekly limit floor. The status re-reads every
 * 60 seconds while the tab is visible.
 */
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import type { AppError } from "../../api/errors";
import { api } from "../../api/functions";
import type { AdminTeams, Json, OpsStatus } from "../../api/types";
import { Card } from "../../components/Card";
import { DataTable, type Column } from "../../components/DataTable";
import { PageHeader } from "../../components/PageHeader";
import { RequireArea } from "../RequireArea";
import { Stat, StatBand, StatBandLoading } from "../../components/StatBand";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { StatusDot } from "../../components/StatusDot";
import { fmt, longDay, pct } from "../../lib/format";
import type { Tone } from "../../lib/labels";
import { ANALYSIS_STATE } from "../lead/logic";
import { StatusArea, useConfirmedWrite, when } from "../admin/common";
import { mappingLine, opsWarnings, sourceLine } from "../admin/teams";
import { dbSize, dbSizeTone, dbSizeWord, mb } from "./dbSize";
import { isWatermark, modelLimit, modelLimitLine, modelLimitStopped } from "./modelLimit";
import "../admin/admin.css";

export const OPS_REFRESH_MS = 60_000;

const LANE_LABEL: Record<string, string> = { facts: "Status and calls", analysis: "Call analysis", housekeeping: "Housekeeping" };

export function age(minutes: number | null | undefined): string {
  if (minutes == null) return "Never";
  if (minutes < 1) return "Just now";
  if (minutes < 60) return `${Math.round(minutes)} min ago`;
  const h = minutes / 60;
  if (h < 48) return `${Math.round(h)} h ago`;
  return `${Math.round(h / 24)} days ago`;
}

function runTone(status: string | null | undefined): Tone {
  if (!status) return "neu";
  if (status === "ok" || status === "succeeded" || status === "success") return "ok";
  if (status === "running") return "neu";
  if (status === "partial" || status === "skipped") return "warn";
  return "bad";
}

function statusWord(status: string | null | undefined): string {
  if (!status) return "No run yet";
  if (status === "ok") return "Succeeded";
  return status.charAt(0).toUpperCase() + status.slice(1).replace(/_/g, " ");
}

function jsonText(v: Json | null | undefined): string {
  if (v == null) return "";
  if (typeof v === "string") return v;
  if (typeof v === "object" && !Array.isArray(v)) {
    return Object.entries(v)
      .map(([k, x]) => `${k}: ${typeof x === "string" ? x : JSON.stringify(x)}`)
      .join(", ");
  }
  return JSON.stringify(v);
}

function minutes(n: number | null | undefined): string {
  return n == null ? "None" : `${n < 10 ? n.toFixed(1) : Math.round(n)} min`;
}

export function OpsPage() {
  const q = useQuery<OpsStatus, AppError>({
    queryKey: ["admin_ops_status"],
    queryFn: ({ signal }) => api.admin_ops_status({ signal }),
    refetchInterval: OPS_REFRESH_MS,
    refetchIntervalInBackground: false,
    staleTime: 30_000,
  });
  const d = q.data;
  return (
    <div data-testid="ops-page">
      <PageHeader
        title="Ops"
        sub={d ? `Data loads, the analysis queue and the model. Read at ${when(d.server_time)}, again every minute while this tab is open` : "Data loads, the analysis queue and the model"}
        actions={
          <button type="button" className="btn btn-sm" onClick={() => void q.refetch()} disabled={q.isFetching} aria-busy={q.isFetching}>
            {q.isFetching ? "Reading" : "Read again"}
          </button>
        }
      />
      {q.isPending ? (
        <>
          <StatBandLoading />
          <div className="card">
            <LoadingBlock rows={6} label="Loading the Ops status" />
          </div>
        </>
      ) : q.isError && !d ? (
        <div className="card">
          <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />
        </div>
      ) : d ? (
        <OpsBody d={d} stale={q.isError ? q.error : null} />
      ) : null}
    </div>
  );
}

/** The route's page: admins only (a clear page for everyone else). */
export function Component() {
  return (
    <RequireArea area="ops">
      <OpsPage />
    </RequireArea>
  );
}

function OpsBody({ d, stale }: { d: OpsStatus; stale: AppError | null }) {
  const facts = d.lanes.find((l) => l.lane === "facts");
  const analysis = d.lanes.find((l) => l.lane === "analysis");
  const waiting = (d.queue.by_state.queued ?? 0) + (d.queue.by_state.delayed ?? 0);
  return (
    <>
      {stale ? (
        <div className="card band-err">
          <ErrorBlock error={stale} title="The latest read failed. The figures below are from the read before" />
        </div>
      ) : null}
      <StatBand label="Ops in figures">
        <Stat label="Status and calls" value={age(facts?.age_minutes)} sub={facts?.running ? "Loading now" : statusWord(facts?.last_status)} testId="ops-facts" />
        <Stat label="Call analysis" value={age(analysis?.age_minutes)} sub={analysis?.running ? "Running now" : statusWord(analysis?.last_status)} testId="ops-analysis" />
        <Stat label="Waiting in the queue" value={waiting} sub={`${fmt(d.queue.waiting_over_2h)} over 2 hours`} testId="ops-waiting" />
        <Stat label="Failed in the last 24 hours" value={d.queue.failed_last_24h} sub={`${fmt(d.queue.done_last_24h)} done`} testId="ops-failed" />
      </StatBand>
      <div className="stack">
        <ModelCard d={d} />
        <DatabaseCard d={d} />
        <TeamsCard />
        <div className="ops-grid">
          <LanesCard d={d} />
          <QueueCard d={d} />
        </div>
        <DailyCard d={d} />
        <FailedCard d={d} />
        <div className="ops-grid">
          <TranscriptsCard d={d} />
          <CallsCard d={d} />
        </div>
        <RunsCard d={d} />
        <SyncStateCard d={d} />
      </div>
    </>
  );
}

function ModelCard({ d }: { d: OpsStatus }) {
  const w = useConfirmedWrite<null, { released: number }>({
    run: () => api.admin_resume_queue(),
    invalidate: [["admin_ops_status"], ["data_freshness"]],
    success: (r) => `Queue resumed. ${fmt(r.released)} delayed ${r.released === 1 ? "job is" : "jobs are"} back in the queue.`,
  });
  const delayed = d.queue.by_state.delayed ?? 0;
  const pausedText = d.model.paused ? (d.model.paused_until ? `Paused until ${when(d.model.paused_until)}` : "Paused, with no end time") : "Running";
  const h = d.model.health;
  const limit = modelLimit(d);
  return (
    <Card title="Model" sub="The analysis model's pause and its last health check" testId="ops-model">
      <div className="ops-model">
        <dl className="kv ops-kv">
          <div>
            <dt>State</dt>
            <dd data-testid="ops-model-state">
              <StatusDot label={pausedText} tone={d.model.paused ? "warn" : "ok"} />
            </dd>
          </div>
          <div>
            <dt>Delayed jobs</dt>
            <dd className="num">{fmt(delayed)}</dd>
          </div>
          {limit ? (
            <div>
              <dt>Weekly limit</dt>
              <dd data-testid="ops-model-limit">
                <StatusDot
                  label={modelLimitLine(limit, d.server_time, when)}
                  tone={modelLimitStopped(limit, d.server_time) ? "warn" : "ok"}
                  sub={limit.readAt ? `Read ${when(limit.readAt)}. The floor changes only with the worker setting HUB_MODEL_WEEKLY_MIN_LEFT_PCT` : undefined}
                />
              </dd>
            </div>
          ) : null}
          <div>
            <dt>Last healthy</dt>
            <dd>{h?.last_ok_at ? when(h.last_ok_at) : <span className="muted">No health check yet</span>}</dd>
          </div>
          {h ? (
            <div>
              <dt>Health record</dt>
              <dd>
                <span className="brk">{jsonText(h.detail) || <span className="muted">No detail</span>}</span>
                <span className="cs">Updated {when(h.updated_at)}</span>
              </dd>
            </div>
          ) : null}
        </dl>
        <div className="acts">
          <button
            type="button"
            className="btn btn-p"
            disabled={w.paused || !!w.asking}
            onClick={() =>
              w.ask(null, "Resume the queue now?", "Resume queue", {
                detail: `This clears the model pause and puts ${fmt(delayed)} delayed ${delayed === 1 ? "job" : "jobs"} back in the queue. It does not lift the weekly limit floor.`,
              })
            }
          >
            Resume queue
          </button>
        </div>
      </div>
      <StatusArea w={w} />
    </Card>
  );
}

function DatabaseCard({ d }: { d: OpsStatus }) {
  const s = dbSize(d);
  const sub = "Measured at the end of each facts run. At the limit the hosted plan turns the database read-only and the app stops";
  return (
    <Card title="Database size" sub={sub} testId="ops-db-size">
      {!s ? (
        <p className="muted">Not measured yet: the first facts run measures it (or the watch is off, size limit 0)</p>
      ) : (
        <dl className="kv ops-kv">
          <div>
            <dt>Size</dt>
            <dd data-testid="ops-db-size-value">
              {s.error ? (
                <StatusDot label="The last measurement failed" tone="warn" sub={s.error} />
              ) : (
                <StatusDot
                  label={s.sizeMb != null && s.limitMb != null ? `${mb(s.sizeMb)} of ${fmt(s.limitMb)} MB${s.pct != null ? ` (${s.pct.toFixed(1)}%)` : ""}` : "Not known"}
                  tone={dbSizeTone(s.level)}
                  sub={dbSizeWord(s)}
                />
              )}
            </dd>
          </div>
          {s.warnPct != null && s.critPct != null ? (
            <div>
              <dt>Alerts at</dt>
              <dd>
                {fmt(s.warnPct)}% and {fmt(s.critPct)}% of the limit
              </dd>
            </div>
          ) : null}
          <div>
            <dt>Measured</dt>
            <dd>{when(s.measuredAt ?? s.updatedAt)}</dd>
          </div>
          {s.largest.length ? (
            <div>
              <dt>Largest tables</dt>
              <dd>
                <ul className="plist" aria-label="The five largest tables, with their indexes">
                  {s.largest.map((t) => (
                    <li key={t.table}>
                      <span className="mono brk">{t.table}</span>
                      <span className="num">{mb(t.mb)}</span>
                    </li>
                  ))}
                </ul>
              </dd>
            </div>
          ) : null}
        </dl>
      )}
    </Card>
  );
}

/** Where teams come from, and only the warnings above 0. Read-only: Admin, Teams and pods changes them. */
function TeamsCard() {
  const q = useQuery<AdminTeams, AppError>({
    queryKey: ["admin_teams"],
    queryFn: ({ signal }) => api.admin_teams({ signal }),
    staleTime: 30_000,
  });
  const warnings = q.data ? opsWarnings(q.data) : [];
  return (
    <Card title="Teams" sub="Who manages which leads" testId="ops-teams">
      {q.isPending ? (
        <LoadingBlock rows={2} />
      ) : q.isError ? (
        <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />
      ) : (
        <>
          <p>{sourceLine(q.data)}</p>
          <p className="sm muted mt4">{mappingLine(q.data, when)}</p>
          {warnings.length ? (
            <ul className="plist mt8" aria-label="Teams warnings" data-testid="ops-teams-warnings">
              {warnings.map((w) => (
                <li key={w.text}>
                  <StatusDot label={w.text} tone={w.danger ? "bad" : "warn"} />
                </li>
              ))}
            </ul>
          ) : null}
          <p className="mt8">
            <Link className="lk" to="/admin?tab=teams">
              Open Teams and pods
            </Link>
          </p>
        </>
      )}
    </Card>
  );
}

function LanesCard({ d }: { d: OpsStatus }) {
  const cols: Column<OpsStatus["lanes"][number]>[] = [
    { id: "lane", header: "Lane", cell: (r) => LANE_LABEL[r.lane] ?? r.lane },
    {
      id: "ok",
      header: "Last good load",
      cell: (r) => (
        <>
          {age(r.age_minutes)}
          {r.last_ok_at ? <span className="cs">{when(r.last_ok_at)}</span> : null}
        </>
      ),
    },
    {
      id: "last",
      header: "Last run",
      cell: (r) => (
        <StatusDot
          label={r.running ? "Running" : statusWord(r.last_status)}
          tone={r.running ? "neu" : runTone(r.last_status)}
          sub={r.last_started_at ? `Started ${when(r.last_started_at)}` : null}
        />
      ),
    },
  ];
  return (
    <Card title="Data age" sub="Each lane's last good load" flush testId="ops-lanes">
      {d.lanes.length ? <DataTable caption="Data age by lane" columns={cols} rows={d.lanes} getRowId={(r) => r.lane} /> : <EmptyState title="No lane has run yet" />}
    </Card>
  );
}

function QueueCard({ d }: { d: OpsStatus }) {
  const states = ["queued", "running", "delayed", "done", "failed", "skipped"] as const;
  const words: Record<(typeof states)[number], string> = {
    queued: "Queued",
    running: "Running",
    delayed: "Delayed, model paused",
    done: "Done",
    failed: "Failed",
    skipped: "Skipped",
  };
  return (
    <Card title="Analysis queue" sub={d.queue.oldest_waiting_at ? `Oldest waiting since ${when(d.queue.oldest_waiting_at)}` : "Nothing waiting"} testId="ops-queue">
      <ul className="plist" aria-label="Jobs by state">
        {states.map((s) => (
          <li key={s}>
            <span>{words[s]}</span>
            <span className="num" data-testid={`ops-q-${s}`}>
              {fmt(d.queue.by_state[s] ?? 0)}
            </span>
          </li>
        ))}
      </ul>
      <h3 className="mt16 mb8">Waiting by priority</h3>
      <ul className="plist" aria-label="Waiting jobs by priority">
        {(["1", "2", "3"] as const).map((p) => (
          <li key={p}>
            <span>Priority {p}</span>
            <span className="num">{fmt(d.queue.by_priority_waiting[p] ?? 0)}</span>
          </li>
        ))}
      </ul>
    </Card>
  );
}

function DailyCard({ d }: { d: OpsStatus }) {
  const cols: Column<OpsStatus["daily"][number]>[] = [
    { id: "day", header: "Day", cell: (r) => longDay(r.day) },
    { id: "n", header: "Calls analysed", num: true, cell: (r) => <span className="num">{fmt(r.analysed)}</span> },
    { id: "med", header: "Median time", num: true, cell: (r) => <span className="num">{minutes(r.median_minutes)}</span> },
    { id: "p90", header: "9 in 10 within", num: true, cell: (r) => <span className="num">{minutes(r.p90_minutes)}</span> },
    { id: "qp", header: "Quotes passing checks", num: true, cell: (r) => <span className="num">{r.quote_pass_rate == null ? "None" : pct(r.quote_pass_rate, 1)}</span> },
  ];
  return (
    <Card title="Last 7 days" sub="Calls analysed and time from transcript seen to analysis done, by IST day" flush testId="ops-daily">
      {d.daily.length ? <DataTable caption="The last 7 days" columns={cols} rows={d.daily} getRowId={(r) => r.day} /> : <EmptyState title="Nothing analysed in the last 7 days" />}
    </Card>
  );
}

function FailedCard({ d }: { d: OpsStatus }) {
  const cols: Column<OpsStatus["failed_jobs"][number]>[] = [
    {
      id: "call",
      header: "Call",
      cell: (r) => (
        <>
          <span className="mono brk">{r.call_id}</span>
          {r.transcript_id ? <span className="cs brk">Transcript {r.transcript_id}</span> : null}
        </>
      ),
    },
    {
      id: "lead",
      header: "Lead",
      cell: (r) =>
        r.lead_id ? (
          <Link className="lk mono nowrap" to={`/leads/${encodeURIComponent(r.lead_id)}`}>
            {r.lead_id}
          </Link>
        ) : (
          <span className="muted">None</span>
        ),
    },
    { id: "att", header: "Attempts", num: true, cell: (r) => <span className="num">{fmt(r.attempts)}</span> },
    { id: "err", header: "Last error", cell: (r) => <span className="brk ops-err">{r.last_error ?? <span className="muted">None</span>}</span> },
    { id: "at", header: "Failed", cell: (r) => when(r.finished_at ?? r.created_at) },
  ];
  return (
    <Card title="Failed jobs" sub="The latest 20" flush testId="ops-failed-jobs">
      {d.failed_jobs.length ? (
        <DataTable caption="Failed jobs" columns={cols} rows={d.failed_jobs} getRowId={(r) => `${r.call_id}:${r.created_at}`} />
      ) : (
        <EmptyState icon="checkc" title="No failed jobs" />
      )}
    </Card>
  );
}

function TranscriptsCard({ d }: { d: OpsStatus }) {
  const states = Object.entries(d.transcripts.by_state).sort((a, b) => b[1] - a[1]);
  return (
    <Card title="Transcripts" sub={`${fmt(d.transcripts.seen_last_24h)} seen in the last 24 hours`} testId="ops-transcripts">
      {states.length ? (
        <ul className="plist" aria-label="Transcripts by state">
          {states.map(([s, n]) => (
            <li key={s}>
              <span>{statusWord(s)}</span>
              <span className="num">{fmt(n)}</span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="muted">No transcripts yet</p>
      )}
      {d.transcripts.closed_last_24h.length ? (
        <>
          <h3 className="mt16 mb8">Closed in the last 24 hours</h3>
          <ul className="plist" aria-label="Transcripts closed in the last 24 hours, by reason">
            {d.transcripts.closed_last_24h.map((r) => (
              <li key={r.reason ?? "none"}>
                <span>{r.reason ? statusWord(r.reason) : "No reason"}</span>
                <span className="num">{fmt(r.n)}</span>
              </li>
            ))}
          </ul>
        </>
      ) : null}
    </Card>
  );
}

function CallsCard({ d }: { d: OpsStatus }) {
  const rows = Object.entries(d.calls).sort((a, b) => b[1] - a[1]);
  return (
    <Card title="Calls by analysis state" sub="Every call stored: calls that connected. Unanswered dials are not stored" testId="ops-calls">
      {rows.length ? (
        <ul className="plist" aria-label="Calls by analysis state">
          {rows.map(([s, n]) => (
            <li key={s}>
              <span>
                {ANALYSIS_STATE[s as keyof typeof ANALYSIS_STATE]?.label ?? statusWord(s)}
              </span>
              <span className="num">{fmt(n)}</span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="muted">No calls yet</p>
      )}
    </Card>
  );
}

function RunsCard({ d }: { d: OpsStatus }) {
  const cols: Column<OpsStatus["runs"][number]>[] = [
    { id: "lane", header: "Lane", cell: (r) => LANE_LABEL[r.lane] ?? r.lane },
    {
      id: "start",
      header: "Started",
      cell: (r) => (
        <>
          <span className="nowrap">{when(r.started_at)}</span>
          <span className="cs">{r.finished_at ? `${fmt(Math.round(r.duration_s))} s` : "Not finished"}</span>
        </>
      ),
    },
    { id: "st", header: "Result", cell: (r) => <StatusDot label={statusWord(r.status)} tone={runTone(r.status)} /> },
    { id: "rows", header: "Rows", cell: (r) => <span className="brk sm">{jsonText(r.rows) || <span className="muted">None</span>}</span> },
    { id: "err", header: "Error", cell: (r) => <span className="brk sm ops-err">{r.error ?? <span className="muted">None</span>}</span> },
  ];
  return (
    <Card title="Recent sync runs" sub="The latest 30" flush testId="ops-runs">
      {d.runs.length ? <DataTable caption="Recent sync runs" columns={cols} rows={d.runs} getRowId={(r) => String(r.run_id)} /> : <EmptyState title="No runs yet" />}
    </Card>
  );
}

function SyncStateCard({ d }: { d: OpsStatus }) {
  // rows that hold kept state (the size measurement, the facts schedule, the BigQuery day, the
  // model's weekly limit) are not watermarks; the size and the limit have their own places
  const rows = d.sync_state.filter(isWatermark);
  const cols: Column<OpsStatus["sync_state"][number]>[] = [
    { id: "src", header: "Source", cell: (r) => <span className="brk">{`${LANE_LABEL[r.lane] ?? r.lane}, ${r.source}`}</span> },
    { id: "wm", header: "Read up to", cell: (r) => <span className="mono brk">{r.watermark ?? "Not yet"}</span> },
    { id: "upd", header: "Updated", cell: (r) => age(r.age_minutes) },
  ];
  return (
    <Card title="Watermarks" sub="How far each source has been read" flush testId="ops-sync">
      {rows.length ? (
        <DataTable caption="Watermarks" columns={cols} rows={rows} getRowId={(r) => `${r.lane}:${r.source}`} />
      ) : (
        <EmptyState title="No watermarks yet" />
      )}
    </Card>
  );
}
