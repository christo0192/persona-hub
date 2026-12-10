/**
 * "Lead facts": the facts of the lead row as a grid of labels and values. Only what api.open_lead
 * returns: no name, phone or email. The CRM record id is shown as text; the API gives no address to
 * link it to. Below the grid: when the lead left the CRM data, and the read-only note.
 */
import type { ReactNode } from "react";
import type { OpenLead } from "../../api/types";
import { Icon } from "../../components/Icon";
import { ENTRY_HELP } from "../../lib/entryDate";
import { fmt, shortDay, shortDayOf } from "../../lib/format";
import { BUCKET_LABEL, TODO_REASON, TODO_STATE } from "../../lib/labels";
import { useCurrentUser } from "../../shell/MeContext";
import { CRM_STAGE } from "./logic";
import { Section } from "./parts/Section";
import { StateWord } from "./parts/StateWord";

interface Fact {
  label: string;
  value: ReactNode;
  testId?: string;
  title?: string;
}

const none = <span className="muted">None</span>;

/** The owner as words: "Advisor 12 (you)", the CRM's name when HR has no match, "Not known". */
export function ownerWords(lead: OpenLead["lead"], myPersonId: number | null): string {
  const owner = lead.owner_name ?? lead.owner_name_raw;
  const isMe = lead.owner_person_id != null && lead.owner_person_id === myPersonId;
  return owner ? (isMe ? `${owner} (you)` : owner) : "Not known";
}

export function LeadSummary({ data, canMark }: { data: OpenLead; canMark: boolean }) {
  const me = useCurrentUser();
  const { lead, state } = data;
  const todo = TODO_STATE[state.todo_state];
  const owner = lead.owner_name ?? lead.owner_name_raw;
  const stageSub = [
    state.promise_due ? `Promise due ${shortDay(state.promise_due)}` : state.todo_reason ? TODO_REASON[state.todo_reason] : null,
    lead.stage ? `In the CRM: ${CRM_STAGE[lead.stage] ?? lead.stage}` : null,
  ]
    .filter(Boolean)
    .join(". ");

  const facts: (Fact | null)[] = [
    { label: "Lead ID", testId: "lf-id", value: <span className="mono">{lead.lead_id}</span> },
    {
      label: "Lead status",
      testId: "lf-status",
      value: (
        <>
          {lead.lead_status ?? <span className="muted">Not set</span>}
          {BUCKET_LABEL[lead.status_bucket] !== lead.lead_status ? <span className="cs">{BUCKET_LABEL[lead.status_bucket]}</span> : null}
        </>
      ),
    },
    {
      label: "Stage",
      testId: "lf-stage",
      value: (
        <>
          <StateWord label={todo.label} tone={todo.tone} tagged={todo.label === "Overdue" || todo.label === "Due today"} />
          {stageSub ? <span className="cs">{stageSub}</span> : null}
        </>
      ),
    },
    {
      label: "Owner",
      testId: "lf-owner",
      value: (
        <>
          {ownerWords(lead, me.person_id)}
          {lead.owner_name == null && lead.owner_name_raw ? <span className="cs">Not matched to anyone in HR</span> : null}
        </>
      ),
    },
    {
      label: "Manager",
      testId: "lf-manager",
      value: lead.manager_name ?? (
        <>
          {none}
          <span className="cs">{lead.owner_person_id != null ? "Seen by the owner, leadership and admin" : "Seen by leadership and admin"}</span>
        </>
      ),
    },
    { label: "Pod", value: lead.pod ?? none },
    {
      label: "Calls dialled",
      testId: "lf-calls",
      value: (
        <>
          <span className="num">{fmt(lead.calls)}</span>
          <span className="cs">{fmt(lead.connected_calls)} connected, as the CRM counts them</span>
        </>
      ),
    },
    { label: "Last call", value: lead.last_call_at ? shortDayOf(lead.last_call_at) : <span className="muted">No call yet</span> },
    { label: "Last connected", value: lead.last_connected_at ? shortDayOf(lead.last_connected_at) : none },
    lead.followup_on ? { label: "Follow-up on", value: shortDay(lead.followup_on) } : null,
    lead.recontact_on ? { label: "Call again on", value: shortDay(lead.recontact_on) } : null,
    { label: "Formatted date", title: ENTRY_HELP, value: lead.entry_date ? shortDay(lead.entry_date) : none },
    lead.enrolled ? { label: "Enrolled", value: lead.sale_date ? shortDay(lead.sale_date) : "Yes" } : null,
    lead.prior_customer ? { label: "Customer before", value: "Yes, bought before" } : null,
    lead.course ? { label: "Course", value: lead.course } : null,
    lead.channel ? { label: "Came from", value: lead.channel } : null,
    lead.sf_record_id ? { label: "CRM record", testId: "lf-crm", value: <span className="mono">{lead.sf_record_id}</span> } : null,
  ];
  const rows = facts.filter((f): f is Fact => f != null);

  return (
    <Section title="Lead facts" count={rows.length} testId="lead-summary">
      <dl className="fg">
        {rows.map((f) => (
          <div key={f.label} data-testid={f.testId}>
            <dt title={f.title}>{f.label}</dt>
            <dd>{f.value}</dd>
          </div>
        ))}
      </dl>
      {lead.missing_since ? (
        <p className="lf-gone sm">
          <Icon name="alert" size={16} />
          <span>Not in the CRM data since {shortDayOf(lead.missing_since)}</span>
        </p>
      ) : null}
      {canMark ? null : (
        <p className="ro-note" data-testid="lead-read-only">
          <Icon name="lock" size={16} />
          <span>
            {owner ? `Owned by ${owner}. ` : ""}Read only: only the owner and their manager can mark promises.
          </span>
        </p>
      )}
    </Section>
  );
}
