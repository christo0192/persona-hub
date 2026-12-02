/**
 * TanStack Query wiring: the client with the retry policy, query keys, and the hooks the shell
 * and Home use. New screens add their own hooks next to them (see web/README.md).
 */
import { QueryClient, useQuery } from "@tanstack/react-query";
import { AppError, toAppError } from "./errors";
import { api, reference } from "./functions";
import type { ListLeadsArgs, PersonaCode, TaxonomyLabel } from "./types";

/** Seconds to wait before retrying a rate-limited call: polite, and growing. */
export const RATE_LIMIT_RETRY_S = [30, 90];

export function retryPolicy(failureCount: number, error: unknown): boolean {
  const e = toAppError(error);
  if (e.kind === "network") return failureCount < 3;
  if (e.kind === "rate_limited") return failureCount < RATE_LIMIT_RETRY_S.length;
  return false;
}

export function retryDelay(failureCount: number, error: unknown): number {
  const e = toAppError(error);
  if (e.kind === "rate_limited") return 1000 * (RATE_LIMIT_RETRY_S[Math.min(failureCount, RATE_LIMIT_RETRY_S.length - 1)] ?? 60);
  return Math.min(1000 * 2 ** failureCount, 8000);
}

export function createQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: retryPolicy,
        retryDelay,
        staleTime: 60_000,
        refetchOnWindowFocus: false,
      },
      mutations: { retry: false },
    },
  });
}

export const keys = {
  me: ["me"] as const,
  freshness: ["data_freshness"] as const,
  homeCounts: ["home_counts"] as const,
  homeBreakdown: ["home_breakdown"] as const,
  personas: ["personas"] as const,
  labels: ["taxonomy_label"] as const,
  listLeads: (args: ListLeadsArgs) => ["list_leads", args] as const,
};

/** The signed-in user. Errors are AppErrors (not_authorised means: no access page). */
export function useMe(enabled = true) {
  return useQuery<Awaited<ReturnType<typeof api.me>>, AppError>({
    queryKey: keys.me,
    queryFn: ({ signal }) => api.me({ signal }),
    enabled,
    staleTime: 5 * 60_000,
  });
}

/** Data age for the header line; refreshed every five minutes. */
export function useFreshness(enabled = true) {
  return useQuery<Awaited<ReturnType<typeof api.data_freshness>>, AppError>({
    queryKey: keys.freshness,
    queryFn: ({ signal }) => api.data_freshness({ signal }),
    enabled,
    refetchInterval: 5 * 60_000,
    staleTime: 60_000,
  });
}

export function useHomeCounts() {
  return useQuery<Awaited<ReturnType<typeof api.home_counts>>, AppError>({
    queryKey: keys.homeCounts,
    queryFn: ({ signal }) => api.home_counts({ signal }),
  });
}

export function useHomeBreakdown() {
  return useQuery<Awaited<ReturnType<typeof api.home_breakdown>>, AppError>({
    queryKey: keys.homeBreakdown,
    queryFn: ({ signal }) => api.home_breakdown({ signal }),
  });
}

export function useListLeads(args: ListLeadsArgs, enabled = true) {
  return useQuery<Awaited<ReturnType<typeof api.list_leads>>, AppError>({
    queryKey: keys.listLeads(args),
    queryFn: ({ signal }) => api.list_leads(args, { signal }),
    enabled,
  });
}

/** Persona names by code, from api.personas() (names are never in the bundle). */
export function usePersonaNames() {
  const q = useQuery<Awaited<ReturnType<typeof api.personas>>, AppError>({
    queryKey: keys.personas,
    queryFn: ({ signal }) => api.personas({ signal }),
    staleTime: 30 * 60_000,
  });
  const names = new Map<PersonaCode, string>();
  for (const p of q.data?.personas ?? []) names.set(p.pid, p.name);
  return { ...q, names };
}

/** Labels for category, objection theme and approach codes. */
export function useTaxonomyLabels() {
  const q = useQuery<TaxonomyLabel[], AppError>({
    queryKey: keys.labels,
    queryFn: ({ signal }) => reference.taxonomy_labels({ signal }),
    staleTime: 30 * 60_000,
  });
  const labels = new Map<string, string>();
  for (const l of q.data ?? []) labels.set(l.code, l.label);
  return { ...q, labels };
}
