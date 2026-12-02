"""The nightly statistics without a database: the persona_stat shape and the approach statistics
gate of design 7.10, with invented units on both sides of every gate condition."""

from __future__ import annotations

import math

import pytest

from hub_worker.stats import (
    MIN_ENROLLED,
    MIN_LEADS,
    Unit,
    approach_rows,
    decide,
    half_of,
    newcombe,
    persona_stats,
    wilson,
)


# ------------------------------------------------------------------ persona_stat
def test_persona_stats_shape_and_method_split():
    rows = [
        ("P01", None, "earlier_lead_method", 40, 5),
        ("P01", None, "per_call_method", 7, 1),
        ("PROV", "P01", "per_call_method", 3, 0),
        ("PROV", "P02", "earlier_lead_method", 2, 1),
        ("NCP", None, "per_call_method", 9, 2),  # a group, not a persona
        ("P99", None, "per_call_method", 4, 4),  # not an approved persona: ignored
    ]
    stats = persona_stats(rows, ["P01", "P02"], "per_call_method")
    assert stats["P01"] == {
        "leads": 47,
        "enrolled": 6,
        "provisional": 3,
        "source": "nightly",
        "by_method": {
            "earlier_lead_method": {"leads": 40, "enrolled": 5, "provisional": 0},
            "per_call_method": {"leads": 7, "enrolled": 1, "provisional": 3},
        },
        "new_method": "per_call_method",
        "new_method_leads": 7,
    }
    assert stats["P02"]["leads"] == 0 and stats["P02"]["provisional"] == 2
    assert stats["P02"]["new_method_leads"] == 0


# ------------------------------------------------------------------ intervals
def test_wilson_interval_known_values():
    low, high = wilson(10, 40)  # 25%
    assert low == pytest.approx(0.1419, abs=1e-4) and high == pytest.approx(0.4019, abs=1e-4)
    assert wilson(0, 30)[0] == 0.0 and wilson(30, 30)[1] == pytest.approx(1.0)
    assert wilson(0, 0) == (0.0, 1.0)


def test_newcombe_difference_interval():
    # Newcombe (1998), table II example: 56/70 against 48/80 -> 0.0524 to 0.3339
    low, high = newcombe(56, 70, 48, 80)
    assert low == pytest.approx(0.0524, abs=1e-3) and high == pytest.approx(0.3339, abs=1e-3)
    low, high = newcombe(5, 30, 5, 30)
    assert low < 0 < high and math.isclose(low, -high, abs_tol=1e-12)


# ------------------------------------------------------------------ the gate
def units(approach: str, leads: int, enrolled: int, *, halves=None, pid="P01", theme="OBJ_A", prefix=None):
    """`leads` units of one approach, the first `enrolled` of them enrolled. `halves` gives each
    unit's half (default: alternating)."""
    prefix = prefix or approach
    out = []
    for i in range(leads):
        half = halves[i] if halves is not None else i % 2
        out.append(Unit(f"{prefix}-{i:03d}", pid, theme, approach, f"X-{prefix}-{i:03d}", i < enrolled, half))
    return out


def test_a_clear_winner_passes():
    d = decide(units("APP_A", 30, 15) + units("APP_B", 40, 4))
    assert d.winner == "APP_A" and d.passed and d.reasons == []


@pytest.mark.parametrize("leads, passes", [(MIN_LEADS - 1, False), (MIN_LEADS, True)])
def test_at_least_30_leads_in_an_approach(leads, passes):
    d = decide(units("APP_A", leads, 15) + units("APP_B", MIN_LEADS - 1, 0))
    assert d.passed is passes
    if not passes:
        assert d.winner is None and d.reasons == ["no approach has 30 leads"]


@pytest.mark.parametrize("enrolled, passes", [(MIN_ENROLLED - 1, False), (MIN_ENROLLED, True)])
def test_at_least_10_enrolled_in_the_winner(enrolled, passes):
    d = decide(units("APP_A", 30, enrolled) + units("APP_B", 60, 0))
    assert d.winner == "APP_A" and d.passed is passes
    assert ("fewer than 10 enrolled" in d.reasons) is (not passes)


@pytest.mark.parametrize(
    "rest_enrolled, passes",
    [(6, False),  # 10/30 against 6/30: the interval of the difference includes zero
     (1, True)],  # 10/30 against 1/30: it does not
)  # fmt: skip
def test_the_interval_must_exclude_zero(rest_enrolled, passes):
    d = decide(units("APP_A", 30, 10) + units("APP_B", 30, rest_enrolled))
    assert d.winner == "APP_A" and d.passed is passes
    assert ("interval includes zero" in d.reasons) is (not passes)


def test_the_split_half_check():
    # 16 of 40 enrolled against 4 of 40: clear overall
    holds = decide(units("APP_A", 40, 16) + units("APP_B", 40, 4))
    assert holds.passed
    # the same totals, but every enrolled lead of the winner falls in half 1 and the rest's
    # enrolled leads in half 0: in half 0 the winner is not ahead
    a_halves = [1] * 16 + [0] * 24
    b_halves = [0] * 4 + [1] * 36
    fails = decide(units("APP_A", 40, 16, halves=a_halves) + units("APP_B", 40, 4, halves=b_halves))
    assert fails.winner == "APP_A" and not fails.passed
    assert fails.reasons == ["split half 0 does not hold"]


def test_nothing_to_compare_with_does_not_pass():
    d = decide(units("APP_A", 40, 20))
    assert d.winner == "APP_A" and not d.passed and "nothing to compare with" in d.reasons


def test_the_winner_is_the_highest_rate_among_approaches_with_30_leads():
    # APP_C has the best rate but only 10 leads; it still counts in the rest of the cell
    d = decide(units("APP_A", 30, 12) + units("APP_B", 35, 2) + units("APP_C", 10, 9))
    assert d.winner == "APP_A"


def test_rows_per_approach_and_only_the_winner_carries_the_gate():
    cell = units("APP_A", 30, 15) + units("APP_B", 40, 4)
    other = units("APP_A", 12, 3, theme="OBJ_B", prefix="B")
    rows, decisions = approach_rows(cell + other)
    assert [(r.theme, r.approach, r.leads, r.enrolled, r.gate_passed) for r in rows] == [
        ("OBJ_A", "APP_A", 30, 15, True),
        ("OBJ_A", "APP_B", 40, 4, False),
        ("OBJ_B", "APP_A", 12, 3, False),
    ]
    a = rows[0]
    assert a.rate == 0.5 and 0 < a.rate_low < 0.5 < a.rate_high < 1
    assert len(a.examples) == 3
    assert decisions[("P01", "OBJ_A")].passed and not decisions[("P01", "OBJ_B")].passed


def test_examples_prefer_a_reply_an_advanced_outcome_and_an_enrolled_lead():
    base = dict(pid="P01", theme="OBJ_A", approach="APP_A", half=0)
    us = [
        Unit("L1", exchange_id="X1", enrolled=False, example_rank=(1, 1, 1), **base),
        Unit("L2", exchange_id="X2", enrolled=True, example_rank=(0, 1, 0), **base),
        Unit("L3", exchange_id="X3", enrolled=False, example_rank=(0, 0, 1), **base),
        Unit("L4", exchange_id="X4", enrolled=True, example_rank=(0, 0, 0), **base),
    ]
    rows, _ = approach_rows(us)
    assert rows[0].examples == ("X4", "X3", "X2")


def test_halves_are_stable():
    assert half_of("LEAD-1") == half_of("LEAD-1")
    assert {half_of(f"LEAD-{i}") for i in range(20)} == {0, 1}
