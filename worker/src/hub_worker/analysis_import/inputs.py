"""Reading the earlier run's files, keeping only the fields the import loads.

Every reader copies an explicit allowlist of keys out of the source objects; anything else in a
file (names, phone numbers, emails, profile facts, free-text fields the app does not show) is
never read into memory past this module. Shapes read:

app data (`window.APP_DATA = {...};`, a script file that assigns one JSON object):
  personas  [{name, pid}]                          the persona labels the leads carry
  calls     [{lead_id, persona, suggested_persona, enrolled, prior_customer, sale_date, summary}]
            one entry per analysed lead; `persona` is a persona or group label, `summary` the
            whole-lead paragraph of the earlier read

lead profiles ({lead_id: {...}}):
  how, anchor {type, category}, anchor_call_no, motivations [codes],
  timeline  [{no, call_id, time, minutes, summary}]           the calls read, numbered from 1
  items     {pain_points | motivations | skill_gaps | target_outcomes | objections:
             [{id, call_no, what, quote, minute, cat, tag, source, response, outcome,
               kind, recovered, lead_quote, advisor_quote}]}
  questions [{what, quote, call_no, minute, answered}]

Errors name the file and the key, never a value from the file.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

APP_DATA_PREFIX = re.compile(r"\s*window\.APP_DATA\s*=\s*")

LEAD_FIELDS = (
    "lead_id",
    "persona",
    "suggested_persona",
    "enrolled",
    "prior_customer",
    "sale_date",
    "summary",
)
PERSONA_LABEL_FIELDS = ("name", "pid")
PROFILE_FIELDS = ("how", "anchor", "anchor_call_no", "motivations", "timeline", "items", "questions")
ANCHOR_FIELDS = ("type", "category")
CALL_FIELDS = ("no", "call_id", "time", "minutes", "summary")
ITEM_FIELDS = (
    "id", "call_no", "what", "quote", "minute", "cat", "tag", "source", "response", "outcome",
    "kind", "recovered", "lead_quote", "advisor_quote",
)  # fmt: skip
QUESTION_FIELDS = ("what", "quote", "call_no", "minute", "answered")
# item lists of a profile and the lead_item kind each becomes
DIMENSIONS = {
    "pain_points": "pain",
    "motivations": "motivation",
    "skill_gaps": "gap",
    "target_outcomes": "outcome",
    "objections": "objection",
}


class InputError(ValueError):
    """An input file is missing or has the wrong shape."""


def pick(obj: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    """Only the allowlisted keys of `obj` (missing keys are left out)."""
    return {k: obj[k] for k in keys if k in obj}


def _load_json(path: Path, what: str) -> Any:
    if not path.is_file():
        raise InputError(f"{what} not found: {path.name}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise InputError(f"{what} is not valid JSON (line {e.lineno})") from None


def _load_app_data(path: Path) -> dict[str, Any]:
    what = "app data file"
    if not path.is_file():
        raise InputError(f"{what} not found: {path.name}")
    text = path.read_text(encoding="utf-8")
    m = APP_DATA_PREFIX.match(text)
    if m is None:
        raise InputError(f"{what} does not start with 'window.APP_DATA ='")
    body = text[m.end() :].rstrip().removesuffix(";")
    try:
        data = json.loads(body)
    except json.JSONDecodeError as e:
        raise InputError(f"{what} does not hold one JSON object (line {e.lineno})") from None
    if not isinstance(data, dict):
        raise InputError(f"{what} must assign a JSON object")
    return data


@dataclass(frozen=True)
class LeadInput:
    """One analysed lead: the allowlisted fields of the app data and of the lead's profile."""

    lead_id: str
    fields: Mapping[str, Any]  # LEAD_FIELDS
    profile: Mapping[str, Any] | None  # PROFILE_FIELDS, with nested allowlists applied


@dataclass(frozen=True)
class AnalysisInput:
    persona_labels: Mapping[str, str]  # label -> pid
    leads: tuple[LeadInput, ...]  # sorted by lead id
    profiles_without_lead: int  # profiles of leads the app data does not hold


def _profile(raw: Mapping[str, Any]) -> dict[str, Any]:
    p = pick(raw, PROFILE_FIELDS)
    if isinstance(p.get("anchor"), Mapping):
        p["anchor"] = pick(p["anchor"], ANCHOR_FIELDS)
    p["timeline"] = [pick(c, CALL_FIELDS) for c in p.get("timeline") or [] if isinstance(c, Mapping)]
    items = p.get("items") if isinstance(p.get("items"), Mapping) else {}
    p["items"] = {
        dim: [pick(x, ITEM_FIELDS) for x in items.get(dim) or [] if isinstance(x, Mapping)]
        for dim in DIMENSIONS
    }
    p["questions"] = [pick(q, QUESTION_FIELDS) for q in p.get("questions") or [] if isinstance(q, Mapping)]
    return p


def read_analysis(app_data: Path, lead_profiles: Path) -> AnalysisInput:
    data = _load_app_data(app_data)
    personas = data.get("personas")
    calls = data.get("calls")
    if not isinstance(personas, list) or not isinstance(calls, list):
        raise InputError("app data file must hold the lists 'personas' and 'calls'")
    labels: dict[str, str] = {}
    for p in personas:
        row = pick(p, PERSONA_LABEL_FIELDS) if isinstance(p, Mapping) else {}
        if not isinstance(row.get("name"), str) or not isinstance(row.get("pid"), str):
            raise InputError("app data file: every entry of 'personas' needs a name and a pid")
        labels[row["name"]] = row["pid"]

    profiles = _load_json(lead_profiles, "lead profiles file")
    if not isinstance(profiles, dict):
        raise InputError("lead profiles file must hold an object keyed by lead id")

    leads: dict[str, LeadInput] = {}
    for c in calls:
        if not isinstance(c, Mapping):
            raise InputError("app data file: every entry of 'calls' must be an object")
        fields = pick(c, LEAD_FIELDS)
        lead_id = fields.get("lead_id")
        if not isinstance(lead_id, str) or not lead_id:
            raise InputError("app data file: an entry of 'calls' has no lead_id")
        if lead_id in leads:
            raise InputError("app data file: a lead appears twice in 'calls'")
        raw = profiles.get(lead_id)
        leads[lead_id] = LeadInput(lead_id, fields, _profile(raw) if isinstance(raw, Mapping) else None)
    return AnalysisInput(
        persona_labels=labels,
        leads=tuple(leads[k] for k in sorted(leads)),
        profiles_without_lead=sum(1 for k in profiles if k not in leads),
    )


def read_json_object(path: Path, what: str) -> dict[str, Any]:
    data = _load_json(path, what)
    if not isinstance(data, dict):
        raise InputError(f"{what} must hold a JSON object")
    return data
