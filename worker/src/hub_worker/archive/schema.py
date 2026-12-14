"""The archive table, defined once.

`TABLE` is the snapshot table's columns, `ERASED` the side table of erased lead ids. From these
one definition come:
- the schema every load job carries (`bigquery_schema`);
- the DDL the owner may run by hand (`render_ddl`), whose placeholder form is the file
  `docs/archive/lead_analysis_v1.sql.template` (a test keeps the two equal);
- the tables and view `python -m hub_worker --archive-init` creates (`bigquery_schema`,
  `PARTITION_FIELD`, `CLUSTER_FIELDS`, `view_sql`);
- the field-by-field check of a built row (`check_row`).

The layout only grows: a new column is nullable and raises `SCHEMA_VERSION`; a breaking change
is a new table.

`doc_json` holds the canonical text of the lead's document and `content_digest` its SHA-256; the
typed columns are derived from that same document for other people's queries and are never read
back by the worker.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

SCHEMA_VERSION = 1
TYPES = ("STRING", "INT64", "BOOL", "TIMESTAMP", "DATE", "NUMERIC", "RECORD")
MODES = ("NULLABLE", "REQUIRED", "REPEATED")
PARTITION_FIELD = "archived_at"  # partitioned by DATE(archived_at)
CLUSTER_FIELDS = ("lead_id",)
REASONS = ("backfill", "mirror", "sweep", "retire")
TABLE_DESCRIPTION = "Lead analysis snapshots, schema v1; see docs/archive-schema.md"

TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


@dataclass(frozen=True)
class Field:
    name: str
    type: str
    mode: str = "NULLABLE"
    fields: tuple[Field, ...] = ()

    def __post_init__(self) -> None:
        if self.type not in TYPES or self.mode not in MODES:
            raise ValueError(f"bad field {self.name}: {self.type} {self.mode}")
        if (self.type == "RECORD") != bool(self.fields):
            raise ValueError(f"field {self.name}: a RECORD needs fields, other types none")


def _f(spec: str) -> Field:
    """`name:TYPE` (nullable), `name:TYPE!` (required), `name:TYPE[]` (repeated)."""
    name, kind = spec.split(":")
    if kind.endswith("!"):
        return Field(name, kind[:-1], "REQUIRED")
    if kind.endswith("[]"):
        return Field(name, kind[:-2], "REPEATED")
    return Field(name, kind)


def _cols(*specs: str) -> tuple[Field, ...]:
    return tuple(_f(s) for s in specs)


def _record(name: str, fields: tuple[Field, ...], repeated: bool = False) -> Field:
    return Field(name, "RECORD", "REPEATED" if repeated else "NULLABLE", fields)


TABLE: tuple[Field, ...] = (
    *_cols(
        "snapshot_id:STRING!", "lead_id:STRING!", "archived_at:TIMESTAMP!", "reason:STRING!",
        "schema_version:INT64!", "content_digest:STRING!", "doc_json:STRING!",
        "analysed_at:TIMESTAMP", "analysed_through:TIMESTAMP", "model:STRING", "prompt_version:STRING",
        "taxonomy_version:STRING", "rules_version:STRING", "source_calls:STRING[]", "card_json:STRING",
        "placement_json:STRING", "not_enrolled_json:STRING",
    ),
    _record("persona", _cols(
        "code:STRING", "suggested:STRING", "placement_json:STRING", "qualified_at:TIMESTAMP", "method:STRING",
        "rules_version:STRING", "changed_at:TIMESTAMP",
    )),
    _record("calls", _cols(
        "call_id:STRING", "transcript_id:STRING", "started_at:TIMESTAMP", "version:INT64", "card_json:STRING",
        "persona_before:STRING", "persona_after:STRING", "model:STRING", "prompt_version:STRING",
        "rules_version:STRING", "transcript_source:STRING", "timings_json:STRING", "checks_json:STRING",
        "created_at:TIMESTAMP",
    ), repeated=True),
    _record("items", _cols(
        "item_id:STRING", "call_id:STRING", "call_started_at:TIMESTAMP", "kind:STRING", "category:STRING",
        "quote:STRING", "minute:NUMERIC", "is_primary:BOOL", "method:STRING", "provisional:BOOL",
        "what:STRING", "source:STRING", "detail_json:STRING",
    ), repeated=True),
    _record("exchanges", _cols(
        "exchange_id:STRING", "call_id:STRING", "persona_code:STRING", "objection_theme:STRING",
        "lead_quote:STRING", "advisor_reply_summary:STRING", "advisor_turn:STRING", "outcome:STRING",
        "approach_code:STRING", "before_sale:BOOL", "lead_enrolled:BOOL",
    ), repeated=True),
    _record("factors", _cols(
        "factor_id:STRING", "call_id:STRING", "call_started_at:TIMESTAMP", "category:STRING", "what:STRING",
        "quote:STRING", "quote_speaker:STRING", "minute:NUMERIC", "is_primary:BOOL",
    ), repeated=True),
    _record("promises", (
        *_cols(
            "promise_key:STRING", "made_by:STRING", "what:STRING", "quote:STRING", "call_id:STRING",
            "call_no:INT64", "minute:NUMERIC", "made_on:DATE", "due_on:DATE", "due_source:STRING",
            "resolved_by_call_id:STRING", "state:STRING",
        ),
        _record("mark", _cols("mark:STRING", "marked_at:TIMESTAMP")),
    ), repeated=True),
    _record("persona_events", _cols(
        "source_id:STRING", "occurred_at:TIMESTAMP", "title:STRING", "detail_json:STRING",
    ), repeated=True),
)  # fmt: skip

ERASED: tuple[Field, ...] = _cols("lead_id:STRING!", "erased_at:TIMESTAMP!")


# ------------------------------------------------------------------ the load-job schema
def bigquery_schema(fields: Sequence[Field] = TABLE) -> list[Any]:
    """The definition as google.cloud.bigquery SchemaField objects (library imported here)."""
    from google.cloud import bigquery

    return [
        bigquery.SchemaField(
            f.name, f.type, mode=f.mode, fields=bigquery_schema(f.fields) if f.fields else ()
        )
        for f in fields
    ]


# ------------------------------------------------------------------ the DDL
def _type_sql(f: Field, indent: str) -> str:
    if f.type == "RECORD":
        inner = indent + "  "
        body = ",\n".join(f"{inner}{c.name} {_type_sql(c, inner)}" for c in f.fields)
        text = f"STRUCT<\n{body}\n{indent}>"
    else:
        text = f.type
    return f"ARRAY<{text}>" if f.mode == "REPEATED" else text


def _columns_sql(fields: Sequence[Field]) -> str:
    lines = []
    for f in fields:
        null = " NOT NULL" if f.mode == "REQUIRED" else ""
        lines.append(f"  {f.name} {_type_sql(f, '  ')}{null}")
    return ",\n".join(lines)


def view_sql(table: str, erased: str) -> str:
    """The latest snapshot of each lead that is not erased."""
    return (
        f"SELECT s.* FROM `{table}` s\n"
        f"WHERE s.lead_id NOT IN (SELECT e.lead_id FROM `{erased}` e)\n"
        "QUALIFY ROW_NUMBER() OVER (PARTITION BY s.lead_id ORDER BY s.archived_at DESC, s.snapshot_id) = 1"
    )


def render_ddl(table: str, erased: str, latest: str) -> str:
    """The statements that create the snapshot table, the erased-ids table and the view."""
    return (
        f"CREATE TABLE `{table}` (\n{_columns_sql(TABLE)}\n)\n"
        f"PARTITION BY DATE({PARTITION_FIELD})\n"
        f"CLUSTER BY {', '.join(CLUSTER_FIELDS)}\n"
        f"OPTIONS (description = '{TABLE_DESCRIPTION}');\n\n"
        f"CREATE TABLE `{erased}` (\n{_columns_sql(ERASED)}\n);\n\n"
        f"CREATE VIEW `{latest}` AS\n{view_sql(table, erased)};\n"
    )


TEMPLATE_HEADER = (
    "-- The archive's tables and view, rendered from hub_worker.archive.schema (do not edit by hand;\n"
    "-- a test keeps this file equal to the definition). Replace the three placeholders with the full\n"
    "-- names project.dataset.table of the private sources file's `archive` object, all in one dataset\n"
    "-- in the sources' location, then run the statements once. `python -m hub_worker --archive-init`\n"
    "-- creates the same objects when its key may create tables.\n\n"
)
PLACEHOLDERS = ("{archive_table}", "{erased_table}", "{latest_view}")


def render_template() -> str:
    """The content of docs/archive/lead_analysis_v1.sql.template."""
    return TEMPLATE_HEADER + render_ddl(*PLACEHOLDERS)


# ------------------------------------------------------------------ checking a built row
class RowMismatch(ValueError):
    """A built row does not match the definition."""


def _check_value(f: Field, value: Any, where: str) -> None:
    if value is None:
        if f.mode == "REQUIRED":
            raise RowMismatch(f"{where}: required")
        return
    t = f.type
    if t == "STRING":
        ok = isinstance(value, str)
    elif t == "INT64":
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif t == "BOOL":
        ok = isinstance(value, bool)
    elif t == "NUMERIC":
        ok = isinstance(value, (int, Decimal)) and not isinstance(value, bool)
    elif t == "TIMESTAMP":
        ok = isinstance(value, str) and TIMESTAMP_RE.fullmatch(value) is not None
    elif t == "DATE":
        ok = isinstance(value, str) and DATE_RE.fullmatch(value) is not None
    else:  # RECORD
        ok = isinstance(value, Mapping)
        if ok:
            check_row(value, f.fields, where)
    if not ok:
        raise RowMismatch(f"{where}: not a {t}")


def check_row(row: Mapping[str, Any], fields: Sequence[Field] = TABLE, where: str = "row") -> None:
    """Raise RowMismatch unless `row` has exactly the definition's fields, each of its type."""
    names = [f.name for f in fields]
    if set(row) != set(names):
        extra, missing = sorted(set(row) - set(names)), sorted(set(names) - set(row))
        raise RowMismatch(f"{where}: fields differ (extra {extra}, missing {missing})")
    for f in fields:
        value = row[f.name]
        if f.mode == "REPEATED":
            if not isinstance(value, list):
                raise RowMismatch(f"{where}.{f.name}: not a list")
            for i, v in enumerate(value):
                if v is None:
                    raise RowMismatch(f"{where}.{f.name}[{i}]: null in an array")
                _check_value(Field(f.name, f.type, "REQUIRED", f.fields), v, f"{where}.{f.name}[{i}]")
        else:
            _check_value(f, value, f"{where}.{f.name}")
