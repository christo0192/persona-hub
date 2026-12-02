import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { LeadStory } from "../api/types";
import { STORY_LABEL, StoryBlock } from "./StoryBlock";

const story: LeadStory = {
  text: "Synthetic story text <b>not markup</b>.",
  what_changed: "Synthetic change.",
  as_of_call_id: "C-1-3",
  as_of_call_at: "2026-11-28T06:00:00Z",
  calls_covered: 3,
  model: "synthetic-model",
  stale: false,
};

describe("StoryBlock", () => {
  it("shows the heading, the call it is as of, the text, what changed and the AI label", () => {
    render(<StoryBlock story={story} latestCallId="C-1-3" />);
    expect(screen.getByRole("heading", { name: "Story so far" })).toBeInTheDocument();
    expect(screen.getByText("after call 3 on 28 Nov")).toBeInTheDocument();
    expect(screen.getByText("Synthetic story text <b>not markup</b>.")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "What changed on that call" })).toBeInTheDocument();
    expect(screen.getByText(STORY_LABEL)).toBeInTheDocument();
    expect(screen.queryByText("Not updated after the latest call")).not.toBeInTheDocument();
  });

  it("marks a stale story and dates what changed when it is not the latest call", () => {
    render(<StoryBlock story={{ ...story, stale: true }} latestCallId="C-1-4" />);
    expect(screen.getByText("Not updated after the latest call")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "What changed on call 3, 28 Nov" })).toBeInTheDocument();
  });

  it("leaves out what changed when there is none", () => {
    render(<StoryBlock story={{ ...story, what_changed: null }} />);
    expect(screen.queryByText(/What changed/)).not.toBeInTheDocument();
  });
});
