/**
 * The access log (leadership and admin): admin_access_log with person, date range and action
 * filters and keyset "Load more", newest first. Dates are IST days, inclusive. Reading the log
 * is itself logged by the database.
 */
import { useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { api } from "../../api/functions";
import { useKeysetList } from "../../api/keyset";
import type { AccessLogAction, AccessLogRow, Json } from "../../api/types";
import { Card } from "../../components/Card";
import type { Column } from "../../components/DataTable";
import { fmt } from "../../lib/format";
import { KeysetTable } from "./AccessSections";
import { Field, when } from "./common";

/** Every action the log can hold, the lead-chat ones included; also the action filter's options. */
export const ACTION_LABEL: Record<AccessLogAction, string> = {
  list: "Listed leads",
  search: "Searched",
  open_lead: "Opened a lead",
  lead_activity: "Read lead activity",
  call_card: "Opened a call",
  mark_promise: "Marked a promise",
  export: "Exported",
  signin: "Signed in",
  admin: "Admin",
  chat_ask: "Chat question",
  chat_answer: "Chat answer",
  chat_read: "Chat history read",
  chat_clear: "Chat cleared",
  lead_load: "Asked to load a lead",
};

interface Filters {
  email: string | null;
  from: string | null;
  to: string | null;
  action: AccessLogAction | null;
}

function detailText(f: Record<string, Json> | null): string {
  if (!f) return "";
  const fn = typeof f.fn === "string" ? f.fn : null;
  const rest = Object.entries(f).filter(([k]) => k !== "fn");
  const parts = rest.map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`);
  return [fn, ...parts].filter(Boolean).join(", ");
}

export function AccessLogSection() {
  const [email, setEmail] = useState("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [action, setAction] = useState("");
  const [applied, setApplied] = useState<Filters>({ email: null, from: null, to: null, action: null });
  const [formErr, setFormErr] = useState<string | null>(null);

  const list = useKeysetList<AccessLogRow>(["admin_access_log", applied], (cursor, signal) =>
    api.admin_access_log({ p_email: applied.email, p_from: applied.from, p_to: applied.to, p_action: applied.action, p_cursor: cursor, p_size: 50 }, { signal }),
  );

  const onApply = (e: FormEvent) => {
    e.preventDefault();
    if (from && to && from > to) {
      setFormErr("The start date is after the end date.");
      return;
    }
    setFormErr(null);
    setApplied({ email: email.trim().toLowerCase() || null, from: from || null, to: to || null, action: (action || null) as AccessLogAction | null });
  };
  const onClear = () => {
    setEmail("");
    setFrom("");
    setTo("");
    setAction("");
    setFormErr(null);
    setApplied({ email: null, from: null, to: null, action: null });
  };

  const cols: Column<AccessLogRow>[] = [
    { id: "at", header: "When", cell: (r) => <span className="nowrap">{when(r.at)}</span> },
    {
      id: "who",
      header: "Person",
      cell: (r) => (
        <>
          {r.name ?? <span className="brk">{r.email ?? "Unknown account"}</span>}
          <span className="cs brk">{[r.name ? r.email : null, r.app_role].filter(Boolean).join(", ")}</span>
        </>
      ),
    },
    { id: "act", header: "Action", cell: (r) => ACTION_LABEL[r.action as AccessLogAction] ?? r.action },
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
    { id: "rows", header: "Rows", num: true, cell: (r) => (r.rows_returned != null ? <span className="num">{fmt(r.rows_returned)}</span> : <span className="muted">None</span>) },
    { id: "detail", header: "Details", cell: (r) => <span className="brk sm">{detailText(r.filters) || <span className="muted">None</span>}</span> },
  ];

  return (
    <div className="stack" data-testid="admin-log">
      <Card title="Access log" sub="Who opened, listed and changed what, newest first. Reading the log is logged too" flush>
        <form className="card-b aform log-f" onSubmit={onApply} noValidate data-testid="log-filters">
          <div className="aform-r">
            <Field id="log-email" label="Person's email">
              <input id="log-email" className="inp" type="email" autoComplete="off" value={email} onChange={(e) => setEmail(e.target.value)} />
            </Field>
            <Field id="log-from" label="From">
              <input id="log-from" className="inp" type="date" value={from} onChange={(e) => setFrom(e.target.value)} />
            </Field>
            <Field id="log-to" label="To">
              <input id="log-to" className="inp" type="date" value={to} onChange={(e) => setTo(e.target.value)} />
            </Field>
            <Field id="log-action" label="Action">
              <select id="log-action" value={action} onChange={(e) => setAction(e.target.value)}>
                <option value="">All actions</option>
                {(Object.keys(ACTION_LABEL) as AccessLogAction[]).map((a) => (
                  <option key={a} value={a}>
                    {ACTION_LABEL[a]}
                  </option>
                ))}
              </select>
            </Field>
          </div>
          {formErr ? (
            <p className="err sm" role="alert">
              {formErr}
            </p>
          ) : null}
          <div className="acts">
            <button type="submit" className="btn btn-p btn-sm">
              Apply
            </button>
            <button type="button" className="btn btn-sm" onClick={onClear}>
              Clear
            </button>
          </div>
        </form>
        <KeysetTable list={list} caption="Access log" columns={cols} getRowId={(r) => String(r.id)} noun="entries" empty="Nothing in the log for these filters" testId="log-table" virtual />
      </Card>
    </div>
  );
}
