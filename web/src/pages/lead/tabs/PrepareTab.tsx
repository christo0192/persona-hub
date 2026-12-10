/**
 * Prepare (the lead page's first tab): six brief tiles, the promises, then the story so far and
 * what the lead said (left) beside what is holding the lead back and the persona playbook (right).
 */
import { useEffect, useRef } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { usePersonaNames, useTaxonomyLabels } from "../../../api/queries";
import type { CardQuote, LeadItem, OpenLead } from "../../../api/types";
import { Icon } from "../../../components/Icon";
import { PersonaMark } from "../../../components/PersonaMark";
import { fmt, pl, shortDay, shortDayOf } from "../../../lib/format";
import { ITEM_KINDS, notEnrolledView, NOT_ENROLLED_EMPTY, storyView } from "../logic";
import { CallRef } from "../parts/CallRef";
import { AdvisorWords, LeadWords } from "../parts/Said";
import { Section } from "../parts/Section";
import { ItemTags, StateWord } from "../parts/StateWord";
import { Topic } from "../parts/Topic";
import { PersonaPanel } from "../PersonaPanel";
import { PromisesCard } from "../Promises";
import { briefTiles, callNumbers, storyParagraphs, tabSearch, type BriefTile, type ObjectionRow, type TileLine } from "../tabsLogic";

export const STORY_LABEL = "AI summary of the calls. The quotes below are the evidence.";

