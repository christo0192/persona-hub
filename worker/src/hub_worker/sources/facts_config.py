"""The private description of the facts sources: `sources.json` in the private directory.

Source names are private (the repository is public), so project, dataset, table and view names,
and the few column names that would identify the company or a vendor, live only in this file.
The ordinary column names of the leads view, the call master and the HR table are written in
the SQL, as the transcript source does. `worker/private.example/sources.json` has the same shape
with invented names.

    {
      "format": "facts_sources/1",
      "datetime_zone": "Area/City",            zone of the DATETIME and DATE columns (no offset)
      "tables": {
        "leads":  "project.dataset.view",      one row per funnel cycle
        "calls":  "project.dataset.view",      one row per dial
        "people": "project.dataset.table",     one row per employee (HR)
        "lookup": "project.dataset.table",     optional: CRM record id per lead id
        "pod_mapping": "project.dataset.table" optional: advisor name -> pod label (the teams)
      },
      "lookup_columns": {"lead_key": "...", "record_id": "...", "created_at": "..."},
      "values": {
        "l10x": ["..."],                       lower-case values of the funnel flag meaning yes
        "people_active": ["..."]               lower-case HR employment statuses meaning active
      },
      "activity": [ ... ],                     CRM activity sources, none by default (below)
      "pod_mapping": {...},                    optional, with tables.pod_mapping (below)
      "checks": { ... },                       names the data checks need (hub_worker.checks)
      "exports": {"tables": {...}}             optional: where the nightly export writes
                                               (hub_worker.app_export; without it the export is off)
      "archive": {"table": ..., "erased": ...} optional: the warehouse archive of finished analysis
                                               (hub_worker.archive.config; without it, not configured)
    }

An activity source is a small declared mapping, so adding one is configuration plus a test:

    {"name": "crm_tasks",                      [a-z][a-z0-9_]*, used in logs and sync_run
     "table": "project.dataset.table",
     "kind": "task",                           one of ACTIVITY_KINDS
     "source": "salesforce",                   activity_event.source
     "key": "column",                          the row's own id (activity_event.source_id)
     "id_prefix": "",                          optional text put before the id
     "lead_key": "column",                     the lead id, or the CRM record id when
     "lead_key_via_lookup": false,             true: mapped to the lead id through tables.lookup
     "occurred_at": {"column": "...", "type": "timestamp|datetime|date"},
     "row_added_at": {"column": "...", "type": "timestamp|datetime|date"},   the watermark column
     "actor_email": "column or null", "actor_name": "column or null", "title": "column or null",
     "detail": {"json_key": "column"},         at most 10, values as text
     "where_equals": {"column": "value"}}      optional fixed filters, values passed as parameters

The pod mapping (optional; without `tables.pod_mapping` nothing is read and teams stay as they
are) names its two columns and, for the leader proposals, the private labels of the managers' pod
and of the pods that have no leader:

    "pod_mapping": {"pa_name": "column",      the advisor's name as written
                    "pod": "column",          the pod label
                    "managers_pod": "label",  optional, 1 to 100 characters, or null
                    "no_leader_pods": [...]}  optional, at most 20 labels of 1 to 100 characters

Every name is checked against a strict pattern before it is placed in SQL text, because BigQuery
cannot take a table or column name as a parameter. Keys starting with "_" are ignored (notes).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hub_worker.private_content import PrivateContentError, PrivateDir
from hub_worker.sources.facts import ACTIVITY_KINDS
from hub_worker.sources.settings import _PROJECT_RE, _TABLE_RE

SOURCES_FILE = "sources.json"
FORMAT = "facts_sources/1"
TIME_TYPES = ("timestamp", "datetime", "date")
ACTIVITY_SOURCES = ("salesforce", "transcript")

_COLUMN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,299}")
_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,40}")
_ZONE_RE = re.compile(r"UTC|[A-Za-z]+(?:/[A-Za-z0-9_+-]+){1,2}")
_PREFIX_RE = re.compile(r"[A-Za-z0-9_:.-]{0,20}")


def _err(msg: str) -> PrivateContentError:
    return PrivateContentError(f"{SOURCES_FILE}: {msg}")


def checked_column(name: Any, what: str) -> str:
    if not isinstance(name, str) or not _COLUMN_RE.fullmatch(name):
        raise _err(f"{what} must be a column name (letters, digits and _)")
    return name


def _table(name: Any, what: str) -> str:
    if not isinstance(name, str) or not _TABLE_RE.fullmatch(name):
        raise _err(f"{what} must be project.dataset.table (letters, digits, - and _ only)")
    return name


def _values(data: Any, what: str) -> tuple[str, ...]:
    if data is None:
        return ()
    if not isinstance(data, list) or not all(isinstance(v, str) and 0 < len(v) <= 200 for v in data):
        raise _err(f"{what} must be a list of short texts")
    return tuple(v.strip().lower() for v in data)


@dataclass(frozen=True)
class TimeColumn:
    column: str
    type: str  # timestamp, datetime or date

    @classmethod
    def parse(cls, data: Any, what: str) -> TimeColumn:
        if not isinstance(data, dict):
            raise _err(f"{what} must be an object with column and type")
        kind = data.get("type")
        if kind not in TIME_TYPES:
            raise _err(f"{what}.type must be one of {', '.join(TIME_TYPES)}")
        return cls(checked_column(data.get("column"), f"{what}.column"), kind)

    def expr(self, alias: str) -> str:
        """A TIMESTAMP expression for this column; DATETIME and DATE columns are read in the
        zone given by the query parameter @zone."""
        col = f"{alias}.`{self.column}`"
        if self.type == "timestamp":
            return col
        if self.type == "datetime":
            return f"TIMESTAMP({col}, @zone)"
        return f"TIMESTAMP(DATETIME({col}), @zone)"


@dataclass(frozen=True)
class ActivityMapping:
    name: str
    table: str
    kind: str
    key: str
    lead_key: str
    occurred_at: TimeColumn
    row_added_at: TimeColumn
    source: str = "salesforce"
    id_prefix: str = ""
    lead_key_via_lookup: bool = False
    actor_email: str | None = None
    actor_name: str | None = None
    title: str | None = None
    detail: tuple[tuple[str, str], ...] = ()
    where_equals: tuple[tuple[str, str], ...] = ()

    @classmethod
    def parse(cls, data: Any, index: int, has_lookup: bool) -> ActivityMapping:
        what = f"activity[{index}]"
        if not isinstance(data, dict):
            raise _err(f"{what} must be an object")
        name = data.get("name")
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
            raise _err(f"{what}.name must be lower-case letters, digits and _")
        kind = data.get("kind")
        if kind not in ACTIVITY_KINDS:
            raise _err(f"{what}.kind must be one of {', '.join(ACTIVITY_KINDS)}")
        if kind == "attempts_day":
            # the day entries of the Activity tab are computed from the calls source (lead_dial)
            raise _err(f"{what}.kind attempts_day is not allowed: attempts come from the calls source")
        source = data.get("source", "salesforce")
        if source not in ACTIVITY_SOURCES:
            raise _err(f"{what}.source must be one of {', '.join(ACTIVITY_SOURCES)}")
        prefix = data.get("id_prefix", "") or ""
        if not isinstance(prefix, str) or not _PREFIX_RE.fullmatch(prefix):
            raise _err(f"{what}.id_prefix must be up to 20 of letters, digits and _ : . -")
        if prefix.startswith("dials:"):
            # source ids starting dials: belong to the computed day entries (private.dial_days)
            raise _err(f"{what}.id_prefix may not start with dials: (the computed day entries use it)")
        via = data.get("lead_key_via_lookup", False)
        if not isinstance(via, bool):
            raise _err(f"{what}.lead_key_via_lookup must be true or false")
        if via and not has_lookup:
            raise _err(f"{what}.lead_key_via_lookup needs tables.lookup")

        def optional(key: str) -> str | None:
            value = data.get(key)
            return None if value is None else checked_column(value, f"{what}.{key}")

        detail = data.get("detail") or {}
        if not isinstance(detail, dict) or len(detail) > 10:
            raise _err(f"{what}.detail must be an object of at most 10 entries")
        for k in detail:
            if not isinstance(k, str) or not _NAME_RE.fullmatch(k):
                raise _err(f"{what}.detail keys must be lower-case letters, digits and _")
        where = data.get("where_equals") or {}
        if not isinstance(where, dict) or len(where) > 5:
            raise _err(f"{what}.where_equals must be an object of at most 5 entries")
        for v in where.values():
            if not isinstance(v, str) or len(v) > 200:
                raise _err(f"{what}.where_equals values must be short texts")
        return cls(
            name=name,
            table=_table(data.get("table"), f"{what}.table"),
            kind=kind,
            key=checked_column(data.get("key"), f"{what}.key"),
            lead_key=checked_column(data.get("lead_key"), f"{what}.lead_key"),
            occurred_at=TimeColumn.parse(data.get("occurred_at"), f"{what}.occurred_at"),
            row_added_at=TimeColumn.parse(data.get("row_added_at"), f"{what}.row_added_at"),
            source=source,
            id_prefix=prefix,
            lead_key_via_lookup=via,
            actor_email=optional("actor_email"),
            actor_name=optional("actor_name"),
            title=optional("title"),
            detail=tuple(sorted((k, checked_column(v, f"{what}.detail.{k}")) for k, v in detail.items())),
            where_equals=tuple(
                sorted((checked_column(k, f"{what}.where_equals key"), v) for k, v in where.items())
            ),
        )


@dataclass(frozen=True)
class LookupColumns:
    lead_key: str
    record_id: str
    created_at: str


POD_LABEL_MAX = 100
NO_LEADER_PODS_MAX = 20


def _label(value: Any, what: str) -> str:
    if not isinstance(value, str):
        raise _err(f"{what} must be a text of 1 to {POD_LABEL_MAX} characters")
    text = " ".join(value.split())
    if not 0 < len(text) <= POD_LABEL_MAX:
        raise _err(f"{what} must be a text of 1 to {POD_LABEL_MAX} characters")
    return text


@dataclass(frozen=True)
class PodMappingColumns:
    """The pod mapping's two columns and the two private label settings."""

    pa_name: str
    pod: str
    managers_pod: str | None = None
    no_leader_pods: tuple[str, ...] = ()

    @classmethod
    def parse(cls, data: Any) -> PodMappingColumns:
        if not isinstance(data, dict):
            raise _err("pod_mapping must be an object with pa_name and pod")
        managers = data.get("managers_pod")
        no_leader = data.get("no_leader_pods")
        if no_leader is None:
            labels: tuple[str, ...] = ()
        elif not isinstance(no_leader, list) or len(no_leader) > NO_LEADER_PODS_MAX:
            raise _err(f"pod_mapping.no_leader_pods must be a list of at most {NO_LEADER_PODS_MAX} labels")
        else:
            labels = tuple(_label(v, "pod_mapping.no_leader_pods entries") for v in no_leader)
        pa_name = checked_column(data.get("pa_name"), "pod_mapping.pa_name")
        pod = checked_column(data.get("pod"), "pod_mapping.pod")
        if pa_name == pod:
            raise _err("pod_mapping.pa_name and pod_mapping.pod must be two different columns")
        return cls(
            pa_name=pa_name,
            pod=pod,
            managers_pod=None if managers is None else _label(managers, "pod_mapping.managers_pod"),
            no_leader_pods=labels,
        )


