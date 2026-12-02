import type { Tone } from "../lib/labels";

/** Status as a dot and text. Only "Overdue" keeps a tinted tag (as in the prototype); no pills. */
export function StatusDot({ label, tone = "neu", sub }: { label: string; tone?: Tone; sub?: string | null }) {
  const tagged = label === "Overdue";
  return (
    <>
      <span className={`st ${tone}${tagged ? " tagged" : ""}`}>
        <i className="bd" aria-hidden="true" />
        {label}
      </span>
      {sub ? <span className="cs">{sub}</span> : null}
    </>
  );
}
