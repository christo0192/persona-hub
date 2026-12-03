/**
 * Filter bar parts for list screens (the prototype's leads toolbar):
 *   <FilterBar label="Filter leads">
 *     <SearchFilter label="Lead ID" value={q} onChange={setQ} />
 *     <CheckboxTreeFilter label="Lead status" groups={tree} selected={sel} onChange={setSel} />
 *     <SelectFilter label="Stage" value={stage} onChange={setStage} options={[...]} allLabel="All stages" />
 *   </FilterBar>
 * Every control is labelled; values are plain strings so they map to URL search params.
 */
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { fmt } from "../lib/format";
import { Icon } from "./Icon";

export function FilterBar({ label, children }: { label: string; children: ReactNode }) {
  return (
    <form className="toolbar" aria-label={label} role="search" onSubmit={(e) => e.preventDefault()}>
      {children}
    </form>
  );
}

export function SearchFilter({
  label,
  value,
  onChange,
  placeholder,
}: {
  label: string;
  value: string;
  onChange: (v: string) => void;
  placeholder?: string;
}) {
  const id = useId();
  return (
    <div className="tsearch">
      <Icon name="search" size={16} />
      <label className="vh" htmlFor={id}>
        {label}
      </label>
      <input
        id={id}
        type="search"
        value={value}
        placeholder={placeholder ?? label}
        autoComplete="off"
        spellCheck={false}
        onChange={(e) => onChange(e.target.value)}
      />
    </div>
  );
}

export interface SelectOption {
  value: string;
  label: string;
  count?: number;
}

export function SelectFilter({
  label,
  value,
  onChange,
  options,
  allLabel,
}: {
  label: string;
  value: string;
  onChange: (v: string) => void;
  options: SelectOption[];
  /** The "no filter" choice, e.g. "All stages". Its value is "". */
  allLabel?: string;
}) {
  const id = useId();
  return (
    <div className="fsel">
      <label className="vh" htmlFor={id}>
        {label}
      </label>
      <select id={id} value={value} onChange={(e) => onChange(e.target.value)}>
        {allLabel ? <option value="">{allLabel}</option> : null}
        {options.map((o) => (
          <option key={o.value} value={o.value}>
            {o.count != null ? `${o.label} (${fmt(o.count)})` : o.label}
          </option>
        ))}
      </select>
    </div>
  );
}

export interface TreeGroup {
  id: string;
  label: string;
  count?: number;
  children?: { id: string; label: string; count?: number }[];
}

/** Leaf ids of a tree: a group without children is itself a leaf. */
export function treeLeaves(groups: TreeGroup[]): string[] {
  return groups.flatMap((g) => (g.children?.length ? g.children.map((c) => c.id) : [g.id]));
}

/**
 * What the button says is checked, in words: "All", "None", the name of the one choice when
 * exactly one group (all of it) or one single box is checked ("Not interested"), else "2 of 5".
 */
export function treeSummary(groups: TreeGroup[], selected: Set<string>): string {
  const leaves = treeLeaves(groups);
  const on = leaves.filter((id) => selected.has(id));
  if (!on.length) return "None";
  if (on.length === leaves.length) return "All";
  for (const g of groups) {
    const ids = g.children?.length ? g.children.map((c) => c.id) : [g.id];
    if (ids.length === on.length && ids.every((id) => selected.has(id))) return g.label;
  }
  if (on.length === 1) {
    const kid = groups.flatMap((g) => g.children ?? []).find((c) => c.id === on[0]);
    if (kid) return kid.label;
  }
  return `${fmt(on.length)} of ${fmt(leaves.length)}`;
}

/**
 * A disclosure button that opens a panel of checkboxes with "Check all" and "Clear"
 * (the "Lead status" filter). Selection is a set of leaf ids.
 */
export function CheckboxTreeFilter({
  label,
  groups,
  selected,
  onChange,
}: {
  label: string;
  groups: TreeGroup[];
  selected: Set<string>;
  onChange: (next: Set<string>) => void;
}) {
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const wrap = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const leaves = treeLeaves(groups);
  const summary = treeSummary(groups, selected);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: PointerEvent) => {
      if (wrap.current && !wrap.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpen(false);
        button.current?.focus();
      }
    };
    document.addEventListener("pointerdown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const toggle = (ids: string[], on: boolean) => {
    const next = new Set(selected);
    ids.forEach((id) => (on ? next.add(id) : next.delete(id)));
    onChange(next);
  };

  return (
    <div className="lsf" ref={wrap}>
      <button
        ref={button}
        type="button"
        className="btn lsb"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((o) => !o)}
      >
        <span>
          {label}: {summary}
        </span>
        <Icon name="chevDown" size={16} />
      </button>
      <div className="lsp" id={panelId} hidden={!open} role="group" aria-label={label}>
        <div className="lsp-a">
          <button type="button" className="btn btn-sm btn-ghost" onClick={() => onChange(new Set(leaves))}>
            Check all
          </button>
          <button type="button" className="btn btn-sm btn-ghost" onClick={() => onChange(new Set())}>
            Clear
          </button>
        </div>
        {groups.map((g) => {
          const kids = g.children ?? [];
          const ids = kids.length ? kids.map((k) => k.id) : [g.id];
          const on = ids.filter((id) => selected.has(id)).length;
          return (
            <div key={g.id}>
              <TreeRow
                label={g.label}
                count={g.count}
                checked={on === ids.length}
                mixed={on > 0 && on < ids.length}
                onToggle={(v) => toggle(ids, v)}
              />
              {kids.map((k) => (
                <TreeRow
                  key={k.id}
                  kid
                  label={k.label}
                  count={k.count}
                  checked={selected.has(k.id)}
                  onToggle={(v) => toggle([k.id], v)}
                />
              ))}
            </div>
          );
        })}
      </div>
    </div>
  );
}

function TreeRow({
  label,
  count,
  checked,
  mixed,
  kid,
  onToggle,
}: {
  label: string;
  count?: number;
  checked: boolean;
  mixed?: boolean;
  kid?: boolean;
  onToggle: (on: boolean) => void;
}) {
  const ref = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (ref.current) ref.current.indeterminate = !!mixed;
  }, [mixed]);
  return (
    <label className={kid ? "lsr kid" : "lsr"}>
      <input ref={ref} type="checkbox" checked={checked} onChange={(e) => onToggle(e.target.checked)} />
      <span className="lsr-t">{label}</span>
      {count != null ? <span className="lsr-n">{fmt(count)}</span> : null}
    </label>
  );
}
