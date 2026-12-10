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

/** The analysis' own words for something nobody was quoted on: plain text, no quote marks. */
export function AnalysisWords({ text }: { text: string }) {
  return <p className="anl">{text}</p>;
}

type ItemSource = "stated" | "confirmed_summary" | "advisor_turn" | "ai_assessed" | null;

/**
 * An item's words: what was said, verbatim and labelled by who said it (the lead, the advisor's
 * summary the lead confirmed, or the advisor); or, when nothing was quoted, the analysis' own words
 * as plain text.
 */
export function ItemWords({ quote, what, source }: { quote: string | null; what: string | null; source: ItemSource }) {
  if (quote) {
    if (source === "confirmed_summary") return <AdvisorWords text={quote} who="Advisor's summary, confirmed by the lead" />;
    if (source === "advisor_turn") return <AdvisorWords text={quote} who="Said by the advisor" />;
    return <LeadWords text={quote} />;
  }
  return what ? <AnalysisWords text={what} /> : null;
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
