"""The nightly export's configuration and its destination allowlist, without a database or
BigQuery (the real export has never run; tests use an in-memory client)."""

from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path

import pytest
from fakes.fake_export import FakeExportClient

from hub_worker.app_export import TABLES, AppTableExport, ExportConfig, ExportRefused, load_export_config
from hub_worker.private_content import PrivateContentError

DEST = {t: f"example-project.results_x.{t}" for t in TABLES}


def test_the_example_file_names_every_table(example_dir):
    config = load_export_config(example_dir, {})
    assert config is not None and set(config.tables) == set(TABLES) and config.keep_days == 7
    assert load_export_config(example_dir, {"HUB_EXPORT_KEEP_DAYS": "3"}).keep_days == 3  # type: ignore[union-attr]


def test_off_without_the_file_or_the_section(tmp_path: Path, example_dir):
    assert load_export_config(tmp_path, {}) is None
    data = json.loads((example_dir / "sources.json").read_text(encoding="utf-8"))
    del data["exports"]
    (tmp_path / "sources.json").write_text(json.dumps(data), encoding="utf-8")
    assert load_export_config(tmp_path, {}) is None


@pytest.mark.parametrize(
    "tables, message",
    [
        ({k: v for k, v in DEST.items() if k != "access_log"}, "exactly these tables"),
        ({**DEST, "app_user": "example-project.results_x.app_user"}, "exactly these tables"),
        ({**DEST, "access_log": "not a table name"}, "project.dataset.table"),
        ({**DEST, "access_log": DEST["promise_mark"]}, "different destination"),
        # a destination in the dated copies' form, or shaped like another destination's copy
        ({**DEST, "program_fact": "example-project.results_x.facts_20261203"}, "eight digits"),
        ({**DEST, "access_log": DEST["promise_mark"] + "_20261203"}, "dated copy of exports.tables.prom"),
    ],
)
def test_a_wrong_exports_section_is_refused(tables, message):
    with pytest.raises(PrivateContentError, match=message):
        ExportConfig.from_dict({"tables": tables})


def test_a_wrong_keep_setting_is_refused(tmp_path: Path, example_dir):
    shutil.copy(example_dir / "sources.json", tmp_path / "sources.json")
    from hub_worker.config import ConfigError

    with pytest.raises(ConfigError, match="HUB_EXPORT_KEEP_DAYS"):
        load_export_config(tmp_path, {"HUB_EXPORT_KEEP_DAYS": "0"})


def test_only_configured_tables_and_their_dated_copies_are_allowed():
    export = AppTableExport(ExportConfig(DEST), FakeExportClient())
    assert export._allowed(DEST["promise_mark"]) == DEST["promise_mark"]
    assert export._allowed(DEST["promise_mark"] + "_20261203")
    for bad in (
        "example-project.results_x.app_user",
        "example-project.other_dataset.promise_mark",
        DEST["promise_mark"] + "_2026120",
        DEST["promise_mark"] + "_20261203_x",
        DEST["promise_mark"] + "x",
        "example-project.results_x.promise",
        # the append-only access log can never be replaced, copied over or deleted
        DEST["access_log"],
        DEST["access_log"] + "_20261203",
    ):
        with pytest.raises(ExportRefused):
            export._allowed(bad)


def test_only_the_access_log_destination_may_be_appended_to():
    export = AppTableExport(ExportConfig(DEST), FakeExportClient())
    assert export._allowed_append(DEST["access_log"]) == DEST["access_log"]
    for bad in (DEST["promise_mark"], DEST["access_log"] + "_20261203", "example-project.results_x.app_user"):
        with pytest.raises(ExportRefused):
            export._allowed_append(bad)


def test_old_dated_copies_are_deleted_and_nothing_else():
    names = [
        DEST["promise_mark"],
        *(f"{DEST['promise_mark']}_{d}" for d in ("20261125", "20261126", "20261127", "20261203")),
        "example-project.results_x.promise_mark_notes",  # not a dated copy
        "example-project.results_x.something_else_20261101",  # not ours
        DEST["program_fact"] + "_20261101",  # another table's copy: pruned with that table
        DEST["access_log"],
    ]
    client = FakeExportClient(existing=names)
    export = AppTableExport(ExportConfig(DEST, keep_days=7), client)
    deleted = export.prune_copies("promise_mark", date(2026, 12, 3))
    assert deleted == 2  # 25 and 26 November; 27 November is the seventh day kept
    left = set(client.tables)
    assert f"{DEST['promise_mark']}_20261127" in left and f"{DEST['promise_mark']}_20261126" not in left
    assert "example-project.results_x.something_else_20261101" in left
    assert DEST["program_fact"] + "_20261101" in left and DEST["access_log"] in left
    assert all(kind != "delete" or name.startswith(DEST["promise_mark"] + "_") for kind, name in client.calls)
    assert export.prune_copies("access_log", date(2026, 12, 3)) == 0  # the access log has no copies
