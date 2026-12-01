from __future__ import annotations

import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub_worker.persona import (
    INSUF,
    LOG,
    NCP,
    NMP,
    PROV,
    CallSignal,
    Item,
    PersonaRules,
    RuleOptions,
    assign_persona,
)
from hub_worker.private_content import PrivateContentError

T0 = datetime(2026, 11, 2, 10, 0, tzinfo=UTC)


@pytest.fixture
def rules(example_dir: Path) -> PersonaRules:
    return PersonaRules.load(example_dir)


def it(
    call: int,
    kind: str,
    cat: str | None,
    primary: bool = False,
    *,
    lead: str = "L1",
    source: str = "stated",
    day: int | None = None,
) -> Item:
    """An item on call `call`; calls start one day apart unless `day` says otherwise."""
    start = T0 + timedelta(days=call if day is None else day)
    return Item(lead, f"call-{call}", start, kind, cat, primary, source)


class TestPlace:
    def test_pain_rule(self, rules: PersonaRules) -> None:
        assert rules.place("pain", "PAIN_E01", []) == "P91"
        assert rules.place("pain", "PAIN_E09", []) is None

    def test_pain_by_motivation_tries_motivations_in_code_order(self, rules: PersonaRules) -> None:
        assert rules.place("pain", "PAIN_E03", ["MOT_E03", "MOT_E02"]) == "P92"
        assert rules.place("pain", "PAIN_E03", ["MOT_E03"]) == "P93"
        assert rules.place("pain", "PAIN_E03", ["MOT_E01"]) == "P94"  # the default

    def test_motivation_rule(self, rules: PersonaRules) -> None:
        assert rules.place("motivation", "MOT_E04", []) == "P94"
        assert rules.place("motivation", "MOT_E02", []) is None

    def test_coverage(self, rules: PersonaRules) -> None:
        assert rules.pain_covered("PAIN_E03") and not rules.pain_covered("PAIN_E09")
        assert rules.motivation_covered("MOT_E01") and not rules.motivation_covered("MOT_E02")


class TestApprovedLeadRule:
    def test_primary_item_counts_double(self, rules: PersonaRules) -> None:
        items = [it(1, "pain", "PAIN_E01"), it(2, "pain", "PAIN_E02", primary=True)]
        p = assign_persona(items, rules, method="approved_lead")
        assert (p.anchor_category, p.persona_code, p.how) == ("PAIN_E02", "P92", "pain")
        assert [r.score for r in p.scores["pain"]] == [2, 1]

    def test_covered_beats_a_higher_score(self, rules: PersonaRules) -> None:
        items = [it(1, "pain", "PAIN_E09"), it(2, "pain", "PAIN_E09"), it(3, "pain", "PAIN_E01")]
        p = assign_persona(items, rules, method="approved_lead")
        assert p.anchor_category == "PAIN_E01"

    def test_earlier_call_wins_a_tie(self, rules: PersonaRules) -> None:
        items = [it(2, "pain", "PAIN_E01"), it(1, "pain", "PAIN_E02")]
        assert assign_persona(items, rules, method="approved_lead").anchor_category == "PAIN_E02"

    def test_every_item_counts_even_on_one_call(self, rules: PersonaRules) -> None:
        items = [it(1, "pain", "PAIN_E01"), it(1, "pain", "PAIN_E01"), it(1, "pain", "PAIN_E02", True)]
        p = assign_persona(items, rules, method="approved_lead")
        # 1 + 1 against 2: tie on score and call, so the first category seen wins (approved behaviour)
        assert p.anchor_category == "PAIN_E01"

    def test_last_tie_break_is_item_order(self, rules: PersonaRules) -> None:
        a, b = it(1, "pain", "PAIN_E01"), it(1, "pain", "PAIN_E02")
        assert assign_persona([a, b], rules, method="approved_lead").anchor_category == "PAIN_E01"
        assert assign_persona([b, a], rules, method="approved_lead").anchor_category == "PAIN_E02"


