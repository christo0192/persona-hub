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


def ctx(transcripts: str | None = TRANSCRIPTS) -> CheckContext:
    return CheckContext(
        FactsSourcesConfig.load(EXAMPLE), transcripts, location="US", status_map=StatusMap.load(EXAMPLE)
    )


def configured_tables(c: CheckContext) -> set[str]:
    cfg = c.cfg
    names = {cfg.leads, cfg.calls, cfg.people, cfg.lookup or "", TRANSCRIPTS}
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
    assert len([ln for ln in lines if "dry run" in ln]) == len(CHECKS)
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
