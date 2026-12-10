/**
 * Today's call list on Home (design S24): in the place of the old "Calls to make today" card, one
 * line per lead in five plain groups, the first 12 with "Show N more". A row opens the pre-call
 * brief in the side column, where "My persona mix" and "Top objections" sit, so the list stays in
 * view; below 1440 layout px the brief sits above the list, as on Recent calls.
 *
 *   <CallWorkspace side={<>the two side cards</>}>
 *     {(link) => <CallListCard link={link} pa={null} canMark />}
 *   </CallWorkspace>
 *
 * CallWorkspace owns which brief is open, the "Called" tick, and where focus returns. Everything
 * shown is plain text from the API (React escapes it); nothing about a lead is logged.
 */
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useCallList, useMarkCalled } from "../../api/callList";
import { toAppError, type AppError } from "../../api/errors";
import { usePersonaNames } from "../../api/queries";
import type { CallList, CallListGroup, CallListRow } from "../../api/types";
import { Card } from "../../components/Card";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { GROUP_LABEL, GROUP_ORDER, reasonText } from "../../lib/callReasons";
import { fmt, istDate, shortDayOf, timeIst } from "../../lib/format";
import { useWritesPaused } from "../../state/writeGate";
import { PersonaCell } from "../leads/cells";
import { BriefPanel } from "./BriefPanel";
import "./callList.css";

// ---------------------------------------------------------------------------
// The workspace: the list's column and the side column
// ---------------------------------------------------------------------------

/** What the list on screen tells the workspace: its rows in order, and whether ticks are allowed. */
export interface ListInfo {
  ids: string[];
  rows: CallListRow[];
  canMark: boolean;
  /** the list's key: null for the caller's own list */
  pa: number | null;
}

/** Handed to the list card: open a brief, tick a lead, and register row buttons for focus. */
export interface BriefLink {
  openId: string | null;
  open: (leadId: string) => void;
  close: () => void;
  /** close without moving focus (the list itself is about to change) */
  dismiss: () => void;
  report: (info: ListInfo) => void;
  rowRef: (leadId: string) => (el: HTMLButtonElement | null) => void;
  mark: (leadId: string) => void;
  undo: () => void;
  /** the last lead ticked from this view (for "Undo"), and a failed tick */
  lastMarked: string | null;
  markError: { leadId: string; error: AppError } | null;
  marking: boolean;
}

const EMPTY_INFO: ListInfo = { ids: [], rows: [], canMark: false, pa: null };

export function CallWorkspace({
  children,
  after,
  side,
  testId,
}: {
  children: (link: BriefLink) => ReactNode;
  /** more cards under the list (the manager's "PAs on the team") */
  after?: ReactNode;
  /** the side column while no brief is open; null keeps the list full width */
  side: ReactNode | null;
  testId?: string;
}) {
  const [openId, setOpenId] = useState<string | null>(null);
  const [info, setInfo] = useState<ListInfo>(EMPTY_INFO);
  const [lastMarked, setLastMarked] = useState<string | null>(null);
  const [markError, setMarkError] = useState<{ leadId: string; error: AppError } | null>(null);
  const rows = useRef(new Map<string, HTMLButtonElement>());
  const rowRefs = useRef(new Map<string, (el: HTMLButtonElement | null) => void>());
  const markM = useMarkCalled(info.pa);

  const rowRef = useCallback((leadId: string) => {
    let fn = rowRefs.current.get(leadId);
    if (!fn) {
      fn = (el) => {
        if (el) rows.current.set(leadId, el);
        else rows.current.delete(leadId);
      };
      rowRefs.current.set(leadId, fn);
    }
    return fn;
  }, []);

  const focusRow = useCallback((leadId: string | null, fallbackIds: string[]) => {
    const el = (leadId && rows.current.get(leadId)) || fallbackIds.map((id) => rows.current.get(id)).find(Boolean);
    el?.focus();
  }, []);

  const close = useCallback(() => {
    const id = openId;
    setOpenId(null);
    focusRow(id, info.ids);
  }, [openId, info.ids, focusRow]);

  const report = useCallback((next: ListInfo) => {
    setInfo((prev) =>
      prev.pa === next.pa && prev.canMark === next.canMark && prev.rows === next.rows && prev.ids.join() === next.ids.join() ? prev : next,
    );
  }, []);

  const mark = useCallback(
    (leadId: string) => {
      setMarkError(null);
      setLastMarked(leadId);
      markM.mutate(
        { leadId, done: true },
        {
          onError: (error) => {
            setLastMarked(null);
            setMarkError({ leadId, error: toAppError(error) });
          },
        },
      );
    },
    [markM],
  );

  const undo = useCallback(() => {
    if (!lastMarked) return;
    const leadId = lastMarked;
    setLastMarked(null);
    setMarkError(null);
    markM.mutate({ leadId, done: false }, { onError: (error) => setMarkError({ leadId, error: toAppError(error) }) });
  }, [lastMarked, markM]);

  // a brief whose lead is no longer on the list (another view, or ticked elsewhere) stays open
  // until closed; "Next lead" then continues from the top of the list
  const idx = openId ? info.ids.indexOf(openId) : -1;
  const nextId = openId ? (idx >= 0 ? (info.ids[idx + 1] ?? null) : (info.ids[0] ?? null)) : null;
  const openRow = openId ? (info.rows.find((r) => r.lead_id === openId) ?? null) : null;

  const link: BriefLink = {
    openId,
    open: setOpenId,
    close,
    dismiss: () => setOpenId(null),
    report,
    rowRef,
    mark,
    undo,
    lastMarked,
    markError,
    marking: markM.isPending,
  };

  const onBriefCalled = () => {
    if (!openId) return;
    const after = nextId;
    mark(openId);
    setOpenId(after);
    if (!after) focusRow(null, info.ids.filter((id) => id !== openId));
  };

  const cls = openId ? "grid-home bf-open" : side ? "grid-home" : "stack";
  return (
    <div className={cls} data-testid={testId}>
      <div className="stack">
        {children(link)}
        {after}
      </div>
      {openId ? (
        <div className="side">
          <BriefPanel
            leadId={openId}
            row={openRow}
            hasNext={!!nextId && nextId !== openId}
            onNext={() => nextId && setOpenId(nextId)}
            onClose={close}
            canMark={info.canMark}
            onCalled={onBriefCalled}
          />
        </div>
      ) : side ? (
        <div className="side">{side}</div>
      ) : null}
    </div>
  );
}

