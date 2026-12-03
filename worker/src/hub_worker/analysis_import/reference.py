"""Reference content: the approved persona definitions into `app.persona`, the taxonomy labels into
`app.taxonomy_label`.

The worker's own role cannot write these tables (by design, migration 20261202000600), so this
part runs with an administrator connection string given explicitly (`--admin-url` or
HUB_ADMIN_DATABASE_URL): a provisioning step, like setting the worker's password. It upserts by
key, writes only rows that differ, never deletes a row (a persona's statistics cascade from it),
and reports added / changed / unchanged, and rows only the database holds.

Inputs:
  persona definitions  {"personas": [{id, name, one_liner, defining_rule, discovery_questions,
                       how_to_sell}]} (the approved definitions file; how_to_sell is a string or
                       a list of strings)
  persona extras       optional, format persona_extras/1: {"personas": {"P01": {name, tier,
                       portrait, rule, confirm_by_asking, mix_up_with, mix_up_note}}}; a value here
                       replaces the definitions file's value for that persona
  taxonomy             format taxonomy/1 (the worker's own taxonomy file): {"version", "dimensions":
                       {pain_points | motivations | skill_gaps | target_outcomes | objections |
                       advisor_factors: {"categories": [{id, name, definition}]}}}; advisor_factors
                       (prompt v6.2) become labels of kind advisor_factor
Every text passes the leak scan and the table's length limits, or the load stops naming the
persona or code and the field (never the text).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from hub_worker.analysis_import.inputs import InputError, pick, read_json_object
from hub_worker.db.connection import transaction
from hub_worker.masking import leak_scan
from hub_worker.persona import PERSONA_CODE_RE

EXTRAS_FORMAT = "persona_extras/1"
TAXONOMY_FORMAT = "taxonomy/1"
DEFINITION_FIELDS = ("id", "name", "one_liner", "defining_rule", "discovery_questions", "how_to_sell")
EXTRA_FIELDS = ("name", "tier", "portrait", "rule", "confirm_by_asking", "mix_up_with", "mix_up_note")
CATEGORY_FIELDS = ("id", "name", "definition")
TAXONOMY_KINDS = {
    "pain_points": "pain",
    "motivations": "motivation",
    "skill_gaps": "gap",
    "target_outcomes": "outcome",
    "objections": "objection",
    # what the advisor said or did not do (prompt v6.2); app.taxonomy_label kind advisor_factor
    # (migration 20261207001300_not_enrolled)
    "advisor_factors": "advisor_factor",
}
# app.persona and app.taxonomy_label length limits (migrations 0200 and 0700)
PERSONA_LIMITS = {"name": 200, "one_liner": 1000, "rule": 2000, "tier": 40, "portrait": 300,
                  "confirm_by_asking": 1000, "mix_up_note": 1000}  # fmt: skip
LIST_ITEM_LIMIT = 1000
_CODE = re.compile(r"[A-Z][A-Z0-9_]{1,31}")

PERSONA_COLUMNS = ("pid", "name", "one_liner", "rule", "discovery_questions", "how_to_sell", "tier",
                   "portrait", "confirm_by_asking", "mix_up_with", "mix_up_note")  # fmt: skip
LABEL_COLUMNS = ("code", "kind", "label", "description", "taxonomy_version")


class ReferenceError(ValueError):
    """Reference content that may not be loaded. The message names the key and field only."""


@dataclass(frozen=True)
class Reference:
    personas: tuple[dict[str, Any], ...]  # PERSONA_COLUMNS
    labels: tuple[dict[str, Any], ...]  # LABEL_COLUMNS


def _text(value: object, where: str, limit: int, *, required: bool = False) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ReferenceError(f"{where} is required")
        return None
    if not isinstance(value, str):
        raise ReferenceError(f"{where} must be text")
    text = value.strip()
    if len(text) > limit:
        raise ReferenceError(f"{where} is longer than {limit} characters")
    if leak_scan(text):
        raise ReferenceError(f"{where} holds what looks like personal data")
    return text


def _text_list(value: object, where: str) -> list[str]:
    if value is None:
        return []
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list):
        raise ReferenceError(f"{where} must be text or a list of text")
    out = []
    for i, v in enumerate(values):
        t = _text(v, f"{where}[{i}]", LIST_ITEM_LIMIT)
        if t is not None:
            out.append(t)
    return out


def build_personas(
    definitions: Mapping[str, Any], extras: Mapping[str, Any] | None
) -> tuple[dict[str, Any], ...]:
    rows = definitions.get("personas")
    if not isinstance(rows, list) or not rows:
        raise ReferenceError("persona definitions: 'personas' must be a non-empty list")
    extra_rows: Mapping[str, Any] = {}
    if extras is not None:
        if extras.get("format") != EXTRAS_FORMAT:
            raise ReferenceError(f"persona extras: format must be {EXTRAS_FORMAT!r}")
        extra_rows = extras.get("personas") or {}
        if not isinstance(extra_rows, Mapping):
            raise ReferenceError("persona extras: 'personas' must map persona codes to objects")
    out: dict[str, dict[str, Any]] = {}
    for raw in rows:
        d = pick(raw, DEFINITION_FIELDS) if isinstance(raw, Mapping) else {}
        pid = d.get("id")
        if not isinstance(pid, str) or not PERSONA_CODE_RE.fullmatch(pid) or pid in out:
            raise ReferenceError("persona definitions: every persona needs a unique id like P01")
        x = extra_rows.get(pid) or {}
        if not isinstance(x, Mapping) or set(x) - set(EXTRA_FIELDS):
            raise ReferenceError(f"persona extras {pid}: only {', '.join(EXTRA_FIELDS)} may be given")
        merged = {**d, **{k: v for k, v in x.items() if v is not None}}
        rule = merged.get("rule", merged.get("defining_rule"))
        out[pid] = {
            "pid": pid,
            "name": _text(merged.get("name"), f"{pid} name", PERSONA_LIMITS["name"], required=True),
            "one_liner": _text(merged.get("one_liner"), f"{pid} one_liner", PERSONA_LIMITS["one_liner"]),
            "rule": _text(rule, f"{pid} rule", PERSONA_LIMITS["rule"]),
            "discovery_questions": _text_list(
                merged.get("discovery_questions"), f"{pid} discovery_questions"
            ),
            "how_to_sell": _text_list(merged.get("how_to_sell"), f"{pid} how_to_sell"),
            "tier": _text(merged.get("tier"), f"{pid} tier", PERSONA_LIMITS["tier"]),
            "portrait": _text(merged.get("portrait"), f"{pid} portrait", PERSONA_LIMITS["portrait"]),
            "confirm_by_asking": _text(
                merged.get("confirm_by_asking"),
                f"{pid} confirm_by_asking",
                PERSONA_LIMITS["confirm_by_asking"],
            ),
            "mix_up_with": merged.get("mix_up_with"),
            "mix_up_note": _text(
                merged.get("mix_up_note"), f"{pid} mix_up_note", PERSONA_LIMITS["mix_up_note"]
            ),
        }
    unknown = sorted(set(extra_rows) - set(out))
    if unknown:
        raise ReferenceError(f"persona extras name personas the definitions do not hold: {unknown}")
    for pid, row in out.items():
        mix = row["mix_up_with"]
        if mix is not None and (mix not in out or mix == pid):
            raise ReferenceError(f"{pid} mix_up_with must name another persona of the definitions")
    return tuple(out[k] for k in sorted(out))


def build_labels(taxonomy: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    if taxonomy.get("format") != TAXONOMY_FORMAT:
        raise ReferenceError(f"taxonomy: format must be {TAXONOMY_FORMAT!r}")
    version = _text(taxonomy.get("version"), "taxonomy version", 40, required=True)
    dims = taxonomy.get("dimensions")
    if not isinstance(dims, Mapping) or set(dims) - set(TAXONOMY_KINDS):
        raise ReferenceError(f"taxonomy: dimensions must be among {', '.join(TAXONOMY_KINDS)}")
    out: dict[str, dict[str, Any]] = {}
    for dim, body in dims.items():
        cats = body.get("categories") if isinstance(body, Mapping) else None
        if not isinstance(cats, list):
            raise ReferenceError(f"taxonomy {dim}: categories must be a list")
        for raw in cats:
            c = pick(raw, CATEGORY_FIELDS) if isinstance(raw, Mapping) else {}
            code = c.get("id")
            if not isinstance(code, str) or not _CODE.fullmatch(code) or code in out:
                raise ReferenceError(f"taxonomy {dim}: every category needs a unique code like PAIN_C01")
            out[code] = {
                "code": code,
                "kind": TAXONOMY_KINDS[dim],
                "label": _text(c.get("name"), f"{code} name", 200, required=True),
                "description": _text(c.get("definition"), f"{code} definition", 1000),
                "taxonomy_version": version,
            }
    return tuple(out[k] for k in sorted(out))


def read_reference(definitions: Path, extras: Path | None, taxonomy: Path) -> Reference:
    try:
        d = read_json_object(definitions, "persona definitions file")
        x = read_json_object(extras, "persona extras file") if extras is not None else None
        t = read_json_object(taxonomy, "taxonomy file")
    except InputError as e:
        raise ReferenceError(str(e)) from None
    return Reference(build_personas(d, x), build_labels(t))


# ---------------------------------------------------------------------------
# Diff and apply (administrator connection)
# ---------------------------------------------------------------------------

_SELECT_PERSONAS = (
    "select pid, name, one_liner, rule, discovery_questions, how_to_sell, tier, portrait, confirm_by_asking,"
    " mix_up_with, mix_up_note from app.persona"
)
_SELECT_LABELS = "select code, kind, label, description, taxonomy_version from app.taxonomy_label"

# mix_up_with is set in a second step, once every persona it may point at exists
_UPSERT_PERSONA = """
insert into app.persona as t (pid, name, one_liner, rule, discovery_questions, how_to_sell, tier, portrait,
                              confirm_by_asking, mix_up_note)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
