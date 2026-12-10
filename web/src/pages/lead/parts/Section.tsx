/**
 * A section of the lead page: a card whose heading has a quiet marker before it and a count after
 * it, an optional right-hand slot (filters, a note) and a one-line sub line under the heading.
 * `flush` lets a table or a list of rows run edge to edge.
 */
import { forwardRef, useId, type ReactNode } from "react";

export const Section = forwardRef<
  HTMLHeadingElement,
  {
    title: ReactNode;
    count?: number | string | null;
    right?: ReactNode;
    sub?: ReactNode;
    flush?: boolean;
    className?: string;
    testId?: string;
    children: ReactNode;
  }
>(function Section({ title, count, right, sub, flush, className, testId, children }, ref) {
  const id = useId();
  return (
    <section className={["card lx", className].filter(Boolean).join(" ")} aria-labelledby={id} data-testid={testId}>
      <div className="lx-h">
        <div className="lx-ht">
          <h2 id={id} ref={ref} tabIndex={ref ? -1 : undefined}>
            {title}
          </h2>
          {count != null ? <span className="cnt">{count}</span> : null}
        </div>
        {right ? <div className="lx-r">{right}</div> : null}
      </div>
      {sub ? <p className="lx-sub">{sub}</p> : null}
      <div className={flush ? "lx-b lx-flush" : "lx-b"}>{children}</div>
    </section>
  );
});
