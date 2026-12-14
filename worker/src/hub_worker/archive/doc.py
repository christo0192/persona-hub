"""The lead's analysis document: its canonical text, its digest, and the archive row built from it.

Where the canonical text is made: in Python, here. The database builds the document
(`worker.archive_docs`) and hands it over as jsonb TEXT; `parse_doc` reads that text with every
decimal as `Decimal` (so `1.10` stays `1.10`, never a float), and `canonical` writes it back in
one fixed form: keys sorted, compact separators (`,` and `:`), arrays in the order the database
gave (each sorted by its key there), strings JSON-escaped to plain ASCII, decimals exactly as
written, no floats at all. That text is what goes into the row's `doc_json`, and
`content_digest` is the SHA-256 of exactly those bytes (ASCII, so the warehouse's
`SHA256(doc_json)` hashes the same bytes). Times in the document are already fixed UTC text
(`private.archive_time`), so no setting of the database session changes a byte.

The document's keys follow the table definition (`schema.TABLE`): every column except the five
the row adds (`ROW_ONLY`), with `_json` columns holding the JSON value itself under the name
without `_json`. `validate` checks a document against that shape; `to_row` derives every typed
column from the document, and the typed columns are never read back.

An archived document of an older schema version is brought up to date by `upgrade`, one step per
version (`UPGRADES`: none yet, version 1 is the first).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from hub_worker.archive.schema import REASONS, SCHEMA_VERSION, TABLE, Field, check_row

# columns of the row that are not in the document
ROW_ONLY = ("snapshot_id", "archived_at", "reason", "content_digest", "doc_json")
JSON_SUFFIX = "_json"


class DocError(ValueError):
    """A document that cannot be archived or read back (its code says why, no lead data)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


# ------------------------------------------------------------------ canonical text
def parse_doc(text: str) -> dict[str, Any]:
    """A document from JSON text, decimals as Decimal, big integers exact."""
    value = json.loads(text, parse_float=Decimal)
    if not isinstance(value, dict):
        raise DocError("corrupt", "a document must be a JSON object")
    return value


def _decimal(v: Decimal) -> str:
    if not v.is_finite():
        raise DocError("corrupt", "a number must be finite")
    return format(v, "f")


def _canon(v: Any, out: list[str]) -> None:
    if v is None:
        out.append("null")
    elif v is True:
        out.append("true")
    elif v is False:
        out.append("false")
    elif isinstance(v, str):
        out.append(json.dumps(v, ensure_ascii=True))
    elif isinstance(v, int):
        out.append(str(v))
    elif isinstance(v, Decimal):
        out.append(_decimal(v))
    elif isinstance(v, float):
        raise TypeError("floats are not allowed in a document: read it with parse_doc (decimals)")
    elif isinstance(v, Mapping):
        if any(not isinstance(k, str) for k in v):
            raise TypeError("document keys must be strings")
        out.append("{")
        for i, k in enumerate(sorted(v)):
            if i:
                out.append(",")
            out.append(json.dumps(k, ensure_ascii=True))
            out.append(":")
            _canon(v[k], out)
        out.append("}")
    elif isinstance(v, (list, tuple)):
        out.append("[")
        for i, x in enumerate(v):
            if i:
                out.append(",")
            _canon(x, out)
        out.append("]")
    else:
        raise TypeError(f"a {type(v).__name__} cannot be written to a document")


def canonical(value: Any) -> str:
    """The one text of a JSON value: sorted keys, compact, ASCII, decimals as written."""
    out: list[str] = []
    _canon(value, out)
    return "".join(out)


def digest(doc_json: str) -> str:
    """SHA-256 (hex) of the canonical text's bytes."""
    return hashlib.sha256(doc_json.encode("ascii")).hexdigest()


def snapshot_id(lead_id: str, content_digest: str) -> str:
    """The row's id: depends only on the lead and the content, so a resent row has the same id."""
    return hashlib.sha256(f"{lead_id}:{content_digest}".encode()).hexdigest()


def archive_time(at: datetime) -> str:
    """A time as the archive writes it: UTC, microseconds, Z."""
    if at.tzinfo is None:
        raise ValueError("an archive time needs a time zone")
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ------------------------------------------------------------------ the document's shape
def _doc_key(f: Field) -> str:
    return f.name[: -len(JSON_SUFFIX)] if f.name.endswith(JSON_SUFFIX) else f.name


def _doc_fields(fields: Sequence[Field]) -> tuple[Field, ...]:
    return tuple(f for f in fields if f.name not in ROW_ONLY)