on conflict (pid) do update
   set name = excluded.name, one_liner = excluded.one_liner, rule = excluded.rule,
       discovery_questions = excluded.discovery_questions, how_to_sell = excluded.how_to_sell,
       tier = excluded.tier, portrait = excluded.portrait, confirm_by_asking = excluded.confirm_by_asking,
       mix_up_note = excluded.mix_up_note
 where (t.name, t.one_liner, t.rule, t.discovery_questions, t.how_to_sell, t.tier, t.portrait,
        t.confirm_by_asking, t.mix_up_note)
       is distinct from
       (excluded.name, excluded.one_liner, excluded.rule, excluded.discovery_questions, excluded.how_to_sell,
        excluded.tier, excluded.portrait, excluded.confirm_by_asking, excluded.mix_up_note)
"""
_SET_MIX_UP = "update app.persona set mix_up_with = %s where pid = %s and mix_up_with is distinct from %s"

_UPSERT_LABEL = """
insert into app.taxonomy_label as t (code, kind, label, description, taxonomy_version)
values (%s, %s, %s, %s, %s)
on conflict (code) do update
   set kind = excluded.kind, label = excluded.label, description = excluded.description,
       taxonomy_version = excluded.taxonomy_version
 where (t.kind, t.label, t.description, t.taxonomy_version)
       is distinct from (excluded.kind, excluded.label, excluded.description, excluded.taxonomy_version)
