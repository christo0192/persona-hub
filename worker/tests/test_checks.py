"""The data checks (`hub_worker.checks`) with a fake client: every check's SQL is read-only and
names only configured tables, every result is aggregates only, `--dry-run` runs nothing and
writes nothing, and results land in the chosen folder. Every name and figure is invented."""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_bigquery import FakeBigQuery

from hub_worker.checks import BY_NAME, CHECKS, CheckContext, CheckNotConfigured
from hub_worker.checks.__main__ import main
from hub_worker.sources.bq_runner import check_read_only
from hub_worker.sources.facts_config import FactsSourcesConfig
from hub_worker.status_map import StatusMap

EXAMPLE = Path(__file__).resolve().parents[1] / "private.example"
TRANSCRIPTS = "example-project.calls_raw.transcripts"
# keys a check result must never carry: ids, people, text
FORBIDDEN = re.compile(
    r"(lead_id|lead_ids|email|emails|name|names|owner|owner_name|pa_name|pa_email|text|transcript_text|phone|mobile)"
)


def example_with_pods() -> FactsSourcesConfig:
    """The example sources with the invented pod mapping block switched on."""
    data = json.loads((EXAMPLE / "sources.json").read_text(encoding="utf-8"))
    block = data["_pod_mapping_example"]
    data["tables"]["pod_mapping"] = block["tables_pod_mapping"]
    data["pod_mapping"] = block["pod_mapping"]
    return FactsSourcesConfig.from_dict(data)


def ctx(transcripts: str | None = TRANSCRIPTS) -> CheckContext:
    return CheckContext(example_with_pods(), transcripts, location="US", status_map=StatusMap.load(EXAMPLE))


def configured_tables(c: CheckContext) -> set[str]:
    cfg = c.cfg
    names = {cfg.leads, cfg.calls, cfg.people, cfg.lookup or "", cfg.pod_mapping or "", TRANSCRIPTS}
    checks = cfg.checks
    names.add(checks["change_log"]["table"])
    names.add(checks["owner_key"]["table"])
    names |= {h["table"] for h in checks["history"]} | {h["table"] for h in checks["landing"]}
    names |= {f"{p}.region-us" for p in checks["inventory"]["projects"]}  # project-wide metadata views
    return names


def _keys(obj: Any) -> set[str]:
    if isinstance(obj, dict):
        return set(obj) | {k for v in obj.values() for k in _keys(v)}
    if isinstance(obj, list):
        return {k for v in obj for k in _keys(v)}
    return set()


@pytest.mark.parametrize("check", CHECKS, ids=lambda c: c.name)
def test_each_check_is_read_only_and_names_only_configured_tables(check) -> None:
    c = ctx()
    queries = check.build(c)
    assert queries
    allowed = configured_tables(c)
    for name, sql, params in queries:
        check_read_only(sql)
        assert re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name)
        for t in re.findall(r"`([^`]+)`", sql):
            if "." not in t:
                continue  # a column name
            base = t.split(".INFORMATION_SCHEMA")[0]
            assert any(base == a or a.startswith(base + ".") for a in allowed), t
        assert set(re.findall(r"@([a-z][a-z0-9_]*)", sql)) <= {p.name for p in params}
        assert "transcript_text AS" not in sql and "SELECT transcript_text" not in sql


@pytest.mark.parametrize("check", CHECKS, ids=lambda c: c.name)
def test_each_check_reduces_empty_answers_to_a_result_without_people_or_ids(check) -> None:
    c = ctx()
    result = check.reduce(c, {name: [] for name, _, _ in check.build(c)})
    json.dumps(result)
    assert not {k for k in _keys(result) if FORBIDDEN.fullmatch(k)}
    assert isinstance(check.summary(result), str)


def test_transcript_checks_need_the_transcript_table() -> None:
    with pytest.raises(CheckNotConfigured):
        BY_NAME["v1"].build(ctx(transcripts=None))


