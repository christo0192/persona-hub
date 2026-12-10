/**
 * A section of the lead page: a card whose heading has a quiet marker before it and a count after
 * it, an optional right-hand slot (filters, a note) and a one-line sub line under the heading.
 * `flush` lets a table or a list of rows run edge to edge.
 */
import { forwardRef, useEffect, useId, useRef, type ReactNode } from "react";

/**
 * A heading that can be jumped to from another tab: when `active`, it is scrolled into view (the
 * page's scroll padding keeps it clear of the pinned bar) and takes focus, then `onDone` is called.
 */
export function useJumpTarget(active: boolean, onDone: () => void) {
  const ref = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (!active) return;
    const h = ref.current;
    if (h) {
      h.scrollIntoView?.({ block: "start" });
      h.focus({ preventScroll: true });
    }
    onDone();
  }, [active, onDone]);
  return ref;
}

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
