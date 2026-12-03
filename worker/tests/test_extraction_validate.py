from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from extraction_fixtures import (
    CALL_1,
    CALL_1_START,
    CALL_2,
    CALL_2_START,
    answer,
    gap,
    item,
    section_1,
    section_2,
)

from hub_worker.extraction.prompt import CallInput, LeadContext, OpenPromise, Prompt, PromptBuilder
from hub_worker.extraction.taxonomy import SummaryTerms, Taxonomy
from hub_worker.extraction.transcript import Transcript
from hub_worker.extraction.validate import (
    BatchResult,
    CallAnalysis,
    CallRejected,
    parse_json_answer,
    summary_ok,
    validate_answer,
)
from hub_worker.masking import Masker, MaskWords
from hub_worker.persona import PersonaRules, assign_persona

CODES = ["P91", "P92", "P93", "P94"]
OPEN = LeadContext(
    open_promises=(
        OpenPromise("PR-1", "advisor", "send the brochure", date(2026, 11, 25), None),
        OpenPromise("PR-2", "lead", "share the resume", date(2026, 11, 25), None),
    )
)


@pytest.fixture
def env(example_dir: Path) -> dict[str, Any]:
    masker = Masker(MaskWords.load(example_dir))
    builder = PromptBuilder.from_dir(example_dir, require_ner=False)
    c1 = CallInput("call-1", CALL_1_START, 7.5, masker.mask(CALL_1).masked, OPEN)
    c2 = CallInput("call-2", CALL_2_START, 0.5, masker.mask(CALL_2).masked)
    return {
        "tax": Taxonomy.load(example_dir),
        "terms": SummaryTerms.load(example_dir),
        "one": builder.build([c1]),
        "two": builder.build([c1, c2]),
        "rules": PersonaRules.load(example_dir),
    }


def run(env: dict[str, Any], text: str, prompt: str = "one") -> BatchResult:
    p: Prompt = env[prompt]
    return validate_answer(text, p, env["tax"], CODES, env["terms"])


def one(env: dict[str, Any], section: dict[str, Any]) -> CallAnalysis:
    r = run(env, answer(section)).results["call-1"]
    assert isinstance(r, CallAnalysis), getattr(r, "errors", r)
    return r


class TestValidAnswer:
    def test_everything_passes(self, env: dict[str, Any]) -> None:
        a = one(env, section_1())
        assert a.quote_pass_rate == 1.0
        assert a.checks.get("quotes_checked") == a.checks.get("quotes_passed")
        kinds = [(x.kind, x.category, x.is_primary) for x in a.items]
        assert ("pain", "PAIN_E01", True) in kinds and ("gap", "GAP_E01", False) in kinds
        assert ("objection", "OBJ_E01", True) in kinds and ("question", None, False) in kinds
        obj = next(x for x in a.items if x.kind == "objection")
        assert obj.advisor_turn == (
            "We have an EMI option of 12,000 per month. Many people in your place joined and found roles."
        )
        assert obj.minute == 2.0 and obj.speaker == "lead"
        assert a.confirmed and a.confirmed[0].category == "MOT_E01"
        assert a.promises[0].due_on == date(2026, 12, 7) and a.promises[0].due_source == "stated"
        assert a.promises[0].made_on == date(2026, 11, 30)
        assert a.next_step is not None and a.next_step.callback_on == date(2026, 12, 5)
        assert a.ctc["current"]["min"] == 8 and a.price["quoted"]["amount"] == 250000
        assert len(a.price["discounts"]) == 1 and len(a.price["discount_asks"]) == 1
        assert a.summary is not None

    def test_items_feed_the_persona_rules(self, env: dict[str, Any]) -> None:
        a = one(env, section_1())
        items = a.persona_items("lead-1", CALL_1_START)
        p = assign_persona(items, env["rules"], calls=[a.call_signal(CALL_1_START)])
        assert (p.persona_code, p.anchor_category) == ("P91", "PAIN_E01")
        assert any(i.source == "confirmed_summary" for i in items)

    def test_fenced_answer_is_accepted(self, env: dict[str, Any]) -> None:
        text = "```json\n" + answer(section_1()) + "\n```"
        assert isinstance(run(env, text).results["call-1"], CallAnalysis)