// ---------------------------------------------------------------------------
// The list card
// ---------------------------------------------------------------------------

/** "Tried 11:40 today", "3 Dec", or "No call yet". */
export function lastCallText(row: CallListRow, today: string): string {
  if (row.facts?.tried_at && istDate(row.facts.tried_at) === today) return `Tried ${timeIst(row.facts.tried_at)} today`;
  return row.last_connected_at ? shortDayOf(row.last_connected_at) : "No call yet";
}

/** The rows in the five groups, in the list's order (rank order inside each group). */
export function groupRows(rows: CallListRow[]): { group: CallListGroup; rows: CallListRow[] }[] {
  // a group a later database adds goes after the five known ones, never lost
  const order: CallListGroup[] = [...GROUP_ORDER];
  for (const r of rows) if (!order.includes(r.group)) order.push(r.group);
  return order
    .map((group) => ({ group, rows: rows.filter((r) => r.group === group).sort((a, b) => a.rank - b.rank) }))
    .filter((g) => g.rows.length);
}

/** The footer's first words: "12 of 15 shown, in order.", "Both shown.", "All 15 shown, in order." */
export function shownWords(shown: number, total: number): string {
  if (shown < total) return `${fmt(shown)} of ${fmt(total)} shown, in order.`;
  if (total === 1) return "The one lead shown.";
  if (total === 2) return "Both shown.";
  return `All ${fmt(total)} shown, in order.`;
}

