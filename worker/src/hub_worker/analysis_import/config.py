"""The private configuration of the analysis import: where the input files are, the stamp the
loaded rows carry, and the expected totals the reconciliation compares with.

Both files live in the private directory (HUB_PRIVATE_DIR, default `worker/private`, which git
ignores); `worker/private.example/` holds invented equivalents that drive the tests.

`analysis_import.json` (format `analysis_import/1`):

    {
      "format": "analysis_import/1",
      "inputs": {
        "app_data": "<path>",             the earlier run's app data file (window.APP_DATA = {...})
        "lead_profiles": "<path>",        per-lead profiles with coded items, keyed by lead id
        "persona_definitions": "<path>",  approved persona definitions ({"personas": [...]})
        "persona_extras": "<path>",       optional: display fields per persona (format persona_extras/1)
        "taxonomy": "<path>"              taxonomy labels (format taxonomy/1, as the worker's own file)
      },
      "expected": "<path>",               expected totals (format analysis_import_expected/1)
      "stamp": {
        "model": "...",                   lead_insight.model (at most 100 characters)
        "prompt_version": "...",          lead_insight.prompt_version (at most 40)
        "taxonomy_version": "...",        lead_insight.taxonomy_version (at most 40)
        "rules_version": "...",           lead_persona / lead_insight rules_version (at most 40)
        "method": "...",                  lead_item.method and lead_persona.method (a-z, 0-9, _)
        "as_of": "YYYY-MM-DD"             the day the earlier run covers calls up to
      },
      "call_time_utc_offset": "+05:30",   the zone the input's call times are written in
      "group_labels": {"<label>": "PROV" | "NCP" | "LOG" | "NMP"}
    }

Relative paths are read from the folder that holds the configuration file. Keys starting with
`_` are ignored. The expected totals file (format `analysis_import_expected/1`):

    {"format": "analysis_import_expected/1", "leads": 0, "enrolled": 0,
     "groups": {"PROV": 0, "NCP": 0, "LOG": 0, "NMP": 0},
     "personas": {"P01": {"leads": 0, "enrolled": 0, "provisional": 0}}}
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from hub_worker.persona import GROUP_CODES, INSUF, PERSONA_CODE_RE

CONFIG_FILE = "analysis_import.json"
FORMAT = "analysis_import/1"
EXPECTED_FORMAT = "analysis_import_expected/1"
# the groups the earlier run used (INSUF did not exist then)
RUN_GROUPS = tuple(g for g in GROUP_CODES if g != INSUF)

_METHOD = re.compile(r"[a-z0-9_]{1,64}")
_OFFSET = re.compile(r"([+-])(\d{2}):(\d{2})")


class ImportConfigError(ValueError):
    """The configuration or the expected totals file is missing or has the wrong shape. The message
    names the file and the key, never a value from an input file."""


@dataclass(frozen=True)
class Stamp:
    model: str
    prompt_version: str
    taxonomy_version: str
    rules_version: str
    method: str
    as_of: date
    zone: timezone

    @property
    def as_of_at(self) -> datetime:
        """The last instant of the as-of day in the input's zone: `analysed_at` and
        `analysed_through` of every loaded card, so the app labels it with the as-of day and a call
        made after that day counts as a call since the analysis."""
        return datetime.combine(self.as_of, time(23, 59, 59), self.zone)


@dataclass(frozen=True)
class ImportConfig:
    path: Path
    app_data: Path
    lead_profiles: Path
    persona_definitions: Path
    persona_extras: Path | None
    taxonomy: Path
    expected: Path
    stamp: Stamp
    group_labels: Mapping[str, str]

    @property
    def zone(self) -> timezone:
        return self.stamp.zone


@dataclass(frozen=True)
class PersonaExpected:
    leads: int
    enrolled: int
    provisional: int


@dataclass(frozen=True)
class Expected:
    leads: int
    enrolled: int
    groups: Mapping[str, int]
    personas: Mapping[str, PersonaExpected]


def _read_json(path: Path, what: str) -> dict[str, Any]:
    if not path.is_file():
        raise ImportConfigError(f"{what} not found: {path.name}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ImportConfigError(f"{what} is not valid JSON (line {e.lineno})") from None
    if not isinstance(data, dict):
        raise ImportConfigError(f"{what} must hold a JSON object")
    return data


def _text(obj: Mapping[str, Any], key: str, where: str, max_len: int) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise ImportConfigError(f"{where}: {key} must be 1 to {max_len} characters")
    if not value.isprintable():
        raise ImportConfigError(f"{where}: {key} must be printable")
    return value


def _zone(raw: object) -> timezone:
    m = _OFFSET.fullmatch(raw) if isinstance(raw, str) else None
    if m is None:
        raise ImportConfigError(f"{CONFIG_FILE}: call_time_utc_offset must look like +05:30")
    minutes = int(m.group(2)) * 60 + int(m.group(3))
    if minutes > 14 * 60:
        raise ImportConfigError(f"{CONFIG_FILE}: call_time_utc_offset is out of range")
    return timezone(timedelta(minutes=minutes if m.group(1) == "+" else -minutes))


def load_config(path: Path) -> ImportConfig:
    data = _read_json(path, CONFIG_FILE)
    if data.get("format") != FORMAT:
        raise ImportConfigError(f"{CONFIG_FILE} has format {data.get('format')!r}, expected {FORMAT!r}")
    base = path.resolve().parent

    def file(value: object, key: str) -> Path:
        if not isinstance(value, str) or not value.strip():
            raise ImportConfigError(f"{CONFIG_FILE}: {key} must name a file")
        p = Path(value).expanduser()
        return (p if p.is_absolute() else base / p).resolve()

    inputs = data.get("inputs")
    if not isinstance(inputs, dict):
        raise ImportConfigError(f"{CONFIG_FILE}: inputs must be an object")
    stamp = data.get("stamp")
    if not isinstance(stamp, dict):
        raise ImportConfigError(f"{CONFIG_FILE}: stamp must be an object")
    where = f"{CONFIG_FILE} stamp"
    method = _text(stamp, "method", where, 64)
    if not _METHOD.fullmatch(method):
        raise ImportConfigError(f"{where}: method must be 1 to 64 of a-z, 0-9 and _")
    try:
        as_of = date.fromisoformat(_text(stamp, "as_of", where, 10))
    except ValueError:
        raise ImportConfigError(f"{where}: as_of must be a date (YYYY-MM-DD)") from None

    labels = data.get("group_labels")
    if not isinstance(labels, dict) or not labels:
        raise ImportConfigError(f"{CONFIG_FILE}: group_labels must map labels to group codes")
    for label, code in labels.items():
        if not isinstance(label, str) or not label or code not in RUN_GROUPS:
            raise ImportConfigError(
                f"{CONFIG_FILE}: group_labels values must be one of {', '.join(RUN_GROUPS)}"
            )

    extras = inputs.get("persona_extras")
    return ImportConfig(
        path=path.resolve(),
        app_data=file(inputs.get("app_data"), "inputs.app_data"),
        lead_profiles=file(inputs.get("lead_profiles"), "inputs.lead_profiles"),
        persona_definitions=file(inputs.get("persona_definitions"), "inputs.persona_definitions"),
        persona_extras=None if extras is None else file(extras, "inputs.persona_extras"),
        taxonomy=file(inputs.get("taxonomy"), "inputs.taxonomy"),
        expected=file(data.get("expected"), "expected"),
        stamp=Stamp(
            model=_text(stamp, "model", where, 100),
            prompt_version=_text(stamp, "prompt_version", where, 40),
            taxonomy_version=_text(stamp, "taxonomy_version", where, 40),
            rules_version=_text(stamp, "rules_version", where, 40),
            method=method,
            as_of=as_of,
            zone=_zone(data.get("call_time_utc_offset")),
        ),
        group_labels=dict(labels),
    )


def _count(obj: Mapping[str, Any], key: str, where: str) -> int:
    value = obj.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ImportConfigError(f"{where}: {key} must be a whole number of 0 or more")
    return value


def load_expected(path: Path) -> Expected:
    name = "expected totals file"
    data = _read_json(path, name)
    if data.get("format") != EXPECTED_FORMAT:
        raise ImportConfigError(f"{name} has format {data.get('format')!r}, expected {EXPECTED_FORMAT!r}")
    groups = data.get("groups")
    if not isinstance(groups, dict) or set(groups) != set(RUN_GROUPS):
        raise ImportConfigError(f"{name}: groups must hold exactly {', '.join(RUN_GROUPS)}")
    personas = data.get("personas")
    if not isinstance(personas, dict) or not personas:
        raise ImportConfigError(f"{name}: personas must map persona codes to their totals")
    out: dict[str, PersonaExpected] = {}
    for pid, row in personas.items():
        if not PERSONA_CODE_RE.fullmatch(str(pid)) or not isinstance(row, dict):
            raise ImportConfigError(f"{name}: personas keys must look like P01 and hold an object")
        where = f"{name} personas.{pid}"
        out[pid] = PersonaExpected(
            _count(row, "leads", where), _count(row, "enrolled", where), _count(row, "provisional", where)
        )
    return Expected(
        leads=_count(data, "leads", name),
        enrolled=_count(data, "enrolled", name),
        groups={g: _count(groups, g, f"{name} groups") for g in RUN_GROUPS},
        personas=out,
    )
