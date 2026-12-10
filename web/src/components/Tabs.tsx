/**
 * Tabs with the sliding indicator from the prototype. Arrow keys, Home and End move between
 * tabs; only the selected tab is in the tab order.
 *
 *   <Tabs label="Lead" tabs={[{ id: "overview", label: "Overview" }, ...]} selected={tab} onSelect={setTab} />
 *   <TabPanel id="overview" selected={tab}>...</TabPanel>
 */
import { useLayoutEffect, useRef, type KeyboardEvent, type ReactNode } from "react";

export interface TabDef {
  id: string;
  label: string;
  /** a count after the name: `text` in a badge, then `words` for screen readers ("22" + "items") */
  count?: { text: string; words?: string } | null;
}

/** How a tab was chosen: a click (or Enter or Space on it), or the arrow, Home and End keys. */
export type TabVia = "pointer" | "key";

export function Tabs({
  label,
  tabs,
  selected,
  onSelect,
  idPrefix = "tab",
  className,
}: {
  label: string;
  tabs: TabDef[];
  selected: string;
  onSelect: (id: string, via: TabVia) => void;
  idPrefix?: string;
  className?: string;
}) {
  const bar = useRef<HTMLDivElement>(null);
  const ind = useRef<HTMLSpanElement>(null);
  const animate = useRef(false);

  useLayoutEffect(() => {
    const place = () => {
      const t = bar.current?.querySelector<HTMLElement>('[aria-selected="true"]');
      const i = ind.current;
      if (!t || !i) return;
      if (!animate.current) i.classList.add("now");
      i.style.transform = `translate(${t.offsetLeft}px,${t.offsetTop + t.offsetHeight - 1}px) scaleX(${t.offsetWidth / 100})`;
      if (!animate.current) {
        void i.offsetWidth;
        i.classList.remove("now");
      }
      animate.current = true;
    };
    place();
    window.addEventListener("resize", place);
    return () => window.removeEventListener("resize", place);
  }, [selected, tabs]);

  const onKey = (e: KeyboardEvent<HTMLButtonElement>, index: number) => {
    let next: number | null = null;
    if (e.key === "ArrowRight") next = (index + 1) % tabs.length;
    else if (e.key === "ArrowLeft") next = (index + tabs.length - 1) % tabs.length;
    else if (e.key === "Home") next = 0;
    else if (e.key === "End") next = tabs.length - 1;
    if (next == null) return;
    e.preventDefault();
    const t = tabs[next];
    if (!t) return;
    onSelect(t.id, "key");
    // at once, so a key pressed straight after lands on the tab just chosen
    bar.current?.querySelector<HTMLElement>(`#${idPrefix}-${t.id}`)?.focus();
  };

  return (
    <div className={["tabs", className].filter(Boolean).join(" ")} role="tablist" aria-label={label} ref={bar}>
      {tabs.map((t, i) => (
        <button
          key={t.id}
          type="button"
          className="tab"
          role="tab"
          id={`${idPrefix}-${t.id}`}
          aria-controls={`${idPrefix}-panel-${t.id}`}
          aria-selected={t.id === selected}
          tabIndex={t.id === selected ? 0 : -1}
          onClick={() => onSelect(t.id, "pointer")}
          onKeyDown={(e) => onKey(e, i)}
        >
          {t.label}
          {t.count ? (
            <>
              {" "}
              <span className="tab-n">{t.count.text}</span>
              {t.count.words ? <span className="vh"> {t.count.words}</span> : null}
            </>
          ) : null}
        </button>
      ))}
      <span className="tab-ind" aria-hidden="true" ref={ind} />
    </div>
  );
}

export function TabPanel({
  id,
  selected,
  idPrefix = "tab",
  children,
}: {
  id: string;
  selected: string;
  idPrefix?: string;
  children: ReactNode;
}) {
  return (
    <div className="tp" role="tabpanel" id={`${idPrefix}-panel-${id}`} aria-labelledby={`${idPrefix}-${id}`} tabIndex={0} hidden={id !== selected}>
      {id === selected ? children : null}
    </div>
  );
}
