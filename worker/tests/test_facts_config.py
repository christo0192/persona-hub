"""The private sources file: its shape, its checks, and that describing it names nothing.
Runs on `private.example` always and on the real `worker/private` when it exists (never on CI)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from hub_worker.config import DEFAULT_PRIVATE_DIR
from hub_worker.private_content import PrivateContentError
from hub_worker.sources.facts_config import SOURCES_FILE, FactsSourcesConfig, load_facts_sources

EXAMPLE = Path(__file__).resolve().parents[1] / "private.example"
DIRS = [pytest.param(EXAMPLE, id="example")]
if (DEFAULT_PRIVATE_DIR / SOURCES_FILE).is_file():
    DIRS.append(pytest.param(DEFAULT_PRIVATE_DIR, id="real"))


def example() -> dict[str, Any]:
    return json.loads((EXAMPLE / SOURCES_FILE).read_text(encoding="utf-8"))


@pytest.mark.parametrize("private_dir", DIRS)
def test_the_file_loads(private_dir: Path) -> None:
    cfg = FactsSourcesConfig.load(private_dir)
    assert cfg.leads and cfg.calls and cfg.people
    assert all(v == v.strip().lower() for v in cfg.people_active_values + cfg.l10x_values)


def test_describe_names_no_table() -> None:
    cfg = FactsSourcesConfig.load(EXAMPLE)
    text = json.dumps(cfg.describe())
    for name in (cfg.leads, cfg.calls, cfg.people, cfg.lookup or "", "example-project"):
        assert name not in text
    assert cfg.describe()["activity_sources"] == 0  # none configured by default


def test_no_file_means_not_configured(tmp_path: Path) -> None:
    assert load_facts_sources(tmp_path) is None
    (tmp_path / SOURCES_FILE).write_text("{not json", encoding="utf-8")
    with pytest.raises(PrivateContentError):
        load_facts_sources(tmp_path)


def test_the_activity_example_parses_as_a_mapping() -> None:
    data = example()
    data["activity"] = data["_activity_example"]
    cfg = FactsSourcesConfig.from_dict(data)
    (m,) = cfg.activity
    assert (m.name, m.kind, m.lead_key_via_lookup, m.id_prefix) == ("crm_tasks", "task", True, "task:")
    assert m.detail == (("state", "task_state"),) and m.where_equals == (("task_type", "Follow up"),)


def _broken(path: list[str | int], value: Any) -> dict[str, Any]:
    data = copy.deepcopy(example())
    data["activity"] = copy.deepcopy(data["_activity_example"])
    target: Any = data
    for key in path[:-1]:
        target = target[key]
    if value is KeyError:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return data


@pytest.mark.parametrize(
    ("path", "value", "needle"),
    [
        (["format"], "facts_sources/0", "format"),
        (["tables", "leads"], "not a table", "tables.leads"),
        (["tables", "calls"], "p.d.t`; DROP", "tables.calls"),
        (["tables", "people"], KeyError, "tables.people"),
        (["datetime_zone"], "IST; x", "datetime_zone"),
        (["lookup_columns"], KeyError, "lookup_columns"),
        (["lookup_columns", "record_id"], "a b", "lookup_columns.record_id"),
        (["values", "l10x"], "flag", "values.l10x"),
        (["activity", 0, "kind"], "meeting", "kind"),
        (["activity", 0, "source"], "other_crm", "source"),
        (["activity", 0, "key"], "id`) --", "key"),
        (["activity", 0, "name"], "Bad Name", "name"),
        (["activity", 0, "occurred_at"], {"column": "x", "type": "string"}, "occurred_at.type"),
        (["activity", 0, "row_added_at"], "loaded_at", "row_added_at"),
        (["activity", 0, "id_prefix"], "x" * 30, "id_prefix"),
        (["activity", 0, "detail"], {"Bad Key": "x"}, "detail"),
        (["activity", 0, "where_equals"], {"x": 1}, "where_equals"),
        (["activity", 0, "lead_key_via_lookup"], "yes", "lead_key_via_lookup"),
    ],
)
def test_bad_values_are_refused_with_the_place_named(path: list, value: Any, needle: str) -> None:
    with pytest.raises(PrivateContentError) as e:
        FactsSourcesConfig.from_dict(_broken(path, value))
    assert needle in str(e.value) and SOURCES_FILE in str(e.value)


def test_lookup_mappings_need_the_lookup_table_and_names_are_unique() -> None:
    data = _broken(["tables", "lookup"], KeyError)
    with pytest.raises(PrivateContentError, match=r"needs tables\.lookup"):
        FactsSourcesConfig.from_dict(data)
    data = example()
    data["activity"] = data["_activity_example"] * 2
    with pytest.raises(PrivateContentError, match="unique"):
        FactsSourcesConfig.from_dict(data)