class TestRCall:
    def test_distinct_calls_not_items(self, rules: PersonaRules) -> None:
        items = [it(1, "pain", "PAIN_E01")] * 3 + [it(1, "pain", "PAIN_E02"), it(2, "pain", "PAIN_E02")]
        p = assign_persona(items, rules)
        assert p.anchor_category == "PAIN_E02"
        rows = {r.category: (r.score, r.calls) for r in p.scores["pain"]}
        assert rows == {"PAIN_E02": (2, 2), "PAIN_E01": (1, 1)}

    def test_primary_comes_from_the_earliest_call_that_names_one(self, rules: PersonaRules) -> None:
        items = [
            it(1, "pain", "PAIN_E01"),
            it(2, "pain", "PAIN_E02", primary=True),
            it(3, "pain", "PAIN_E01", primary=True),
        ]
        p = assign_persona(items, rules)
        # PAIN_E01: 2 calls, PAIN_E02: 1 call + 1 for the lead's primary (call 2): tie at 2,
        # and PAIN_E01 was stated first
        assert {r.category: r.score for r in p.scores["pain"]} == {"PAIN_E01": 2, "PAIN_E02": 2}
        assert p.anchor_category == "PAIN_E01"
        assert [r.primary for r in p.scores["pain"]] == [False, True]

    def test_ties_fall_to_category_code(self, rules: PersonaRules) -> None:
        items = [it(1, "pain", "PAIN_E02"), it(1, "pain", "PAIN_E01")]
        assert assign_persona(items, rules).anchor_category == "PAIN_E01"
        assert assign_persona(items[::-1], rules).anchor_category == "PAIN_E01"

    def test_call_start_time_orders_calls_not_analysis_order(self, rules: PersonaRules) -> None:
        late_analysed = it(9, "pain", "PAIN_E02", day=0)  # analysed last, but the earliest call
        items = [it(1, "pain", "PAIN_E01"), late_analysed]
        p = assign_persona(items, rules)
        assert p.anchor_category == "PAIN_E02" and p.anchor_call_id == "call-9"

    def test_uncoded_primary_gives_no_bonus(self, rules: PersonaRules) -> None:
        items = [
            it(1, "pain", "none", primary=True),
            it(2, "pain", "PAIN_E02", primary=True),
            it(3, "pain", "PAIN_E01"),
            it(4, "pain", "PAIN_E01"),
        ]
        p = assign_persona(items, rules)
        assert p.anchor_category == "PAIN_E01"
        assert not any(r.primary for r in p.scores["pain"])

    def test_order_independence_on_random_leads(self, rules: PersonaRules) -> None:
        rnd = random.Random(20261202)
        pains = ["PAIN_E01", "PAIN_E02", "PAIN_E03", "PAIN_E09", "none"]
        mots = ["MOT_E01", "MOT_E02", "MOT_E03", "MOT_E04", "MOT_E09", None]
        for lead in range(300):
            n_calls = rnd.randint(1, 6)
            items: list[Item] = []
            for c in range(n_calls):
                day = rnd.randint(0, 3)  # several calls can share a day
                for _ in range(rnd.randint(0, 4)):
                    kind = rnd.choice(["pain", "motivation", "gap", "objection"])
                    cat = rnd.choice(pains if kind == "pain" else mots)
                    items.append(it(c, kind, cat, rnd.random() < 0.3, lead=f"L{lead}", day=day))
            base = assign_persona(items, rules).to_record()
            for _ in range(20):
                shuffled = items[:]
                rnd.shuffle(shuffled)
                assert assign_persona(shuffled, rules).to_record() == base

    def test_adding_a_call_between_earlier_ones(self, rules: PersonaRules) -> None:
        first = [it(1, "pain", "PAIN_E01", True), it(3, "pain", "PAIN_E02")]
        middle = [it(2, "pain", "PAIN_E02", True)]
        once = assign_persona(first + middle, rules)
        in_steps = assign_persona(middle + first, rules)
        assert once.to_record() == in_steps.to_record()
        # PAIN_E01: 1 call + 1 (primary of the earliest call) = 2; PAIN_E02: 2 calls = 2 (its
        # primary on call 2 does not count); the tie goes to the earlier call
        assert once.anchor_category == "PAIN_E01"
        assert {r.category: r.score for r in once.scores["pain"]} == {"PAIN_E01": 2, "PAIN_E02": 2}


