import { useEffect, useRef, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { Icon } from "./Icon";

let firstPage = true;

/** Sets the document title to "<page>, Persona Hub". */
export function usePageTitle(title: string): void {
  useEffect(() => {
    document.title = title ? `${title}, Persona Hub` : "Persona Hub";
  }, [title]);
}

/**
 * The page header: optional breadcrumbs, the h1, a one-line subtitle and actions on the right.
 * After in-app navigation the h1 takes focus (as in the prototype), so screen readers hear the
 * new page; on the first page load focus is left alone.
 */
export function PageHeader({
  title,
  sub,
  actions,
  crumbs,
  tile,
  extra,
}: {
  title: string;
  sub?: ReactNode;
  actions?: ReactNode;
  crumbs?: { label: string; to?: string }[];
  tile?: ReactNode;
  extra?: ReactNode;
}) {
  const h1 = useRef<HTMLHeadingElement>(null);
  usePageTitle(title);
  useEffect(() => {
    if (firstPage) {
      firstPage = false;
      return;
    }
    window.scrollTo(0, 0);
    h1.current?.focus({ preventScroll: true });
  }, [title]);

  return (
    <header className="ph">
      {crumbs?.length ? (
        <nav className="crumbs" aria-label="Breadcrumb">
          {crumbs.map((c, i) =>
            i < crumbs.length - 1 && c.to ? (
              <span key={c.label} style={{ display: "contents" }}>
                <Link to={c.to}>{c.label}</Link>
                <Icon name="chevRight" size={14} />
              </span>
            ) : (
              <span key={c.label} aria-current="page">
                {c.label}
              </span>
            ),
          )}
        </nav>
      ) : null}
      <div className="ph-r">
        <div className="ph-t">
          <div className="ph-tt">
            {tile}
            <h1 tabIndex={-1} ref={h1}>
              {title}
            </h1>
          </div>
          {sub ? <p className="ph-s">{sub}</p> : null}
          {extra}
        </div>
        {actions ? <div className="ph-a">{actions}</div> : null}
      </div>
    </header>
  );
}
