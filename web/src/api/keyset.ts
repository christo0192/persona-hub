/**
 * Keyset paging for list functions that return {rows, next_cursor[, total]}: one query whose
 * pages are appended by "Load more". A cursor the server refuses (invalid_cursor, for example
 * after the sort changed) restarts the list from the first page.
 *
 *   const leads = useKeysetList(["list_leads", filters, sort], (cursor, signal) =>
 *     api.list_leads({ p_filters: filters, p_sort: sort, p_cursor: cursor, p_size: 50 }, { signal }));
 *   leads.rows, leads.total, leads.hasNextPage, leads.fetchNextPage()
 */
import { useEffect } from "react";
import { useInfiniteQuery, type QueryKey } from "@tanstack/react-query";
import type { AppError } from "./errors";

export interface KeysetPage<Row> {
  rows: Row[];
  next_cursor: string | null;
  total?: number;
  /** The server's IST date, for lists that send it (list_leads). */
  today?: string;
}

export function useKeysetList<Row>(
  key: QueryKey,
  fetchPage: (cursor: string | null, signal: AbortSignal) => Promise<KeysetPage<Row>>,
  opts: { enabled?: boolean } = {},
) {
  const q = useInfiniteQuery<KeysetPage<Row>, AppError, { pages: KeysetPage<Row>[] }, QueryKey, string | null>({
    queryKey: key,
    queryFn: ({ pageParam, signal }) => fetchPage(pageParam, signal),
    initialPageParam: null,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    enabled: opts.enabled ?? true,
  });

  const badCursor = q.error?.kind === "invalid_input" && q.error.code === "invalid_cursor";
  const { refetch } = q;
  useEffect(() => {
    if (badCursor) void refetch();
  }, [badCursor, refetch]);

  const pages = q.data?.pages ?? [];
  return {
    ...q,
    rows: pages.flatMap((p) => p.rows),
    total: pages[0]?.total ?? null,
    today: pages[0]?.today ?? null,
  };
}
