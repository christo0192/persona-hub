/**
 * The one way the lead page draws a state: a shape and a word, never colour alone. Red, amber and
 * green states get a filled dot; a state with no signal gets a hollow ring. "Overdue" and
 * "Due today" are tagged (a tinted tag behind the dot and word).
 */
import { Icon } from "../../../components/Icon";
import type { Tone } from "../../../lib/labels";

export function StateWord({
  label,
  tone = "neu",
  tagged = false,
  shape,
  testId,
}: {
  label: string;
  tone?: Tone;
  tagged?: boolean;
  /** "ring" for a state with no signal (the default for the neutral tone) */
  shape?: "dot" | "ring";
  testId?: string;
}) {
  const ring = (shape ?? (tone === "neu" ? "ring" : "dot")) === "ring";
  const cls = ["sw", `sw-${tone}`, ring ? "sw-ring" : "", tagged ? "sw-tag" : ""].filter(Boolean).join(" ");
  return (
    <span className={cls} data-testid={testId}>
      <i aria-hidden="true" />
      {label}
    </span>
  );
}

/** A small tag: "Main one", "Provisional" (dashed), or a plain one. */
export function Tag({ kind, children }: { kind: "main" | "prov" | "plain"; children: string }) {
  return <span className={`tg tg-${kind}`}>{children}</span>;
}

/** Marks an item quoted as evidence of what holds the lead back (matched by id, never by text). */
export function EvidenceTag() {
  return (
    <span className="tg tg-ev" data-testid="ev-tag">
      <Icon name="flag" size={12} />
      Holding back evidence
    </span>
  );
}

/** The tags of an item: Main one, Provisional, the evidence flag. */
export function ItemTags({ main, provisional, evidence }: { main?: boolean; provisional?: boolean; evidence?: boolean }) {
  if (!main && !provisional && !evidence) return null;
  return (
    <span className="tgs">
      {main ? <Tag kind="main">Main one</Tag> : null}
      {provisional ? <Tag kind="prov">Provisional</Tag> : null}
      {evidence ? <EvidenceTag /> : null}
    </span>
  );
}
