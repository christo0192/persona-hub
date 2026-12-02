"""Picking the gate's sample (design 7.8): stable and repeatable, by a hash of the id with a seed.

Arm A: a quota of leads per persona (the leads whose stored placement is that persona), plus a
shared total from the groups that are not counted in a persona, taken in turn from each group
so one small group cannot leave the total short while another has leads. Arm B: within each
persona, the first leads of arm A by the same hash, so arm B is always a subset of arm A. The
batch run: arm A leads with two calls or more, by their own hash order, until the wanted number
of calls is reached.

Within a stratum the order is the hash of `seed` and the lead id; leads of the gold set, when one
is given, come first in their stratum, so they are included as long as the quota allows. The
same baseline, seed and quotas always give the same sample; a new lead in the baseline can only
change a stratum if its hash ranks inside that stratum's quota.

Persona and group codes are parameters; nothing here knows the real codes.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from hub_worker.persona import PERSONA_CODE_RE

DEFAULT_GROUPS = ("PROV", "NCP", "LOG", "NMP")


def rank(seed: str, key: str) -> str:
    """The sort key of `key` under `seed`: 64 hex characters, uniform and stable."""
    return hashlib.sha256(f"{seed}\x1f{key}".encode()).hexdigest()


def ordered(seed: str, keys: Iterable[str]) -> list[str]:
    return sorted(keys, key=lambda k: (rank(seed, k), k))


@dataclass(frozen=True)
class Candidate:
    lead_id: str
    code: str  # the stored persona or group code
    calls: int  # source calls of the stored read that are loaded in the database


@dataclass(frozen=True)
class SampleSpec:
    seed: str
    personas: tuple[str, ...] = ()  # empty: every persona code found in the baseline
    persona_quota: int = 20
    arm_b_quota: int = 10
    groups: tuple[str, ...] = DEFAULT_GROUPS
    group_total: int = 50
    batch_calls: int = 60
    batch_size: int = 3

    def __post_init__(self) -> None:
        if not self.seed or len(self.seed) > 100:
            raise ValueError("the seed must be 1 to 100 characters")
        if self.persona_quota < 0 or self.arm_b_quota < 0 or self.group_total < 0 or self.batch_calls < 0:
            raise ValueError("quotas must be 0 or more")
        if self.arm_b_quota > self.persona_quota:
            raise ValueError("arm B is a subset of arm A: its quota cannot be larger")
        if not 1 <= self.batch_size <= 3:
            raise ValueError("a batch holds 1 to 3 calls")
        bad = [p for p in self.personas if not PERSONA_CODE_RE.fullmatch(p)]
        if bad:
            raise ValueError(f"persona codes must be P and two digits: {bad}")
        if set(self.personas) & set(self.groups):
            raise ValueError("a code cannot be both a persona and a group")

    def record(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "personas": list(self.personas),
            "persona_quota": self.persona_quota,
            "arm_b_quota": self.arm_b_quota,
            "groups": list(self.groups),
            "group_total": self.group_total,
            "batch_calls": self.batch_calls,
            "batch_size": self.batch_size,
        }


def _entry(c: Candidate, gold: frozenset[str]) -> dict[str, Any]:
    return {"lead_id": c.lead_id, "stratum": c.code, "calls": c.calls, "gold": c.lead_id in gold}


def pick_sample(
    candidates: Sequence[Candidate], spec: SampleSpec, gold: Iterable[str] = ()
) -> dict[str, Any]:
    """The sample as a plain dict (the `arms` and `strata` parts of sample.json)."""
    gold_set = frozenset(gold)
    ids = [c.lead_id for c in candidates]
    if len(set(ids)) != len(ids):
        raise ValueError("a lead appears twice among the candidates")
    by_code: dict[str, list[Candidate]] = {}
    for c in candidates:
        by_code.setdefault(c.code, []).append(c)
    personas = spec.personas or tuple(sorted(code for code in by_code if PERSONA_CODE_RE.fullmatch(code)))

    def in_order(cands: Sequence[Candidate]) -> list[Candidate]:
        return sorted(cands, key=lambda c: (c.lead_id not in gold_set, rank(spec.seed, c.lead_id), c.lead_id))

    arm_a: list[Candidate] = []
    arm_b: list[Candidate] = []
    strata: list[dict[str, Any]] = []
    for code in personas:
        pool = in_order(by_code.get(code, []))
        picked = pool[: spec.persona_quota]
        # arm B: the first of arm A's picks by the plain hash (the gold set does not steer B)
        b = sorted(picked, key=lambda c: (rank(spec.seed, c.lead_id), c.lead_id))[: spec.arm_b_quota]
        arm_a += picked
        arm_b += b
        strata.append(
            {
                "stratum": code,
                "kind": "persona",
                "available": len(pool),
                "wanted_a": spec.persona_quota,
                "picked_a": len(picked),
                "short_a": spec.persona_quota - len(picked),
                "wanted_b": spec.arm_b_quota,
                "picked_b": len(b),
                "short_b": spec.arm_b_quota - len(b),
            }
        )

    # groups: in turn from each group, in the order the groups are given
    queues = {g: in_order(by_code.get(g, [])) for g in spec.groups}
    taken: dict[str, int] = {g: 0 for g in spec.groups}
    total = 0
    while total < spec.group_total and any(taken[g] < len(queues[g]) for g in spec.groups):
        for g in spec.groups:
            if total >= spec.group_total:
                break
            if taken[g] < len(queues[g]):
                arm_a.append(queues[g][taken[g]])
                taken[g] += 1
                total += 1
    for g in spec.groups:
        strata.append(
            {
                "stratum": g,
                "kind": "group",
                "available": len(queues[g]),
                "picked_a": taken[g],
            }
        )

    # the batch run: arm A leads with 2 calls or more, until the wanted number of calls
    batch: list[Candidate] = []
    calls = 0
    for c in sorted(arm_a, key=lambda c: (rank(spec.seed + "|batch", c.lead_id), c.lead_id)):
        if calls >= spec.batch_calls:
            break
        if c.calls >= 2:
            batch.append(c)
            calls += c.calls

    known = set(personas) | set(spec.groups)
    return {
        "spec": {**spec.record(), "personas": list(personas)},
        "strata": strata,
        "groups": {"wanted": spec.group_total, "picked": total, "short": spec.group_total - total},
        "other_codes": {code: len(v) for code, v in sorted(by_code.items()) if code not in known},
        "gold": {
            "listed": len(gold_set),
            "eligible": sum(1 for c in candidates if c.lead_id in gold_set),
            "picked": sum(1 for c in arm_a if c.lead_id in gold_set),
        },
        "arms": {
            "A": [_entry(c, gold_set) for c in arm_a],
            "B": [_entry(c, gold_set) for c in arm_b],
            "batch": [_entry(c, gold_set) for c in batch],
        },
        "estimate": estimate(arm_a, arm_b, batch, spec.batch_size),
    }


def estimate(
    arm_a: Sequence[Candidate], arm_b: Sequence[Candidate], batch: Sequence[Candidate], batch_size: int
) -> dict[str, int]:
    """Model runs each arm needs at most (one per call; the batch run one per group of calls),
    before retries."""
    return {
        "calls_a": sum(c.calls for c in arm_a),
        "model_runs_a": sum(c.calls for c in arm_a),
        "calls_b": sum(c.calls for c in arm_b),
        "model_runs_b": sum(c.calls for c in arm_b),
        "calls_batch": sum(c.calls for c in batch),
        "model_runs_batch": sum(math.ceil(c.calls / batch_size) for c in batch),
    }


def arm_lead_ids(sample: Mapping[str, Any], arm: str) -> list[str]:
    return [e["lead_id"] for e in sample["arms"][arm]]
