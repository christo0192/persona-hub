/**
 * The persona mark: a small square in the persona's colour with a white line icon, then the
 * persona's name (which always comes from the database). Colour and icon are chosen from the
 * persona code's number only (P01 is slot 1, P11 wraps to slot 1), never from a name, so no
 * persona content is in the bundle. Groups (PROV, NCP, LOG, NMP, INSUF) get a neutral mark.
 */
import { Link } from "react-router-dom";

/** Ten abstract shapes, one per colour slot. */
const SLOT_ICONS: Record<number, string> = {
  1: '<rect x="3.5" y="13" width="7.5" height="7" rx="1.5"/><rect x="13" y="13" width="7.5" height="7" rx="1.5"/><rect x="8.25" y="4" width="7.5" height="7" rx="1.5"/>',
  2: '<path d="M10 4H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h4"/><path d="m15 8 4 4-4 4"/><path d="M19 12H9"/>',
  3: '<path d="M3.5 4.5h17l-6.5 7.8v5.2l-4 2v-7.2z"/>',
  4: '<path d="M4 4v16h16"/><path d="m7.5 15 3.5-4.5h8.5"/>',
  5: '<circle cx="12" cy="12" r="1.8"/><path d="M15.5 8.5a5 5 0 0 1 0 7"/><path d="M8.5 15.5a5 5 0 0 1 0-7"/><path d="M18.4 5.6a9 9 0 0 1 0 12.8"/><path d="M5.6 18.4a9 9 0 0 1 0-12.8"/>',
  6: '<rect x="5" y="3" width="14" height="18" rx="2"/><path d="M9 7.5h6"/><path d="M9 11h4"/><path d="m9.5 15.5 1.8 1.8 3.4-3.6"/>',
  7: '<rect x="7" y="7" width="10" height="10" rx="2"/><path d="M10 3.5V7M14 3.5V7M10 17v3.5M14 17v3.5M3.5 10H7M3.5 14H7M17 10h3.5M17 14h3.5"/>',
  8: '<path d="M12 3v18"/><path d="M6 6.5h10.5l2.5 2.5-2.5 2.5H6z"/><path d="M9 21h6"/>',
  9: '<circle cx="12" cy="12" r="8.5"/><path d="m15.2 8.8-1.9 4.5-4.5 1.9 1.9-4.5z"/>',
  10: '<path d="M6.5 3.5h11M6.5 20.5h11"/><path d="M8 3.5v2.3a4 4 0 0 0 1.6 3.2L12 12l2.4-3A4 4 0 0 0 16 5.8V3.5"/><path d="M8 20.5v-2.3a4 4 0 0 1 1.6-3.2L12 12l2.4 3a4 4 0 0 1 1.6 3.2v2.3"/>',
};
const GROUP_ICON = '<circle cx="12" cy="12" r="7" stroke-dasharray="3 3"/>';

/** Colour and icon slot (1 to 10) of a persona code, or null for a group or an unknown code. */
export function personaSlot(code: string | null | undefined): number | null {
  const m = /^P(\d{2})$/.exec(code ?? "");
  if (!m) return null;
  const n = Number(m[1]);
  if (n < 1) return null;
  return ((n - 1) % 10) + 1;
}

/** The CSS class that sets --pc for a code ("h-P03"), or "" for groups. */
export function personaClass(code: string | null | undefined): string {
  const slot = personaSlot(code);
  return slot ? `h-P${String(slot).padStart(2, "0")}` : "";
}

/** Plain-language names for the group codes. These are app terms, not persona content. */
export const GROUP_NAMES: Record<string, string> = {
  PROV: "Provisional, best fit",
  NCP: "No clear persona",
  LOG: "Logistics-only calls",
  NMP: "No matching persona",
  INSUF: "Not enough said yet",
};

/** The same groups as words inside a sentence ("59 provisional, 65 no clear persona"). */
export const GROUP_SHORT: Record<string, string> = {
  PROV: "provisional",
  NCP: "no clear persona",
  LOG: "logistics-only calls",
  NMP: "no matching persona",
  INSUF: "not enough said yet",
};

export function personaLabel(code: string | null | undefined, names: Map<string, string>): string {
  if (!code) return "Not analysed yet";
  return names.get(code) ?? GROUP_NAMES[code] ?? code;
}

type MarkSize = "" | "lg" | "xl";

export function PersonaMark({ code, size = "" }: { code: string | null | undefined; size?: MarkSize }) {
  const slot = personaSlot(code);
  const px = size === "xl" ? 24 : size === "lg" ? 18 : 14;
  const stroke = size === "xl" ? 1.5 : 1.75;
  const cls = ["pmark", slot ? personaClass(code) : "grp", size].filter(Boolean).join(" ");
  return (
    <span className={cls} aria-hidden="true">
      <svg
        className="ic"
        width={px}
        height={px}
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth={stroke}
        strokeLinecap="round"
        strokeLinejoin="round"
        focusable="false"
        dangerouslySetInnerHTML={{ __html: slot ? (SLOT_ICONS[slot] ?? GROUP_ICON) : GROUP_ICON }}
      />
    </span>
  );
}

/**
 * Mark plus name. `low` ("Provisional", "Best guess") draws the dashed hollow mark and the words.
 */
export function PersonaChip({
  code,
  name,
  href,
  low,
}: {
  code: string | null | undefined;
  name: string;
  href?: string;
  low?: string;
}) {
  const cls = ["pchip", personaClass(code), low ? "low" : ""].filter(Boolean).join(" ");
  const inner = (
    <>
      <PersonaMark code={code} />
      <span className="pn">{name}</span>
    </>
  );
  const chip = href ? (
    <Link className={cls} to={href}>
      {inner}
    </Link>
  ) : (
    <span className={cls}>{inner}</span>
  );
  if (!low) return chip;
  return (
    <span className="pcell">
      {chip}
      <span className="conf">{low}</span>
    </span>
  );
}