class TestFallThrough:
    def test_motivation_anchor_needs_a_covered_motivation(self, rules: PersonaRules) -> None:
        p = assign_persona([it(1, "motivation", "MOT_E02"), it(2, "motivation", "MOT_E04")], rules)
        assert (p.persona_code, p.how, p.anchor_kind) == ("P94", "motivation", "motivation")

    def test_pain_by_motivation_uses_the_leads_motivations(self, rules: PersonaRules) -> None:
        items = [it(1, "pain", "PAIN_E03"), it(2, "motivation", "MOT_E03")]
        p = assign_persona(items, rules)
        assert (p.persona_code, p.motivations) == ("P93", ("MOT_E03",))

    def test_uncovered_pain_is_no_matching_persona(self, rules: PersonaRules) -> None:
        p = assign_persona([it(1, "pain", "PAIN_E09"), it(1, "motivation", "MOT_E01")], rules)
        assert (p.persona_code, p.how, p.counted) == (NMP, "none", False)

    def test_lead_form_comes_after_motivation(self, rules: PersonaRules) -> None:
        items = [it(1, "motivation", "MOT_E02")]
        p = assign_persona(items, rules, laid_off=True)
        assert (p.persona_code, p.how, p.anchor_category) == ("P91", "form", "PAIN_E01")
        p2 = assign_persona([it(1, "motivation", "MOT_E03")], rules, laid_off=True)
        assert p2.how == "motivation"

    def test_no_anchor_and_no_hint_is_insufficient(self, rules: PersonaRules) -> None:
        p = assign_persona([it(1, "gap", "GAP_E01")], rules)
        assert (p.persona_code, p.how, p.counted) == (INSUF, "insufficient", False)

    def test_best_fit_hint_of_the_latest_call_is_provisional(self, rules: PersonaRules) -> None:
        calls = [
            CallSignal("call-1", T0, persona_hint="P92"),
            CallSignal("call-2", T0 + timedelta(days=1), persona_hint="P93"),
        ]
        p = assign_persona([], rules, lead_id="L1", calls=calls)
        assert (p.persona_code, p.persona_suggested, p.how) == (PROV, "P93", "best_fit")
        p2 = assign_persona([], rules, lead_id="L1", calls=[CallSignal("c", T0, persona_hint="NONE")])
        assert (p2.persona_code, p2.how) == (NCP, "no_clear_persona")
        with pytest.raises(ValueError, match="hint"):
            assign_persona([], rules, lead_id="L1", calls=[CallSignal("c", T0, persona_hint="P99")])

    def test_confirmed_summaries_only_with_option_c(self, rules: PersonaRules) -> None:
        items = [it(1, "pain", "PAIN_E02", source="confirmed_summary"), it(1, "motivation", "MOT_E02")]
        assert assign_persona(items, rules).persona_code == INSUF
        p = assign_persona(items, rules, options=RuleOptions(confirmed_summaries=True))
        assert (p.persona_code, p.how) == ("P92", "confirmed_summary")
        # stated evidence always ranks first; the lead form ranks before confirmed summaries
        p2 = assign_persona(items, rules, laid_off=True, options=RuleOptions(confirmed_summaries=True))
        assert p2.how == "form"

    def test_logistics_rule_only_with_its_option(self, rules: PersonaRules) -> None:
        calls = [CallSignal("c1", T0, logistics_only=True), CallSignal("c2", T0 + timedelta(1), True)]
        assert assign_persona([], rules, lead_id="L1", calls=calls).persona_code == INSUF
        on = RuleOptions(logistics_rule=True)
        assert assign_persona([], rules, lead_id="L1", calls=calls, options=on).persona_code == LOG
        mixed = [calls[0], CallSignal("c2", T0 + timedelta(1), False)]
        assert assign_persona([], rules, lead_id="L1", calls=mixed, options=on).persona_code == INSUF
        with_item = [Item("L1", "c1", T0, "question", None)]
        assert assign_persona(with_item, rules, calls=calls, options=on).persona_code == INSUF


class TestValidation:
    def test_items_of_two_leads(self, rules: PersonaRules) -> None:
        with pytest.raises(ValueError, match="more than one lead"):
            assign_persona([it(1, "pain", "PAIN_E01", lead="A"), it(1, "pain", "PAIN_E01", lead="B")], rules)

    def test_bad_items(self) -> None:
        with pytest.raises(ValueError, match="kind"):
            Item("L", "c", T0, "feeling", None)
        with pytest.raises(ValueError, match="offset"):
            Item("L", "c", datetime(2026, 1, 1), "pain", None)
        with pytest.raises(ValueError, match="confirmed"):
            Item("L", "c", T0, "gap", None, source="confirmed_summary")

    def test_one_call_with_two_start_times(self, rules: PersonaRules) -> None:
        items = [it(1, "pain", "PAIN_E01"), Item("L1", "call-1", T0, "pain", "PAIN_E02")]
        with pytest.raises(ValueError, match="start times"):
            assign_persona(items, rules)

    def test_record_is_json(self, rules: PersonaRules) -> None:
        p = assign_persona([it(1, "pain", "PAIN_E03", True), it(2, "motivation", "MOT_E02")], rules)
        rec = json.loads(json.dumps(p.to_record()))
        assert rec["anchor"] == {"kind": "pain", "category": "PAIN_E03", "call_id": "call-1"}
        assert rec["persona_code"] == "P92" and rec["how"] == "pain" and rec["method"] == "r_call"
        assert rec["scores"]["pain"][0]["primary"] is True


class TestRulesFile:
    def base(self) -> dict:
        return {
            "format": "persona_rules/1",
            "rules_version": "t",
            "personas": [{"code": "P01"}, {"code": "P02"}],
            "pain_rules": {"P1": "P01"},
            "pain_by_motivation": {},
            "motivation_rules": {"M1": "P02"},
            "form_laid_off_category": "P1",
        }

    def test_valid(self) -> None:
        assert PersonaRules.from_dict(self.base()).personas == ("P01", "P02")

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"pain_rules": {"P1": "Z"}}, "unknown persona"),
            ({"personas": [{"code": "P01"}, {"code": "P01"}]}, "unique"),
            ({"personas": [{"code": "P01"}, {"code": "P02"}, {"code": "PROV"}]}, "group codes"),
            ({"personas": [{"code": "P01"}, {"code": "P02"}, {"code": "INSUF"}]}, "group codes"),
            ({"personas": [{"code": "P01"}, {"code": "P02"}, {"code": "A"}]}, "look like P01"),
            ({"personas": [{"code": "P01"}, {"code": "P02"}, {"code": "P100"}]}, "look like P01"),
            ({"pain_by_motivation": {"P1": {"by_motivation": {}, "default": None}}}, "both"),
            ({"form_laid_off_category": "P9"}, "form_laid_off_category"),
        ],
    )
    def test_invalid(self, change: dict, message: str) -> None:
        with pytest.raises(PrivateContentError, match=message):
            PersonaRules.from_dict(self.base() | change)
