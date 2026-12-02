"""The analysis import without a database: configuration, reading through the allowlists, mapping
of each input shape to rows, the privacy drops, the reconciliation and the reference content. All
data is the invented miniature of `analysis_import_fixtures`."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from analysis_import_fixtures import EXAMPLE, build, render, write

from hub_worker.analysis_import import reconcile
from hub_worker.analysis_import.__main__ import main
from hub_worker.analysis_import.config import ImportConfigError, load_config, load_expected
from hub_worker.analysis_import.inputs import InputError, read_analysis
from hub_worker.analysis_import.mapping import Mapper
from hub_worker.analysis_import.privacy import text_problem
from hub_worker.analysis_import.reference import (
    ReferenceError,
    _diff,
    build_labels,
    build_personas,
    read_reference,
)

IST = timezone(timedelta(hours=5, minutes=30))


def _setup(tmp_path: Path, mutate=None):
    files = build()
    if mutate is not None:
        mutate(files)
    cfg = load_config(write(tmp_path, files))
    data = read_analysis(cfg.app_data, cfg.lead_profiles)
    return cfg, data, Mapper(cfg, data.persona_labels)


def _profile(files, lead_id: str) -> dict:
    return files["analysis_import_lead_profiles.json"][lead_id]


def _call(files, lead_id: str) -> dict:
    return next(c for c in files["analysis_import_app_data.js"]["calls"] if c["lead_id"] == lead_id)


# ---------------------------------------------------------------- the example files
def test_the_committed_example_is_the_generator_s_output():
    for name, value in build().items():
        assert (EXAMPLE / name).read_text(encoding="utf-8") == render(name, value), name


def test_the_example_reconciles(tmp_path):
    out: list[str] = []
    assert main(["--config", str(write(tmp_path)), "leads", "--dry-run"], env={}, out=out.append) == 0
    assert any(line.startswith("mapped: 36 of 36 leads") for line in out)
    assert not any("DIFFER" in line for line in out)


# ---------------------------------------------------------------- configuration
def test_config_reads_relative_paths_and_the_stamp(tmp_path):
    cfg = load_config(write(tmp_path))
    assert cfg.app_data == (tmp_path / "analysis_import_app_data.js").resolve()
    assert cfg.stamp.method == "example_earlier_run"
    assert cfg.stamp.as_of_at == datetime(2026, 9, 30, 23, 59, 59, tzinfo=IST)
    assert cfg.group_labels["Logistics only"] == "LOG"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda c: c.update(format="other/1"), "format"),
        (lambda c: c["stamp"].update(method="Not A Method"), "method"),
        (lambda c: c["stamp"].update(as_of="30 Sep"), "as_of"),
        (lambda c: c["stamp"].update(model="x" * 101), "model"),
        (lambda c: c.update(call_time_utc_offset="IST"), "call_time_utc_offset"),
        (lambda c: c["group_labels"].update({"Other": "XYZ"}), "group_labels"),
        (lambda c: c["inputs"].pop("app_data"), "inputs.app_data"),
    ],
)
def test_a_bad_config_is_refused_naming_the_key(tmp_path, change, message):
    files = build()
    change(files["analysis_import.json"])
    with pytest.raises(ImportConfigError, match=message):
        load_config(write(tmp_path, files))


def test_a_bad_expected_file_is_refused(tmp_path):
    files = build()
    files["analysis_import_expected.json"]["groups"].pop("LOG")
    cfg = load_config(write(tmp_path, files))
    with pytest.raises(ImportConfigError, match="groups"):
        load_expected(cfg.expected)


def test_the_app_data_must_be_the_assignment_script(tmp_path):
    cfg = load_config(write(tmp_path))
    cfg.app_data.write_text("var x = 1;", encoding="utf-8")
    with pytest.raises(InputError, match=r"window\.APP_DATA"):
        read_analysis(cfg.app_data, cfg.lead_profiles)


# ---------------------------------------------------------------- mapping of each shape
def test_a_lead_maps_to_the_live_row_shapes(tmp_path):
    files = build()
    cfg, data, mapper = _setup(tmp_path)
    lead = next(x for x in data.leads if x.lead_id == "990007")  # P91, two calls
    rows = mapper.map_lead(lead)
    assert rows is not None
    p = rows.persona
    assert (p.persona_code, p.persona_suggested, p.method, p.rules_version) == (
        "P91",
        None,
        "example_earlier_run",
        "example-rules-1",
    )
    assert p.placement["how"] == "pain"
    assert p.placement["anchor"] == {"kind": "pain", "category": "PAIN_E01", "call_id": "EXC-990007-1"}
    assert p.placement["reason"] == "pain: pain PAIN_E01"
    assert p.placement["earlier_run"] == {"as_of": "2026-09-30", "enrolled": False, "prior_customer": False}
    assert p.qualified_at == datetime(2026, 8, 10, 12, 15, tzinfo=IST)  # the first call over 5 minutes

    kinds = sorted(i.kind for i in rows.items)
    assert kinds == ["gap", "motivation", "objection", "outcome", "pain", "pain", "question"]
    pain = next(i for i in rows.items if i.item_id == "PAIN-990007-1")
    assert pain.call_id == "EXC-990007-1" and pain.call_started_at == datetime(2026, 8, 9, 11, 15, tzinfo=IST)
    assert (pain.category, pain.method, pain.is_primary, pain.source) == (
        "PAIN_E01",
        "example_earlier_run",
        False,
        "stated",
    )
    assert pain.detail == {"tag": "agreed"}
    confirmed = next(i for i in rows.items if i.item_id == "PAIN-990007-2")
    assert confirmed.source == "confirmed_summary"
    assert confirmed.quote == "Invented advisor summary of the problem."
    assert confirmed.detail == {
        "lead_quote": "Yes, that is right.",
        "speaker": "advisor",
        "recovered": True,
        "tag": "agreed",
    }
    gap = next(i for i in rows.items if i.kind == "gap")
    assert gap.detail["gap_source"] == "self_stated"
    outcome = next(i for i in rows.items if i.kind == "outcome")
    assert outcome.minute is None
    question = next(i for i in rows.items if i.kind == "question")
    assert (question.item_id, question.category, question.detail) == (
        "QST-990007-1",
        None,
        {"answered": False},
    )

    (x,) = rows.exchanges
    assert (x.exchange_id, x.objection_theme, x.persona_code, x.outcome) == (
        "OBJ-990007-1",
        "OBJ_E01",
        "P91",
        "unanswered",
    )
    assert x.advisor_reply_summary == "Invented summary of the advisor's reply."
    assert (x.advisor_turn, x.approach_code, x.before_sale, x.lead_enrolled) == (None, None, True, False)

    i = rows.insight
    assert (i.model, i.prompt_version, i.taxonomy_version) == (
        "example-model@example-run",
        "example-prompt-1",
        "example-taxonomy-1",
    )
    assert i.source_calls == ("EXC-990007-1", "EXC-990007-2")
    assert i.analysed_at == i.analysed_through == cfg.stamp.as_of_at
    card = i.card
    assert set(card) == {
        "summary",
        "situation",
        "pains",
        "motivations",
        "gaps",
        "outcomes",
        "objections",
        "questions",
        "call_summaries",
        "pay_quotes",
    }
    assert card["situation"] == _profile(files, "990007")["summary"]
    assert card["summary"].startswith("Invented call 2:")
    assert len(card["call_summaries"]) == 2 and card["pay_quotes"] == [] and "story" not in card
    assert [e["item_id"] for e in card["pains"]] == ["PAIN-990007-1"]  # the advisor's summary stays out
    assert i.placement == {
        "persona_code": "P91",
        "persona_suggested": None,
        "how": "pain",
        "anchor": p.placement["anchor"],
        "reason": "pain: pain PAIN_E01",
    }


def test_group_leads_and_the_provisional_suggestion(tmp_path):
    _, data, mapper = _setup(tmp_path)
    by_code = {}
    for lead in data.leads:
        rows = mapper.map_lead(lead)
        by_code.setdefault(rows.persona.persona_code, []).append(rows)
    prov = by_code["PROV"]
    assert sorted(r.persona.persona_suggested for r in prov) == ["P91", "P91", "P92", "P93", "P93", "P93"]
    assert all(
        r.persona.placement["anchor"] is None and r.persona.placement["how"] == "tiebreak" for r in prov
    )
    assert all(x.persona_code == "PROV" for r in prov for x in r.exchanges)
    (nmp,) = by_code["NMP"]
    assert nmp.persona.persona_suggested is None
    assert nmp.persona.placement["anchor"]["category"] == "PAIN_E09"
    assert all(r.persona.persona_suggested is None for code in ("NCP", "LOG") for r in by_code[code])


def test_an_enrolled_lead_s_exchanges_after_the_sale_are_marked(tmp_path):
    def mutate(files):
        _call(files, "990001")["sale_date"] = "2026-08-02"  # its objection was raised on 2026-08-04

    _, data, mapper = _setup(tmp_path, mutate)
    rows = mapper.map_lead(next(x for x in data.leads if x.lead_id == "990001"))
    assert [(x.before_sale, x.lead_enrolled) for x in rows.exchanges] == [(False, True)]


# ---------------------------------------------------------------- the allowlist
def test_only_allowlisted_fields_reach_the_rows(tmp_path):
    secret = "Invented Person Name"

    def mutate(files):
        for c in files["analysis_import_app_data.js"]["calls"]:
            c.update(name=secret, email="someone@example.test", phone="+91 98765 43210", city=secret)
        for p in files["analysis_import_lead_profiles.json"].values():
            p.update(name=secret, situation={"city": secret, "current_role": secret}, moves=[secret])
            p["timeline"][0]["transcript"] = secret
            p["items"]["pain_points"][0]["lead_name"] = secret
            p["questions"][0]["asked_by"] = secret

    _, data, mapper = _setup(tmp_path, mutate)
    for lead in data.leads:
        assert secret not in json.dumps(lead.fields) and secret not in json.dumps(lead.profile)
        rows = mapper.map_lead(lead)
        everything = json.dumps(
            [
                rows.persona.columns(),
                rows.insight.columns(),
                [i.columns() for i in rows.items],
                [x.columns() for x in rows.exchanges],
            ],
            default=str,
        )
        assert secret not in everything and "example.test" not in everything and "98765" not in everything


# ---------------------------------------------------------------- privacy drops
@pytest.mark.parametrize(
    ("value", "field", "reason"),
    [
        ("", "quote", "empty"),
        (None, "what", "empty"),
        (12, "what", "not_text"),
        ("x" * 201, "what", "too_long"),
        ("x" * 601, "quote", "too_long"),
        ("call me on 9876543210", "quote", "personal_data"),
        ("mail me at someone@example.test", "quote", "personal_data"),
        ("nine eight seven six five four three two", "quote", "personal_data"),
        ("line one\nline two", "quote", "unsafe_text"),
        ("see {{TRANSCRIPT}}", "quote", "unsafe_text"),
        ("=== CALL 2 ===", "what", "unsafe_text"),
    ],
)
def test_text_problems(value, field, reason):
    assert text_problem(value, field) == reason


def test_text_that_passes():
    assert text_problem("I want a better role, maybe 20 lakh a year.", "quote") is None
    assert text_problem(None, "reply", required=False) is None


def test_failing_rows_are_dropped_and_counted_by_reason(tmp_path):
    def mutate(files):
        p = _profile(files, "990002")
        p["items"]["pain_points"][0]["quote"] = "Call me on 9876543210 please."
        p["items"]["motivations"][0]["what"] = "w" * 250
        p["items"]["objections"][0]["response"] = "Advisor said write to someone@example.test"
        p["items"]["skill_gaps"][0]["call_no"] = 9
        p["items"]["target_outcomes"][0]["minute"] = 900
        p["questions"][0]["quote"] = ""
        p["timeline"][0]["summary"] = "Summary with {{TEMPLATE}}"
        _call(files, "990002")["summary"] = "s" * 700
        _profile(files, "990003")["items"]["pain_points"][0]["id"] = "OBJ-990002-1"  # the same id twice
        _profile(files, "990004")["items"]["pain_points"][0]["cat"] = "Pay"

    _, data, mapper = _setup(tmp_path, mutate)
    rows = {lead.lead_id: mapper.map_lead(lead) for lead in data.leads}
    two = rows["990002"]
    assert {i.kind for i in two.items} == {"objection", "outcome"}
    assert two.exchanges == ()
    assert two.insight.card["situation"] is None
    assert len(two.insight.card["call_summaries"]) == len(two.insight.columns()["source_calls"]) - 1
    assert next(i for i in two.items if i.kind == "outcome").minute is None
    assert not any(i.item_id == "OBJ-990002-1" for i in rows["990003"].items)
    assert next(i for i in rows["990004"].items if i.item_id == "PAIN-990004-1").category is None
    d = mapper.drops.counts
    assert d["quote:personal_data"] == 1
    assert d["what:too_long"] == 1
    assert d["reply:personal_data"] == 1
    assert d["item:no_call"] == 1
    assert d["minute:out_of_range"] == 1
    assert d["quote:empty"] == 1
    assert d["call_summary:unsafe_text"] == 1
    assert d["situation:too_long"] == 1
    assert d["item:duplicate_item_id"] == 1
    assert d["item:category_not_a_code"] == 1


def test_a_lead_that_cannot_be_loaded_is_counted(tmp_path):
    def mutate(files):
        files["analysis_import_lead_profiles.json"].pop("990005")
        _profile(files, "990006")["timeline"] = []
        _call(files, "990008")["lead_id"] = "bad id!"

    _, data, mapper = _setup(tmp_path, mutate)
    assert [mapper.map_lead(x) for x in data.leads].count(None) == 3
    assert mapper.drops.counts["lead:no_profile"] == 1
    assert mapper.drops.counts["lead:no_calls"] == 1
    assert mapper.drops.counts["lead:bad_lead_id"] == 1
    assert data.profiles_without_lead == 1


# ---------------------------------------------------------------- reconciliation
def _reconcile(files) -> tuple[int, list[str]]:
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        out: list[str] = []
        code = main(["--config", str(write(Path(d), files)), "leads", "--dry-run"], env={}, out=out.append)
    return code, out


def test_reconciliation_passes_on_the_example():
    code, out = _reconcile(build())
    assert code == 0 and sum("match" in line for line in out) == 19


@pytest.mark.parametrize(
    ("mutate", "measure"),
    [
        (lambda f: f["analysis_import_expected.json"].update(leads=35), "leads"),
        (lambda f: f["analysis_import_expected.json"].update(enrolled=6), "enrolled"),
        (lambda f: f["analysis_import_expected.json"]["groups"].update(NCP=4), "group NCP"),
        (lambda f: f["analysis_import_expected.json"]["personas"]["P92"].update(leads=8), "P92 leads"),
        (lambda f: f["analysis_import_expected.json"]["personas"]["P91"].update(enrolled=1), "P91 enrolled"),
        (
            lambda f: f["analysis_import_expected.json"]["personas"]["P93"].update(provisional=2),
            "P93 provisional",
        ),
        (lambda f: f["analysis_import_expected.json"]["personas"].pop("P94"), "P94 leads"),
        (lambda f: _call(f, "990001").update(persona="A label nobody knows"), "unknown labels"),
        (lambda f: _call(f, "990001").update(enrolled=True, persona="Example Climber"), "P91 leads"),
    ],
)
def test_any_difference_stops_the_load_naming_the_measure(mutate, measure):
    files = build()
    mutate(files)
    code, out = _reconcile(files)
    assert code == 1
    failed = next(line for line in out if line.startswith("RECONCILIATION FAILED"))
    assert measure in failed.split(": ", 1)[1].split(", ")
    assert "nothing written" in failed
    assert not any(line.startswith("mapped:") for line in out)  # stopped before mapping
    assert not any("99000" in line for line in out)  # never a lead id


def test_measures_and_compare():
    from hub_worker.analysis_import.mapping import Placed

    m = reconcile.measures(
        [Placed("P01", None, True), Placed("PROV", "P01", False), Placed(None, None, False)]
    )
    assert m == {
        "leads": 3,
        "enrolled": 1,
        "P01 leads": 1,
        "P01 enrolled": 1,
        "group PROV": 1,
        "P01 provisional": 1,
        "unknown labels": 1,
    }
    lines = reconcile.compare({"leads": 3}, m)
    assert next(x.measure for x in reconcile.differences(lines)) == "enrolled"


# ---------------------------------------------------------------- reference content
def test_reference_content_from_definitions_and_extras(tmp_path):
    cfg = load_config(write(tmp_path))
    ref = read_reference(cfg.persona_definitions, cfg.persona_extras, cfg.taxonomy)
    assert [p["pid"] for p in ref.personas] == ["P91", "P92", "P93", "P94"]
    p91 = ref.personas[0]
    assert p91["name"] == "Example Restarter"  # the extras' name wins
    assert p91["rule"] == "Invented plain-words rule for P91."
    assert p91["how_to_sell"] == ["Invented selling note for P91."]
    assert p91["discovery_questions"] == ["Invented question one for P91?", "Invented question two for P91?"]
    assert (p91["tier"], p91["mix_up_with"]) == ("Pain-led", "P92")
    assert set(p91) == {
        "pid",
        "name",
        "one_liner",
        "rule",
        "discovery_questions",
        "how_to_sell",
        "tier",
        "portrait",
        "confirm_by_asking",
        "mix_up_with",
        "mix_up_note",
    }
    kinds = {r["code"]: r["kind"] for r in ref.labels}
    assert kinds["PAIN_E01"] == "pain" and kinds["GAP_E01"] == "gap" and kinds["OUT_E01"] == "outcome"
    assert {r["taxonomy_version"] for r in ref.labels} == {"example-taxonomy-1"}


def test_reference_without_extras_uses_the_definitions():
    files = build()
    ref = build_personas(files["analysis_import_persona_definitions.json"], None)
    assert ref[0]["name"] == "The Example Restarter" and ref[0]["rule"] == "Invented rule text for P91."
    assert ref[0]["tier"] is None and ref[0]["mix_up_with"] is None


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d, x: d["personas"][0].update(id="X1"), "unique id"),
        (lambda d, x: d["personas"][0].update(one_liner="Call 9876543210"), "P91 one_liner"),
        (lambda d, x: x["personas"]["P91"].update(portrait="p" * 301), "P91 portrait"),
        (lambda d, x: x["personas"]["P91"].update(phone="1"), "only"),
        (lambda d, x: x["personas"]["P91"].update(mix_up_with="P99"), "mix_up_with"),
        (lambda d, x: x["personas"].update(P95={"name": "x"}), "do not hold"),
        (lambda d, x: x.update(format="nope"), "format"),
    ],
)
def test_bad_reference_content_is_refused(mutate, message):
    files = build()
    d, x = (
        files["analysis_import_persona_definitions.json"],
        copy.deepcopy(files["analysis_import_persona_extras.json"]),
    )
    mutate(d, x)
    with pytest.raises(ReferenceError, match=message):
        build_personas(d, x)


def test_bad_taxonomy_is_refused():
    t = json.loads((EXAMPLE / "taxonomy.json").read_text(encoding="utf-8"))
    t["dimensions"]["pain_points"]["categories"][0]["definition"] = "mail a@b.co"
    with pytest.raises(ReferenceError, match="PAIN_E01 definition"):
        build_labels(t)


def test_reference_diff_counts():
    wanted = [{"code": "A1", "v": 1}, {"code": "A2", "v": 2}, {"code": "A3", "v": 3}]
    have = {"A1": ("A1", 1), "A2": ("A2", 9), "B9": ("B9", 0)}
    d = _diff(wanted, have, ("code", "v"))
    assert (d.added, d.changed, d.unchanged, d.database_only) == (1, 1, 1, 1)


def test_reference_needs_an_admin_connection(tmp_path):
    out: list[str] = []
    assert main(["--config", str(write(tmp_path)), "reference", "--dry-run"], env={}, out=out.append) == 2
    assert "administrator connection" in out[-1]


def test_leads_without_a_database_url_writes_nothing(tmp_path):
    out: list[str] = []
    assert main(["--config", str(write(tmp_path)), "leads"], env={}, out=out.append) == 2
    assert out[-1] == "leads: HUB_DATABASE_URL must be set"


def test_a_missing_config_is_exit_2(tmp_path):
    out: list[str] = []
    assert main(["leads", "--dry-run"], env={"HUB_PRIVATE_DIR": str(tmp_path)}, out=out.append) == 2
    assert "not found" in out[-1]
