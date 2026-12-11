/**
 * Invented rows for Home's work tables, in the shape of home_breakdown.by_pod and by_owner
 * (server "today" 2026-12-02). dcd is the count of leads in the dcd status bucket (Discovery call
 * done); the *_OLD rows are what a server without that count returns (the key left out).
 */
import type { HomeBreakdown, OwnerRow, PodRow } from "../api/types";
import { BREAKDOWN } from "./fakes";

const COUNTS = { promises_due: 2, going_quiet: 3, ready_to_enrol: 4, enrolled: 5, enrolled_this_month: 1, calls: 96 };

export const HOME_PODS: PodRow[] = [
  { pod: "Pod North", owners: 9, leads: 400, my_leads: 310, dcd: 1234, calls_today: 61, ...COUNTS },
  { pod: "Pod South", owners: 7, leads: 250, my_leads: 180, dcd: 0, calls_today: 22, ...COUNTS },
  { pod: null, owners: 1, leads: 12, my_leads: 9, dcd: 4, calls_today: 1, ...COUNTS },
];

export const HOME_OWNERS: OwnerRow[] = [
  { person_id: 12, name: "Advisor 12", pod: "Pod North", leads: 40, my_leads: 31, dcd: 12, calls_today: 6, ...COUNTS },
  { person_id: 19, name: "Advisor 19", pod: "Pod North", leads: 30, my_leads: 20, dcd: 0, calls_today: 4, ...COUNTS },
  { person_id: null, name: null, pod: null, leads: 5, my_leads: 4, dcd: 3, calls_today: 0, ...COUNTS },
];

/** The same rows from a server that does not send dcd yet. */
export const HOME_PODS_OLD: PodRow[] = HOME_PODS.map(({ dcd: _dcd, ...r }) => r);
export const HOME_OWNERS_OLD: OwnerRow[] = HOME_OWNERS.map(({ dcd: _dcd, ...r }) => r);

export const HOME_BREAKDOWN_TEAMS: HomeBreakdown = { ...BREAKDOWN, by_pod: HOME_PODS, by_owner: HOME_OWNERS };
