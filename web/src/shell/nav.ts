/** Sidebar navigation. Admin and Ops appear by role (the pages check the role again). */
import type { AppRole } from "../api/types";
import { canSee } from "../auth/guard";
import type { IconName } from "../components/Icon";

export interface NavItem {
  to: string;
  label: string;
  icon: IconName;
  /** Other paths that light this item, e.g. a lead page lights "Leads". */
  match: string[];
}

export const MAIN_NAV: NavItem[] = [
  { to: "/", label: "Home", icon: "home", match: [] },
  { to: "/my-leads", label: "My leads", icon: "clip", match: [] },
  { to: "/leads", label: "Leads", icon: "users", match: ["/leads/"] },
  { to: "/personas", label: "Personas", icon: "contact", match: ["/personas/"] },
  { to: "/calls", label: "Recent calls", icon: "phone", match: ["/calls/"] },
];

export const ADMIN_NAV: NavItem[] = [
  { to: "/admin", label: "Admin", icon: "shield", match: ["/admin/"] },
  { to: "/ops", label: "Ops", icon: "activity", match: ["/ops/"] },
];

export function navFor(role: AppRole): { main: NavItem[]; admin: NavItem[]; adminHeading: string } {
  const admin = ADMIN_NAV.filter((i) => canSee(role, i.to === "/ops" ? "ops" : "admin"));
  return { main: MAIN_NAV, admin, adminHeading: role === "leadership" ? "Leadership" : "Admin" };
}

export function isCurrent(item: NavItem, pathname: string): boolean {
  if (item.to === "/") return pathname === "/";
  return pathname === item.to || item.match.some((m) => pathname.startsWith(m));
}
