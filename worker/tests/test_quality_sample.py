"""The gate's sample: stable by hash, quotas per persona, groups in turn, arm B inside arm A, short
strata reported, gold leads first. Every id and code is invented (personas P91 to P94)."""

from __future__ import annotations

import pytest

from hub_worker.quality.sample import Candidate, SampleSpec, arm_lead_ids, ordered, pick_sample, rank

PERSONAS = ("P91", "P92", "P93", "P94")
GROUPS = ("PROV", "NCP", "LOG", "NMP")


def world(per_persona=(30, 25, 8, 0), per_group=(40, 3, 0, 20), calls=3) -> list[Candidate]:
    out = []
    for code, n in zip(PERSONAS, per_persona, strict=True):
        out += [Candidate(f"L-{code}-{i:03d}", code, calls + i % 3) for i in range(n)]
    for code, n in zip(GROUPS, per_group, strict=True):
        out += [Candidate(f"L-{code}-{i:03d}", code, 1 + i % 4) for i in range(n)]
    out.append(Candidate("L-OTHER-1", "INSUF", 2))
    return out


def spec(**kw) -> SampleSpec:
    values = {"seed": "gate-test", "personas": PERSONAS, "groups": GROUPS}
    values.update(kw)
    return SampleSpec(**values)


def test_the_same_seed_gives_the_same_sample_and_order_does_not_matter():
    cands = world()
    first = pick_sample(cands, spec())
    again = pick_sample(list(reversed(cands)), spec())
    assert first == again
    other = pick_sample(cands, spec(seed="another-seed"))
    assert arm_lead_ids(other, "A") != arm_lead_ids(first, "A")


def test_rank_is_a_stable_hash_of_seed_and_id():
    assert rank("s", "L1") == rank("s", "L1")
    assert rank("s", "L1") != rank("t", "L1")
    assert ordered("s", ["L2", "L1", "L3"]) == sorted(["L1", "L2", "L3"], key=lambda k: rank("s", k))


def test_quotas_per_persona_and_short_strata_are_reported():
    picked = pick_sample(world(), spec())
    strata = {s["stratum"]: s for s in picked["strata"]}
    a = picked["arms"]["A"]
    by = {code: [e for e in a if e["stratum"] == code] for code in PERSONAS}
    assert [len(by[c]) for c in PERSONAS] == [20, 20, 8, 0]
    assert strata["P93"]["short_a"] == 12 and strata["P93"]["short_b"] == 2
    assert strata["P94"] == {
        "stratum": "P94",
        "kind": "persona",
        "available": 0,
        "wanted_a": 20,
        "picked_a": 0,
        "short_a": 20,
        "wanted_b": 10,
        "picked_b": 0,
        "short_b": 10,
    }
    # the picks inside a stratum are the first by hash
    pool = [c.lead_id for c in world() if c.code == "P91"]
    assert [e["lead_id"] for e in by["P91"]] == ordered("gate-test", pool)[:20]
    assert picked["other_codes"] == {"INSUF": 1}
    assert "L-OTHER-1" not in arm_lead_ids(picked, "A")


def test_groups_are_taken_in_turn_so_a_small_group_does_not_leave_the_total_short():
    picked = pick_sample(world(), spec(group_total=50))
    groups = [e for e in picked["arms"]["A"] if e["stratum"] in GROUPS]
    counts = {g: sum(1 for e in groups if e["stratum"] == g) for g in GROUPS}
    # NCP has 3 and LOG none: PROV and NMP fill the rest, in turn
    assert counts == {"PROV": 27, "NCP": 3, "LOG": 0, "NMP": 20}
    assert picked["groups"] == {"wanted": 50, "picked": 50, "short": 0}
    small = pick_sample(world(per_group=(2, 1, 0, 0)), spec(group_total=50))
    assert small["groups"] == {"wanted": 50, "picked": 3, "short": 47}


def test_arm_b_is_a_subset_of_arm_a_with_its_own_quota():
    picked = pick_sample(world(), spec())
    a, b = set(arm_lead_ids(picked, "A")), arm_lead_ids(picked, "B")
    assert set(b) <= a
    per = {code: sum(1 for e in picked["arms"]["B"] if e["stratum"] == code) for code in PERSONAS}
    assert per == {"P91": 10, "P92": 10, "P93": 8, "P94": 0}
    assert not any(e["stratum"] in GROUPS for e in picked["arms"]["B"])
    with pytest.raises(ValueError, match="subset"):
        spec(persona_quota=5, arm_b_quota=6)


def test_gold_leads_come_first_in_their_stratum():
    cands = world()
    last = ordered("gate-test", [c.lead_id for c in cands if c.code == "P91"])[-1]
    picked = pick_sample(cands, spec(), gold=[last, "L-NOT-IN-BASELINE"])
    assert last in arm_lead_ids(picked, "A")
    assert picked["gold"] == {"listed": 2, "eligible": 1, "picked": 1}
    assert next(e for e in picked["arms"]["A"] if e["lead_id"] == last)["gold"] is True


def test_batch_run_takes_leads_with_two_calls_or_more_until_the_wanted_calls():
    picked = pick_sample(world(), spec(batch_calls=60))
    batch = picked["arms"]["batch"]
    assert set(arm_lead_ids(picked, "batch")) <= set(arm_lead_ids(picked, "A"))
    assert all(e["calls"] >= 2 for e in batch)
    total = sum(e["calls"] for e in batch)
    assert total >= 60 and total - batch[-1]["calls"] < 60
    est = picked["estimate"]
    assert est["calls_batch"] == total
    assert est["model_runs_batch"] == sum(-(-e["calls"] // 3) for e in batch)
    assert est["calls_a"] == sum(e["calls"] for e in picked["arms"]["A"])


def test_personas_default_to_those_in_the_baseline_and_codes_are_checked():
    picked = pick_sample(world(), SampleSpec(seed="s", groups=GROUPS))
    assert picked["spec"]["personas"] == ["P91", "P92", "P93"]  # P94 has no lead
    with pytest.raises(ValueError, match="two digits"):
        SampleSpec(seed="s", personas=("X1",))
    with pytest.raises(ValueError, match="twice"):
        pick_sample([Candidate("L1", "P91", 1), Candidate("L1", "P92", 1)], spec())
