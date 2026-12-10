/**
 * Today's call list on Home, in the place of the old "Calls to make today" card: one line per
 * lead in five plain groups, the first 12 with "Show N more". A row opens the pre-call brief in
 * the side column, where "My persona mix" and "Top objections" sit, so the list stays in view;
 * below 1440 layout px the brief sits above the list, as on Recent calls.
 *
 *   <CallWorkspace side={<>the two side cards</>}>
 *     {(link) => <CallListCard link={link} pa={null} myPersonId={me.person_id} />}
 *   </CallWorkspace>
 *
 * CallWorkspace owns which brief is open, the "Called" tick, and where focus returns. "Called"
 * shows only on leads the signed-in person owns. Nothing polls (see api/callList.ts). When the
 * list cannot be read (an older database without the function, or an error) the card says so
 * calmly and the rest of Home is untouched; a failed re-read keeps the list on screen.
 * Everything shown is plain text from the API (React escapes it); nothing about a lead is logged.
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useLocation } from "react-router-dom";
import { useCallList, useMarkCalled, useRefreshCallLists } from "../../api/callList";
import { toAppError, type AppError } from "../../api/errors";
import { usePersonaNames } from "../../api/queries";
import type { CallList, CallListGroup, CallListRow } from "../../api/types";
import { Card } from "../../components/Card";
import { Icon } from "../../components/Icon";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { GROUP_LABEL, GROUP_ORDER, reasonText } from "../../lib/callReasons";
import { daysBetween, fmt, istDate, shortDay, shortDayOf, timeIst } from "../../lib/format";
import { useWritesPaused } from "../../state/writeGate";
import { PersonaMark, personaClass, personaLabel } from "../../components/PersonaMark";
import { PersonaCell } from "../leads/cells";
import { BriefPanel } from "./BriefPanel";
import "./callList.css";

/** The address fragment the "Calls to make today" figure links to. */
export const CALLS_ANCHOR = "calls-today";

// ---------------------------------------------------------------------------
// The workspace: the list's column and the side column
// ---------------------------------------------------------------------------