def _v1_row(hour: int | None, calls: int, given: list[int], plus: list[int], neg_given: int,
            neg_plus: int) -> dict[str, Any]:  # fmt: skip
    return {
        "call_hour_local": hour, "calls_over_5_min": calls, "with_transcript": calls - 2,
        "measured_as_given": calls - 2, "lag_as_given_min_5pct_steps": given, "negative_as_given": neg_given,
        "measured_plus_duration": calls - 3, "lag_plus_duration_min_5pct_steps": plus,
        "negative_plus_duration": neg_plus, "calls_with_several_rows": 1, "rewritten_after_1h": 0,
        "lead_id": "100001",
    }  # fmt: skip


def test_v1_measures_the_delay_against_both_readings_of_the_call_time() -> None:
    c = ctx()
    ((_, sql, _),) = BY_NAME["v1"].build(c)
    assert "lag_as_given_min" in sql and "lag_plus_duration_min" in sql and "ROLLUP" in sql
    steps = list(range(21))
    rows = [
        _v1_row(10, 60, [3 + x for x in steps], [x - 9 for x in steps], 0, 40),
        _v1_row(11, 42, [4 + x for x in steps], [x - 8 for x in steps], 1, 30),
        _v1_row(None, 102, [3 + x for x in steps], [x - 9 for x in steps], 1, 70),  # the ROLLUP total
    ]
    result = BY_NAME["v1"].reduce(c, {"v1_lag": rows})
    json.dumps(result)
    assert not {k for k in _keys(result) if FORBIDDEN.fullmatch(k)}
    assert [h["call_hour_local"] for h in result["by_hour"]] == [10, 11]
    assert result["calls_over_5_min"] == 102 and result["with_transcript"] == 100
    given, plus = result["readings"]["as_given"], result["readings"]["plus_duration"]
    assert given["median_min"] == 13 and given["negative"] == 1 and given["share_negative"] == 0.01
    assert plus["median_min"] == 1 and plus["negative"] == 70 and plus["share_negative"] == round(70 / 99, 4)
    assert result["consistent_reading"] == "as_given"
    line = BY_NAME["v1"].summary(result)
    assert "vs call time as given: median 13 min, 1 negative (1.0%)" in line
    assert "vs call time plus duration: median 1 min, 70 negative" in line
    assert "consistent: the call time as given" in line


def test_v1_verdicts_without_a_total_row() -> None:
    c = ctx()
    steps = list(range(21))
    fine = BY_NAME["v1"].reduce(c, {"v1_lag": [_v1_row(9, 50, steps, steps, 0, 0)]})
    assert fine["consistent_reading"] == "both" and fine["readings"]["as_given"]["minutes_5pct_steps"] is None
    assert fine["readings"]["plus_duration"]["measured"] == 47
    bad = BY_NAME["v1"].reduce(c, {"v1_lag": [_v1_row(9, 50, steps, steps, 20, 20)]})
    assert bad["consistent_reading"] == "neither" and "neither" in BY_NAME["v1"].summary(bad)
    plus = BY_NAME["v1"].reduce(c, {"v1_lag": [_v1_row(9, 50, steps, steps, 20, 0)]})
    assert plus["consistent_reading"] == "plus_duration"
    empty = BY_NAME["v1"].reduce(c, {"v1_lag": []})
    assert empty["consistent_reading"] == "unknown" and "not known" in BY_NAME["v1"].summary(empty)


def test_v4_reads_the_call_master_time_both_ways() -> None:
    c = ctx()
    queries = dict((name, sql) for name, sql, _ in BY_NAME["v4"].build(c))
    assert "source_minus_master_less_duration_min_5pct_steps" in queries["v4_time_vs_master"]
    steps = list(range(21))
    result = BY_NAME["v4"].reduce(c, {"v4_rewrites": [], "v4_time_vs_master": [{
        "calls_with_both": 80, "source_time_more_than_1_day_off": 0,
        "source_minus_master_min_5pct_steps": [x - 18 for x in steps],
        "source_minus_master_less_duration_min_5pct_steps": [x - 10 for x in steps],
    }]})  # fmt: skip
    assert result["source_minus_master_median_min"] == -8
    assert result["source_minus_master_less_duration_median_min"] == 0
    assert "0 min with the master time read as the end" in BY_NAME["v4"].summary(result)


