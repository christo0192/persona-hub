/** Table cells shared by the Leads, Search and persona Leads screens. */
import { Link } from "react-router-dom";
import type { IsoDate, LeadRow, PersonaCode } from "../../api/types";
import { GROUP_NAMES, PersonaChip, personaLabel, personaSlot } from "../../components/PersonaMark";
import { StatusDot } from "../../components/StatusDot";
import { ENTRY_LABEL, dayMonYear, monthBucket } from "../../lib/entryDate";
import { fmt, pl, shortDay, shortDayOf } from "../../lib/format";
import { BUCKET_LABEL, TODO_STATE } from "../../lib/labels";

/** A lead's page; with a tab, that tab (Prepare, the default, has no parameter). */
export const leadHref = (leadId: string, tab?: "prepare" | "objections" | "calls" | "coaching" | "facts") =>
  `/leads/${encodeURIComponent(leadId)}${tab && tab !== "prepare" ? `?tab=${tab}` : ""}`;

export function LeadLink({ id }: { id: string }) {
  return (
    <Link className="lk mono lid" to={leadHref(id)}>
      {id}
    </Link>
  );
}

/** Persona mark and name; provisional leads show the suggested persona with a dashed mark. */
export function PersonaCell({
  code,
  suggested,
  names,
}: {
  code: PersonaCode | null;
  suggested?: PersonaCode | null;
  names: Map<string, string>;
}) {
  if (!code) return <span className="muted">Not analysed yet</span>;
  if (code === "PROV" && suggested) {
    return <PersonaChip code={suggested} name={personaLabel(suggested, names)} low="Provisional" />;
  }
  if (!personaSlot(code)) return <span className="muted">{GROUP_NAMES[code] ?? code}</span>;
  return <PersonaChip code={code} name={personaLabel(code, names)} href={`/personas/${code}`} />;
}

/** The line under the stage: when a promise is due, else when the last call was. */
export function stageSub(row: Pick<LeadRow, "promise_due" | "todo_state" | "last_call_at" | "followup_on">): string {
  if (row.promise_due && (row.todo_state === "overdue" || row.todo_state === "due_today" || row.todo_state === "promise_open")) {
    return `Promise due ${shortDay(row.promise_due)}`;
  }
  if (row.todo_state === "followup_due" && row.followup_on) return `Follow-up date ${shortDay(row.followup_on)}`;
  return row.last_call_at ? `Last call ${shortDayOf(row.last_call_at)}` : "No call yet";
}

export function StageCell({ row }: { row: LeadRow }) {
  const s = TODO_STATE[row.todo_state];
  return <StatusDot label={s.label} tone={s.tone} sub={stageSub(row)} />;
}

export function StatusCell({ status, bucket, enrolled, prior }: { status: string | null; bucket: LeadRow["status_bucket"]; enrolled?: boolean; prior?: boolean }) {
  return (
    <>
      {status ?? BUCKET_LABEL[bucket]}
      {enrolled ? <span className="cs">Enrolled</span> : prior ? <span className="cs">Prior customer</span> : null}
    </>
  );
}

export function RoleCell({ row }: { row: LeadRow }) {
  const sub = [row.experience_band, row.city].filter(Boolean).join(", ");
  return (
    <>
      {row.role_domain ?? <span className="muted">Not recorded</span>}
      {sub ? <span className="cs">{sub}</span> : null}
    </>
  );
}

export function LastCallCell({ row }: { row: LeadRow }) {
  return (
    <>
      {row.last_call_at ? shortDayOf(row.last_call_at) : <span className="muted">No call yet</span>}
      <span className="cs">
        {fmt(row.calls)} {pl(row.calls, "call")}, {fmt(row.connected_calls)} connected
      </span>
    </>
  );
}

/** The formatted date ("12 Nov 2026") with its month bucket under it ("M-1"), counted from the server's `today`. */
export function EntryDateCell({ date, today }: { date: IsoDate | null; today: IsoDate }) {
  if (!date) return <span className="muted">No date</span>;
  return (
    <>
      <span className="nw">{dayMonYear(date)}</span>
      <span className="cs">{ENTRY_LABEL[monthBucket(date, today)]}</span>
    </>
  );
}