export function CallListCard({
  link,
  pa,
  canMark,
  title = "Calls to make today",
  actions,
  readOnlyNote,
}: {
  link: BriefLink;
  pa: number | null;
  canMark: boolean;
  title?: string;
  actions?: ReactNode;
  /** a manager's view of an advisor's list says so */
  readOnlyNote?: string;
}) {
  const [showAll, setShowAll] = useState(false);
  const [how, setHow] = useState(false);
  const capped = useCallList(pa, false);
  const full = useCallList(pa, true, showAll);
  const paused = useWritesPaused();
  const { names } = usePersonaNames();

  const data: CallList | undefined = showAll && full.data ? full.data : capped.data;
  const rows = useMemo(() => data?.rows ?? [], [data]);
  const ids = useMemo(() => rows.map((r) => r.lead_id), [rows]);

  const { report } = link;
  useEffect(() => {
    report({ ids, rows, canMark, pa });
  }, [report, ids, rows, canMark, pa]);

  const sub = readOnlyNote ?? "In order. A lead leaves the list once a call connects or is marked called.";
  const card = (body: ReactNode) => (
    <Card title={title} sub={sub} flush className="cl-card" testId="calls-today" actions={actions}>
      {body}
    </Card>
  );

  if (capped.isPending) return card(<LoadingBlock rows={6} label="Loading today's calls" />);
  if (capped.isError || !data) return card(<ErrorBlock error={capped.error} onRetry={() => void capped.refetch()} />);

  const today = data.today;
  const markWords = <MarkLine link={link} rows={rows} />;

  if (!rows.length) {
    const at = data.next_refresh_at ? ` at ${timeIst(data.next_refresh_at)}` : "";
    return card(
      <>
        <EmptyState icon="checkc" title="No calls due today" body={`Called today: ${fmt(data.called_today)}. New work arrives with the next data refresh${at}.`} />
        {link.lastMarked || link.markError ? <div className="tfoot cl-foot">{markWords}</div> : null}
      </>,
    );
  }

  const groups = groupRows(rows);
  const cols = canMark ? 6 : 5;
  const more = data.total - rows.length;

  return card(
    <>
      <div className="tw cl">
        <table className="dt cl-t">
          <caption className="vh">{title}</caption>
          <thead>
            <tr>
              <th scope="col" className="cl-rk">
                <span aria-hidden="true">#</span>
                <span className="vh">Rank</span>
              </th>
              <th scope="col">Lead ID</th>
              <th scope="col">Why call now</th>
              <th scope="col">Persona</th>
              <th scope="col">Last call</th>
              {canMark ? (
                <th scope="col" className="cl-act">
                  <span className="vh">Mark as called</span>
                </th>
              ) : null}
            </tr>
          </thead>
          {groups.map((g) => (
            <tbody key={g.group} data-group={g.group}>
              <tr className="grp">
                <th colSpan={cols} scope="rowgroup">
                  {GROUP_LABEL[g.group] ?? g.group}
                </th>
              </tr>
              {g.rows.map((r) => (
                <CallRow
                  key={r.lead_id}
                  row={r}
                  today={today}
                  names={names}
                  on={link.openId === r.lead_id}
                  canMark={canMark}
                  paused={paused}
                  link={link}
                />
              ))}
            </tbody>
          ))}
        </table>
      </div>
      <div className="tfoot cl-foot">
        <p data-testid="calls-today-foot">
          {shownWords(rows.length, data.total)} Called today: {fmt(data.called_today)}.
          {markWords}
        </p>
        <div className="acts">
          <button type="button" className="btn btn-sm btn-ghost" aria-expanded={how} aria-controls="cl-how" onClick={() => setHow((v) => !v)}>
            How the order works
          </button>
          {more > 0 ? (
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => setShowAll(true)}
              disabled={showAll && full.isFetching}
              aria-busy={showAll && full.isFetching}
            >
              {showAll && full.isFetching ? "Loading" : `Show ${fmt(more)} more`}
            </button>
          ) : showAll && data.total > data.cap ? (
            <button type="button" className="btn btn-sm" onClick={() => setShowAll(false)}>
              Show the first {fmt(data.cap)}
            </button>
          ) : null}
        </div>
      </div>
      {showAll && full.isError ? (
        <div className="card-f">
          <ErrorBlock error={full.error} onRetry={() => void full.refetch()} title="The rest of the list did not load" />
        </div>
      ) : null}
      {how ? (
        <p className="note cl-how" id="cl-how">
          Promises due today or overdue come first, then leads who asked to be called, buying signals, new leads and leads going cold. Inside
          each group the most urgent is first. A lead leaves the list once a call with it connects or it is marked called, and returns
          tomorrow if it is still due.
        </p>
      ) : null}
    </>,
  );
}

function MarkLine({ link, rows }: { link: BriefLink; rows: CallListRow[] }) {
  if (link.markError) {
    return (
      <span className="err" role="alert">
        {" "}
        Not saved for {link.markError.leadId}. {link.markError.error.message}
      </span>
    );
  }
  if (link.lastMarked && !rows.some((r) => r.lead_id === link.lastMarked)) {
    return (
      <span role="status">
        {" "}
        Marked {link.lastMarked} as called.
        <button type="button" className="cl-undo" onClick={link.undo} disabled={link.marking}>
          Undo
        </button>
      </span>
    );
  }
  return null;
}

function CallRow({
  row,
  today,
  names,
  on,
  canMark,
  paused,
  link,
}: {
  row: CallListRow;
  today: string;
  names: Map<string, string>;
  on: boolean;
  canMark: boolean;
  paused: boolean;
  link: BriefLink;
}) {
  const id = row.lead_id;
  return (
    <tr
      className={on ? "clk on" : "clk"}
      data-lead={id}
      onClick={(e) => {
        if ((e.target as HTMLElement).closest("a,button")) return;
        link.open(id);
      }}
    >
      <td className="cl-rk num">{row.rank}</td>
      <th scope="row">
        <button type="button" className="cl-open mono" ref={link.rowRef(id)} aria-expanded={on} onClick={() => (on ? link.close() : link.open(id))}>
          <span className="vh">Brief for lead </span>
          {id}
        </button>
      </th>
      <td className="cl-w">{reasonText(row.reason, row.facts, today, row.status_bucket, row.group)}</td>
      <td>
        <PersonaCell code={row.persona_code} suggested={row.persona_suggested} names={names} />
      </td>
      <td className="cl-d">{lastCallText(row, today)}</td>
      {canMark ? (
        <td className="cl-act">
          <button
            type="button"
            className="btn btn-ghost cl-done"
            onClick={() => link.mark(id)}
            disabled={paused}
            aria-label={`Mark lead ${id} as called today`}
          >
            Called
          </button>
        </td>
      ) : null}
    </tr>
  );
}
