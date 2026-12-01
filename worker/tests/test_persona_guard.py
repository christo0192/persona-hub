"""Personas come only from what the lead says: an item whose quote lies in an advisor's turn is kept,
marked `advisor_turn`, counted in the checks, and never scored by the persona rule. Every
transcript and quote here is invented."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from extraction_fixtures import item
from pipeline_fixtures import LEAD, NOW, StubRunner, empty_section, make_deps

from hub_worker.analysis.pipeline import analyse_batch
from hub_worker.analysis.types import CallToAnalyse, LeadState, Outcome
from hub_worker.extraction.transcript import Transcript
from hub_worker.persona import Item, PersonaRules, RuleOptions, assign_persona

START = datetime(2026, 11, 24, 5, 0, tzinfo=UTC)

TEXT = "\n".join(
    [
        "Speaker Sales Rep [0:00:02.000]: Good morning, thank you for taking the call today.",
        "Speaker Prospect [0:00:06.000]: Sure, I have some time now, go ahead with the questions please.",
        "Speaker Sales Rep [0:01:00.000]: Many people tell me their salary has not moved in years.",
        "Speaker Prospect [0:01:30.000]: Honestly my role leads nowhere, there is no ladder above me.",
        "Speaker Sales Rep [0:02:00.000]: The fee is a big amount for many people, I know that.",
        "Speaker Sales Rep [0:09:00.000]: Noted, reference guard.",
    ]
)


def guard_section() -> dict[str, Any]:
    s = empty_section("Call about the role and the fee.")
    s["pain_points"] = [
        # the advisor's words, flagged primary: without the guard this would anchor the lead
        item("pay stuck", "their salary has not moved in years", 1.0, "PAIN_E02", True),
        item("role leads nowhere", "my role leads nowhere", 1.5, "PAIN_E03"),
    ]
    s["objections"] = [
        dict(
            item("fee is high", "The fee is a big amount for many people", 2.0, "OBJ_E01"),
            outcome="neutral",
            reply_start_minute=None,
            reply_end_minute=None,
        )
    ]
    return s


def analyse(example_dir: Path, section: dict[str, Any], *, call_id: str = "callG", start: datetime = START,
            lead: LeadState | None = None):  # fmt: skip
    runner = StubRunner(lambda block: section)
    deps = make_deps(example_dir, runner)
    c = CallToAnalyse(call_id, f"t-{call_id}", start, TEXT, duration_ms=600_000)
    return analyse_batch([c], lead or LeadState(LEAD), deps)


@pytest.fixture
def first(example_dir: Path):
    return analyse(example_dir, guard_section())


def test_advisor_turn_items_are_kept_and_marked(first) -> None:
    assert first.outcomes[0].outcome is Outcome.READY
    by_quote = {it.quote: it for it in first.write_set.lead_items}
    advisor = by_quote["their salary has not moved in years"]
    assert advisor.source == "advisor_turn" and advisor.is_primary and advisor.category == "PAIN_E02"
    assert advisor.detail["speaker"] == "advisor"
    assert by_quote["my role leads nowhere"].source == "stated"
    assert by_quote["The fee is a big amount for many people"].source == "advisor_turn"


def test_the_persona_ignores_advisor_turn_items(first) -> None:
    persona = first.write_set.lead_persona
    assert persona is not None
    # the lead's own pain (no motivation: the default persona of that pain), not the advisor's
    assert persona.persona_code == "P94"
    assert persona.placement["anchor"]["category"] == "PAIN_E03"
    scored = {r["category"] for r in persona.placement["scores"]["pain"]}
    assert scored == {"PAIN_E03"}


def test_advisor_turn_items_are_counted_and_left_out_of_card_and_exchanges(first) -> None:
    ws = first.write_set
    (analysis,) = ws.call_analysis
    assert analysis.checks["advisor_turn_items"] == 2
    assert analysis.checks["exchange_advisor_turn"] == 1
    assert ws.objection_exchanges == ()
    assert ws.lead_insight is not None
    card = ws.lead_insight.card
    assert [p["quote"] for p in card["pains"]] == ["my role leads nowhere"]
    assert card["objections"] == []


def test_stored_advisor_turn_items_stay_unscored_on_a_later_call(example_dir: Path, first) -> None:
    stored = first.write_set.lead_persona
    assert stored is not None
    lead = LeadState(
        LEAD,
        items=first.write_set.lead_items,
        persona_code=stored.persona_code,
        anchor_category="PAIN_E03",
        persona_changed_at=stored.changed_at,
    )
    later = analyse(example_dir, empty_section(), call_id="callH", start=START + timedelta(days=1), lead=lead)
    persona = later.write_set.lead_persona
    assert persona is not None and persona.persona_code == "P94"
    assert persona.placement["anchor"]["category"] == "PAIN_E03"
    assert later.persona_changed is False and later.write_set.activity_events == ()


def test_without_the_guard_the_advisor_words_would_have_decided(example_dir: Path) -> None:
    """The same answer with the advisor's line spoken by the lead anchors on that pain: the test
    above is about the speaker, not about the categories."""
    lead_said = TEXT.replace(
        "Speaker Sales Rep [0:01:00.000]: Many people tell me",
        "Speaker Prospect [0:01:00.000]: Many people tell me",
    )
    runner = StubRunner(lambda block: guard_section())
    deps = make_deps(example_dir, runner)
    res = analyse_batch(
        [CallToAnalyse("callG", "t-g", START, lead_said, duration_ms=600_000)], LeadState(LEAD), deps
    )
    persona = res.write_set.lead_persona
    assert persona is not None and persona.persona_code == "P92"
    assert persona.placement["anchor"]["category"] == "PAIN_E02"


def test_confirmed_summary_option_does_not_reach_advisor_turn_items(example_dir: Path) -> None:
    rules = PersonaRules.load(example_dir)
    items = [
        Item(LEAD, "c1", START, "pain", "PAIN_E02", True, "advisor_turn"),
        Item(LEAD, "c1", START, "motivation", "MOT_E01", False, "advisor_turn"),
    ]
    for options in (RuleOptions(), RuleOptions(confirmed_summaries=True, logistics_rule=True)):
        p = assign_persona(items, rules, options=options)
        assert p.persona_code == "INSUF" and p.anchor_category is None
    # a stated item next to them is what counts
    p = assign_persona([*items, Item(LEAD, "c2", START + timedelta(hours=1), "pain", "PAIN_E01")], rules)
    assert (p.persona_code, p.anchor_category) == ("P91", "PAIN_E01")


REP = "Speaker Sales Rep [0:00:01.000]: "
LEAD_LINE = "\nSpeaker Prospect [0:00:05.000]: "


@pytest.mark.parametrize(
    ("text", "quote", "expected"),
    [
        (REP + "the fee is high" + LEAD_LINE + "ok", "fee is high", True),
        ("Speaker Sales Rep - 1 [0:00:01.000]: the fee is high", "the fee is high", True),
        # said by both: the lead's words too, so not taken away from the lead
        (REP + "the fee is high" + LEAD_LINE + "yes the fee is high", "fee is high", False),
        ("Speaker Prospect [0:00:01.000]: the fee is high", "fee is high", False),
        # generic labels: the speaker is not known
        ("Speaker A [0:00:01.000]: the fee is high\nSpeaker B [0:00:05.000]: ok", "fee is high", False),
        # a quote across two turns has no single speaker
        (REP + "the fee" + LEAD_LINE + "is high", "fee is high", False),
        (REP + "the fee is high", "not there", False),
    ],
)
def test_only_in_advisor_turns(text: str, quote: str, expected: bool) -> None:
    assert Transcript.parse(text).only_in_advisor_turns(quote) is expected


def test_the_clock_is_the_fixture_clock(first) -> None:
    (state,) = first.write_set.call_states
    assert state.state_changed_at == NOW