class TestContentChecks:
    def test_invented_quote_drops_the_item(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["pain_points"].append(item("hates the boss", "my boss shouts every day", 1.0, "PAIN_E03"))
        a = one(env, s)
        assert [x.what for x in a.items if x.kind == "pain"] == ["lost job, still at home"]
        assert a.checks["dropped_quote_pain_points"] == 1
        assert a.quote_pass_rate is not None and a.quote_pass_rate < 1.0

    def test_unknown_category_becomes_none(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["pain_points"][0]["category"] = "PAIN_Z01"  # well formed, but not in this taxonomy
        s["skill_gaps"][0]["category"] = "PAIN_E01"  # a code of another dimension
        a = one(env, s)
        assert [x.category for x in a.items if x.kind in ("pain", "gap")] == [None, None]
        assert a.checks["unknown_category"] == 2

    def test_only_one_primary_per_list(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["pain_points"].append(item("job search slow", "I need a job fast", 1.3, "PAIN_E01", True))
        a = one(env, s)
        assert [x.is_primary for x in a.items if x.kind == "pain"] == [True, False]
        assert a.checks["extra_primary"] == 1

    def test_confirmed_summary_needs_the_next_line(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["confirmed_summaries"][0]["advisor_quote"] = "Hello, this is the advisor"
        a = one(env, s)
        assert a.confirmed == () and a.checks["confirmed_dropped"] == 1

    def test_reply_minutes_out_of_range(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["objections"][0]["reply_start_minute"] = 0.5
        a = one(env, s)
        obj = next(x for x in a.items if x.kind == "objection")
        assert obj.advisor_turn is None and obj.advisor_turn_check == "before_objection"

    def test_due_text_must_be_said_in_the_call(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["promises"][0]["due_text"] = "by Thursday"
        a = one(env, s)
        assert a.promises[0].due_on is None and a.promises[0].due_source == "default_2_working_days"
        assert a.checks["due_text_not_in_call"] == 1

    def test_promise_updates(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["promise_updates"] = [
            {"key": "PR-1", "status": "delivered", "quote": "I will send you the fee plan", "minute": 6.0},
            {"key": "PR-2", "status": "replaced", "quote": "she said something else", "minute": 1.0},
            {"key": "PR-9", "status": "delivered", "quote": "I will send you the fee plan", "minute": 6.0},
            {"key": "PR-1", "status": "still_open", "quote": None, "minute": None},
        ]
        a = one(env, s)
        assert [(u.key, u.status) for u in a.promise_updates] == [("PR-1", "delivered")]
        assert a.checks["update_dropped"] == 3

    def test_quantities(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["ctc"]["current"]["raw"] = "9 LPA"  # not inside its quote
        s["ctc"]["expected"]["min"], s["ctc"]["expected"]["max"] = 14, 12
        s["price"]["discounts"][0]["quote"] = "a big discount for you"
        a = one(env, s)
        assert a.ctc == {"current": None, "expected": None}
        assert a.price["discounts"] == []
        assert a.checks["value_dropped"] == 3

    @pytest.mark.parametrize(
        "summary",
        [
            "Lead found the 3 lakh fee high.",  # "3" is not said ("2.3" is)
            "Lead will decide in January.",  # a month not said
            "Lead joined the Puzzle Bootcamp.",  # a program name not said
            "Lead talked of a crore.",  # an amount word not said
        ],
    )
    def test_summary_checks(self, env: dict[str, Any], summary: str) -> None:
        s = section_1()
        s["summary"] = summary
        a = one(env, s)
        assert a.summary is None and a.checks["summary_dropped"] == 1

    def test_summary_numbers_ignore_timestamps(self) -> None:
        t = Transcript.parse("Speaker A [0:12:00.000]: hello there")
        assert not summary_ok("They spoke for 12 minutes.", t, [])
        assert summary_ok("They said hello.", t, [])

    def test_persona_hint(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["persona_hint"] = "Z99"
        a = one(env, s)
        assert a.persona_hint is None and a.checks["persona_hint_dropped"] == 1
        s["persona_hint"] = "NONE"
        assert one(env, s).persona_hint == "NONE"


class TestBatches:
    def test_two_calls_keyed_back_to_call_ids(self, env: dict[str, Any]) -> None:
        r = run(env, answer(section_1(), section_2()), "two")
        a1, a2 = r.results["call-1"], r.results["call-2"]
        assert isinstance(a1, CallAnalysis) and isinstance(a2, CallAnalysis)
        assert a2.call_key == "C2" and [x.category for x in a2.items] == ["PAIN_E09"]
        assert a2.summary is not None  # "Cloud Track" is said in call 2

    def test_quote_from_the_other_call_is_dropped(self, env: dict[str, Any]) -> None:
        s2 = section_2()
        s2["pain_points"].append(item("lost job", "I lost my job last month", 0.2, "PAIN_E01"))
        a2 = run(env, answer(section_1(), s2), "two").results["call-2"]
        assert isinstance(a2, CallAnalysis)
        assert [x.category for x in a2.items] == ["PAIN_E09"]
        assert a2.checks["dropped_quote_pain_points"] == 1

    def test_a_bad_section_rejects_only_that_call(self, env: dict[str, Any]) -> None:
        s2 = section_2()
        s2["surprise"] = 1
        r = run(env, answer(section_1(), s2), "two")
        assert isinstance(r.results["call-1"], CallAnalysis)
        bad = r.results["call-2"]
        assert isinstance(bad, CallRejected) and any("unexpected field" in e for e in bad.errors)
        assert r.rejected == ["call-2"]

    def test_missing_duplicate_and_unknown_sections(self, env: dict[str, Any]) -> None:
        stray = section_1()
        stray["call_key"] = "C3"
        r = run(env, answer(section_1(), section_1(), stray), "two")
        assert (
            isinstance(r.results["call-1"], CallRejected) and "more than one" in r.results["call-1"].errors[0]
        )
        assert isinstance(r.results["call-2"], CallRejected) and "no section" in r.results["call-2"].errors[0]
        assert r.unexpected_sections == 1

    @pytest.mark.parametrize(
        "text",
        [None, "", "no json here", "[1, 2]", json.dumps({"calls": []}) + "x{", json.dumps({"other": []})],
    )
    def test_unusable_answers_reject_every_call(self, env: dict[str, Any], text: str | None) -> None:
        r = run(env, text, "two")  # type: ignore[arg-type]
        assert set(r.rejected) == {"call-1", "call-2"}


LEAD_LINE = "I lost my job last month and I am still at home"
ADVISOR_LINE = "Many people in your place joined and found roles."
SAID = ("self_stated", "GAP_E01", False, None)
ASSESSED = ("ai_assessed", "GAP_E01", False, "high")


def gaps_of(a: CallAnalysis) -> list[tuple[str | None, str | None, bool, str | None]]:
    """(source, category, primary, confidence) of each kept skill gap, in order."""
    return [(x.source, x.category, x.is_primary, x.confidence) for x in a.items if x.kind == "gap"]


class TestSkillGapSources:
    """Prompt v6.1: skill gaps carry a source of three and a confidence (schema "Skill gaps")."""

    @pytest.mark.parametrize(
        ("change", "error"),
        [
            (lambda g: g.pop("confidence"), "missing confidence"),
            (lambda g: g.update(confidence="low"), "skill_gaps[0].confidence: not one of the allowed values"),
            (lambda g: g.update(source="model_guess"), "skill_gaps[0].source: not one of the allowed values"),
        ],
    )
    def test_confidence_is_required_and_both_enums_are_closed(
        self, env: dict[str, Any], change: Any, error: str
    ) -> None:
        s = section_1()
        change(s["skill_gaps"][0])
        r = run(env, answer(s)).results["call-1"]
        assert isinstance(r, CallRejected) and any(error in e for e in r.errors), r

    def test_the_list_limit_is_unchanged(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["skill_gaps"] = [gap(LEAD_LINE, "ai_assessed") for _ in range(16)]
        r = run(env, answer(s)).results["call-1"]
        assert isinstance(r, CallRejected) and any("more than 15 items" in e for e in r.errors)

    def test_the_lead_said_and_the_advisor_named_ignore_confidence(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["skill_gaps"] = [
            gap("I am weak at puzzles honestly", "self_stated", "medium"),
            gap(ADVISOR_LINE, "advisor_diagnosed", "medium"),
        ]
        a = one(env, s)
        assert gaps_of(a) == [SAID, ("advisor_diagnosed", "GAP_E01", False, None)]
        said, named = (x for x in a.items if x.kind == "gap")
        assert said.speaker == "lead" and not said.in_advisor_turn
        assert named.speaker == "advisor" and named.in_advisor_turn  # quoted from the advisor, as before
        assert not any(k.startswith("gap_ai_") for k in a.checks)

    def test_an_assessed_gap_on_a_lead_line_at_high_confidence_is_kept(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["skill_gaps"].append(gap(LEAD_LINE, "ai_assessed", "high", minute=0.1))
        a = one(env, s)
        assert gaps_of(a) == [SAID, ASSESSED]
        kept = next(x for x in a.items if x.source == "ai_assessed")
        assert kept.speaker == "lead" and not kept.in_advisor_turn and kept.quote == LEAD_LINE
        assert a.checks["gap_ai_kept"] == 1

    def test_a_medium_assessed_gap_is_dropped_and_counted(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["skill_gaps"].append(gap(LEAD_LINE, "ai_assessed", "medium"))
        a = one(env, s)
        assert gaps_of(a) == [SAID]
        assert a.checks["gap_ai_dropped_medium"] == 1 and "gap_ai_kept" not in a.checks
        assert a.quote_pass_rate == 1.0  # a drop for confidence is not a quote failure

    def test_an_assessed_gap_quoting_the_advisor_is_dropped(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["skill_gaps"].append(gap(ADVISOR_LINE, "ai_assessed"))
        a = one(env, s)
        assert [x.source for x in a.items if x.kind == "gap"] == ["self_stated"]
        assert a.checks["gap_ai_dropped_advisor_line"] == 1

    def test_an_assessed_gap_whose_quote_spans_two_lines_is_dropped(self, env: dict[str, Any]) -> None:
        lines = env["one"].keys["C1"].transcript.text.splitlines()
        i = next(n for n, line in enumerate(lines) if "weak at puzzles" in line)
        spanning = "found roles. " + lines[i][:40]  # end of the advisor's line, start of the lead's
        assert Transcript.parse(env["one"].keys["C1"].transcript.text).contains(spanning)
        s = section_1()
        s["skill_gaps"].append(gap(spanning, "ai_assessed"))
        a = one(env, s)
        assert [x.source for x in a.items if x.kind == "gap"] == ["self_stated"]
        assert a.checks["gap_ai_dropped_not_one_line"] == 1

    def test_an_invented_quote_fails_the_quote_check_first(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["skill_gaps"].append(gap("I can never solve a puzzle", "ai_assessed"))
        a = one(env, s)
        assert a.checks["dropped_quote_skill_gaps"] == 1
        assert not any(k.startswith("gap_ai_") for k in a.checks)

    def test_generic_speaker_labels_are_accepted_as_for_the_lead_said(self, env: dict[str, Any]) -> None:
        s2 = section_2()
        s2["skill_gaps"] = [gap("My commute is three hours a day", "ai_assessed")]
        a2 = run(env, answer(section_1(), s2), "two").results["call-2"]
        assert isinstance(a2, CallAnalysis)
        assert gaps_of(a2) == [ASSESSED]
        assert a2.items[-1].speaker == "generic"

    def test_a_dropped_assessed_gap_does_not_take_the_primary_flag(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["skill_gaps"] = [
            gap(LEAD_LINE, "ai_assessed", "medium", primary=True),
            gap("I am weak at puzzles honestly", "self_stated", primary=True),
        ]
        a = one(env, s)
        assert gaps_of(a) == [("self_stated", "GAP_E01", True, None)]
        assert "extra_primary" not in a.checks

    def test_a_kept_assessed_gap_follows_the_primary_rule_as_any_item(self, env: dict[str, Any]) -> None:
        s = section_1()
        s["skill_gaps"] = [
            gap(LEAD_LINE, "ai_assessed", primary=True),
            gap("I am weak at puzzles honestly", "self_stated", primary=True),
        ]
        a = one(env, s)
        assert gaps_of(a) == [("ai_assessed", "GAP_E01", True, "high"), SAID]
        assert a.checks["extra_primary"] == 1

    def test_assessed_gaps_never_reach_the_persona_rule(self, env: dict[str, Any]) -> None:
        plain = one(env, section_1())
        s = section_1()
        s["skill_gaps"].append(gap(LEAD_LINE, "ai_assessed"))
        with_assessed = one(env, s)
        items = with_assessed.persona_items("lead-1", CALL_1_START)
        assert items == plain.persona_items("lead-1", CALL_1_START)
        assert [i.source for i in items if i.kind == "gap"] == ["stated"]
        signal = [with_assessed.call_signal(CALL_1_START)]
        assert assign_persona(items, env["rules"], calls=signal) == assign_persona(
            plain.persona_items("lead-1", CALL_1_START), env["rules"], calls=signal
        )


def test_parse_json_answer() -> None:
    assert parse_json_answer('note: {"a": 1} done') == {"a": 1}
    assert parse_json_answer("{bad}") is None
