/**
 * The lead page (/leads/:leadId), as in the approved prototype without its sample-only parts
 * (opening line, call mode, handover): the lead's facts on the left, promises and the Overview
 * and Activity tabs in the middle, the persona and its playbook on the right.
 *
 * Data: api.open_lead (everything on first paint, with the first page of activity),
 * api.lead_activity (later activity pages), api.mark_promise (owner and manager only),
 * api.persona_page (the playbook), api.personas and app.taxonomy_label (names and labels).
 * Ask Luna (chat/LeadChat.tsx) adds its own launcher and popover when chat is on for the person.
 * A lead that does not exist and a lead outside the caller's scope show the same page.
 */
import { useQuery } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router-dom";
import type { AppError } from "../../api/errors";
import { api } from "../../api/functions";
import { usePersonaNames } from "../../api/queries";
import type { OpenLead } from "../../api/types";
import { PageHeader, usePageTitle } from "../../components/PageHeader";
import { GROUP_NAMES, PersonaChip, personaLabel, personaSlot } from "../../components/PersonaMark";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { StatusDot } from "../../components/StatusDot";
import { TabPanel, Tabs } from "../../components/Tabs";
import { TODO_STATE } from "../../lib/labels";
import { useCurrentUser } from "../../shell/MeContext";
import { LeadActivity } from "./Activity";
import { LeadChat } from "./chat/LeadChat";
import { canMarkPromises } from "./logic";
import { LeadOverview } from "./Overview";
import { PersonaPanel } from "./PersonaPanel";
import { PromisesCard } from "./Promises";
import { LeadSummary } from "./Summary";
import "./lead.css";

export const openLeadKey = (leadId: string) => ["open_lead", leadId] as const;

const TABS = [
  { id: "overview", label: "Overview" },
  { id: "activity", label: "Activity" },
];

export function LeadPage() {
  const { leadId = "" } = useParams();
  const q = useQuery<OpenLead, AppError>({
    queryKey: openLeadKey(leadId),
    queryFn: ({ signal }) => api.open_lead({ p_lead_id: leadId }, { signal }),
  });

  if (q.isPending) {
    return (
      <div data-testid="lead-loading">
        <PageHeader title={`Lead ${leadId}`} crumbs={[{ label: "Leads", to: "/leads" }, { label: `Lead ${leadId}` }]} />
        <div className="card">
          <LoadingBlock rows={6} label="Loading the lead" />
        </div>
      </div>
    );
  }
  if (q.isError) {
    // invalid_input: an id that cannot be a lead id. It is "not found" for the person too.
    if (q.error.kind === "not_found" || q.error.kind === "invalid_input") return <LeadNotFound />;
    return <LeadError error={q.error} onRetry={() => void q.refetch()} leadId={leadId} />;
  }
  return <LeadRecord data={q.data} />;
}

export { LeadPage as Component };

function LeadNotFound() {
  usePageTitle("Lead not found");
  return (
    <div data-testid="lead-not-found">
      <EmptyState
        page
        icon="search"
        title="Lead not found"
        body="There is no lead with this ID that you can open. Check the ID, or find the lead in the leads list."
        actions={
          <Link className="btn btn-p" to="/leads">
            Go to leads
          </Link>
        }
      />
    </div>
  );
}

function LeadError({ error, onRetry, leadId }: { error: AppError; onRetry: () => void; leadId: string }) {
  return (
    <div data-testid="lead-error">
      <PageHeader title={`Lead ${leadId}`} crumbs={[{ label: "Leads", to: "/leads" }, { label: `Lead ${leadId}` }]} />
      <div className="card">
        <ErrorBlock error={error} onRetry={onRetry} />
      </div>
    </div>
  );
}

function LeadRecord({ data }: { data: OpenLead }) {
  const me = useCurrentUser();
  const { names } = usePersonaNames();
  const [search, setSearch] = useSearchParams();
  const tab = search.get("tab") === "activity" ? "activity" : "overview";
  const { lead, state, persona } = data;
  const todo = TODO_STATE[state.todo_state];
  const canMark = canMarkPromises(me, lead);
  const sub = [lead.role_domain, lead.experience_band, lead.city ? `in ${lead.city}` : null].filter(Boolean).join(", ");

  const code = persona?.persona_code ?? null;
  const shownCode = code === "PROV" ? persona?.persona_suggested ?? null : code;

  const onTab = (id: string) => {
    const next = new URLSearchParams(search);
    if (id === "overview") next.delete("tab");
    else next.set("tab", id);
    setSearch(next, { replace: true });
  };

  return (
    <div data-testid="lead-page">
      <PageHeader
        title={`Lead ${lead.lead_id}`}
        sub={sub || undefined}
        crumbs={[{ label: "Leads", to: "/leads" }, { label: `Lead ${lead.lead_id}` }]}
        extra={
          <div className="ph-meta ph-badges" data-testid="lead-badges">
            {shownCode && personaSlot(shownCode) ? (
              <PersonaChip code={shownCode} name={personaLabel(shownCode, names)} low={code === "PROV" ? "Provisional" : undefined} />
            ) : (
              <span className="metas">{code ? (GROUP_NAMES[code] ?? code) : "Not analysed yet"}</span>
            )}
            {lead.lead_status ? <span className="metas">{lead.lead_status}</span> : null}
            <StatusDot label={todo.label} tone={todo.tone} />
          </div>
        }
      />
      <div className="rec">
        <LeadSummary data={data} canMark={canMark} />
        <div className="r-main">
          <PromisesCard data={data} canMark={canMark} />
          <section className="card r-tabs" aria-label="Lead details">
            <Tabs label="Lead details" tabs={TABS} selected={tab} onSelect={onTab} idPrefix="lead-tab" />
            <TabPanel id="overview" selected={tab} idPrefix="lead-tab">
              <LeadOverview data={data} />
            </TabPanel>
            <TabPanel id="activity" selected={tab} idPrefix="lead-tab">
              <LeadActivity data={data} />
            </TabPanel>
          </section>
        </div>
        <PersonaPanel persona={persona} calls={data.calls} />
      </div>
      {/* keyed by lead: the page is reused for a cached lead, the chat must start afresh */}
      <LeadChat key={lead.lead_id} data={data} />
    </div>
  );
}
