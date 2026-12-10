/**
 * The "Formatted date" filter of the Leads toolbar: a disclosure button like "Lead status" that
 * opens one native radio group:
 *   All dates · M0 · M-1 · M-2 · M-3 and older · No formatted date (only when some lead has none)
 *   · Custom range (native From / To date inputs and Apply)
 * A month chosen by a click, Space or Enter applies at once; a month reached with the arrow keys
 * applies after a short pause, so moving through the options reads the list once, not once per
 * option passed. A custom range applies on Apply (or Enter in a date field). Month names and counts
 * come from the server's options (lead_filter_options.entry_months), never from the browser's clock.
 */
import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import type { EntryMonth, EntryMonthOption, IsoDate, LeadFilters } from "../api/types";
import { ENTRY_HELP, ENTRY_MONTHS, entryFilterWords, entryOptionLabel, isIsoDate } from "../lib/entryDate";
import { fmt, pl } from "../lib/format";
import { useDisclosure } from "./disclosure";
import { Icon } from "./Icon";

export type EntryFilter = Pick<LeadFilters, "entry_month" | "entry_from" | "entry_to">;

type Choice = "all" | EntryMonth | "range";

/** How long a month reached with the arrow keys waits before it applies. */
export const ARROW_APPLY_MS = 250;

const ARROWS = new Set(["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"]);

const LOWEST: IsoDate = "2000-01-01";
const HIGHEST: IsoDate = "2100-12-31";

export function DateRangeFilter({
  label = "Formatted date",
  options,
  dates,
  value,
  onChange,
}: {
  label?: string;
  options: readonly EntryMonthOption[];
  dates?: { min: IsoDate | null; max: IsoDate | null } | null;
  value: EntryFilter;
  /** The new date filter; {} is "All dates". */
  onChange: (next: EntryFilter) => void;
}) {
  const { open, toggle, wrap, button } = useDisclosure<HTMLDivElement, HTMLButtonElement>();
  const panelId = useId();
  const name = useId();
  const fromId = useId();
  const toId = useId();
  const msgId = useId();
  const helpId = useId();

  const applied: Choice = value.entry_month ?? (value.entry_from || value.entry_to ? "range" : "all");
  // "Custom range" chosen but not applied yet; the drafts of its two dates.
  const [custom, setCustom] = useState(false);
  const [from, setFrom] = useState(value.entry_from ?? "");
  const [to, setTo] = useState(value.entry_to ?? "");
  const [tried, setTried] = useState(false);
  // a month reached with the arrow keys, shown as checked while it waits to apply
  const [pending, setPending] = useState<Choice | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  // set by an arrow key press, read by the change it causes
  const byArrow = useRef(false);

  const cancel = () => {
    if (timer.current != null) clearTimeout(timer.current);
    timer.current = null;
  };

  // nothing applies after the filter is gone
  useEffect(() => cancel, []);

  // a change from outside (Clear filters, a link, Back) resets the drafts
  useEffect(() => {
    setCustom(false);
    setFrom(value.entry_from ?? "");
    setTo(value.entry_to ?? "");
    setTried(false);
    setPending(null);
  }, [value.entry_month, value.entry_from, value.entry_to]);

  const chosen: Choice = custom ? "range" : (pending ?? applied);
  const shown = ENTRY_MONTHS.map((code) => options.find((o) => o.code === code)).filter(
    (o): o is EntryMonthOption => !!o && (o.code !== "none" || o.leads > 0 || value.entry_month === "none"),
  );

  const lo = dates?.min && isIsoDate(dates.min) ? dates.min : LOWEST;
  const hi = dates?.max && isIsoDate(dates.max) && dates.max > lo ? dates.max : HIGHEST;
  const fromBad = from !== "" && !isIsoDate(from);
  const toBad = to !== "" && !isIsoDate(to);
  const reversed = !fromBad && !toBad && from !== "" && to !== "" && from > to;
  const message = fromBad || toBad ? "Choose dates from 2000 to 2100" : reversed ? "From must be on or before To" : null;
  const empty = from === "" && to === "";
  const showMsg = message != null && (tried || reversed);

  const pick = (c: Choice) => {
    const delayed = byArrow.current;
    byArrow.current = false;
    cancel();
    if (c === "range") {
      setPending(null);
      setCustom(true);
      return;
    }
    setCustom(false);
    const next: EntryFilter = c === "all" ? {} : { entry_month: c };
    if (!delayed) {
      setPending(null);
      onChange(next);
      return;
    }
    setPending(c);
    timer.current = setTimeout(() => {
      timer.current = null;
      setPending(null);
      onChange(next);
    }, ARROW_APPLY_MS);
  };

  const apply = () => {
    setTried(true);
    if (empty || message) return;
    const next: EntryFilter = {};
    if (from) next.entry_from = from;
    if (to) next.entry_to = to;
    onChange(next);
  };

  const onEnter = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter") {
      e.preventDefault();
      apply();
    }
  };

  const radio = (c: Choice, text: string, count?: number) => (
    <label
      className="lsr"
      key={c}
      onPointerDown={() => {
        byArrow.current = false;
      }}
    >
      <input
        type="radio"
        name={name}
        value={c}
        checked={chosen === c}
        onKeyDown={(e) => {
          byArrow.current = ARROWS.has(e.key);
        }}
        onChange={() => pick(c)}
        aria-label={count != null ? `${text}, ${fmt(count)} ${pl(count, "lead")}` : undefined}
      />
      <span className="lsr-t">{text}</span>
      {count != null ? (
        <span className="lsr-n" aria-hidden="true">
          {fmt(count)}
        </span>
      ) : null}
    </label>
  );

  return (
    <div className="lsf" ref={wrap}>
      <button ref={button} type="button" className="btn lsb" aria-expanded={open} aria-controls={panelId} onClick={toggle}>
        <span>
          {label}: {entryFilterWords(value, options)}
        </span>
        <Icon name="chevDown" size={16} />
      </button>
      <div className="lsp drp" id={panelId} hidden={!open}>
        <fieldset className="drf" aria-describedby={helpId}>
          <legend className="vh">{label}</legend>
          <p className="drf-h" id={helpId}>
            {ENTRY_HELP}
          </p>
          {radio("all", "All dates")}
          {shown.map((o) => radio(o.code, entryOptionLabel(o), o.leads))}
          {radio("range", "Custom range")}
          {chosen === "range" ? (
            <div className="drf-r">
              <label className="flabel" htmlFor={fromId}>
                From
              </label>
              <input
                id={fromId}
                className="inp"
                type="date"
                min={lo}
                max={hi}
                value={from}
                aria-invalid={showMsg ? true : undefined}
                aria-describedby={showMsg ? msgId : undefined}
                onChange={(e) => setFrom(e.target.value)}
                onKeyDown={onEnter}
              />
              <label className="flabel" htmlFor={toId}>
                To
              </label>
              <input
                id={toId}
                className="inp"
                type="date"
                min={lo}
                max={hi}
                value={to}
                aria-invalid={showMsg ? true : undefined}
                aria-describedby={showMsg ? msgId : undefined}
                onChange={(e) => setTo(e.target.value)}
                onKeyDown={onEnter}
              />
              <div className="drf-a">
                <button type="button" className="btn btn-sm" disabled={empty} onClick={apply}>
                  Apply
                </button>
              </div>
              {showMsg ? (
                <p className="err drf-e" id={msgId} role="alert">
                  {message}
                </p>
              ) : null}
            </div>
          ) : null}
        </fieldset>
      </div>
    </div>
  );
}
