import { describe, expect, it } from "vitest";
import type { Me } from "../api/types";
import { personaClass, personaSlot } from "../components/PersonaMark";
import { profileLines } from "../shell/profile";
import { fmt, longDay, pct, shortDay, timeIst } from "./format";
import { leadsHref, parseLeadsSearch } from "./leadsLink";

const me: Me = {
  user_id: "u",
  email: "a.b@example.test",
  person_id: 13,
  name: "Advisor One",
  role: "pa",
  pod: "Pod North",
  manager: { person_id: 1, name: "Manager One" },
  reports: 0,
  scope: "own",
  leads_in_scope: 1234,
  maintenance: false,
  today: "2026-12-02",
};

describe("profileLines", () => {
  it("PA: role and pod with the manager, own leads", () => {
    expect(profileLines(me)).toEqual({ name: "Advisor One", where: "PA, Pod North, reports to Manager One", sees: "Sees own leads: 1,234" });
  });
  it("manager: team size", () => {
    expect(profileLines({ ...me, role: "manager", reports: 5, manager: null, scope: "team" })).toEqual({
      name: "Advisor One",
      where: "Manager, Pod North, 5 PAs",
      sees: "Sees the team's leads: 1,234",
    });
  });
  it("leadership and admin without an HR row show the email", () => {
    const p = profileLines({ ...me, role: "leadership", name: null, pod: null, manager: null, scope: "all" });
    expect(p).toEqual({ name: "a.b@example.test", where: "Leadership, all pods", sees: "Sees every lead: 1,234" });
    expect(profileLines({ ...me, role: "admin", scope: "all" }).where).toBe("Admin, all pods");
  });
});

describe("persona mark slots come from the code only", () => {
  it("maps P01..P10 to slots 1..10 and wraps after", () => {
    expect(personaSlot("P01")).toBe(1);
    expect(personaSlot("P10")).toBe(10);
    expect(personaSlot("P11")).toBe(1);
    expect(personaSlot("P23")).toBe(3);
    expect(personaClass("P07")).toBe("h-P07");
  });
  it("gives groups and junk no colour", () => {
    for (const c of ["PROV", "NCP", "LOG", "NMP", "INSUF", null, "", "P00", "X01"]) expect(personaSlot(c)).toBeNull();
    expect(personaClass("PROV")).toBe("");
  });
});

describe("leads links mirror list_leads filters", () => {
  it("round-trips", () => {
    const filters = { buckets: ["dcd", "fu"] as const, statuses: ["Follow up, callback"], todo: "today" as const, pa: 7, pod: "Pod North", enrolled: true };
    const href = leadsHref({ ...filters, buckets: [...filters.buckets] }, "last_call");
    expect(href).toBe("/leads?buckets=dcd&buckets=fu&statuses=Follow+up%2C+callback&todo=today&enrolled=true&pa=7&pod=Pod+North&sort=last_call");
    expect(parseLeadsSearch(href.slice("/leads".length))).toEqual({
      filters: { buckets: ["dcd", "fu"], statuses: ["Follow up, callback"], todo: "today", pa: 7, pod: "Pod North", enrolled: true },
      sort: "last_call",
    });
  });
  it("ignores bad values", () => {
    expect(parseLeadsSearch("?todo=later&pa=abc&sort=evil&enrolled=maybe")).toEqual({ filters: {}, sort: "priority" });
    expect(leadsHref()).toBe("/leads");
  });
});

describe("format", () => {
  it("formats numbers, percentages and IST dates", () => {
    expect(fmt(12480)).toBe("12,480");
    expect(pct(312, 12480)).toBe("2.5%");
    expect(pct(1, 0)).toBe("No rate");
    expect(longDay("2026-12-02")).toBe("Wednesday 2 December");
    expect(shortDay("2026-11-28")).toBe("28 Nov");
    expect(timeIst("2026-12-02T08:30:00Z")).toBe("14:00");
  });
});

describe("profileLines when teams come from the pod mapping", () => {
  const mgr = { ...me, role: "manager" as const, reports: 12, manager: null, scope: "team" as const, team_source: "pod" as const };
  it("names the pods a manager leads", () => {
    expect(profileLines({ ...mgr, leads_pods: ["Pod Alpha"] }).where).toBe("Manager, leads Pod Alpha, 12 PAs");
    expect(profileLines({ ...mgr, leads_pods: ["Pod Alpha", "Pod Beta"] }).where).toBe("Manager, leads Pod Alpha and Pod Beta, 12 PAs");
    expect(profileLines({ ...mgr, reports: 0, leads_pods: [] }).where).toBe("Manager, leads no pod");
  });
  it("PA and HR mode unchanged", () => {
    expect(profileLines({ ...me, team_source: "pod", leads_pods: [] }).where).toBe("PA, Pod North, reports to Manager One");
    expect(profileLines({ ...mgr, team_source: "hr", leads_pods: [] }).where).toBe("Manager, Pod North, 12 PAs");
  });
});