def test_v2_numbers_pods_instead_of_naming_them() -> None:
    c = ctx()
    rows = [
        {"day": date(2026, 11, 2), "pod": "Pod Person A", "calls_over_5_min": 30, "with_transcript": 21},
        {"day": date(2026, 11, 2), "pod": "Pod Person B", "calls_over_5_min": 50, "with_transcript": 49},
        {"day": date(2026, 11, 3), "pod": "Pod Person A", "calls_over_5_min": 10, "with_transcript": 9},
    ]
    result = BY_NAME["v2"].reduce(c, {"v2_coverage": rows})
    text = json.dumps(result)
    assert "Person" not in text
    assert [p["pod"] for p in result["by_pod"]] == ["pod_1", "pod_2"]
    assert result["by_pod"][0]["calls_over_5_min"] == 50 and result["pods_under_85pct"] == 1
    assert result["coverage"] == round(79 / 90, 4)


def test_check_pod_mapping_numbered_pods() -> None:
    c = ctx()
    (name, sql, params), = BY_NAME["pod_mapping"].build(c)
    assert name == "pod_mapping" and [p.name for p in params] == ["active_values"]
    assert set(re.findall(r"m\.`([^`]+)`", sql)) == {"advisor_name", "pod_label"}  # two columns only
    row = {"rows_read": 410, "blank_rows": 8, "spellings": 402, "duplicate_spellings": 3, "empty_pod": 28,
           "conflicts": 0, "labels": 3, "spellings_per_pod": [40, 300, 34], "hr_people": 209,
           "hr_matched_by_pa_name": 135, "active": 58, "active_same_pod": 43, "active_other_pod": 2,
           "active_no_row": 13, "active_hr_pod_not_a_label": 1,
           "pod": "Pod Person A", "pa_name": "x"}  # fmt: skip
    result = BY_NAME["pod_mapping"].reduce(c, {"pod_mapping": [row]})
    text = json.dumps(result)
    assert "Person" not in text and '"x"' not in text
    assert result["spellings_per_pod"] == [
        {"pod": "pod_1", "spellings": 300},
        {"pod": "pod_2", "spellings": 40},
        {"pod": "pod_3", "spellings": 34},
    ]
    assert BY_NAME["pod_mapping"].summary(result) == (
        "402 names in 3 pods; 135 of 209 HR people found by PA name; "
        "active: 43 same pod, 2 other pod, 13 no row"
    )


def test_check_pod_mapping_needs_the_key() -> None:
    plain = CheckContext(FactsSourcesConfig.load(EXAMPLE), TRANSCRIPTS, location="US")
    with pytest.raises(CheckNotConfigured):
        BY_NAME["pod_mapping"].build(plain)


def test_statuses_are_mapped_with_the_private_status_map() -> None:
    c = ctx()
    rows = [
        {"lead_status": "chasing", "leads": 10, "working_set_leads": 8, "enrolled_leads": 0},
        {"lead_status": "brand new value", "leads": 3, "working_set_leads": 2, "enrolled_leads": 0},
    ]
    result = BY_NAME["statuses"].reduce(c, {"lead_status_values": rows})
    known = {v["lead_status"]: v["known"] for v in result["values"]}
    assert known == {"chasing": True, "brand new value": False}
    assert result["working_set_leads_with_unknown_status"] == 2


