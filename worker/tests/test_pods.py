"""Teams from the pod mapping, the worker's pure parts: the mapping query, the configuration, the
normalising and guarding of a read, and the matching of spellings to people. Every name, label
and table is invented."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_bigquery import FakeBigQuery

from hub_worker.private_content import PrivateContentError
from hub_worker.sources import InMemoryFactsSource
from hub_worker.sources.bigquery_facts import BigQueryFactsSource, pod_mapping_sql, pod_row_from_row
from hub_worker.sources.bq_runner import BigQueryRunner, SourceQueryError, check_read_only
from hub_worker.sources.facts import PodMappingUnavailable, PodMapRow, read_pod_mapping
from hub_worker.sources.facts_config import SOURCES_FILE, FactsSourcesConfig
from hub_worker.sync.pods import (
    AliasInfo,
    MemberRow,
    PersonInfo,
    alias_key,
    mapping_verdict,
    match_people,
    normalise_mapping,
)
from hub_worker.sync.settings import FactsSettings, load_facts_settings

EXAMPLE = Path(__file__).resolve().parents[1] / "private.example"
TABLE = "example-project.sales_ops.advisor_pods"


def sources(**pod: Any) -> dict[str, Any]:
    """The example sources file with the invented pod mapping block switched on."""
    data = json.loads((EXAMPLE / SOURCES_FILE).read_text(encoding="utf-8"))
    block = copy.deepcopy(data["_pod_mapping_example"])
    data["tables"]["pod_mapping"] = block["tables_pod_mapping"]
    data["pod_mapping"] = {**block["pod_mapping"], **pod}
    return data


def config(**pod: Any) -> FactsSourcesConfig:
    return FactsSourcesConfig.from_dict(sources(**pod))


def row(
    key: str, pod: str | None = "Pod A", pods: int | None = None, name: str | None = None
) -> PodMapRow:
    n = (1 if pod else 0) if pods is None else pods
    return PodMapRow(key, name or key.title(), pod if n == 1 else None, n, 1)


def member(key: str, pod: str | None = "Pod A", state: str = "ok") -> MemberRow:
    return MemberRow(key, key.title(), pod if state == "ok" else None, state)


def person(pid: int, name: str, pa_name: str | None = None, active: bool = True) -> PersonInfo:
    return PersonInfo(pid, f"advisor{pid}@example.com", name, pa_name, active)


# ------------------------------------------------------------------ the query


def test_pod_mapping_sql_reads_two_configured_columns_only() -> None:
    sql = pod_mapping_sql(config())
    columns = set(re.findall(r"m\.`([^`]+)`", sql))
    assert columns == {"advisor_name", "pod_label"}
    assert re.findall(r"FROM `([^`]+)`", sql) == [TABLE]
    assert "@" not in sql  # no parameters
    assert "GROUP BY k" in sql and "ORDER BY k" in sql and "k <> ''" in sql


def test_pod_mapping_sql_follows_renamed_columns() -> None:
    sql = pod_mapping_sql(config(pa_name="name_2", pod="team_2"))
    assert set(re.findall(r"m\.`([^`]+)`", sql)) == {"name_2", "team_2"}


def test_pod_mapping_sql_passes_the_read_only_guard() -> None:
    assert check_read_only(pod_mapping_sql(config())) is not None


def test_pod_mapping_sql_needs_the_key() -> None:
    plain = FactsSourcesConfig.from_dict(json.loads((EXAMPLE / SOURCES_FILE).read_text(encoding="utf-8")))
    with pytest.raises(ValueError):
        pod_mapping_sql(plain)


def test_pod_rows_map_odd_values() -> None:
    assert pod_row_from_row({"pa_key": None, "pa_name": "x"}) is None
    r = pod_row_from_row({"pa_key": "advisor one", "pa_name": " Advisor One ", "pods": 1, "pod": "Pod A",
                          "source_rows": 2})  # fmt: skip
    assert r == PodMapRow("advisor one", "Advisor One", "Pod A", 1, 2)
    two = pod_row_from_row({"pa_key": "advisor two", "pa_name": "Advisor Two", "pods": 2, "pod": "Pod A"})
    assert two is not None and two.pod is None and two.pods == 2


# ------------------------------------------------------------------ configuration


def test_config_pod_mapping_optional() -> None:
    plain = FactsSourcesConfig.from_dict(json.loads((EXAMPLE / SOURCES_FILE).read_text(encoding="utf-8")))
    assert plain.pod_mapping is None and plain.pod_mapping_columns is None
    assert plain.describe()["pod_mapping"] is False
    cfg = config()
    assert cfg.pod_mapping == TABLE
    assert cfg.pod_mapping_columns is not None
    assert cfg.pod_mapping_columns.no_leader_pods == ("Pod Managers", "Pod Misc", "Pod Exited")
    assert cfg.pod_mapping_columns.managers_pod == "Pod Managers"
    text = json.dumps(cfg.describe())
    assert cfg.describe()["pod_mapping"] is True
    for name in (TABLE, "advisor_name", "pod_label", "Pod Managers", "Pod Misc"):
        assert name not in text


def test_config_pod_mapping_needs_its_object() -> None:
    data = sources()
    del data["pod_mapping"]
    with pytest.raises(PrivateContentError, match=r"pod_mapping needs tables\.pod_mapping"):
        FactsSourcesConfig.from_dict(data)


def test_config_object_without_the_table_is_checked_but_unused() -> None:
    data = sources()
    del data["tables"]["pod_mapping"]
    assert FactsSourcesConfig.from_dict(data).pod_mapping is None
    data["pod_mapping"]["pod"] = "bad name"
    with pytest.raises(PrivateContentError):
        FactsSourcesConfig.from_dict(data)


@pytest.mark.parametrize(
    "change",
    [
        {"pa_name": "advisor name"},
        {"pa_name": "x`; select 1 --"},
        {"pod": None},
        {"pod": "a.b"},
        {"pod": "advisor_name"},  # the same column twice
        {"managers_pod": ""},
        {"managers_pod": "x" * 101},
        {"managers_pod": 5},
    ],
)
def test_config_pod_mapping_bad_names_refused(change: dict[str, Any]) -> None:
    with pytest.raises(PrivateContentError):
        config(**change)


def test_config_pod_mapping_bad_table_refused() -> None:
    data = sources()
    data["tables"]["pod_mapping"] = "not a table"
    with pytest.raises(PrivateContentError):
        FactsSourcesConfig.from_dict(data)
    data = sources()
    data["pod_mapping"] = ["advisor_name"]
    with pytest.raises(PrivateContentError):
        FactsSourcesConfig.from_dict(data)


def test_config_no_leader_pods_limits() -> None:
    assert config(no_leader_pods=None).pod_mapping_columns.no_leader_pods == ()  # type: ignore[union-attr]
    assert config(no_leader_pods=[f"Pod {i}" for i in range(20)]).pod_mapping_columns is not None
    assert config(managers_pod=None).pod_mapping_columns.managers_pod is None  # type: ignore[union-attr]
    assert config(no_leader_pods=["  Pod   Z "]).pod_mapping_columns.no_leader_pods == ("Pod Z",)  # type: ignore[union-attr]
    for bad in ([f"Pod {i}" for i in range(21)], ["x" * 101], [""], "Pod A", [3]):
        with pytest.raises(PrivateContentError):
            config(no_leader_pods=bad)


def test_settings_defaults_and_limits() -> None:
    s = load_facts_settings({})
    assert (s.pod_map_guard_ratio, s.pod_map_guard_min, s.pod_map_max_pods) == (0.8, 50, 40)
    s = load_facts_settings(
        {"HUB_POD_MAP_GUARD_RATIO": "0.5", "HUB_POD_MAP_GUARD_MIN": "10", "HUB_POD_MAP_MAX_PODS": "12"}
    )
    assert (s.pod_map_guard_ratio, s.pod_map_guard_min, s.pod_map_max_pods) == (0.5, 10, 12)
    for name, bad in (("HUB_POD_MAP_GUARD_RATIO", "1.5"), ("HUB_POD_MAP_GUARD_MIN", "-1"),
                      ("HUB_POD_MAP_MAX_PODS", "0"), ("HUB_POD_MAP_MAX_PODS", "501")):  # fmt: skip
        with pytest.raises(Exception, match=name):
            load_facts_settings({name: bad})


# ------------------------------------------------------------------ normalising


def test_normalise_merges_case_and_space_variants() -> None:
    members, counts = normalise_mapping(
        [row("advisor one", "Pod A"), row("Advisor  One ", "pod  a"), row("advisor two", "Pod B")]
    )
    assert [m.pa_key for m in members] == ["advisor one", "advisor two"]
    assert members[0].pod_state == "ok" and members[0].pod in ("Pod A", "pod a")
    assert (counts["spellings"], counts["with_pod"], counts["labels"]) == (2, 2, 2)


def test_conflicting_labels_conflict() -> None:
    members, counts = normalise_mapping(
        [row("advisor one", "Pod A"), row("ADVISOR ONE", "Pod B"), row("advisor two", None, pods=3)]
    )
    assert [(m.pa_key, m.pod, m.pod_state) for m in members] == [
        ("advisor one", None, "conflict"),
        ("advisor two", None, "conflict"),
    ]
    assert counts["conflicts"] == 2 and counts["with_pod"] == 0


def test_empty_label_empty() -> None:
    members, counts = normalise_mapping([row("advisor one", None), row("advisor two", "   ", pods=1)])
    assert [m.pod_state for m in members] == ["empty", "empty"]
    assert counts["empty"] == 2 and counts["labels"] == 0


def test_normalise_rejects_long_keys_and_clips_labels() -> None:
    members, counts = normalise_mapping([row("a" * 201, "Pod A"), row("advisor one", "P" * 150)])
    assert counts["rejected"] == 1
    assert [m.pa_key for m in members] == ["advisor one"]
    assert members[0].pod == "P" * 100


def test_normalise_is_deterministic_whatever_the_order() -> None:
    rows = [row("advisor one", "Pod A", name="Advisor One"), row("advisor one", "pod a", name="advisor one"),
            row("advisor two", None)]  # fmt: skip
    assert normalise_mapping(rows) == normalise_mapping(list(reversed(rows)))


# ------------------------------------------------------------------ the verdict


def ok_members(n: int, labels: int = 3) -> list[MemberRow]:
    return [member(f"advisor {i}", f"Pod {i % labels}") for i in range(n)]


def test_verdict_ok() -> None:
    assert mapping_verdict(ok_members(100), 0, FactsSettings()) == ("ok", None)
    assert mapping_verdict(ok_members(80), 100, FactsSettings()) == ("ok", None)
    # under the guard's floor the ratio does not apply
    assert mapping_verdict(ok_members(1), 49, FactsSettings()) == ("ok", None)


def test_verdict_held_empty_even_with_allow_shrink() -> None:
    empty = [member("advisor 1", None, "empty"), member("advisor 2", None, "conflict")]
    assert mapping_verdict([], 100, FactsSettings()) == ("held", "empty")
    assert mapping_verdict(empty, 0, FactsSettings(), allow_shrink=True) == ("held", "empty")


def test_verdict_held_shrank_and_allow_shrink_accepts() -> None:
    assert mapping_verdict(ok_members(79), 100, FactsSettings()) == ("held", "shrank")
    assert mapping_verdict(ok_members(79), 100, FactsSettings(), allow_shrink=True) == ("ok", None)
    loose = FactsSettings(pod_map_guard_ratio=0.5)
    assert mapping_verdict(ok_members(60), 100, loose) == ("ok", None)


def test_verdict_held_too_many_pods() -> None:
    assert mapping_verdict(ok_members(41, labels=41), 0, FactsSettings()) == ("held", "too_many_pods")
    assert mapping_verdict(ok_members(41, labels=41), 0, FactsSettings(), allow_shrink=True)[1] == (
        "too_many_pods"
    )
    assert mapping_verdict(ok_members(40, labels=40), 0, FactsSettings()) == ("ok", None)


# ------------------------------------------------------------------ matching


def test_match_manual_alias_first() -> None:
    people = [person(1, "Advisor One", "Advisor One"), person(2, "Advisor Two")]
    aliases = [AliasInfo("advisor one", 1, "pa_name"), AliasInfo("Advisor  ONE", 2, "manual")]
    r = match_people([member("advisor one", "Pod A")], people, aliases)
    assert r.members["advisor one"] == ("alias", 2)
    assert r.people[2] == ("Pod A", "alias")
    assert r.people[1] == (None, "no_row")


def test_match_pa_name_before_aliases() -> None:
    people = [person(1, "Advisor One", "A One"), person(2, "Advisor Two")]
    aliases = [AliasInfo("a one", 2, "hr_name")]  # an older alias pointing elsewhere
    r = match_people([member("a one", "Pod A")], people, aliases)
    assert r.members["a one"] == ("pa_name", 1)
    assert r.people[1] == ("Pod A", "pa_name")


def test_match_alias_second() -> None:
    people = [person(1, "Advisor One", "A One")]
    aliases = [AliasInfo("Advisor One", 1, "hr_name"), AliasInfo("sf-owner-9", 1, "sf_owner_id")]
    r = match_people([member("advisor one", "Pod B"), member("sf-owner-9", "Pod B")], people, aliases)
    assert r.members["advisor one"] == ("alias", 1)
    assert r.people[1] == ("Pod B", "alias")
    assert r.counts["active_by_alias"] == 1


def test_strong_spelling_wins_over_alias() -> None:
    people = [person(1, "Advisor One", "A One")]
    aliases = [AliasInfo("Advisor One", 1, "hr_name")]
    r = match_people([member("a one", "Pod A"), member("advisor one", "Pod B")], people, aliases)
    assert r.people[1] == ("Pod A", "pa_name")


def test_shared_pa_name_places_nobody() -> None:
    people = [person(1, "Advisor One", "Sam"), person(2, "Advisor Two", "Sam"), person(3, "Advisor Three")]
    r = match_people([member("sam", "Pod A")], people, [])
    assert r.members["sam"] == ("ambiguous", None)
    assert r.people[1] == (None, "ambiguous") and r.people[2] == (None, "ambiguous")
    assert r.people[3] == (None, "no_row")
    assert r.counts["spellings_ambiguous"] == 1 and r.counts["active_ambiguous"] == 2


def test_shared_hr_name_through_aliases_places_nobody() -> None:
    people = [person(1, "Kim Lee"), person(2, "Kim Lee", "K Lee")]
    aliases = [AliasInfo("Kim Lee", 1, "hr_name")]
    r = match_people([member("kim lee", "Pod A")], people, aliases)
    assert r.members["kim lee"] == ("ambiguous", None)
    assert r.people[1][1] == r.people[2][1] == "ambiguous"


def test_ambiguous_person_placed_by_another_spelling() -> None:
    people = [person(1, "Advisor One", "Sam"), person(2, "Advisor Two", "Sam")]
    aliases = [AliasInfo("Advisor One", 1, "hr_name")]
    r = match_people([member("sam", "Pod A"), member("advisor one", "Pod B")], people, aliases)
    assert r.people[1] == ("Pod B", "alias")
    assert r.people[2] == (None, "ambiguous")


def test_no_first_name_guess() -> None:
    people = [person(1, "Ann Example", "Ann Example"), person(2, "Anna Sample")]
    aliases = [AliasInfo("Ann Example", 1, "hr_name"), AliasInfo("Anna Sample", 2, "hr_name")]
    r = match_people([member("ann", "Pod A"), member("anna s", "Pod A"), member("ann example x", "Pod A")],
                     people, aliases)  # fmt: skip
    assert {k: v for k, v in r.members.items()} == {
        "ann": ("none", None),
        "anna s": ("none", None),
        "ann example x": ("none", None),
    }
    assert r.people[1] == (None, "no_row") and r.people[2] == (None, "no_row")


def test_two_aliases_two_pods_conflict() -> None:
    people = [person(1, "Advisor One")]
    aliases = [AliasInfo("Advisor One", 1, "hr_name"), AliasInfo("A. One", 1, "pa_name")]
    r = match_people([member("advisor one", "Pod A"), member("a. one", "Pod B")], people, aliases)
    assert r.people[1] == (None, "conflict")
    assert r.counts["active_conflict"] == 1


def test_same_label_twice_is_no_conflict_and_empty_is_empty_pod() -> None:
    people = [person(1, "Advisor One", "A One"), person(2, "Advisor Two", "A Two")]
    aliases = [AliasInfo("Advisor One", 1, "hr_name")]
    r = match_people(
        [member("a one", "Pod A"), member("advisor one", "pod  a"), member("a two", None, "empty")],
        people,
        aliases,
    )
    assert r.people[1] == ("Pod A", "pa_name")
    assert r.people[2] == (None, "empty_pod")


def test_unmatched_spelling_counted() -> None:
    r = match_people(
        [member("advisor nine", "Pod A"), member("advisor ten", None, "empty")],
        [person(1, "Advisor One")],
        [],
    )
    assert r.counts["spellings_unmatched"] == 1  # only the one with a pod
    assert r.people[1] == (None, "no_row")
    assert r.counts["active_no_row"] == 1


def test_inactive_people_placed_but_not_counted() -> None:
    r = match_people([member("a one", "Pod A")], [person(1, "Advisor One", "A One", active=False)], [])
    assert r.people[1] == ("Pod A", "pa_name")
    assert r.counts["active_by_pa_name"] == 0


def test_counts_hold_no_names_or_labels() -> None:
    people = [person(1, "Advisor One", "A One"), person(2, "Advisor Two", "Sam"), person(3, "X", "Sam")]
    members, read = normalise_mapping(
        [row("a one", "Pod Secret"), row("sam", "Pod Secret"), row("zed", "Pod Zulu")]
    )
    r = match_people(members, people, [AliasInfo("Advisor One", 1, "hr_name")])
    for counts in (read, r.counts):
        assert all(isinstance(v, int) for v in counts.values())
        text = json.dumps(dict(counts)).lower()
        for word in ("advisor", "sam", "secret", "zulu", "zed", "a one"):
            assert word not in text


def test_alias_key_is_the_syncs() -> None:
    from hub_worker.sync.facts import alias_key as sync_key

    for text in ("  Advisor   One ", "ADVISOR ONE", "advisor\tone", "", None):
        assert alias_key(text) == sync_key(text)


# ------------------------------------------------------------------ the sources


def bq_source(fake: FakeBigQuery, cfg: FactsSourcesConfig | None = None) -> BigQueryFactsSource:
    runner = BigQueryRunner(fake, "US", 5_000_000_000, 100_000_000_000)
    return BigQueryFactsSource(cfg or config(), runner)


def test_bigquery_source_reads_the_mapping() -> None:
    fake = FakeBigQuery(respond=lambda sql, params: [
        {"pa_key": "advisor one", "pa_name": "Advisor One", "source_rows": 1, "pods": 1, "pod": "Pod A"},
        {"pa_key": None, "pa_name": None, "source_rows": 1, "pods": 0, "pod": None},
    ])  # fmt: skip
    source = bq_source(fake)
    assert source.pod_mapping() == [PodMapRow("advisor one", "Advisor One", "Pod A", 1, 1)]
    assert [c.kind for c in fake.calls] == ["dry", "run"]  # dry run first
    assert {t for t in fake.tables() if "." in t} == {TABLE}
    assert all(c.timeout_s is not None for c in fake.calls)
    assert source.pod_mapping_labels() == ("Pod Managers", ("Pod Managers", "Pod Misc", "Pod Exited"))
    assert source.query_stats()["per_query"]["pod_mapping"]["queries"] == 1


def test_bigquery_source_without_the_key_reads_nothing() -> None:
    plain = FactsSourcesConfig.from_dict(json.loads((EXAMPLE / SOURCES_FILE).read_text(encoding="utf-8")))
    fake = FakeBigQuery()
    source = bq_source(fake, plain)
    assert source.pod_mapping() is None
    assert fake.calls == []
    assert "pod_mapping" not in [name for name, _, _ in source.planned_queries(sample_ids=3)]


@pytest.mark.parametrize("failure", ["dry", "run", "cap"])
def test_bigquery_source_failure_is_unavailable(failure: str) -> None:
    if failure == "dry":
        fake = FakeBigQuery(fail_dry=RuntimeError("table not found: example"))
    elif failure == "run":
        fake = FakeBigQuery(fail_run=TimeoutError("slow"))
    else:
        fake = FakeBigQuery(dry_bytes=10_000_000_000)
    with pytest.raises(PodMappingUnavailable) as caught:
        bq_source(fake).pod_mapping()
    assert re.fullmatch(r"[A-Za-z]+", str(caught.value))  # a class name, nothing from the source
    assert issubclass(PodMappingUnavailable, RuntimeError)
    assert not issubclass(PodMappingUnavailable, SourceQueryError)


def test_planned_queries_include_pod_mapping_when_configured() -> None:
    planned = {name: (sql, params) for name, sql, params in bq_source(FakeBigQuery()).planned_queries(3)}
    assert planned["pod_mapping"] == (pod_mapping_sql(config()), [])


def test_memory_source_pod_mapping_failure() -> None:
    assert InMemoryFactsSource().pod_mapping() is None
    assert read_pod_mapping(InMemoryFactsSource()) is None
    assert read_pod_mapping(object()) is None  # a source without the method: off
    rows = [row("advisor one")]
    assert read_pod_mapping(InMemoryFactsSource(pod_rows=rows)) == rows
    failing = InMemoryFactsSource(pod_rows=rows, fail_on="pod_mapping")
    with pytest.raises(PodMappingUnavailable):
        failing.pod_mapping()
    assert failing.pod_reads == 1


# ------------------------------------------------------------------ --check


def test_check_line_counts_and_codes_only() -> None:
    from hub_worker.sync.pods import check_line

    assert check_line(False, None) == "pod mapping: not configured"
    assert check_line(True, None) == "pod mapping: configured, not read yet"
    detail = {"status": "held", "reason": "shrank", "last_good_at": "2026-12-09T08:32:00+00:00",
              "spellings": 402, "labels": 10, "team_source": "hr", "managers_pod": "Pod Secret",
              "no_leader_pods": ["Pod Secret"]}  # fmt: skip
    line = check_line(True, detail)
    assert line == (
        "pod mapping: configured, last ok 9 Dec 14:02 (402 names, 10 pods), status held (shrank); "
        "teams from hr"
    )
    assert "Secret" not in line
    odd = check_line(True, {"status": "boom", "last_good_at": "x", "spellings": "many", "team_source": 3})
    assert odd == (
        "pod mapping: configured, never read ok (0 names, 0 pods), status unknown; teams from unknown"
    )
