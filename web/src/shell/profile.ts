/**
 * The sidebar profile block: name, role and pod with the manager, and what the person can see.
 * When teams come from the pod mapping a manager's line names the pods they lead; the server
 * already sends the team pod and manager for everyone else.
 */
import type { Me } from "../api/types";
import { fmt, pl } from "../lib/format";

export interface ProfileLines {
  name: string;
  where: string;
  sees: string;
}

export function profileLines(me: Me): ProfileLines {
  const name = me.name ?? me.email;
  const reportsTo = me.manager?.name ? `, reports to ${me.manager.name}` : "";
  const n = fmt(me.leads_in_scope);
  switch (me.role) {
    case "pa":
      return { name, where: `PA${me.pod ? `, ${me.pod}` : ""}${reportsTo}`, sees: `Sees own leads: ${n}` };
    case "manager": {
      const team = me.reports ? `, ${fmt(me.reports)} ${pl(me.reports, "PA")}` : "";
      if (me.team_source === "pod") {
        const pods = me.leads_pods ?? [];
        const leads = pods.length ? `leads ${joinAnd(pods)}` : "leads no pod";
        return { name, where: `Manager, ${leads}${team}${reportsTo}`, sees: `Sees the team's leads: ${n}` };
      }
      return { name, where: `Manager${me.pod ? `, ${me.pod}` : ""}${team}${reportsTo}`, sees: `Sees the team's leads: ${n}` };
    }
    case "leadership":
      return { name, where: "Leadership, all pods", sees: `Sees every lead: ${n}` };
    case "admin":
      return { name, where: "Admin, all pods", sees: `Sees every lead: ${n}` };
  }
}

/** "A", "A and B", "A, B and C" */
export function joinAnd(items: string[]): string {
  if (items.length <= 1) return items.join("");
  return `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}`;
}
