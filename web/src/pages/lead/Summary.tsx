/**
 * "Lead facts": the summary column. Only what api.open_lead returns: no name, phone or email.
 * The CRM record id is shown as text; the API gives no address to link it to.
 */
import type { ReactNode } from "react";
import type { OpenLead } from "../../api/types";
import { Icon } from "../../components/Icon";
import { StatusDot } from "../../components/StatusDot";
import { ENTRY_HELP } from "../../lib/entryDate";
import { fmt, shortDay, shortDayOf } from "../../lib/format";
import { BUCKET_LABEL, TODO_REASON, TODO_STATE } from "../../lib/labels";
import { useCurrentUser } from "../../shell/MeContext";
import { CRM_STAGE } from "./logic";

function Row({ label, children, testId, title }: { label: string; children: ReactNode; testId?: string; title?: string }) {
  return (
    <div data-testid={testId}>
      <dt title={title}>{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

const none = <span className="muted">None</span>;

export function LeadSummary({ data, canMark }: { data: OpenLead; canMark: boolean }) {
  const me = useCurrentUser();
  const { lead, state } = data;
  const todo = TODO_STATE[state.todo_state];
  const isMe = lead.owner_person_id != null && lead.owner_person_id === me.person_id;
  const owner = lead.owner_name ?? lead.owner_name_raw;
  const ownerText = owner ? (isMe ? `${owner} (you)` : owner) : "Not known";
  const stageSub = state.promise_due
    ? `Promise due ${shortDay(state.promise_due)}`
    : state.todo_reason
      ? TODO_REASON[state.todo_reason]
      : "";

  return (
    <section className="card r-about" aria-labelledby="lead-facts-h" data-testid="lead-summary">
      <div className="card-h">
        <div className="card-ht">
          <h2 id="lead-facts-h">Lead facts</h2>
        </div>
      </div>
      <div className="card-b">
        <dl className="kv lf-kv">
          <Row label="Lead ID" testId="lf-id">
            <span className="mono">{lead.lead_id}</span>
          </Row>
          <Row label="Lead status" testId="lf-status">
            {lead.lead_status ?? <span className="muted">Not set</span>}
            {BUCKET_LABEL[lead.status_bucket] !== lead.lead_status ? <span className="cs">{BUCKET_LABEL[lead.status_bucket]}</span> : null}
          </Row>
          <Row label="Stage" testId="lf-stage">
            <StatusDot label={todo.label} tone={todo.tone} sub={stageSub || null} />
            {lead.stage ? <span className="cs">In the CRM: {CRM_STAGE[lead.stage] ?? lead.stage}</span> : null}
          </Row>
          <Row label="Owner" testId="lf-owner">
            {ownerText}
            {lead.owner_name == null && lead.owner_name_raw ? <span className="cs">Not matched to anyone in HR</span> : null}
          </Row>
          <Row label="Manager" testId="lf-manager">
            {lead.manager_name ?? (
              <>
                {none}
                <span className="cs">{lead.owner_person_id != null ? "Seen by the owner, leadership and admin" : "Seen by leadership and admin"}</span>
              </>
            )}
          </Row>
          <Row label="Pod">{lead.pod ?? none}</Row>
          <Row label="Calls dialled" testId="lf-calls">
            <span className="num">{fmt(lead.calls)}</span>
            <span className="cs">{fmt(lead.connected_calls)} connected, as the CRM counts them</span>
          </Row>
          <Row label="Last call">{lead.last_call_at ? shortDayOf(lead.last_call_at) : <span className="muted">No call yet</span>}</Row>
          <Row label="Last connected">{lead.last_connected_at ? shortDayOf(lead.last_connected_at) : none}</Row>
          {lead.followup_on ? <Row label="Follow-up on">{shortDay(lead.followup_on)}</Row> : null}
          {lead.recontact_on ? <Row label="Call again on">{shortDay(lead.recontact_on)}</Row> : null}
          <Row label="Formatted date" title={ENTRY_HELP}>{lead.entry_date ? shortDay(lead.entry_date) : none}</Row>
          {lead.enrolled ? <Row label="Enrolled">{lead.sale_date ? shortDay(lead.sale_date) : "Yes"}</Row> : null}
          {lead.prior_customer ? <Row label="Customer before">Yes, bought before</Row> : null}
          {lead.course ? <Row label="Course">{lead.course}</Row> : null}
          {lead.channel ? <Row label="Came from">{lead.channel}</Row> : null}
          {lead.sf_record_id ? (
            <Row label="CRM record" testId="lf-crm">
              <span className="mono">{lead.sf_record_id}</span>
            </Row>
          ) : null}
        </dl>
        {lead.missing_since ? (
          <p className="lf-gone sm">
            <Icon name="alert" size={16} />
            <span>Not in the CRM data since {shortDayOf(lead.missing_since)}</span>
          </p>
        ) : null}
      </div>
      {canMark ? null : (
        <div className="card-f">
          <p className="ro-note" data-testid="lead-read-only">
            <Icon name="lock" size={16} />
            <span>
              {owner ? `Owned by ${owner}. ` : ""}Read only: only the owner and their manager can mark promises.
            </span>
          </p>
        </div>
      )}
    </section>
  );
}
