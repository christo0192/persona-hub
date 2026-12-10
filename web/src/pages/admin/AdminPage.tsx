/**
 * Admin (/admin), for leadership and admins. Sections as tabs (?tab=...); a role sees only the
 * sections docs/api.md lets it use (sections.ts), and never a control it may not use.
 * The route wraps this page in <RequireArea area="admin">; the database checks again.
 */
import { useSearchParams } from "react-router-dom";
import { PageHeader } from "../../components/PageHeader";
import { RequireArea } from "../RequireArea";
import { TabPanel, Tabs } from "../../components/Tabs";
import { useCurrentUser } from "../../shell/MeContext";
import { AccessLogSection } from "./AccessLog";
import { LeadershipSection, OwnersSection, PeopleSection, WorkDaysSection } from "./AccessSections";
import { FactsSection, SnippetsSection } from "./ContentSections";
import { TeamsSection } from "./TeamsSection";
import { adminSections, pickSection, type AdminSectionId } from "./sections";
import "./admin.css";

const BODY: Record<AdminSectionId, () => JSX.Element> = {
  leadership: LeadershipSection,
  people: PeopleSection,
  teams: TeamsSection,
  owners: OwnersSection,
  days: WorkDaysSection,
  facts: FactsSection,
  snippets: SnippetsSection,
  log: AccessLogSection,
};

export function AdminPage() {
  const me = useCurrentUser();
  const [search, setSearch] = useSearchParams();
  const sections = adminSections(me.role);
  const selected = pickSection(me.role, search.get("tab"));

  const onSelect = (id: string) => {
    const next = new URLSearchParams(search);
    next.set("tab", id);
    setSearch(next, { replace: true });
  };

  return (
    <div data-testid="admin-page">
      <PageHeader
        title="Admin"
        sub={me.role === "admin" ? "Who can use Persona Hub, teams and pods, the work calendar, program facts, playbook snippets and the access log" : "Leadership access, program facts, playbook snippets and the access log"}
      />
      {selected ? (
        <>
          <div className="card adm-tabs">
            <Tabs label="Admin sections" tabs={sections.map((s) => ({ id: s.id, label: s.label }))} selected={selected} onSelect={onSelect} idPrefix="adm" />
          </div>
          {sections.map((s) => {
            const Body = BODY[s.id];
            return (
              <TabPanel key={s.id} id={s.id} selected={selected} idPrefix="adm">
                <Body />
              </TabPanel>
            );
          })}
        </>
      ) : null}
    </div>
  );
}

/** The route's page: leadership and admins only (a clear page for everyone else). */
export function Component() {
  return (
    <RequireArea area="admin">
      <AdminPage />
    </RequireArea>
  );
}
