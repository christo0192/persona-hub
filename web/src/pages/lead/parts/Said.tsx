/**
 * Words people said, set apart from analysis. The lead's own words are a quote block; the
 * advisor's words have a dotted rule and say whose they are. The quote marks are part of the text
 * (copied and read out with it).
 */
import type { ReactNode } from "react";

export function LeadWords({ text, who }: { text: string; who?: string }) {
  return (
    <div className="said">
      {who ? <span className="who">{who}</span> : null}
      <blockquote className="lw">&ldquo;{text}&rdquo;</blockquote>
    </div>
  );
}

export function AdvisorWords({ text, who = "The advisor said" }: { text: string; who?: string | null }) {
  return (
    <div className="aw">
      {who ? <span className="who">{who}</span> : null}
      <blockquote className="aw-q">&ldquo;{text}&rdquo;</blockquote>
    </div>
  );
}

/** Whose words they are, on one line with where they were said (right). */
export function Speaker({ who, children }: { who: string; children?: ReactNode }) {
  return (
    <div className="spk">
      <span className="who">{who}</span>
      {children}
    </div>
  );
}
