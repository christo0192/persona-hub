/**
 * The records table (.dt) on TanStack Table, with optional virtual rows (TanStack Virtual) and a
 * keyset "Load more" footer. The first column is the row header. Below 640px the prototype's CSS
 * turns each row into a labelled block, using each cell's data-l label.
 *
 *   <DataTable caption="Leads" columns={cols} rows={rows} getRowId={r => r.lead_id}
 *              rowHref={r => `/leads/${r.lead_id}`} virtual={{ maxHeight: 640, estimateRowHeight: 64 }}
 *              footer={{ shown: rows.length, total, hasMore, loadingMore, onLoadMore }} />
 */
import { useMemo, useRef, type MouseEvent, type ReactNode } from "react";
import { flexRender, getCoreRowModel, useReactTable, type ColumnDef } from "@tanstack/react-table";
import { useVirtualizer } from "@tanstack/react-virtual";
import { useNavigate } from "react-router-dom";
import { fmt } from "../lib/format";
import { Icon } from "./Icon";
import { measureCss, observeCssRect } from "./virtualCss";

export interface Column<T> {
  id: string;
  header: string;
  cell: (row: T) => ReactNode;
  /** Right-aligned figures. */
  num?: boolean;
  className?: string;
  /** Header text only for screen readers. */
  hideHeader?: boolean;
  /** When set, the header is a sort button for this key. */
  sortKey?: string;
  /** Help text shown on hover over the header. */
  title?: string;
  /** The header's accessible name when the visible header is short (an abbreviation). */
  ariaLabel?: string;
}

export interface TableFooter {
  shown: number;
  total?: number | null;
  hasMore: boolean;
  loadingMore: boolean;
  onLoadMore: () => void;
  /** Words for the rows, e.g. "leads". */
  noun?: string;
  extra?: ReactNode;
}

interface Meta {
  num?: boolean;
  className?: string;
  hideHeader?: boolean;
  sortKey?: string;
  title?: string;
  ariaLabel?: string;
  label: string;
}

