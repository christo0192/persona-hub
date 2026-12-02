"""An invented miniature of the earlier analysis run, in the shapes of the real input files, for the
analysis import's tests. Every lead, call, quote and persona here is invented (personas P91 to P94,
the codes of worker/private.example). The files worker/private.example/analysis_import*.* are this
module's output (a test checks they stay equal); regenerate them with

    .venv\\Scripts\\python tests\\analysis_import_fixtures.py
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

EXAMPLE = Path(__file__).resolve().parents[1] / "private.example"

NAMES = {
    "P91": "Example Restarter",
    "P92": "Example Climber",
    "P93": "Example Explorer",
    "P94": "Example Mover",
}
GROUP_LABELS = {
    "Provisional (best fit)": "PROV",
    "No clear persona": "NCP",
    "Logistics only": "LOG",
    "No matching persona": "NMP",
}
LABEL_OF = {code: label for label, code in GROUP_LABELS.items()}
STAMP = {
    "model": "example-model@example-run",
    "prompt_version": "example-prompt-1",
    "taxonomy_version": "example-taxonomy-1",
    "rules_version": "example-rules-1",
    "method": "example_earlier_run",
    "as_of": "2026-09-30",
}

# (code, suggested, how, anchor kind, anchor category, count, enrolled among them)
PLAN = [
    ("P91", None, "pain", "pain", "PAIN_E01", 8, 2),
    ("P92", None, "pain", "pain", "PAIN_E02", 7, 1),
    ("P93", None, "motivation", "motivation", "MOT_E03", 5, 1),
    ("P94", None, "pain", "pain", "PAIN_E03", 4, 0),
    ("PROV", "P91", "tiebreak", None, None, 2, 1),
    ("PROV", "P92", "tiebreak", None, None, 1, 0),
    ("PROV", "P93", "tiebreak", None, None, 3, 0),
    ("NCP", None, "no_clear_persona", None, None, 3, 0),
    ("LOG", None, "logistics_only", None, None, 2, 0),
    ("NMP", None, "none", "pain", "PAIN_E09", 1, 0),
]
PRIOR_CUSTOMERS = {"990010", "990030"}  # flagged, not enrolled in the window


def _label(code: str) -> str:
    return NAMES.get(code) or LABEL_OF[code]


def _lead(
    n: int, code: str, suggested: str | None, how: str, kind: str | None, cat: str | None, enrolled: bool
) -> tuple[dict[str, Any], dict[str, Any]]:
    lead_id = f"9900{n:02d}"
    n_calls = 1 + n % 3
    timeline = [
        {
            "no": k,
            "call_id": f"EXC-{lead_id}-{k}",
            "time": f"2026-08-{(n % 20) + k + 1:02d} {10 + k}:15:00",
            "minutes": [3.5, 7.5, 12.0][k - 1],
            "chars": 4000 + 100 * k,
            "summary": f"Invented call {k}: the example lead talked about the course and the next step.",
        }
        for k in range(1, n_calls + 1)
    ]
    last = n_calls
    pain_cat = cat if kind == "pain" else ("PAIN_E02" if n % 2 else "none")
    items: dict[str, list[dict[str, Any]]] = {
        "pain_points": [
            {
                "id": f"PAIN-{lead_id}-1",
                "call_no": 1,
                "what": "invented pain",
                "quote": f"Invented pain words {n}.",
                "minute": 2.5,
                "cat": pain_cat,
                "tag": "agreed",
                "theme": "Invented theme",
            },
        ],
        "motivations": [
            {
                "id": f"MOT-{lead_id}-1",
                "call_no": last,
                "what": "invented reason to act now",
                "quote": f"Invented motivation words {n}.",
                "minute": 4.0,
                "cat": cat if kind == "motivation" else "MOT_E02",
                "tag": "contested",
                "theme": "Invented theme",
            },
        ],
        "skill_gaps": [
            {
                "id": f"GAP-{lead_id}-1",
                "call_no": 1,
                "what": "invented gap",
                "quote": f"Invented gap words {n}.",
                "minute": 6.0,
                "source": "self_stated",
                "cat": "GAP_E01",
                "tag": "agreed",
                "theme": "Invented theme",
            },
        ],
        "target_outcomes": [
            {
                "id": f"OUT-{lead_id}-1",
                "call_no": last,
                "what": "invented goal",
                "quote": f"Invented goal words {n}.",
                "minute": None,
                "cat": "OUT_E01",
                "tag": "opus_only",
                "theme": "Invented theme",
            },
        ],
        "objections": [
            {
                "id": f"OBJ-{lead_id}-1",
                "call_no": last,
                "what": "invented objection",
                "quote": f"Invented objection words {n}.",
                "minute": 8.5,
                "response": "Invented summary of the advisor's reply.",
                "outcome": ["advanced", "pushback", "neutral", "unanswered"][n % 4],
                "cat": "OBJ_E01" if n % 2 else "OBJ_E02",
                "tag": "agreed",
                "theme": "Invented theme",
            },
        ],
    }
    if n % 5 == 0:  # an uncoded objection: an item, but no exchange
        items["objections"].append(
            {
                "id": f"OBJ-{lead_id}-2",
                "call_no": 1,
                "what": "invented uncoded objection",
                "quote": f"Invented other objection {n}.",
                "minute": 9.0,
                "response": "",
                "outcome": "neutral",
                "cat": "none",
                "tag": "contested",
                "theme": "No matching category",
            }
        )
    if n % 7 == 0:  # a lead-confirmed advisor summary from the second read
        items["pain_points"].append(
            {
                "id": f"PAIN-{lead_id}-2",
                "call_no": 1,
                "what": "invented confirmed pain",
                "quote": "Invented combined quote.",
                "minute": 3.0,
                "cat": "PAIN_E02",
                "tag": "agreed",
                "theme": "Invented theme",
                "recovered": True,
                "kind": "confirmed_summary",
                "advisor_quote": "Invented advisor summary of the problem.",
                "lead_quote": "Yes, that is right.",
            }
        )
    profile = {
        "lead_id": lead_id,
        "n_calls_read": n_calls,
        "n_calls_total": n_calls,
        "anchor": {"type": kind or "insufficient_signal", "category": cat},
        "anchor_call_no": 1 if kind == "pain" else (last if kind == "motivation" else None),
        "motivations": sorted({items["motivations"][0]["cat"]}),
        "persona": _label(code if code != "PROV" else suggested),  # type: ignore[arg-type]
        "how": how,
        "behaviour": "Invented behaviour",
        "summary": f"Invented whole-lead paragraph {n}: an example lead weighing the course.",
        "timeline": timeline,
        "calls_not_read": [],
        "items": items,
        "questions": [
            {
                "what": "invented question",
                "quote": f"Invented question {n}?",
                "call_no": 1,
                "minute": 5.0,
                "answered": n % 2 == 0,
            },
        ],
        "situation": {"employment_status": "employed", "current_role": "invented role", "city": None},
        "status": "follow_up_scheduled",
    }
    call = {
        "lead_id": lead_id,
        "id": lead_id,
        "persona": _label(code),
        "enrolled": enrolled,
        "prior_customer": lead_id in PRIOR_CUSTOMERS,
        "sale_date": "2026-09-05" if enrolled else None,
        "summary": profile["summary"],
        "campaign": "Invented campaign",
        "situation": profile["situation"],
    }
    if code == "PROV":
        call["suggested_persona"] = _label(suggested)  # type: ignore[arg-type]
    return call, profile


def build() -> dict[str, Any]:
    calls, profiles = [], {}
    n = 1
    expected: dict[str, Any] = {
        "format": "analysis_import_expected/1",
        "leads": 0,
        "enrolled": 0,
        "groups": {"PROV": 0, "NCP": 0, "LOG": 0, "NMP": 0},
        "personas": {p: {"leads": 0, "enrolled": 0, "provisional": 0} for p in NAMES},
    }
    for code, suggested, how, kind, cat, count, enrolled in PLAN:
        for i in range(count):
            e = i < enrolled
            call, profile = _lead(n, code, suggested, how, kind, cat, e)
            calls.append(call)
            profiles[call["lead_id"]] = profile
            n += 1
            expected["leads"] += 1
            expected["enrolled"] += e
            if code in NAMES:
                expected["personas"][code]["leads"] += 1
                expected["personas"][code]["enrolled"] += e
            else:
                expected["groups"][code] += 1
                if suggested:
                    expected["personas"][suggested]["provisional"] += 1
    app_data = {
        "generated": "invented",
        "personas": [{"name": NAMES[p], "pid": p, "tier": "Example tier"} for p in NAMES],
        "calls": calls,
    }
    definitions = {
        "personas": [
            {
                "id": p,
                "name": f"The {NAMES[p]}",
                "one_liner": f"Invented one-line description of {p}.",
                "defining_rule": f"Invented rule text for {p}.",
                "discovery_questions": [f"Invented question one for {p}?", f"Invented question two for {p}?"],
                "how_to_sell": f"Invented selling note for {p}.",
                "call_ids": ["EXC-990001-1"],
            }
            for p in NAMES
        ],
        "_meta": {"model": "invented"},
    }
    pids = list(NAMES)
    extras = {
        "format": "persona_extras/1",
        "_note": "Invented display fields for the example personas.",
        "personas": {
            p: {
                "name": NAMES[p],
                "tier": "Pain-led" if i % 2 == 0 else "Motivation-led",
                "portrait": f"Invented short portrait of {p}",
                "rule": f"Invented plain-words rule for {p}.",
                "confirm_by_asking": f"Invented confirming question for {p}?",
                "mix_up_with": pids[(i + 1) % len(pids)],
                "mix_up_note": f"Invented note on telling {p} apart.",
            }
            for i, p in enumerate(pids)
        },
    }
    config = {
        "format": "analysis_import/1",
        "_note": "Invented stand-in for worker/private/analysis_import.json; paths are relative to it.",
        "inputs": {
            "app_data": "analysis_import_app_data.js",
            "lead_profiles": "analysis_import_lead_profiles.json",
            "persona_definitions": "analysis_import_persona_definitions.json",
            "persona_extras": "analysis_import_persona_extras.json",
            "taxonomy": "taxonomy.json",
        },
        "expected": "analysis_import_expected.json",
        "stamp": copy.deepcopy(STAMP),
        "call_time_utc_offset": "+05:30",
        "group_labels": dict(GROUP_LABELS),
    }
    return {
        "analysis_import.json": config,
        "analysis_import_expected.json": expected,
        "analysis_import_app_data.js": app_data,
        "analysis_import_lead_profiles.json": profiles,
        "analysis_import_persona_definitions.json": definitions,
        "analysis_import_persona_extras.json": extras,
    }


def render(name: str, value: Any) -> str:
    text = json.dumps(value, indent=1, ensure_ascii=False)
    return f"window.APP_DATA = {text};\n" if name.endswith(".js") else text + "\n"


def write(target: Path, files: dict[str, Any] | None = None) -> Path:
    """Write the example files under `target` (with the example taxonomy) and return the config path."""
    files = build() if files is None else files
    for name, value in files.items():
        p = target / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(render(name, value), encoding="utf-8", newline="\n")
    taxonomy = target / "taxonomy.json"
    if not taxonomy.exists():
        taxonomy.write_text(
            (EXAMPLE / "taxonomy.json").read_text(encoding="utf-8"), encoding="utf-8", newline="\n"
        )
    return target / "analysis_import.json"


if __name__ == "__main__":
    write(EXAMPLE)
    print("example files written under", EXAMPLE)
