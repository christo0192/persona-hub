"""Advisor factors and why a lead has not enrolled (owner decision of 3 December 2026, prompt v6.2):
the schema and the validator (speaker per quote_speaker, caps, drop counts), the grounding of the
note and its side, the lead digest, the rows and their storage, re-analysis and calls read out of
order, the persona rule and the lead card untouched, the taxonomy start-up check, the reference
labels and the quality gate's own lines. Every lead, call, quote and sentence here is invented."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from extraction_fixtures import CALL_1, CALL_1_START, answer, section_1
from pipeline_fixtures import MemoryStore, StubRunner, call, default_answer, make_deps

import hub_worker.__main__ as cli
from hub_worker.analysis.pipeline import analyse_batch, ground_not_enrolled
from hub_worker.analysis_import.reference import build_labels
from hub_worker.extraction.prompt import (
    NOT_ENROLLED_ASKED,
    NOT_ENROLLED_NOT_ASKED,
    CallInput,
    LeadContext,
    LeadDigest,
    PromptBuilder,
)
from hub_worker.extraction.schema import CALL_OUTPUT, MAX_REASONING, NOT_ENROLLED
from hub_worker.extraction.taxonomy import SummaryTerms, Taxonomy
from hub_worker.extraction.validate import CallAnalysis, CallRejected, validate_answer
from hub_worker.masking import Masker, MaskWords
from hub_worker.private_content import PrivateContentError
from hub_worker.quality import measures as m

CODES = ["P91", "P92", "P93", "P94"]
EXAMPLE_TAXONOMY = Path(__file__).resolve().parents[1] / "private.example" / "taxonomy.json"

ADVISOR_LINE = "Many people in your place joined and found roles."
LEAD_LINE = "The fee of 2.5 lakh is too high for me right now."
OTHER_LEAD_LINE = "I am weak at puzzles honestly."
OTHER_ADVISOR_LINE = "We have an EMI option of 12,000 per month."


def factor(
    quote: str,
    speaker: str = "advisor",
    category: str = "ADV_E01",
    primary: bool = False,
    what: str = "a factor",
) -> dict[str, Any]:
    return {
        "what": what,
        "category": category,
        "quote": quote,
        "minute": 1.0,
        "quote_speaker": speaker,
        "is_primary": primary,
    }


def note(
    side: str = "both",
    lead_reason: Any = "OBJ_E01",
    advisor_reason: Any = "ADV_E03",
    reasoning: str = "The fee weighs on the lead and the advisor did not answer the concern.",
    confidence: str = "medium",
) -> dict[str, Any]:
    return {
        "side": side,
        "lead_reason": lead_reason,
        "advisor_reason": advisor_reason,
        "reasoning": reasoning,
        "confidence": confidence,
    }


# ------------------------------------------------------------------ the validator
@pytest.fixture
def env(example_dir: Path) -> dict[str, Any]:
    masker = Masker(MaskWords.load(example_dir))
    builder = PromptBuilder.from_dir(example_dir, require_ner=False)
    masked = masker.mask(CALL_1).masked
    asked = CallInput("call-1", CALL_1_START, 7.5, masked, LeadContext(digest=LeadDigest()))
    return {
        "tax": Taxonomy.load(example_dir),
        "terms": SummaryTerms.load(example_dir),
        "plain": builder.build([CallInput("call-1", CALL_1_START, 7.5, masked)]),
        "asked": builder.build([asked]),
    }


def analyse(env: dict[str, Any], section: dict[str, Any], prompt: str = "plain") -> CallAnalysis:
    r = validate_answer(answer(section), env[prompt], env["tax"], CODES, env["terms"]).results["call-1"]
    assert isinstance(r, CallAnalysis), getattr(r, "errors", r)
    return r


def rejected(env: dict[str, Any], section: dict[str, Any]) -> CallRejected:
    r = validate_answer(answer(section), env["plain"], env["tax"], CODES, env["terms"]).results["call-1"]
    assert isinstance(r, CallRejected)
    return r


class TestAdvisorFactorShape:
    def test_every_section_must_list_them_even_when_empty(self, env: dict[str, Any]) -> None:
        s = section_1()
        del s["advisor_factors"]
        assert any("missing advisor_factors" in e for e in rejected(env, s).errors)
        assert analyse(env, section_1()).advisor_factors == ()  # [] is a correct answer

    @pytest.mark.parametrize(
        ("change", "error"),
        [
            (lambda f: f.update(quote_speaker="someone"), "quote_speaker: not one of the allowed values"),
            (lambda f: f.pop("quote_speaker"), "missing quote_speaker"),
            (lambda f: f.update(category="adv-1"), "category: does not match the expected form"),
            (lambda f: f.update(extra=1), "unexpected field extra"),
        ],
    )
    def test_each_field_is_checked(self, env: dict[str, Any], change: Callable, error: str) -> None:
        s = section_1()
        s["advisor_factors"] = [factor(ADVISOR_LINE)]
        change(s["advisor_factors"][0])
        assert any(error in e for e in rejected(env, s).errors)

    def test_more_than_six_is_a_malformed_answer(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["advisor_factors"] = [factor(ADVISOR_LINE) for _ in range(7)]
        assert any("more than 6 items" in e for e in rejected(env, s).errors)
        assert CALL_OUTPUT["properties"]["advisor_factors"]["maxItems"] == 6


class TestAdvisorFactorChecks:
    def test_the_speaker_must_agree_with_quote_speaker(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["advisor_factors"] = [
            factor(ADVISOR_LINE, "advisor", "ADV_E02"),  # the advisor's own line: kept
            factor(LEAD_LINE, "lead", "ADV_E01"),  # the lead's line that got no answer: kept
            factor(OTHER_LEAD_LINE, "advisor"),  # given as the advisor's, but the lead said it
            factor(OTHER_ADVISOR_LINE, "lead"),  # given as the lead's, but the advisor said it
        ]
        a = analyse(env, s)
        assert [(f.quote, f.quote_speaker, f.category) for f in a.advisor_factors] == [
            (ADVISOR_LINE, "advisor", "ADV_E02"),
            (LEAD_LINE, "lead", "ADV_E01"),
        ]
        assert a.checks["advisor_factor_dropped_speaker"] == 2
        assert a.checks["advisor_factor_kept"] == 2

    def test_a_quote_on_both_a_lead_line_and_an_advisor_line_is_the_gap_rule(
        self, env: dict[str, Any]
    ) -> None:
        """ "the fee" is on a lead line and on an advisor line of CALL_1. As for a gap the AI
        assessed, "lead" needs one line that is not the advisor's, so it is accepted; "advisor"
        needs the quote in the advisor's turns only, so it is refused. A quote only in advisor
        turns is refused as "lead" (the test above)."""
        s = section_1()
        s["advisor_factors"] = [
            factor("the fee", "lead", what="both, as lead"),
            factor("the fee", what="both"),
        ]
        s["skill_gaps"].append(
            dict(factor("the fee", "lead"), category="GAP_E01", source="ai_assessed", confidence="high")
        )
        del s["skill_gaps"][-1]["quote_speaker"]
        a = analyse(env, s)
        assert [(f.what, f.quote_speaker) for f in a.advisor_factors] == [("both, as lead", "lead")]
        assert a.checks["advisor_factor_dropped_speaker"] == 1
        assert a.checks["gap_ai_kept"] == 1  # the same quote passes the gap's own rule
        only_advisor = section_1()
        only_advisor["advisor_factors"] = [factor("so the fee becomes", "lead")]
        only_advisor["skill_gaps"].append(
            dict(
                factor("so the fee becomes", "lead"),
                category="GAP_E01",
                source="ai_assessed",
                confidence="high",
            )
        )
        del only_advisor["skill_gaps"][-1]["quote_speaker"]
        b = analyse(env, only_advisor)
        assert b.advisor_factors == () and b.checks["advisor_factor_dropped_speaker"] == 1
        assert b.checks["gap_ai_dropped_advisor_line"] == 1

    def test_a_quote_not_in_the_call_or_not_on_one_line_is_dropped_and_counted(
        self, env: dict[str, Any]
    ) -> None:
        s = section_1()
        s["advisor_factors"] = [
            factor("We never said this on the call."),
            factor("found roles. Speaker Prospect [0:04:00.000]: I am weak"),
        ]
        a = analyse(env, s)
        assert a.advisor_factors == ()
        assert a.checks["advisor_factor_dropped_quote"] == 1
        assert a.checks["advisor_factor_dropped_not_one_line"] == 1
        assert "advisor_factor_kept" not in a.checks  # zero counts are left out

    def test_at_most_three_are_kept_the_primary_first(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["advisor_factors"] = [
            factor(ADVISOR_LINE, what="one"),
            factor(OTHER_ADVISOR_LINE, what="two"),
            factor("For you I can do 20,000 off", what="three"),
            factor(LEAD_LINE, "lead", what="four", primary=True),
            factor("So you are looking for a fresh start quickly?", what="five"),
        ]
        a = analyse(env, s)
        assert [f.what for f in a.advisor_factors] == ["one", "two", "four"]
        assert [f.is_primary for f in a.advisor_factors] == [False, False, True]
        assert a.checks["advisor_factor_dropped_over_cap"] == 2 and a.checks["advisor_factor_kept"] == 3

    def test_one_primary_and_codes_of_their_own_dimension_only(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["advisor_factors"] = [
            factor(ADVISOR_LINE, primary=True, category="OBJ_E01"),  # an objection code: not an advisor's
            factor(OTHER_ADVISOR_LINE, primary=True, category="ADV_E09"),  # well formed, not in the taxonomy
            factor(LEAD_LINE, "lead", category="none"),
        ]
        a = analyse(env, s)
        assert [(f.category, f.is_primary) for f in a.advisor_factors] == [
            (None, True),
            (None, False),
            (None, False),
        ]
        assert a.checks["advisor_factor_extra_primary"] == 1
        assert a.checks["unknown_category"] == 2

    def test_factors_are_never_items_and_their_quotes_count_as_checked(self, env: dict[str, Any]) -> None:
        plain = analyse(env, section_1())
        s = section_1()
        s["advisor_factors"] = [factor(ADVISOR_LINE)]
        a = analyse(env, s)
        assert a.items == plain.items and a.confirmed == plain.confirmed
        assert a.checks["quotes_checked"] == plain.checks["quotes_checked"] + 1
        assert ADVISOR_LINE not in [x.quote for x in a.items]


class TestNotEnrolledChecks:
    def section(self, value: Any) -> dict[str, Any]:
        s = section_1()
        s["not_enrolled"] = value
        return s

    def test_a_good_note_in_the_asked_section_is_kept(self, env: dict[str, Any]) -> None:
        a = analyse(
            env, self.section(note(reasoning="The fee of 2.5 lakh  is too high,\n the lead said.")), "asked"
        )
        n = a.not_enrolled
        assert n is not None
        assert (n.side, n.lead_reason, n.advisor_reason, n.confidence) == (
            "both",
            "OBJ_E01",
            "ADV_E03",
            "medium",
        )
        assert n.reasoning == "The fee of 2.5 lakh is too high, the lead said."  # one paragraph

    def test_a_note_never_rejects_the_call(self, env: dict[str, Any]) -> None:
        for bad in ({"side": "lead"}, note(side="maybe"), note(confidence="certain"), "text", 7):
            a = analyse(env, self.section(bad), "asked")
            assert a.not_enrolled is None and a.checks["not_enrolled_dropped_shape"] == 1

    def test_drops_are_counted_by_reason(self, env: dict[str, Any]) -> None:
        cases = {
            "not_enrolled_dropped_length": (note(reasoning="x" * (MAX_REASONING + 1)), "asked"),
            "not_enrolled_dropped_facts": (note(reasoning="The lead earns 99 a month and waits."), "asked"),
            "not_enrolled_dropped_not_requested": (note(), "plain"),
            "not_enrolled_missing": (None, "asked"),
        }
        for key, (value, prompt) in cases.items():
            a = analyse(env, self.section(value), prompt)
            assert a.not_enrolled is None and a.checks[key] == 1, key
        assert "not_enrolled_missing" not in analyse(env, self.section(None), "plain").checks

    def test_a_reason_that_is_not_a_code_of_its_own_side_refuses_the_whole_note(
        self, env: dict[str, Any]
    ) -> None:
        """No reasoning without its evidence: the reasoning was written for the refused reason."""
        a = analyse(env, self.section(note(lead_reason="ADV_E01", advisor_reason="OBJ_E01")), "asked")
        assert a.not_enrolled is None
        assert a.checks["not_enrolled_lead_reason_unknown"] == 1
        assert a.checks["not_enrolled_advisor_reason_unknown"] == 1
        assert a.checks["not_enrolled_dropped_unknown_reason"] == 1
        one = analyse(env, self.section(note(lead_reason="OBJ_E01", advisor_reason="ADV_E09")), "asked")
        assert one.not_enrolled is None and one.checks["not_enrolled_dropped_unknown_reason"] == 1
        kept = analyse(env, self.section(note(lead_reason="none", advisor_reason=None)), "asked").not_enrolled
        assert kept is not None and (kept.lead_reason, kept.advisor_reason) == ("none", None)

    def test_the_schema_matches_the_brief(self) -> None:
        props = NOT_ENROLLED["properties"]
        assert props["side"]["enum"] == ["lead", "advisor", "both", "unclear"]
        assert props["confidence"]["enum"] == ["high", "medium", "low"]
        assert props["reasoning"]["maxLength"] == MAX_REASONING == 500


# ------------------------------------------------------------------ grounding and the side
OBJ = {"OBJ_E01", None}  # the lead's stated objections: one coded, one uncoded
ADV = {"ADV_E01"}


@pytest.mark.parametrize(
    ("given", "lead", "advisor", "want", "counts"),
    [
        # every reason given grounds: kept, the side set from the reasons
        ("both", "OBJ_E01", "ADV_E01", ("OBJ_E01", "ADV_E01", "both"), {}),
        ("lead", "OBJ_E01", None, ("OBJ_E01", None, "lead"), {}),
        ("advisor", None, "ADV_E01", (None, "ADV_E01", "advisor"), {}),
        ("lead", "none", None, ("none", None, "lead"), {}),  # an uncoded objection grounds "none"
        # the model named no reason: kept as unclear, its reasoning says the calls do not show why
        ("unclear", None, None, (None, None, "unclear"), {}),
        ("lead", None, None, (None, None, "unclear"), {"side_corrected": 1, "side_lead_to_unclear": 1}),
        # a side label that does not fit the reasons given is corrected, and counted
        (
            "unclear",
            "OBJ_E01",
            "ADV_E01",
            ("OBJ_E01", "ADV_E01", "both"),
            {"side_corrected": 1, "side_unclear_to_both": 1},
        ),
        (
            "lead",
            None,
            "ADV_E01",
            (None, "ADV_E01", "advisor"),
            {"side_corrected": 1, "side_lead_to_advisor": 1},
        ),
        (
            "lead",
            "OBJ_E01",
            "ADV_E01",
            ("OBJ_E01", "ADV_E01", "both"),
            {"side_corrected": 1, "side_lead_to_both": 1},
        ),
        # a reason given without a row behind it refuses the whole note
        ("advisor", None, "none", None, {"advisor_reason_ungrounded": 1, "dropped_ungrounded": 1}),
        ("both", "OBJ_E02", "ADV_E01", None, {"lead_reason_ungrounded": 1, "dropped_ungrounded": 1}),
        ("both", "OBJ_E01", "ADV_E02", None, {"advisor_reason_ungrounded": 1, "dropped_ungrounded": 1}),
        (
            "lead",
            "OBJ_E02",
            "ADV_E02",
            None,
            {"lead_reason_ungrounded": 1, "advisor_reason_ungrounded": 1, "dropped_ungrounded": 1},
        ),
    ],
)
def test_grounding_and_the_side(
    given: str, lead: Any, advisor: Any, want: tuple | None, counts: dict
) -> None:
    grounded, got = ground_not_enrolled(given, lead, advisor, OBJ, ADV)
    assert grounded == want
    assert dict(got) == {f"not_enrolled_{k}": v for k, v in counts.items()}


def test_none_needs_an_uncoded_row_on_its_side() -> None:
    assert ground_not_enrolled("lead", "none", None, {"OBJ_E01"}, set())[0] is None
    assert ground_not_enrolled("advisor", None, "none", set(), {None})[0] == (None, "none", "advisor")


# ------------------------------------------------------------------ through the pipeline
CALL_A_ADVISOR = "many people come to us with that"  # an advisor line of callA
CALL_B_LEAD = "there is no ladder above me"  # a lead line of callB


def answers(factors: dict[str, list[dict[str, Any]]] | None = None, the_note: Any = None) -> Callable:
    """The default answers, plus advisor factors per call (by the call's marker) and the note in the
    section asked for it."""
    factors = factors or {}

    def answer_for(block: str) -> dict[str, Any] | None:
        s = default_answer(block)
        if s is None:
            return None
        for marker, rows in factors.items():
            if f"reference {marker}" in block:
                s["advisor_factors"] = copy.deepcopy(rows)
        if the_note is not None and "WHY NOT ENROLLED: answer" in block:
            s["not_enrolled"] = copy.deepcopy(the_note)
        return s

    return answer_for


A_FACTOR = {
    "alpha": [factor(CALL_A_ADVISOR, "advisor", "ADV_E03", primary=True, what="glossed over the worry")]
}
B_FACTOR = {"bravo": [factor(CALL_B_LEAD, "lead", "ADV_E01", what="left the ladder point unanswered")]}


def run(example_dir: Path, store: MemoryStore, names: list[str], answer_for: Callable):
    runner = StubRunner(answer_for)
    res = analyse_batch([call(n) for n in names], store.lead_state(), make_deps(example_dir, runner))
    store.apply(res.write_set)
    return res, runner


def test_factors_are_rows_of_their_own_and_change_nothing_the_lead_said(example_dir: Path) -> None:
    told, silent = MemoryStore(), MemoryStore()
    res, _ = run(example_dir, told, ["callA"], answers(A_FACTOR))
    run(example_dir, silent, ["callA"], answers())
    (f,) = res.write_set.advisor_factors
    assert f.factor_id.startswith("callA:adv:") and len(f.factor_id) == len("callA:adv:") + 12
    assert (f.category, f.quote_speaker, f.is_primary, f.minute) == ("ADV_E03", "advisor", True, 1.5)
    assert f.call_started_at == res.write_set.lead_items[0].call_started_at
    assert set(f.columns()) == {
        "factor_id",
        "lead_id",
        "call_id",
        "call_started_at",
        "category",
        "what",
        "quote",
        "quote_speaker",
        "minute",
        "is_primary",
    }
    # nothing the lead said moves: items, card, persona, exchanges
    assert told.item_rows() == silent.item_rows()
    assert told.insight is not None and silent.insight is not None
    assert told.insight.card == silent.insight.card
    assert told.persona is not None and silent.persona is not None
    assert (told.persona.persona_code, told.persona.placement) == (
        silent.persona.persona_code,
        silent.persona.placement,
    )
    assert told.exchanges == silent.exchanges
    assert CALL_A_ADVISOR not in json.dumps(told.insight.card)
    assert res.write_set.call_analysis[0].checks["advisor_factor_kept"] == 1


def test_the_same_answer_gives_the_same_ids_and_a_repeat_is_kept_once(example_dir: Path) -> None:
    twice = {"alpha": A_FACTOR["alpha"] * 2}
    res, _ = run(example_dir, MemoryStore(), ["callA"], answers(twice))
    again, _ = run(example_dir, MemoryStore(), ["callA"], answers(twice))
    assert len(res.write_set.advisor_factors) == 1
    assert res.write_set.advisor_factors == again.write_set.advisor_factors
    assert res.write_set.call_analysis[0].checks["duplicate_advisor_factors_dropped"] == 1


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        (note(), ("both", "OBJ_E01", "ADV_E03")),
        (note(side="lead"), ("both", "OBJ_E01", "ADV_E03")),  # the label corrected, the reasons kept
        (note(side="advisor", lead_reason=None), ("advisor", None, "ADV_E03")),
        (note(side="unclear", lead_reason=None, advisor_reason=None), ("unclear", None, None)),
    ],
)
def test_the_note_is_grounded_by_code_before_it_is_stored(
    example_dir: Path, given: dict, stored: tuple
) -> None:
    store = MemoryStore()
    res, runner = run(example_dir, store, ["callA"], answers(A_FACTOR, given))
    assert NOT_ENROLLED_ASKED in runner.prompts[0]
    assert store.insight is not None and store.insight.not_enrolled is not None
    n = store.insight.not_enrolled
    assert (n["side"], n["lead_reason"], n["advisor_reason"]) == stored
    assert n["as_of_call_id"] == "callA" and n["stale"] is False and n["model"] == "test-model"
    assert n["reasoning"] == given["reasoning"] and n["confidence"] == "medium"
    assert n["prompt_version"].startswith("v6.2@") and n["written_at"] == "2026-12-02T09:00:00+00:00"
    checks = res.write_set.call_analysis[0].checks
    assert checks["not_enrolled_stored"] == 1 and checks[f"not_enrolled_side_{stored[0]}"] == 1
    assert checks.get("not_enrolled_side_corrected", 0) == (given["side"] != stored[0])
    # the note never reaches the card, so it is never searched
    assert "not_enrolled" not in store.insight.card and given["reasoning"] not in json.dumps(
        store.insight.card
    )


@pytest.mark.parametrize(
    "given",
    [
        note(advisor_reason="ADV_E01"),  # no factor of that code
        note(lead_reason="OBJ_E02"),  # no objection of that code
        note(lead_reason="none"),  # the only objection is coded
    ],
)
def test_a_note_whose_reason_has_no_row_behind_it_is_refused_whole(example_dir: Path, given: dict) -> None:
    """No reasoning without its evidence: nothing of the read's note is stored, not even with the
    reason nulled, because its reasoning was written to explain that reason."""
    store = MemoryStore()
    res, _ = run(example_dir, store, ["callA"], answers(A_FACTOR, given))
    assert store.insight is not None and store.insight.not_enrolled is None
    checks = res.write_set.call_analysis[0].checks
    assert checks["not_enrolled_dropped_ungrounded"] == 1 and "not_enrolled_stored" not in checks
    assert given["reasoning"] not in json.dumps([ca.card for ca in res.write_set.call_analysis])


def test_a_refused_note_leaves_the_previous_one_carried(example_dir: Path) -> None:
    store = MemoryStore()
    run(example_dir, store, ["callA"], answers(A_FACTOR, note()))
    first = store.insight.not_enrolled if store.insight else None
    assert first is not None and first["as_of_call_id"] == "callA"
    res, _ = run(example_dir, store, ["callB"], answers(B_FACTOR, note(advisor_reason="ADV_E02")))
    assert store.insight is not None and store.insight.not_enrolled is not None
    n = store.insight.not_enrolled
    assert (n["as_of_call_id"], n["stale"], n["reasoning"]) == ("callA", True, first["reasoning"])
    checks = res.write_set.call_analysis[0].checks
    assert checks["not_enrolled_dropped_ungrounded"] == 1 and checks["not_enrolled_carried"] == 1


def test_stored_factors_and_objections_of_other_calls_ground_a_later_note(example_dir: Path) -> None:
    store = MemoryStore()
    run(example_dir, store, ["callA"], answers(A_FACTOR))
    _, runner = run(example_dir, store, ["callB"], answers(B_FACTOR, note()))
    assert store.insight is not None and store.insight.not_enrolled is not None
    n = store.insight.not_enrolled
    assert (n["side"], n["lead_reason"], n["advisor_reason"], n["as_of_call_id"]) == (
        "both",
        "OBJ_E01",
        "ADV_E03",
        "callB",
    )
    # the digest showed the model the stored advisor factor with its code
    prompt = runner.prompts[0]
    assert "advisor factors stored so far (what the advisor said or did not do, newest first):" in prompt
    assert "- advisor · ADV_E03 · call 1: glossed over the worry" in prompt
    assert CALL_A_ADVISOR not in prompt  # its quote is not: the digest carries labels only
    assert sorted(f.call_id for f in store.factors.values()) == ["callA", "callB"]


def test_the_first_call_digest_says_none(example_dir: Path) -> None:
    _, runner = run(example_dir, MemoryStore(), ["callA"], answers())
    assert "advisor factors stored so far: none" in runner.prompts[0]


def test_in_a_batch_only_the_story_call_is_asked_and_a_note_elsewhere_is_dropped(example_dir: Path) -> None:
    def everywhere(block: str) -> dict[str, Any] | None:
        s = default_answer(block)
        if s is not None:
            s["not_enrolled"] = note(lead_reason=None, side="advisor", advisor_reason=None)
        return s

    store = MemoryStore()
    res, runner = run(example_dir, store, ["callA", "callB"], everywhere)
    prompt = runner.prompts[0]
    assert prompt.count(NOT_ENROLLED_ASKED) == 1
    assert NOT_ENROLLED_NOT_ASKED.format(key="C2") in prompt
    checks = {ca.call_id: ca.checks for ca in res.write_set.call_analysis}
    assert checks["callA"]["not_enrolled_dropped_not_requested"] == 1
    assert store.insight is not None and store.insight.not_enrolled is not None
    assert store.insight.not_enrolled["as_of_call_id"] == "callB"
    assert store.insight.not_enrolled["side"] == "unclear"  # given advisor, with no reason named


def test_reasoning_with_personal_data_is_never_stored(example_dir: Path) -> None:
    store = MemoryStore()
    bad = note(reasoning="The lead asked to write to someone@examplemail.com about the fee.")
    res, _ = run(example_dir, store, ["callA"], answers(A_FACTOR, bad))
    assert store.insight is not None and store.insight.not_enrolled is None
    assert res.write_set.call_analysis[0].checks["not_enrolled_dropped_masking"] == 1


def test_reanalysis_replaces_a_calls_factors_as_it_replaces_its_items(example_dir: Path) -> None:
    store = MemoryStore()
    run(example_dir, store, ["callA"], answers(A_FACTOR))
    run(example_dir, store, ["callB"], answers(B_FACTOR))
    other = {"alpha": [factor("We can split the fee into small monthly parts for you", "advisor", "ADV_E02")]}
    run(example_dir, store, ["callA"], answers(other))
    assert sorted((f.call_id, f.category) for f in store.factors.values()) == [
        ("callA", "ADV_E02"),
        ("callB", "ADV_E01"),
    ]
    run(example_dir, store, ["callA"], answers())
    assert [f.call_id for f in store.factors.values()] == ["callB"]


def test_the_newest_read_wins_whatever_the_call_order_and_a_silent_read_marks_it_stale(
    example_dir: Path,
) -> None:
    store = MemoryStore()
    run(
        example_dir,
        store,
        ["callB"],
        answers(B_FACTOR, note(lead_reason=None, side="advisor", advisor_reason="ADV_E01")),
    )
    assert store.insight is not None and store.insight.not_enrolled is not None
    assert store.insight.not_enrolled["as_of_call_id"] == "callB"
    # an earlier call read later: its read is the newest, so its note replaces the other
    run(example_dir, store, ["callA"], answers(A_FACTOR, note()))
    n = store.insight.not_enrolled
    assert (n["as_of_call_id"], n["side"], n["stale"]) == ("callA", "both", False)
    # a read that produces no note keeps the last one, marked stale
    res, _ = run(example_dir, store, ["callC"], answers())
    carried = store.insight.not_enrolled
    assert carried is not None and carried["stale"] is True
    assert {k: v for k, v in carried.items() if k != "stale"} == {k: v for k, v in n.items() if k != "stale"}
    assert res.write_set.call_analysis[0].checks["not_enrolled_carried"] == 1


def test_a_carried_note_whose_evidence_is_gone_is_removed(example_dir: Path) -> None:
    store = MemoryStore()
    run(example_dir, store, ["callA"], answers(A_FACTOR, note()))
    # callA read again: its factor is gone, so the advisor reason no longer stands, and the note
    # (written to explain it) is removed rather than kept with the reason nulled
    res, _ = run(example_dir, store, ["callA"], answers())
    assert store.insight is not None and store.insight.not_enrolled is None
    checks = res.write_set.call_analysis[0].checks
    assert checks["not_enrolled_carried_advisor_reason_ungrounded"] == 1
    assert checks["not_enrolled_carried_dropped_ungrounded"] == 1
    assert "not_enrolled_carried" not in checks


def test_a_carried_note_whose_evidence_stands_stays_stale(example_dir: Path) -> None:
    store = MemoryStore()
    run(example_dir, store, ["callA"], answers(A_FACTOR, note()))
    res, _ = run(example_dir, store, ["callA"], answers(A_FACTOR))  # read again, same factor
    assert store.insight is not None and store.insight.not_enrolled is not None
    n = store.insight.not_enrolled
    assert (n["side"], n["lead_reason"], n["advisor_reason"], n["stale"]) == (
        "both",
        "OBJ_E01",
        "ADV_E03",
        True,
    )
    assert res.write_set.call_analysis[0].checks["not_enrolled_carried"] == 1


def test_a_lead_never_given_a_note_stays_without_one(example_dir: Path) -> None:
    store = MemoryStore()
    run(example_dir, store, ["callA"], answers(A_FACTOR))
    assert store.insight is not None and store.insight.not_enrolled is None
    assert "not_enrolled_missing" in store.analyses[("callA", 1)].checks


def test_the_persona_never_sees_advisor_factors(example_dir: Path) -> None:
    """The lead's persona and card come from what the lead said only: calls read with and without
    advisor factors and notes give the same persona, card, items and exchanges."""
    told, silent = MemoryStore(), MemoryStore()
    for names in (["callA"], ["callB", "callC"], ["callD"]):
        run(example_dir, told, names, answers({**A_FACTOR, **B_FACTOR}, note()))
        run(example_dir, silent, names, answers())
    assert told.persona is not None and silent.persona is not None
    assert told.persona.persona_code == silent.persona.persona_code
    assert told.persona.placement == silent.persona.placement
    assert told.insight is not None and silent.insight is not None
    assert told.insight.card == silent.insight.card
    assert told.item_rows() == silent.item_rows() and told.exchanges == silent.exchanges
    assert told.factors and not silent.factors


# ------------------------------------------------------------------ the taxonomy and the labels
def _taxonomy() -> dict[str, Any]:
    return json.loads(EXAMPLE_TAXONOMY.read_text(encoding="utf-8"))


def test_a_taxonomy_without_the_advisor_dimension_fails_to_start_with_a_clear_message() -> None:
    t = _taxonomy()
    del t["dimensions"]["advisor_factors"]
    with pytest.raises(PrivateContentError, match=r"dimension advisor_factors is missing\. Prompt v6\.2"):
        Taxonomy.from_dict(t)


def test_the_worker_refuses_to_start_on_such_a_taxonomy(
    tmp_path: Path, example_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    private = tmp_path / "private"
    private.mkdir()
    for f in example_dir.iterdir():
        (private / f.name).write_bytes(f.read_bytes())
    t = _taxonomy()
    del t["dimensions"]["advisor_factors"]
    (private / "taxonomy.json").write_text(json.dumps(t), encoding="utf-8")
    env = {
        "HUB_PRIVATE_DIR": str(private),
        "HUB_LOG_SALT": "a-test-salt-of-enough-length",
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": "postgresql://hub_worker@127.0.0.1:1/none",
    }
    assert cli.main(["--check"], env) == 2
    err = capsys.readouterr().err
    assert "refusing to start" in err and "dimension advisor_factors is missing" in err


def test_only_advisor_codes_start_adv_and_every_advisor_code_does() -> None:
    t = _taxonomy()
    t["dimensions"]["advisor_factors"]["categories"][0]["id"] = "OBJ_E09"
    with pytest.raises(PrivateContentError, match="only advisor_factors codes"):
        Taxonomy.from_dict(t)
    t = _taxonomy()
    t["dimensions"]["objections"]["categories"][0]["id"] = "ADV_E09"
    with pytest.raises(PrivateContentError, match="only advisor_factors codes"):
        Taxonomy.from_dict(t)
    ok = Taxonomy.from_dict(_taxonomy())
    assert ok.codes("advisor_factors") == {"ADV_E01", "ADV_E02", "ADV_E03"}
    assert "advisor_factors (Advisor factor:" in ok.render()


def test_the_reference_import_loads_advisor_labels_as_their_own_kind() -> None:
    labels = {r["code"]: r for r in build_labels(_taxonomy())}
    assert (
        labels["ADV_E01"]["kind"] == "advisor_factor" and labels["ADV_E01"]["label"] == "Question left open"
    )
    assert labels["OBJ_E01"]["kind"] == "objection"


# ------------------------------------------------------------------ the quality gate's own lines
def test_the_gate_reports_factors_and_notes_on_their_own_lines() -> None:
    c1 = {
        "call_id": "c1",
        "outcome": "ready",
        "items": [{"kind": "objection", "category": "OBJ_E01", "source": "stated"}],
        "checks": {"advisor_factor_dropped_speaker": 2, "not_enrolled_side_corrected": 1},
        "advisor_factors": [
            {"category": "ADV_E01", "quote_speaker": "advisor"},
            {"category": None, "quote_speaker": "lead"},
        ],
        "not_enrolled": {"side": "lead"},
    }
    c2 = {"call_id": "c2", "outcome": "ready", "items": [], "checks": {}, "advisor_factors": []}
    failed = {"call_id": "c3", "outcome": "failed", "advisor_factors": [{"category": "ADV_E02"}]}
    records = [
        {
            "lead_id": "L1",
            "calls": [c1, c2, failed],
            "not_enrolled": {
                "side": "both",
                "lead_reason": "OBJ_E01",
                "advisor_reason": "ADV_E01",
                "confidence": "high",
            },
        },
        {"lead_id": "L2", "calls": [failed], "not_enrolled": None},
    ]
    f = m.advisor_factors(records)
    assert (f.calls, f.kept, f.calls_with_one, f.per_call) == (2, 2, 1, 1.0)
    assert f.by_code == {"ADV_E01": 1, "none": 1} and f.by_speaker == {"advisor": 1, "lead": 1}
    assert f.dropped["advisor_factor_dropped_speaker"] == 2
    n = m.not_enrolled_notes(records)
    assert (n.leads, n.written, n.leads_with_one, n.share) == (1, 1, 1, 1.0)
    assert n.by_side == {"both": 1} and n.by_lead_reason == {"OBJ_E01": 1}
    assert n.by_advisor_reason == {"ADV_E01": 1} and n.by_confidence == {"high": 1}
    assert n.corrected["not_enrolled_side_corrected"] == 1
    # never a disagreement with the stored read: the objection measure reads items only
    baseline = {
        "L1": {
            "items": [
                {
                    "call_id": "c1",
                    "kind": "objection",
                    "category": "OBJ_E01",
                    "source": "stated",
                    "item_id": "b1",
                    "minute": 1.0,
                }
            ]
        }
    }
    stripped = [
        {
            **r,
            "not_enrolled": None,
            "calls": [
                {k: v for k, v in c.items() if k not in ("advisor_factors", "not_enrolled")}
                for c in r["calls"]
            ],
        }
        for r in records
    ]
    with_them, without = m.objection_counts(records, baseline), m.objection_counts(stripped, baseline)
    assert (with_them.stored, with_them.found, with_them.matched) == (
        without.stored,
        without.found,
        without.matched,
    )
