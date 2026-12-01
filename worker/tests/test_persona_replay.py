"""Replay of the persona rules on the stored three-month items (design 7.7). Local only.

Skipped unless these point at data that stays outside the repository:
  HUB_REPLAY_DATA       the stored lead profiles file (items with resolved categories and call numbers)
  HUB_REPLAY_RUN_DIR    the stored per-lead extraction outputs (read for the named primaries only)
  HUB_REPLAY_RULES_DIR  the private directory with the real persona_rules.json (default worker/private)

The data is read in place and never copied. Nothing about a lead is printed: counts only.

Expected (design 7.7): the approved rule reproduces the stored anchor for 6,396 of 6,396
call-anchored leads; R-call changes the persona of 56. Both are asserted.

Design 7.7 also says R-call keeps the same anchor for 6,334. Measured here: 6,322 (12 more leads
whose anchor category changes to another category of the same persona). No reading of the rule
tried (primary from the earliest call, from any call, per item; with or without second-read
items) gives 6,334 together with 56 persona changes, so that figure is printed, not asserted.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub_worker.config import DEFAULT_PRIVATE_DIR
from hub_worker.persona import Item, PersonaRules, assign_persona

DATA = os.environ.get("HUB_REPLAY_DATA")
RUN_DIR = os.environ.get("HUB_REPLAY_RUN_DIR")
RULES_DIR = Path(os.environ.get("HUB_REPLAY_RULES_DIR") or DEFAULT_PRIVATE_DIR)

pytestmark = pytest.mark.skipif(
    not (DATA and RUN_DIR and Path(DATA).is_file() and Path(RUN_DIR).is_dir()),
    reason="local only: set HUB_REPLAY_DATA and HUB_REPLAY_RUN_DIR",
)

BASE = datetime(2026, 7, 1, tzinfo=UTC)
DIMS = (("pain_points", "pain", "pain_point"), ("motivations", "motivation", "motivation"))


def _primaries(run_dir: Path, lead_id: str) -> dict[str, str | None]:
    with open(run_dir / f"{lead_id}.json", encoding="utf-8") as f:
        parsed = json.load(f).get("parsed") or {}
    prim = parsed.get("primary") or {}
    return {key: prim.get(key) for _, _, key in DIMS}


def _items(lead_id: str, profile: dict, primaries: dict[str, str | None]) -> list[Item]:
    """The approved anchor set (pipeline 37 `profile`): first-read items, plus second-read items
    only where both models agreed on the category. A call's start is set from its call number,
    which is the call's place in time order in the stored read."""
    out = []
    for dim, kind, pkey in DIMS:
        for x in profile["items"][dim]:
            if x.get("recovered") and x.get("tag") != "agreed":
                continue
            n = x.get("call_no") or 99
            out.append(
                Item(
                    lead_id=lead_id,
                    call_id=f"call-{n}",
                    call_started_at=BASE + timedelta(hours=n),
                    kind=kind,
                    category=x.get("cat"),
                    is_primary=primaries[pkey] is not None and x.get("what") == primaries[pkey],
                )
            )
    return out


def test_replay_on_stored_items() -> None:
    assert DATA and RUN_DIR
    rules_doc = json.loads((RULES_DIR / "persona_rules.json").read_text(encoding="utf-8"))
    rules = PersonaRules.from_dict(rules_doc)
    code_of = {p["name"]: p["code"] for p in rules_doc["personas"]}
    with open(DATA, encoding="utf-8") as f:
        profiles = json.load(f)

    n = approved_anchor = approved_persona = rcall_anchor = rcall_changed = 0
    for lead_id, prof in profiles.items():
        if prof.get("how") not in ("pain", "motivation"):
            continue
        n += 1
        stored_anchor = (prof["anchor"]["type"], prof["anchor"]["category"])
        stored_persona = code_of.get(prof.get("persona"))
        items = _items(lead_id, prof, _primaries(Path(RUN_DIR), lead_id))

        a = assign_persona(items, rules, method="approved_lead")
        approved_anchor += (a.anchor_kind, a.anchor_category) == stored_anchor
        approved_persona += a.persona_code == stored_persona

        r = assign_persona(items, rules, method="r_call")
        rcall_anchor += (r.anchor_kind, r.anchor_category) == stored_anchor
        rcall_changed += r.persona_code != stored_persona

    print(
        f"\nREPLAY call-anchored leads={n} approved_same_anchor={approved_anchor} "
        f"approved_same_persona={approved_persona} rcall_same_anchor={rcall_anchor} "
        f"rcall_persona_changed={rcall_changed}"
    )
    assert n == 6396
    assert approved_anchor == 6396
    assert approved_persona == 6396
    assert rcall_changed == 56
    assert rcall_anchor >= n - rcall_changed - 20  # measured 6,322; design text says 6,334
