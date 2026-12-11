/** What both Excel exports share: the About sheet, the words for who and when, progress. */
import type { QueryClient } from "@tanstack/react-query";
import { api, reference } from "../api/functions";
import { keys } from "../api/queries";
import type { DataFreshness, IsoTime, Me, PersonasResult, TaxonomyLabel } from "../api/types";
import { fmt, istDate, timeIst } from "../lib/format";
import { ROLE_LABEL } from "../lib/labels";
import type { Cell, Column, Sheet } from "../lib/xlsx/workbook";

export const ABOUT_SHEET = "About this export";
export const NONE_FOR_LEAD = "None for this lead";
export const INTERNAL_NOTE = "For internal use. Do not share outside the team.";
export const IST_NOTE = "Times are India time (IST).";

export type ExportProgress =
  | { phase: "starting" }
  | { phase: "loading"; sent: number; total: number }
  | { phase: "preparing" }
  | { phase: "building" };

/** The result a button shows: a file that was saved, or a refusal with its message. */
export type ExportOutcome = { kind: "saved"; text: string } | { kind: "refused"; text: string };

export interface ExportControl {
  signal?: AbortSignal;
  onProgress?: (p: ExportProgress) => void;
}

const ABOUT_COLUMNS: Column[] = [
  { header: "Field", kind: "label", width: 28 },
  { header: "Value", kind: "long", width: 80 },
];

export function aboutSheet(rows: Cell[][]): Sheet {
  return { name: ABOUT_SHEET, columns: ABOUT_COLUMNS, rows, freezeHeader: true, autoFilter: false };
}

/** "Synthetic Advisor 001 (PA)": the name, else the email, and the role. */
export function exportedBy(me: Pick<Me, "name" | "email" | "role">): string {
  return `${me.name ?? me.email} (${ROLE_LABEL[me.role]})`;
}

export function scopeWords(me: Pick<Me, "scope">): string {
  return me.scope === "own" ? "Your leads" : me.scope === "team" ? "Your team's leads" : "Every lead";
}

/** "2026-12-10 14-32" in IST, for file names. */
export function fileStamp(at: IsoTime): string {
  return `${istDate(at)} ${timeIst(at).replace(":", "-")}`;
}

/** The rows every About sheet starts with. */
export function aboutHead(kind: string, me: Pick<Me, "name" | "email" | "role" | "scope">, generatedAt: IsoTime, freshness?: DataFreshness | null): Cell[][] {
  const rows: Cell[][] = [
    ["Export", kind],
    ["Exported by", exportedBy(me)],
    ["Exported at (IST)", { at: generatedAt }],
  ];
  if (freshness?.facts_as_of) rows.push(["CRM data as of (IST)", { at: freshness.facts_as_of }]);
  rows.push(["Scope", scopeWords(me)]);
  return rows;
}

/** One note row per sheet with cells cut at the cell limit. */
export function cutNotes(cuts: { sheet: string; count: number }[]): Cell[][] {
  return cuts.map((c) => [
    "Note",
    `${fmt(c.count)} ${c.count === 1 ? "cell" : "cells"} on the sheet "${c.sheet}" ${c.count === 1 ? "was" : "were"} longer than a cell holds: cut, marked [cut].`,
  ]);
}

/** "Yes" / "No" / "" for a flag. */
export function yesNo(v: boolean | null | undefined): string {
  return v == null ? "" : v ? "Yes" : "No";
}

/** True when the error is the user's own cancel (the signal was aborted). */
export function wasCancelled(error: unknown, signal?: AbortSignal): boolean {
  if (signal?.aborted) return true;
  return error instanceof DOMException && error.name === "AbortError";
}

export function cancelled(): DOMException {
  return new DOMException("The export was cancelled.", "AbortError");
}

/**
 * Persona names and category labels from the page's cache (loaded when absent), the data age when
 * known. A list that does not load leaves the codes as they are rather than stopping the export.
 */
export async function lookups(qc: QueryClient, want: { labels?: boolean } = {}): Promise<{
  names: Map<string, string>;
  labels: Map<string, string>;
  freshness: DataFreshness | null;
}> {
  const personas = await qc
    .ensureQueryData<PersonasResult>({ queryKey: keys.personas, queryFn: ({ signal }) => api.personas({ signal }) })
    .catch(() => null);
  const rows = want.labels
    ? await qc.ensureQueryData<TaxonomyLabel[]>({ queryKey: keys.labels, queryFn: ({ signal }) => reference.taxonomy_labels({ signal }) }).catch(() => null)
    : null;
  const names = new Map<string, string>();
  for (const p of personas?.personas ?? []) names.set(p.pid, p.name);
  const labels = new Map<string, string>();
  for (const l of rows ?? []) labels.set(l.code, l.label);
  return { names, labels, freshness: qc.getQueryData<DataFreshness>(keys.freshness) ?? null };
}