export function PrepareTab({
  data,
  canMark,
  objections,
  evidence,
  showClosed,
  onShowClosed,
  focusPromises,
  onPromisesFocused,
}: {
  data: OpenLead;
  canMark: boolean;
  objections: ObjectionRow[];
  evidence: Set<string>;
  showClosed: boolean;
  onShowClosed: (shown: boolean) => void;
  /** "Open in Prepare" was chosen: bring the promises into view and focus their heading */
  focusPromises: boolean;
  onPromisesFocused: () => void;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (!focusPromises) return;
    const h = heading.current;
    if (h) {
      h.scrollIntoView?.({ block: "start" });
      h.focus({ preventScroll: true });
    }
    onPromisesFocused();
  }, [focusPromises, onPromisesFocused]);

  return (
    <div className="lp" data-testid="tab-prepare">
      <BriefTiles data={data} objections={objections} />
      <PromisesCard data={data} canMark={canMark} showClosed={showClosed} onShowClosed={onShowClosed} headingRef={heading} />
      <div className="g21">
        <div className="stack">
          <StorySection data={data} />
          <SaidSection data={data} evidence={evidence} />
        </div>
        <div className="stack">
          <HoldingBackSummary data={data} />
          <PersonaPanel persona={data.persona} calls={data.calls} />
        </div>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------

function TileRow({ line }: { line: TileLine }) {
  const words = (
    <>
      {line.text}
      {line.strong ? <b>{line.strong}</b> : null}
      {line.after ?? null}
    </>
  );
  if (line.tone) return <StateWord label={`${line.text}${line.strong ?? ""}${line.after ?? ""}`} tone={line.tone} />;
  return <span className={line.muted ? "rep" : undefined}>{words}</span>;
}

function Tile({ t }: { t: BriefTile }) {
  return (
    <div className="tile" data-testid={`tile-${t.key}`}>
      <h3 className="tile-l">{t.label}</h3>
      {t.big != null ? (
        <p className="tile-big">
          {t.big}
          {t.small ? <small>{t.small}</small> : null}
        </p>
      ) : null}
      {t.state ? (
        <div>
          <StateWord label={t.state.label} tone={t.state.tone} tagged={t.state.tagged} />
        </div>
      ) : null}
      {t.persona ? (
        <p className={t.persona.provisional ? "tile-pc low" : "tile-pc"}>
          {t.persona.group && !t.persona.code ? null : <PersonaMark code={t.persona.code} />}
          <span className={t.persona.group ? undefined : "rep"}>{t.persona.name}</span>
        </p>
      ) : null}
      {t.lines.length ? (
        <div className="tile-r">
          {t.lines.map((l, i) => (
            <TileRow key={i} line={l} />
          ))}
        </div>
      ) : null}
    </div>
  );
}

function BriefTiles({ data, objections }: { data: OpenLead; objections: ObjectionRow[] }) {
  const { labels } = useTaxonomyLabels();
  const { names } = usePersonaNames();
  const tiles = briefTiles(data, labels, names, objections);
  return (
    <section className="brief" aria-label="Brief" data-testid="brief-tiles">
      {tiles.map((t) => (
        <Tile key={t.key} t={t} />
      ))}
    </section>
  );
}

// ---------------------------------------------------------------------------

function SinceBand({ stale, since }: { stale: boolean; since: number }) {
  if (!stale && since <= 0) return null;
  return (
    <p className="band band-warn">
      <Icon name="info" size={16} />
      {stale ? <span>Not updated after the latest call</span> : null}
      {since > 0 ? (
        <span data-testid="calls-since">
          {fmt(since)} connected {pl(since, "call")} since the last analysis
        </span>
      ) : null}
    </p>
  );
}

/** "12 Aug 2026" */
function longDate(iso: string): string {
  return `${shortDay(iso)} ${iso.slice(0, 4)}`;
}

function StorySection({ data }: { data: OpenLead }) {
  const v = storyView(data.insight?.card, data.calls, data.insight?.analysed_through);
  const since = data.insight?.calls_since_analysis ?? 0;
  if (v.kind === "story") {
    const s = v.story;
    const when = shortDayOf(s.as_of_call_at);
    const isLatest = !v.latestCallId || v.latestCallId === s.as_of_call_id;
    return (
      <Section title="Story so far" right={<span className="lx-note">after call {s.calls_covered} on {when}</span>} testId="story">
        <SinceBand stale={s.stale} since={since} />
        <div className="story-p">
          {storyParagraphs(s.text).map((p, i) => (
            <p key={i}>{p}</p>
          ))}
        </div>
        {s.what_changed ? (
          <div className="chg">
            <h3>{isLatest ? "What changed on that call" : `What changed on call ${s.calls_covered}, ${when}`}</h3>
            <p>{s.what_changed}</p>
          </div>
        ) : null}
        <p className="ailbl">{STORY_LABEL}</p>
      </Section>
    );
  }
  if (v.kind === "situation") {
    return (
      <Section title="Where the lead stands" right={v.asOf ? <span className="lx-note">as of {longDate(v.asOf)}</span> : null} testId="situation">
        <SinceBand stale={false} since={since} />
        <p className="story-p">{v.text}</p>
        <p className="ailbl">AI summary from an earlier reading of the calls. The quotes below are the evidence.</p>
      </Section>
    );
  }
  if (v.kind === "timeline") {
    return (
      <Section title="Call by call" count={v.rows.length} testId="call-timeline">
        <SinceBand stale={false} since={since} />
        <ol className="cbc">
          {v.rows.map((r, i) => (
            <li key={r.call_id}>
              <span className="cref">
                <b>Call {i + 1}</b>
                <span>{shortDayOf(r.started_at)}</span>
              </span>
              <p>{r.summary}</p>
            </li>
          ))}
        </ol>
        <p className="ailbl">AI summary of each call. The quotes below are the evidence.</p>
      </Section>
    );
  }
  return (
    <Section title="Story so far">
      <SinceBand stale={false} since={since} />
      <p className="muted" data-testid="no-story">
        {data.insight ? "No summary of the calls yet" : "No call has been analysed yet"}
      </p>
    </Section>
  );
}

// ---------------------------------------------------------------------------

function ItemWords({ item }: { item: Pick<LeadItem, "quote" | "what" | "source"> }) {
  const text = item.quote ?? item.what;
  if (!text) return null;
  if (item.source === "confirmed_summary") return <AdvisorWords text={text} who="Advisor's summary, confirmed by the lead" />;
  if (item.source === "advisor_turn") return <AdvisorWords text={text} who="Said by the advisor" />;
  return <LeadWords text={text} />;
}

function SaidSection({ data, evidence }: { data: OpenLead; evidence: Set<string> }) {
  const callNo = callNumbers(data);
  const card = data.insight?.card ?? null;
  const pay = Array.isArray(card?.pay_quotes) ? card.pay_quotes.filter((q): q is CardQuote & { quote: string } => !!q && typeof q.quote === "string" && !!q.quote.trim()) : [];
  const kinds = ITEM_KINDS.filter((k) => k.kind === "pain" || k.kind === "motivation" || k.kind === "outcome");
  const lists = kinds.map((k) => ({ ...k, rows: data.items.filter((i) => i.kind === k.kind) }));
  const total = lists.reduce((n, l) => n + l.rows.length, 0) + pay.length;
  return (
    <Section title="What they said" count={total} right={total ? <span className="lx-note">The lead&apos;s words, by kind</span> : null} testId="lead-items">
      {total ? (
        <div className="ins">
          {lists.map((k) => (
            <div key={k.kind} data-testid={`items-${k.kind}`}>
              <h3 className="h4">
                {k.title}
                <span className="cnt">{k.rows.length}</span>
              </h3>
              {k.rows.length ? (
                <ul className="il">
                  {k.rows.map((i) => (
                    <li key={i.item_id}>
                      <div className="il-top">
                        <Topic code={i.category} />
                        <ItemTags main={i.is_primary} provisional={i.provisional} evidence={evidence.has(i.item_id)} />
                      </div>
                      <CallRef callNo={i.call_id ? (callNo.get(i.call_id) ?? null) : null} date={i.call_started_at} minute={i.minute} noCall="On a call" />
                      <ItemWords item={i} />
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="muted sm">{k.empty}</p>
              )}
            </div>
          ))}
          <div data-testid="lead-pay">
            <h3 className="h4">
              Pay, in their words
              <span className="cnt">{pay.length}</span>
            </h3>
            {pay.length ? (
              <ul className="il">
                {pay.map((q, i) => (
                  <li key={i}>
                    <div className="il-top">
                      <Topic code={typeof q.category === "string" ? q.category : null} />
                    </div>
                    <CallRef callNo={null} date={null} />
                    <LeadWords text={q.quote} />
                  </li>
                ))}
              </ul>
            ) : (
              <p className="muted sm">No pay mentioned yet</p>
            )}
          </div>
        </div>
      ) : (
        <p className="muted">{data.insight ? "No quoted items yet" : "No call has been analysed yet"}</p>
      )}
    </Section>
  );
}

// ---------------------------------------------------------------------------

function HoldingBackSummary({ data }: { data: OpenLead }) {
  const [search] = useSearchParams();
  const v = notEnrolledView(data.not_enrolled, data.lead);
  if (!v) return null;
  const a = v.assessment;
  return (
    <Section title={v.heading} testId="ne-summary">
      {a ? (
        <>
          <div className="side-l">
            <StateWord label={a.side.label} tone={a.side.tone} />
            <span className="sm tx2">{a.side.line}</span>
          </div>
          {a.stale ? (
            <p className="band band-warn">
              <Icon name="info" size={16} />
              <span>Not updated after the latest call. This assessment is from an earlier read.</span>
            </p>
          ) : null}
          <div className="sides">
            <div className="side">
              <span className="side-k">On the lead&apos;s side</span>
              <b className="side-v">{a.leadReason}</b>
              <span className="cs">
                {fmt(a.leadEvidence.length)} {pl(a.leadEvidence.length, "quote")}
              </span>
            </div>
            <div className="side">
              <span className="side-k">On the advisor&apos;s side</span>
              <b className="side-v">{a.advisorReason}</b>
              <span className="cs">
                {fmt(a.advisorEvidence.length)} {pl(a.advisorEvidence.length, "quote")}
              </span>
            </div>
          </div>
          <p className="ailbl">{a.note}</p>
          <p className="mt8">
            <Link className="lk lk-i" to={{ search: `?${tabSearch(search, "coaching").toString()}` }} data-testid="to-coaching">
              Evidence in Coaching
              <Icon name="arrowR" size={16} />
            </Link>
          </p>
        </>
      ) : (
        <p className="muted">{NOT_ENROLLED_EMPTY}</p>
      )}
    </Section>
  );
}