export function DataTable<T>({
  caption,
  columns,
  rows,
  getRowId,
  rowHref,
  className,
  virtual,
  sort,
  onSort,
  footer,
  testId,
}: {
  caption: string;
  columns: Column<T>[];
  rows: T[];
  getRowId: (row: T) => string;
  rowHref?: (row: T) => string | undefined;
  className?: string;
  virtual?: { maxHeight: number; estimateRowHeight: number };
  sort?: { key: string; dir: "asc" | "desc" };
  onSort?: (key: string) => void;
  footer?: TableFooter;
  testId?: string;
}) {
  const navigate = useNavigate();
  const scroller = useRef<HTMLDivElement>(null);

  const defs = useMemo<ColumnDef<T>[]>(
    () =>
      columns.map((c) => ({
        id: c.id,
        header: c.header,
        cell: (ctx) => c.cell(ctx.row.original),
        meta: { num: c.num, className: c.className, hideHeader: c.hideHeader, sortKey: c.sortKey, title: c.title, ariaLabel: c.ariaLabel, label: c.header } satisfies Meta,
      })),
    [columns],
  );

  const table = useReactTable({ data: rows, columns: defs, getCoreRowModel: getCoreRowModel(), getRowId: (r) => getRowId(r) });
  const tableRows = table.getRowModel().rows;

  const virtualizer = useVirtualizer({
    count: virtual ? tableRows.length : 0,
    getScrollElement: () => scroller.current,
    estimateSize: () => virtual?.estimateRowHeight ?? 56,
    overscan: 8,
    // measured in CSS px, so the scaled desktop UI sizes rows and the scroll box right (virtualCss.ts)
    measureElement: measureCss,
    observeElementRect: observeCssRect,
  });
  const items = virtual ? virtualizer.getVirtualItems() : [];
  const padTop = virtual && items.length ? (items[0]?.start ?? 0) : 0;
  const padBottom = virtual && items.length ? virtualizer.getTotalSize() - (items[items.length - 1]?.end ?? 0) : 0;
  const visible = virtual ? items.map((v) => tableRows[v.index]).filter((r) => r !== undefined) : tableRows;

  const onRowClick = (e: MouseEvent<HTMLTableRowElement>, href: string | undefined) => {
    if (!href) return;
    if ((e.target as HTMLElement).closest("a,button,input,select,label")) return;
    navigate(href);
  };

  const cls = (m: Meta) => [m.num ? "num" : "", m.className ?? ""].filter(Boolean).join(" ") || undefined;

  return (
    <>
      <div
        className={virtual ? "tw virt" : "tw"}
        ref={scroller}
        style={virtual ? { maxHeight: virtual.maxHeight } : undefined}
        data-testid={testId}
      >
        <table className={["dt", className].filter(Boolean).join(" ")}>
          <caption className="vh">{caption}</caption>
          <thead>
            {table.getHeaderGroups().map((hg) => (
              <tr key={hg.id}>
                {hg.headers.map((h) => {
                  const m = h.column.columnDef.meta as Meta;
                  const on = sort && m.sortKey && sort.key === m.sortKey;
                  return (
                    <th
                      key={h.id}
                      scope="col"
                      className={cls(m)}
                      title={m.title}
                      aria-label={m.ariaLabel}
                      aria-sort={on ? (sort.dir === "asc" ? "ascending" : "descending") : undefined}
                    >
                      {m.sortKey && onSort ? (
                        <button type="button" className="sortb" onClick={() => onSort(m.sortKey as string)}>
                          {m.label}
                          <Icon name={on ? (sort.dir === "asc" ? "up" : "down") : "sort"} size={14} />
                        </button>
                      ) : m.hideHeader ? (
                        <span className="vh">{m.label}</span>
                      ) : (
                        flexRender(h.column.columnDef.header, h.getContext())
                      )}
                    </th>
                  );
                })}
              </tr>
            ))}
          </thead>
          <tbody>
            {padTop > 0 ? (
              <tr aria-hidden="true" className="vpad">
                <td colSpan={columns.length} style={{ height: padTop }} />
              </tr>
            ) : null}
            {visible.map((row, i) => {
              const href = rowHref?.(row.original);
              const vItem = virtual ? items[i] : undefined;
              return (
                <tr
                  key={row.id}
                  className={href ? "clk" : undefined}
                  onClick={href ? (e) => onRowClick(e, href) : undefined}
                  data-index={vItem?.index}
                  ref={virtual ? virtualizer.measureElement : undefined}
                >
                  {row.getVisibleCells().map((cell, ci) => {
                    const m = cell.column.columnDef.meta as Meta;
                    const content = <div className="cv">{flexRender(cell.column.columnDef.cell, cell.getContext())}</div>;
                    return ci === 0 ? (
                      <th key={cell.id} scope="row" className={cls(m)} data-l={m.ariaLabel ?? m.label}>
                        {content}
                      </th>
                    ) : (
                      <td key={cell.id} className={cls(m)} data-l={m.hideHeader ? "" : (m.ariaLabel ?? m.label)}>
                        {content}
                      </td>
                    );
                  })}
                </tr>
              );
            })}
            {padBottom > 0 ? (
              <tr aria-hidden="true" className="vpad">
                <td colSpan={columns.length} style={{ height: padBottom }} />
              </tr>
            ) : null}
          </tbody>
        </table>
      </div>
      {footer ? <TableFoot {...footer} /> : null}
    </>
  );
}

export function TableFoot({ shown, total, hasMore, loadingMore, onLoadMore, noun = "rows", extra }: TableFooter) {
  return (
    <div className="tfoot">
      <p>
        {total != null ? `Showing ${fmt(shown)} of ${fmt(total)} ${noun}` : `Showing ${fmt(shown)} ${noun}`}
        {extra}
      </p>
      {hasMore ? (
        <button type="button" className="btn btn-sm" onClick={onLoadMore} disabled={loadingMore} aria-busy={loadingMore}>
          {loadingMore ? "Loading" : "Load more"}
        </button>
      ) : null}
    </div>
  );
}