def test_extra_columns_a_query_returns_are_dropped() -> None:
    c = ctx()
    rows = [{"matched": "by_name", "owners": 3, "leads": 40, "owner": "Somebody", "lead_id": "100001"}]
    result = BY_NAME["owner_match"].reduce(c, {"owner_match": rows})
    assert result["classes"] == [{"matched": "by_name", "owners": 3, "leads": 40}]


# ------------------------------------------------------------------ the command line


def env(**extra: str) -> dict[str, str]:
    e = {
        "HUB_PRIVATE_DIR": str(EXAMPLE),
        "HUB_BQ_PROJECT": "example-project",
        "HUB_BQ_TRANSCRIPT_TABLE": TRANSCRIPTS,
    }
    e.update(extra)
    return e


def run_main(args: list[str], fake: FakeBigQuery, **extra: str) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = main(args, env(**extra), client_factory=lambda conn: fake, out=lines.append)
    return code, lines


def test_dry_run_reports_bytes_runs_nothing_and_writes_nothing(tmp_path: Path) -> None:
    fake = FakeBigQuery(dry_bytes=1_234)
    code, lines = run_main(["all", "--dry-run", "--out", str(tmp_path)], fake)
    assert code == 0
    assert fake.runs() == [] and {c.kind for c in fake.calls} == {"dry"}
    assert list(tmp_path.iterdir()) == []
    # the example sources do not read the pod mapping: that check is skipped, every other runs
    assert len([ln for ln in lines if "dry run" in ln]) == len(CHECKS) - 1
    assert any(ln.startswith("pod_mapping") and "skipped" in ln for ln in lines)
    assert lines[-1].startswith("total: 0 bytes")


def test_a_run_writes_one_result_file_per_check(tmp_path: Path) -> None:
    fake = FakeBigQuery(dry_bytes=10, billed=10_485_760)
    code, lines = run_main(["working_set", "call_ids", "--out", str(tmp_path)], fake)
    assert code == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["call_ids.json", "working_set.json"]
    doc = json.loads((tmp_path / "working_set.json").read_text(encoding="utf-8"))
    assert doc["check"] == "working_set" and doc["queries"][0]["bytes_billed"] == 10_485_760
    assert [c.kind for c in fake.calls] == ["dry", "run", "dry", "run"]  # dry run first, every time
    assert "10,485,760 bytes billed" in lines[0]


def test_checks_stop_at_the_total_cap(tmp_path: Path) -> None:
    fake = FakeBigQuery(dry_bytes=30_000_000)
    code, lines = run_main(
        ["working_set", "call_ids", "--out", str(tmp_path)], fake, HUB_BQ_TOTAL_MAX_BYTES="40000000"
    )
    assert code == 1
    assert "FAILED" in lines[1] and "total cap" in lines[1]
    assert [p.name for p in tmp_path.iterdir()] == ["working_set.json"]


def test_unknown_names_missing_settings_and_a_tracked_output_folder_are_refused(tmp_path: Path) -> None:
    fake = FakeBigQuery()
    assert run_main(["nope"], fake)[0] == 2
    assert main(["all", "--dry-run"], {"HUB_PRIVATE_DIR": str(tmp_path), "HUB_BQ_PROJECT": "example-project"},
                client_factory=lambda conn: fake, out=lambda s: None) == 2  # fmt: skip
    assert run_main(["v7", "--out", str(EXAMPLE / "checks")], fake)[0] == 2
    assert fake.calls == []


def test_a_check_without_its_settings_is_skipped(tmp_path: Path) -> None:
    fake = FakeBigQuery()
    lines: list[str] = []
    code = main(["v1", "--dry-run"], {k: v for k, v in env().items() if k != "HUB_BQ_TRANSCRIPT_TABLE"},
                client_factory=lambda conn: fake, out=lines.append)  # fmt: skip
    assert code == 0 and "skipped" in lines[0] and fake.calls == []


def test_list() -> None:
    lines: list[str] = []
    assert main(["--list"], {}, out=lines.append) == 0
    assert len(lines) == len(CHECKS)