@dataclass(frozen=True)
class FactsSourcesConfig:
    leads: str
    calls: str
    people: str
    datetime_zone: str
    lookup: str | None = None
    lookup_columns: LookupColumns | None = None
    l10x_values: tuple[str, ...] = ()
    people_active_values: tuple[str, ...] = ()
    activity: tuple[ActivityMapping, ...] = ()
    checks: dict[str, Any] = field(default_factory=dict)
    # the pod mapping table and its columns (both or neither)
    pod_mapping: str | None = None
    pod_mapping_columns: PodMappingColumns | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FactsSourcesConfig:
        if data.get("format") != FORMAT:
            raise _err(f"format must be {FORMAT!r}")
        tables = data.get("tables")
        if not isinstance(tables, dict):
            raise _err("tables must be an object")
        zone = data.get("datetime_zone")
        if not isinstance(zone, str) or not _ZONE_RE.fullmatch(zone):
            raise _err("datetime_zone must be a time zone name such as Area/City")
        lookup = tables.get("lookup")
        lookup_cols = None
        if lookup is not None:
            lookup = _table(lookup, "tables.lookup")
            lc = data.get("lookup_columns")
            if not isinstance(lc, dict):
                raise _err("lookup_columns is required with tables.lookup")
            lookup_cols = LookupColumns(
                lead_key=checked_column(lc.get("lead_key"), "lookup_columns.lead_key"),
                record_id=checked_column(lc.get("record_id"), "lookup_columns.record_id"),
                created_at=checked_column(lc.get("created_at"), "lookup_columns.created_at"),
            )
        values = data.get("values") or {}
        if not isinstance(values, dict):
            raise _err("values must be an object")
        activity = data.get("activity") or []
        if not isinstance(activity, list):
            raise _err("activity must be a list")
        mappings = tuple(ActivityMapping.parse(a, i, lookup is not None) for i, a in enumerate(activity))
        names = [m.name for m in mappings]
        if len(names) != len(set(names)):
            raise _err("activity names must be unique")
        checks = data.get("checks") or {}
        if not isinstance(checks, dict):
            raise _err("checks must be an object")
        pod_table = tables.get("pod_mapping")
        pod_cols = None
        if pod_table is not None:
            pod_table = _table(pod_table, "tables.pod_mapping")
            if data.get("pod_mapping") is None:
                raise _err("pod_mapping needs tables.pod_mapping and the pod_mapping object")
            pod_cols = PodMappingColumns.parse(data.get("pod_mapping"))
        elif data.get("pod_mapping") is not None:
            # checked, so a typo shows at start, but unused: without the table nothing is read
            PodMappingColumns.parse(data.get("pod_mapping"))
        return cls(
            leads=_table(tables.get("leads"), "tables.leads"),
            calls=_table(tables.get("calls"), "tables.calls"),
            people=_table(tables.get("people"), "tables.people"),
            datetime_zone=zone,
            lookup=lookup,
            lookup_columns=lookup_cols,
            l10x_values=_values(values.get("l10x"), "values.l10x"),
            people_active_values=_values(values.get("people_active"), "values.people_active"),
            activity=mappings,
            checks=checks,
            pod_mapping=pod_table,
            pod_mapping_columns=pod_cols,
        )

    @classmethod
    def load(cls, private_dir: Path) -> FactsSourcesConfig:
        return cls.from_dict(PrivateDir(private_dir).json(SOURCES_FILE))

    def describe(self) -> dict[str, Any]:
        """What is configured, without any name: for `--check` and logs."""
        return {
            "leads": True,
            "calls": True,
            "people": True,
            "lookup": self.lookup is not None,
            "activity_sources": len(self.activity),
            "activity_kinds": sorted({m.kind for m in self.activity}),
            "pod_mapping": self.pod_mapping is not None,
        }


def load_facts_sources(private_dir: Path) -> FactsSourcesConfig | None:
    """The configuration, or None when the private directory has no sources file (the facts
    source is then not configured). A file that exists but is wrong raises."""
    if not (private_dir / SOURCES_FILE).is_file():
        return None
    return FactsSourcesConfig.load(private_dir)


def checked_project(name: Any, what: str) -> str:
    if not isinstance(name, str) or not _PROJECT_RE.fullmatch(name):
        raise _err(f"{what} must be a project id")
    return name