"""


@dataclass(frozen=True)
class Diff:
    added: int
    changed: int
    unchanged: int
    database_only: int

    def line(self, what: str) -> str:
        return (
            f"{what}: {self.added} added, {self.changed} changed, {self.unchanged} unchanged,"
            f" {self.database_only} only in the database (kept)"
        )


def _diff(
    wanted: Sequence[Mapping[str, Any]], have: Mapping[str, tuple[Any, ...]], cols: Sequence[str]
) -> Diff:
    added = changed = unchanged = 0
    keys = set()
    for row in wanted:
        key = row[cols[0]]
        keys.add(key)
        values = tuple(row[c] for c in cols)
        if key not in have:
            added += 1
        elif have[key] != values:
            changed += 1
        else:
            unchanged += 1
    return Diff(added, changed, unchanged, sum(1 for k in have if k not in keys))


def diff_reference(conn: psycopg.Connection, ref: Reference) -> tuple[Diff, Diff]:
    with transaction(conn):
        personas = {r[0]: tuple(r) for r in conn.execute(_SELECT_PERSONAS).fetchall()}
        labels = {r[0]: tuple(r) for r in conn.execute(_SELECT_LABELS).fetchall()}
    return _diff(ref.personas, personas, PERSONA_COLUMNS), _diff(ref.labels, labels, LABEL_COLUMNS)


def apply_reference(conn: psycopg.Connection, ref: Reference) -> tuple[Diff, Diff]:
    """Write the reference content in ONE transaction; returns the diff it applied."""
    diffs = diff_reference(conn, ref)
    with transaction(conn), conn.cursor() as cur:
        cur.executemany(
            _UPSERT_PERSONA,
            [
                (p["pid"], p["name"], p["one_liner"], p["rule"], Jsonb(p["discovery_questions"]),
                 Jsonb(p["how_to_sell"]), p["tier"], p["portrait"], p["confirm_by_asking"], p["mix_up_note"])
                for p in ref.personas
            ],
        )  # fmt: skip
        cur.executemany(_SET_MIX_UP, [(p["mix_up_with"], p["pid"], p["mix_up_with"]) for p in ref.personas])
        cur.executemany(_UPSERT_LABEL, [tuple(r[c] for c in LABEL_COLUMNS) for r in ref.labels])
    return diffs
