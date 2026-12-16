/**
 * The lead page (/leads/:leadId): the header, a bar pinned under the top bar on every tab (the
 * lead's key facts, its open promises and the tab list), then one of five tabs:
 *   Prepare (no parameter) · Objections and questions (?tab=objections) · Calls (?tab=calls)
 *   · Coaching (?tab=coaching) · Facts and activity (?tab=facts)
 * Older addresses (?tab=activity, ?tab=overview) are rewritten once. Choosing a tab with a click,
 * Enter or Space adds a history entry, so Back returns to the previous tab; the arrow keys, Home
 * and End replace it.
 *
 * Data: api.open_lead (everything on first paint, with the first page of activity; one request per
 * open, never one per tab), api.lead_activity (later activity pages, on Load more),
 * api.mark_promise (owner and manager only), api.persona_page (the playbook), api.personas and
 * app.taxonomy_label (names and labels). Ask Luna (chat/LeadChat.tsx) adds its own launcher and
 * popover when chat is on for the person. A lead that does not exist and a lead outside the
 * caller's scope show the same page; for an id of the loadable shape it offers to load the lead again
 * (LoadLeadPanel), and once loaded the page opens the lead with the panel's line above it.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router-dom";
import type { AppError } from "../../api/errors";
import { api } from "../../api/functions";
import { loadableId } from "../../api/leadLoad";
import type { OpenLead } from "../../api/types";
import { PageHeader, usePageTitle } from "../../components/PageHeader";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { TabPanel, Tabs, type TabVia } from "../../components/Tabs";
import { cssRect } from "../../lib/uiScale";
import { useCurrentUser } from "../../shell/MeContext";
import { useActivityPages } from "./Activity";
import { CaseBar } from "./CaseBar";
import { ExportLeadButton } from "./ExportLeadButton";
import { LoadLeadPanel } from "./LoadLeadPanel";
import { LeadChat } from "./chat/LeadChat";
import { canMarkPromises, type DialFilter } from "./logic";
import { CallsTab } from "./tabs/CallsTab";
import { CoachingTab } from "./tabs/CoachingTab";
import { FactsTab } from "./tabs/FactsTab";
import { ObjectionsTab } from "./tabs/ObjectionsTab";
import { PrepareTab } from "./tabs/PrepareTab";
import {
  callNumbers,
  evidenceIds,
  LEAD_TABS,
  pairObjections,
  parseLeadTab,
  tabCounts,
  tabSearch,
  type AnsweredFilter,
  type JumpTarget,
  type LeadTab,
  type ResultFilter,
} from "./tabsLogic";
import "./lead.css";

export const openLeadKey = (leadId: string) => ["open_lead", leadId] as const;

export function LeadPage() {
  const { leadId = "" } = useParams();
  const q = useQuery<OpenLead, AppError>({
    queryKey: openLeadKey(leadId),
    queryFn: ({ signal }) => api.open_lead({ p_lead_id: leadId }, { signal }),
  });
  // the line of a lead just loaded again, shown above it for this visit
  const [loaded, setLoaded] = useState<{ leadId: string; note: string } | null>(null);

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
    if (q.error.kind === "not_found" || q.error.kind === "invalid_input") {
      const onOpen = (note: string) => {
        setLoaded({ leadId, note });
        void q.refetch();
      };
      return <LeadNotFound key={leadId} leadId={leadId} onOpen={onOpen} />;
    }
    return <LeadError error={q.error} onRetry={() => void q.refetch()} leadId={leadId} />;
  }
  // keyed by lead: filters, folded rows and loaded activity pages belong to one lead
  const record = <LeadRecord key={q.data.lead.lead_id} data={q.data} />;
  if (loaded?.leadId !== q.data.lead.lead_id) return record;
  return (
    <>
      <p className="callout" role="status" data-testid="lead-loaded-note">
        Lead loaded. {loaded.note}
      </p>
      {record}
    </>
  );
}

export { LeadPage as Component };

function LeadNotFound({ leadId, onOpen }: { leadId: string; onOpen: (note: string) => void }) {
  usePageTitle("Lead not found");
  const plain = (
    <EmptyState
      page
      icon="search"
      title="Lead not found"
      body="There is no lead with this ID that you can open. Check the ID, or find the lead in the leads list. An older lead with no recent activity may no longer be kept in the dashboard; it returns after its next call, form or sale."
      actions={
        <Link className="btn btn-p" to="/leads">
          Go to leads
        </Link>
      }
    />
  );
  const id = loadableId(leadId);
  return (
    <div data-testid="lead-not-found">
      {id ? <LoadLeadPanel page leadId={id} title="Lead not found" fallback={plain} onOpen={onOpen} /> : plain}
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
  const [search, setSearch] = useSearchParams();
  const { tab: fromAddress, rewrite } = parseLeadTab(search);
  const here = search.toString();
  // A tab chosen here shows at once; the address catches up a moment later (navigation renders as a
  // transition). Until it does, a second key press must start from the tab now shown, not from the
  // one the address still names, or it is lost. Once the address changes, the address decides.
  const [chosen, setChosen] = useState<{ tab: LeadTab; from: string } | null>(null);
  const tab = chosen && chosen.from === here ? chosen.tab : fromAddress;
  useEffect(() => setChosen(null), [here]);
  const { lead } = data;
  const canMark = canMarkPromises(me, lead);
  const sub = [lead.role_domain, lead.experience_band, lead.city ? `in ${lead.city}` : null].filter(Boolean).join(", ");

  // what each tab keeps while another tab is shown (the panels unmount when hidden)
  const [showClosed, setShowClosed] = useState(false);
  const [dialFilter, setDialFilter] = useState<DialFilter>("all");
  const [dialsExpanded, setDialsExpanded] = useState(false);
  const [objFilter, setObjFilter] = useState<ResultFilter>("all");
  const [qFilter, setQFilter] = useState<AnsweredFilter>("all");
  const [jump, setJump] = useState<JumpTarget | null>(null);
  const pages = useActivityPages(data);

  const evidence = useMemo(() => evidenceIds(data.not_enrolled), [data.not_enrolled]);
  const objections = useMemo(() => pairObjections(data.items, data.exchanges, callNumbers(data), evidence), [data, evidence]);
  const counts = tabCounts(data, objections, { loaded: pages.rows.length, more: pages.hasMore });
  const tabs = LEAD_TABS.map((t) => ({ ...t, count: counts[t.id] }));

  // an old or unknown tab name: written once in its plain form, without a history entry
  useEffect(() => {
    if (rewrite) setSearch(tabSearch(search, tab), { replace: true });
  }, [rewrite, search, setSearch, tab]);

  const select = (id: LeadTab, replace: boolean) => {
    if (id === tab) return;
    setChosen({ tab: id, from: here });
    setSearch(tabSearch(search, id), { replace });
  };
  const onTab = (id: string, via: TabVia) => select(id as LeadTab, via === "key");

  /** Another tab's section, with focus on its heading ("Open in Prepare", "Evidence in Coaching"). */
  const goTo = (id: LeadTab, target: JumpTarget) => {
    select(id, false);
    setJump(target);
  };
  const jumped = useCallback(() => setJump(null), []);

  // after a switch, a panel that starts above the pinned bar is brought up to just under it
  const shownTab = useRef(tab);
  useEffect(() => {
    if (shownTab.current === tab) return;
    shownTab.current = tab;
    if (jump) return;
    const panel = document.getElementById(`lead-tab-panel-${tab}`);
    const bar = document.querySelector<HTMLElement>("[data-testid=case-bar]");
    if (!panel || !bar || getComputedStyle(bar).position !== "sticky") return;
    if (cssRect(panel).top < cssRect(bar).bottom) panel.scrollIntoView?.({ block: "start" });
  }, [tab, jump]);

  return (
    <div className="lead-page" data-testid="lead-page">
      <PageHeader
        title={`Lead ${lead.lead_id}`}
        sub={sub || undefined}
        crumbs={[{ label: "Leads", to: "/leads" }, { label: `Lead ${lead.lead_id}` }]}
        actions={<ExportLeadButton leadId={lead.lead_id} />}
      />
      <CaseBar data={data} onOpenPromises={() => goTo("prepare", "promises")}>
        <Tabs label="Lead" tabs={tabs} selected={tab} onSelect={onTab} idPrefix="lead-tab" className="lead-tabs" />
      </CaseBar>
      <div className="lead-panels">
        <TabPanel id="prepare" selected={tab} idPrefix="lead-tab">
          <PrepareTab
            data={data}
            canMark={canMark}
            objections={objections}
            evidence={evidence}
            showClosed={showClosed}
            onShowClosed={setShowClosed}
            jump={jump}
            onJumped={jumped}
            onJump={goTo}
          />
        </TabPanel>
        <TabPanel id="objections" selected={tab} idPrefix="lead-tab">
          <ObjectionsTab data={data} objections={objections} evidence={evidence} objFilter={objFilter} onObjFilter={setObjFilter} qFilter={qFilter} onQFilter={setQFilter} />
        </TabPanel>
        <TabPanel id="calls" selected={tab} idPrefix="lead-tab">
          <CallsTab
            data={data}
            objections={objections}
            evidence={evidence}
            filter={dialFilter}
            expanded={dialsExpanded}
            onFilter={setDialFilter}
            onExpanded={setDialsExpanded}
          />
        </TabPanel>
        <TabPanel id="coaching" selected={tab} idPrefix="lead-tab">
          <CoachingTab data={data} evidence={evidence} jump={jump} onJumped={jumped} />
        </TabPanel>
        <TabPanel id="facts" selected={tab} idPrefix="lead-tab">
          <FactsTab data={data} canMark={canMark} pages={pages} />
        </TabPanel>
      </div>
      {/* keyed by lead: the page is reused for a cached lead, the chat must start afresh */}
      <LeadChat key={lead.lead_id} data={data} />
    </div>
  );
}