/** What the list on screen tells the workspace: its rows in order and whose list it is. */
export interface ListInfo {
  ids: string[];
  rows: CallListRow[];
  /** the list's key: null for the caller's own list */
  pa: number | null;
  /** the signed-in person: "Called" shows only on their own leads */
  myPersonId: number | null;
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

const EMPTY_INFO: ListInfo = { ids: [], rows: [], pa: null, myPersonId: null };

/** May the signed-in person tick this lead? Only their own leads; the database refuses the rest. */
export function canTick(row: CallListRow | null | undefined, myPersonId: number | null): boolean {
  return !!row && myPersonId != null && row.owner_person_id === myPersonId;
}

export function CallWorkspace({
  children,
  after,
  side,
  wide,
  testId,
}: {
  children: (link: BriefLink) => ReactNode;
  /** more cards under the list (the manager's "PAs on the team") */
  after?: ReactNode;
  /** the side column while no brief is open */
  side: ReactNode;
  /** keep the side column at the brief's width all the time, so opening a brief never narrows the list */
  wide?: boolean;
  testId?: string;
}) {
  const [openId, setOpenIdState] = useState<string | null>(null);
  const [info, setInfo] = useState<ListInfo>(EMPTY_INFO);
  const [lastMarked, setLastMarked] = useState<string | null>(null);
  const [markError, setMarkError] = useState<{ leadId: string; error: AppError } | null>(null);
  const rows = useRef(new Map<string, HTMLButtonElement>());
  const rowRefs = useRef(new Map<string, (el: HTMLButtonElement | null) => void>());
  const markM = useMarkCalled(info.pa);
  const refresh = useRefreshCallLists();

  // opening or closing a brief re-reads a list that is older than half a minute (no timer)
  const openRef = useRef<string | null>(null);
  const setOpenId = useCallback(
    (id: string | null) => {
      if ((openRef.current === null) !== (id === null)) refresh(true);
      openRef.current = id;
      setOpenIdState(id);
    },
    [refresh],
  );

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
  }, [openId, info.ids, focusRow, setOpenId]);

  const report = useCallback((next: ListInfo) => {
    setInfo((prev) =>
      prev.pa === next.pa && prev.myPersonId === next.myPersonId && prev.rows === next.rows && prev.ids.join() === next.ids.join() ? prev : next,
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

  // a brief whose lead is no longer on the list (ticked, or another view) stays open until
  // closed; "Next lead" then continues from the top of the list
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

  const cls = ["grid-home", openId ? "bf-open" : "", wide ? "bf-wide" : ""].filter(Boolean).join(" ");
  return (
    <div className={cls} data-testid={testId}>
      <div className="stack">
        {children(link)}
        {after}
      </div>
      <div className="side">
        {openId ? (
          <BriefPanel
            leadId={openId}
            row={openRow}
            hasNext={!!nextId && nextId !== openId}
            onNext={() => nextId && setOpenId(nextId)}
            onClose={close}
            canMark={canTick(openRow, info.myPersonId)}
            onCalled={onBriefCalled}
          />
        ) : (
          side
        )}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Shared pieces of the list card and the team table
// ---------------------------------------------------------------------------

/**
 * Wraps the card the "Calls to make today" figure links to (#calls-today): following the link
 * scrolls to the card and moves focus to it, so the figure leads to the list it counts.
 */
export function CallsAnchor({ children }: { children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  const location = useLocation();
  useEffect(() => {
    if (location.hash !== `#${CALLS_ANCHOR}`) return;
    ref.current?.scrollIntoView?.({ block: "start" });
    ref.current?.focus({ preventScroll: true });
  }, [location.key, location.hash]);
  return (
    <div id={CALLS_ANCHOR} className="cl-anchor" tabIndex={-1} ref={ref}>
      {children}
    </div>
  );
}

/** The card's calm state when the list cannot be read at all. */
export function CallListUnavailable({ onRetry, busy }: { onRetry: () => void; busy?: boolean }) {
  return (
    <EmptyState
      icon="info"
      title="The call list is not available right now"
      body="The rest of Home works as usual. Try again in a moment."
      actions={
        <button type="button" className="btn btn-sm" onClick={onRetry} disabled={busy} aria-busy={busy}>
          <Icon name="refresh" size={16} />
          <span>{busy ? "Trying" : "Try again"}</span>
        </button>
      }
    />
  );
}

/** A quiet "Refresh" for the card's footer, and the line shown when a re-read failed. */
export function RefreshButton({ onClick, busy }: { onClick: () => void; busy: boolean }) {
  return (
    <button type="button" className="btn btn-sm btn-ghost" onClick={onClick} disabled={busy} aria-busy={busy}>
      {busy ? "Refreshing" : "Refresh"}
    </button>
  );
}

export function StaleLine({ failed }: { failed: boolean }) {
  if (!failed) return null;
  return (
    <span className="cl-stale" role="status">
      {" "}
      Could not refresh; showing the list as last read.
    </span>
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

/**
 * The footer's first words: "12 of 15 shown, in order.", "Both shown.", "All 15 shown, in order.",
 * and, when everything the API returns is on screen but the list is longer, "Showing the first 200
 * of 250, in order."
 */
export function shownWords(shown: number, total: number, all = false): string {
  if (shown < total) return all ? `Showing the first ${fmt(shown)} of ${fmt(total)}, in order.` : `${fmt(shown)} of ${fmt(total)} shown, in order.`;
  if (total === 1) return "The one lead shown.";
  if (total === 2) return "Both shown.";
  return `All ${fmt(total)} shown, in order.`;
}

/** "New work arrives with the next data refresh at 13:00", "..., tomorrow at 09:00", or "..., on 14 Dec at 09:00". */
export function refreshWords(nextRefreshAt: string | null, today: string): string {
  if (!nextRefreshAt) return "New work arrives with the next data refresh.";
  const day = istDate(nextRefreshAt);
  const at = timeIst(nextRefreshAt);
  const d = daysBetween(today, day);
  if (d <= 0) return `New work arrives with the next data refresh at ${at}.`;
  if (d === 1) return `New work arrives with the next data refresh, tomorrow at ${at}.`;
  return `New work arrives with the next data refresh, on ${shortDay(day)} at ${at}.`;
}

// ---------------------------------------------------------------------------
// Making room: every reason shows whole on one line, nothing is ever cut off
// ---------------------------------------------------------------------------

/**
 * How much the list shows besides the reason, for the whole table at once:
 *   full     persona mark and name, last call
 *   marks    persona as its coloured mark only (the name is its accessible name and tooltip)
 *   compact  marks, and no "Last call" column (the brief shows the last call)
 * Rank, lead ID, reason and "Called" always stay.
 */
export type Density = "full" | "marks" | "compact";
const NEXT_DENSITY: Record<Density, Density | null> = { full: "marks", marks: "compact", compact: null };

/** Does a reason (or, at "full", a persona name) need more room than its column gives? CSS px both. */
export function tableOverflows(table: HTMLElement, density: Density): boolean {
  const sel = density === "full" ? "td.cl-w, td.cl-pe" : "td.cl-w";
  return Array.from(table.querySelectorAll<HTMLElement>(sel)).some((c) => c.scrollWidth > c.clientWidth + 1);
}

/**
 * The density for the table in `el`: start at "full" whenever the list or the room changes (the
 * brief opening, the window resizing), then step down, before paint, while any reason would not
 * fit. It measures the table's own room, not the window, since the brief changes that room.
 */
export function useDensity(el: HTMLElement | null, key: unknown): Density {
  const [density, setDensity] = useState<Density>("full");
  const [round, setRound] = useState(0);
  useLayoutEffect(() => {
    setDensity("full");
  }, [key, round]);
  // after the table renders at a density (a new list, a new room, or the step before), measure it
  useLayoutEffect(() => {
    const next = NEXT_DENSITY[density];
    if (el && next && tableOverflows(el, density)) setDensity(next);
  }, [density, el, key, round]);
  useEffect(() => {
    if (!el || typeof ResizeObserver === "undefined") return;
    let last = -1;
    const ro = new ResizeObserver((entries) => {
      const w = Math.round(entries[0]?.contentRect.width ?? 0);
      if (last >= 0 && w !== last) setRound((r) => r + 1);
      last = w;
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [el]);
  return density;
}

export function CallListCard({
  link,
  pa,
  myPersonId,
  title = "Calls to make today",
  actions,
  readOnlyNote,
}: {
  link: BriefLink;
  pa: number | null;
  /** the signed-in person; "Called" shows only on leads they own */
  myPersonId: number | null;
  title?: string;
  actions?: ReactNode;
  /** someone else's list says so */
  readOnlyNote?: string;
}) {
  const [showAll, setShowAll] = useState(false);
  const [how, setHow] = useState(false);
  const capped = useCallList(pa, false);
  const full = useCallList(pa, true, showAll);
  const paused = useWritesPaused();
  const { names } = usePersonaNames();

  const [tableEl, setTableEl] = useState<HTMLDivElement | null>(null);
  const shownQ = showAll && full.data ? full : capped;
  const data: CallList | undefined = shownQ.data;
  const rows = useMemo(() => data?.rows ?? [], [data]);
  const ids = useMemo(() => rows.map((r) => r.lead_id), [rows]);
  const density = useDensity(tableEl, rows);

  const { report } = link;
  useEffect(() => {
    report({ ids, rows, pa, myPersonId });
  }, [report, ids, rows, pa, myPersonId]);

  const sub = readOnlyNote ?? "In order. A lead leaves the list once a call connects or is marked called.";
  const card = (body: ReactNode) => (
    <CallsAnchor>
      <Card title={title} sub={sub} flush className="cl-card" testId="calls-today" actions={actions}>
        {body}
      </Card>
    </CallsAnchor>
  );

  if (capped.isPending) return card(<LoadingBlock rows={6} label="Loading today's calls" />);
  // only a list that never loaded gives way to the calm "not available" state; a failed re-read
  // keeps the list on screen with a quiet line (below)
  if (!data) return card(<CallListUnavailable onRetry={() => void capped.refetch()} busy={capped.isFetching} />);

  const today = data.today;
  const refreshing = capped.isFetching || full.isFetching;
  const refreshFailed = shownQ.isError;
  const onRefresh = () => {
    void capped.refetch();
    if (showAll) void full.refetch();
  };
  const markWords = <MarkLine link={link} rows={rows} />;

  if (!rows.length) {
    return card(
      <>
        <EmptyState icon="checkc" title="No calls due today" body={`Called today: ${fmt(data.called_today)}. ${refreshWords(data.next_refresh_at, today)}`} />
        <div className="tfoot cl-foot">
          <p data-testid="calls-today-foot">
            <StaleLine failed={refreshFailed} />
            {markWords}
          </p>
          <div className="acts">
            <RefreshButton onClick={onRefresh} busy={refreshing} />
          </div>
        </div>
      </>,
    );
  }

  const groups = groupRows(rows);
  const markable = rows.some((r) => canTick(r, myPersonId));
  const lastCol = density !== "compact";
  const cols = 4 + (lastCol ? 1 : 0) + (markable ? 1 : 0);
  const more = data.total - rows.length;

  return card(
    <>
      <div className="tw cl" ref={setTableEl}>
        <table className={`dt cl-t d-${density}`} data-density={density}>
          <caption className="vh">{title}</caption>
          <thead>
            <tr>
              <th scope="col" className="cl-rk">
                <span aria-hidden="true">#</span>
                <span className="vh">Rank</span>
              </th>
              <th scope="col" className="cl-id">
                Lead ID
              </th>
              <th scope="col">Why call now</th>
              <th scope="col" className="cl-pe">
                {density === "full" ? "Persona" : <span className="vh">Persona</span>}
              </th>
              {lastCol ? (
                <th scope="col" className="cl-d">
                  Last call
                </th>
              ) : null}
              {markable ? (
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
                  column={markable}
                  density={density}
                  canMark={canTick(r, myPersonId)}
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
          {shownWords(rows.length, data.total, showAll && !!full.data)} Called today: {fmt(data.called_today)}.
          <StaleLine failed={refreshFailed} />
          {markWords}
        </p>
        <div className="acts">
          <RefreshButton onClick={onRefresh} busy={refreshing} />
          <button type="button" className="btn btn-sm btn-ghost" aria-expanded={how} aria-controls="cl-how" onClick={() => setHow((v) => !v)}>
            How the order works
          </button>
          {!showAll && more > 0 ? (
            <button type="button" className="btn btn-sm" onClick={() => setShowAll(true)}>
              Show {fmt(more)} more
            </button>
          ) : showAll && full.isPending ? (
            <button type="button" className="btn btn-sm" disabled aria-busy>
              Loading
            </button>
          ) : showAll && data.total > data.cap ? (
            <button type="button" className="btn btn-sm" onClick={() => setShowAll(false)}>
              Show the first {fmt(data.cap)}
            </button>
          ) : null}
        </div>
      </div>
      {showAll && full.isError && !full.data ? (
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

/**
 * The persona in a row. A provisional lead shows its suggested persona with the dashed hollow mark
 * (the app's sign for provisional) and the word only for screen readers, so the row keeps to one
 * line with the brief open; the brief's subtitle says "provisional" in words.
 */
function RowPersona({ row, names }: { row: CallListRow; names: Map<string, string> }) {
  if (row.persona_code === "PROV" && row.persona_suggested) {
    const name = personaLabel(row.persona_suggested, names);
    return (
      <span className={`pchip low ${personaClass(row.persona_suggested)}`}>
        <PersonaMark code={row.persona_suggested} />
        <span className="pn">{name}</span>
        <span className="vh">, provisional</span>
      </span>
    );
  }
  return <PersonaCell code={row.persona_code} suggested={row.persona_suggested} names={names} />;
}

/** The persona as its coloured mark only; its name is the accessible name and the tooltip. */
function PersonaMarkOnly({ row, label }: { row: CallListRow; label: string }) {
  const prov = row.persona_code === "PROV" && !!row.persona_suggested;
  return (
    <span className={prov ? "cl-pm low" : "cl-pm"} role="img" aria-label={label} title={label}>
      <PersonaMark code={prov ? row.persona_suggested : row.persona_code} />
    </span>
  );
}

function CallRow({
  row,
  today,
  names,
  on,
  column,
  density,
  canMark,
  paused,
  link,
}: {
  row: CallListRow;
  density: Density;
  today: string;
  names: Map<string, string>;
  on: boolean;
  /** the list has a "Called" column */
  column: boolean;
  /** this row's lead is the signed-in person's own */
  canMark: boolean;
  paused: boolean;
  link: BriefLink;
}) {
  const id = row.lead_id;
  const reason = reasonText(row.reason, row.facts, today, row.status_bucket, row.group);
  const persona = row.persona_code === "PROV" && row.persona_suggested ? `${personaLabel(row.persona_suggested, names)}, provisional` : personaLabel(row.persona_code, names);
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
      <th scope="row" className="cl-id">
        <button type="button" className="cl-open mono" ref={link.rowRef(id)} aria-expanded={on} onClick={() => (on ? link.close() : link.open(id))}>
          <span className="vh">Brief for lead </span>
          {id}
        </button>
      </th>
      <td className="cl-w">{reason}</td>
      <td className="cl-pe" title={persona}>
        {density === "full" ? <RowPersona row={row} names={names} /> : <PersonaMarkOnly row={row} label={persona} />}
      </td>
      {density !== "compact" ? <td className="cl-d">{lastCallText(row, today)}</td> : null}
      {column ? (
        <td className="cl-act">
          {canMark ? (
            <button
              type="button"
              className="btn btn-ghost cl-done"
              onClick={() => link.mark(id)}
              disabled={paused}
              aria-label={`Mark lead ${id} as called today`}
            >
              Called
            </button>
          ) : null}
        </td>
      ) : null}
    </tr>
  );
}
