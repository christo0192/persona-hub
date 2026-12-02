import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { fmt } from "../lib/format";
import { Icon } from "./Icon";

/**
 * The stat band: one surface with hairline dividers, four stats in a row (two below 900px).
 * Each stat is a label, a figure and one line of context. Figures are final on first paint:
 * no count-up animation.
 */
export function StatBand({ children, label }: { children: ReactNode; label?: string }) {
  return (
    <div className="stats" role="group" aria-label={label}>
      {children}
    </div>
  );
}

export function Stat({
  label,
  value,
  sub,
  to,
  testId,
}: {
  label: string;
  /** A number (formatted 12,480) or a node; null shows a placeholder while it loads. */
  value: number | ReactNode;
  sub?: ReactNode;
  to?: string;
  testId?: string;
}) {
  const shown = typeof value === "number" ? fmt(value) : (value ?? <span className="sk sk-v" aria-label="Loading" />);
  const inner = (
    <>
      <span className="stat-l">
        {label}
        {to ? <Icon name="arrowUR" size={14} /> : null}
      </span>
      <span className="stat-v num" data-testid={testId ? `${testId}-value` : undefined}>
        {shown}
      </span>
      {sub ? <span className="stat-s">{sub}</span> : null}
    </>
  );
  return to ? (
    <Link className="stat" to={to} data-testid={testId}>
      {inner}
    </Link>
  ) : (
    <div className="stat" data-testid={testId}>
      {inner}
    </div>
  );
}

/** Placeholder band while the figures load: same size, no numbers. */
export function StatBandLoading({ count = 4 }: { count?: number }) {
  return (
    <div className="stats" aria-hidden="true">
      {Array.from({ length: count }, (_, i) => (
        <div className="stat" key={i}>
          <span className="sk sk-l" />
          <span className="sk sk-v" />
          <span className="sk sk-s" />
        </div>
      ))}
    </div>
  );
}
