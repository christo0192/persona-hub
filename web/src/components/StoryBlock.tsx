/**
 * The labelled AI summary of a lead across calls (design 7.6, docs/api.md "story").
 * Put it at the top of the lead overview, above the quoted items it summarises:
 *
 *   {card.story ? <StoryBlock story={card.story} latestCallId={calls[0]?.call_id} /> : <fallback />}
 *
 * The text is rendered as plain text (React escapes it); it is never searched or counted.
 */
import type { LeadStory } from "../api/types";
import { shortDayOf } from "../lib/format";
import { Icon } from "./Icon";

export const STORY_LABEL = "AI summary of the calls. The quotes below are the evidence.";

export function StoryBlock({ story, latestCallId }: { story: LeadStory; latestCallId?: string | null }) {
  const when = shortDayOf(story.as_of_call_at);
  const isLatest = !latestCallId || latestCallId === story.as_of_call_id;
  return (
    <section className="story" aria-labelledby="story-h" data-testid="story">
      <div className="story-hd">
        <h3 id="story-h">Story so far</h3>
        <p className="story-m">
          after call {story.calls_covered} on {when}
        </p>
      </div>
      {story.stale ? (
        <p className="story-stale">
          <Icon name="info" size={16} />
          <span>Not updated after the latest call</span>
        </p>
      ) : null}
      <p className="story-t">{story.text}</p>
      {story.what_changed ? (
        <div className="story-c">
          <h4>{isLatest ? "What changed on that call" : `What changed on call ${story.calls_covered}, ${when}`}</h4>
          <p>{story.what_changed}</p>
        </div>
      ) : null}
      <p className="story-l">{STORY_LABEL}</p>
    </section>
  );
}