def _check_shape(obj: Any, fields: Sequence[Field], where: str) -> None:
    if not isinstance(obj, Mapping):
        raise DocError("corrupt", f"{where} must be an object")
    keys = {_doc_key(f) for f in fields}
    if set(obj) != keys:
        raise DocError("corrupt", f"{where} has other keys than the schema ({len(set(obj) ^ keys)} differ)")
    for f in fields:
        value = obj[_doc_key(f)]
        if f.name.endswith(JSON_SUFFIX) or value is None:
            continue
        if f.type == "RECORD" and f.mode == "REPEATED":
            if not isinstance(value, list):
                raise DocError("corrupt", f"{where}.{f.name} must be a list")
            for i, x in enumerate(value):
                _check_shape(x, f.fields, f"{where}.{f.name}[{i}]")
        elif f.type == "RECORD":
            _check_shape(value, f.fields, f"{where}.{f.name}")
        elif f.mode == "REPEATED" and not isinstance(value, list):
            raise DocError("corrupt", f"{where}.{f.name} must be a list")


Upgrade = Callable[[dict[str, Any]], dict[str, Any]]
# version -> the step that turns a document of that version into one of the next version
UPGRADES: Mapping[int, Upgrade] = {}


def upgrade(doc: dict[str, Any], upgrades: Mapping[int, Upgrade] | None = None) -> dict[str, Any]:
    """The document brought to SCHEMA_VERSION, one step at a time. A version with no way up, or
    one newer than this code knows, is refused (`schema_unknown`)."""
    steps = UPGRADES if upgrades is None else upgrades
    version = doc.get("schema_version")
    while isinstance(version, int) and not isinstance(version, bool) and version < SCHEMA_VERSION:
        step = steps.get(version)
        if step is None:
            break
        doc = step(doc)
        new = doc.get("schema_version")
        if not isinstance(new, int) or new <= version:
            raise DocError("schema_unknown", f"the upgrade from version {version} did not move it forward")
        version = new
    if version != SCHEMA_VERSION or isinstance(version, bool):
        raise DocError("schema_unknown", f"schema version {version!r} is not one this code reads")
    return doc


def validate(doc: Mapping[str, Any]) -> None:
    """Raise DocError unless `doc` is a current document of one lead."""
    if doc.get("schema_version") != SCHEMA_VERSION or isinstance(doc.get("schema_version"), bool):
        raise DocError("schema_unknown", f"schema version {doc.get('schema_version')!r} is not current")
    if not isinstance(doc.get("lead_id"), str) or not doc["lead_id"]:
        raise DocError("corrupt", "the document has no lead id")
    _check_shape(doc, _doc_fields(TABLE), "doc")


# ------------------------------------------------------------------ the snapshot and its row
@dataclass(frozen=True)
class Snapshot:
    """One lead's document, its canonical text and digest."""

    lead_id: str
    doc: dict[str, Any]
    doc_json: str
    content_digest: str

    @property
    def analysed_at(self) -> str | None:
        value = self.doc.get("analysed_at")
        return value if isinstance(value, str) else None


def snapshot_from_text(text: str) -> Snapshot:
    """A snapshot from the document text the database returned (validated)."""
    doc = parse_doc(text)
    validate(doc)
    doc_json = canonical(doc)
    return Snapshot(doc["lead_id"], doc, doc_json, digest(doc_json))


def _derive(obj: Mapping[str, Any], fields: Sequence[Field]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in fields:
        value = obj[_doc_key(f)]
        if f.name.endswith(JSON_SUFFIX):
            out[f.name] = None if value is None else canonical(value)
        elif f.type == "RECORD" and f.mode == "REPEATED":
            out[f.name] = [_derive(x, f.fields) for x in value or []]
        elif f.type == "RECORD":
            out[f.name] = None if value is None else _derive(value, f.fields)
        elif f.mode == "REPEATED":
            out[f.name] = list(value or [])
        else:
            out[f.name] = value
    return out


def to_row(snap: Snapshot, archived_at: datetime, reason: str) -> dict[str, Any]:
    """The table row of a snapshot: the five row columns, then every typed column derived from
    the document. Checked against the definition field by field."""
    if reason not in REASONS:
        raise ValueError(f"reason must be one of {', '.join(REASONS)}")
    parts = {
        "snapshot_id": snapshot_id(snap.lead_id, snap.content_digest),
        "archived_at": archive_time(archived_at),
        "reason": reason,
        "content_digest": snap.content_digest,
        "doc_json": snap.doc_json,
        **_derive(snap.doc, _doc_fields(TABLE)),
    }
    row = {f.name: parts[f.name] for f in TABLE}  # in the table's column order
    check_row(row)
    return row


def ndjson_line(row: Mapping[str, Any]) -> bytes:
    """One line of the load file (numbers written exactly, ASCII)."""
    return canonical(row).encode("ascii") + b"\n"
