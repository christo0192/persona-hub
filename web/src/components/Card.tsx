import { useId, type ReactNode } from "react";

/**
 * A panel (.card): heading, optional one-line subtitle and actions, then the body.
 * `flush` drops the body padding (tables and lists that run edge to edge).
 */
export function Card({
  title,
  sub,
  actions,
  flush,
  foot,
  className,
  children,
  testId,
}: {
  title: ReactNode;
  sub?: ReactNode;
  actions?: ReactNode;
  flush?: boolean;
  foot?: ReactNode;
  className?: string;
  children: ReactNode;
  testId?: string;
}) {
  const id = useId();
  return (
    <section className={["card", className].filter(Boolean).join(" ")} aria-labelledby={id} data-testid={testId}>
      <div className="card-h">
        <div className="card-ht">
          <h2 id={id}>{title}</h2>
          {sub ? <p className="card-s">{sub}</p> : null}
        </div>
        {actions ? <div className="card-a">{actions}</div> : null}
      </div>
      {flush ? children : <div className="card-b">{children}</div>}
      {foot}
    </section>
  );
}
