"""The analysis import on a real Postgres: reference content with an administrator connection, the
per-lead results as `hub_worker`, read back through the api as a signed-in user. Every lead, call,
quote and persona here is invented (`analysis_import_fixtures`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import psycopg
import pytest
from analysis_import_fixtures import build, write
from psycopg.types.json import Jsonb

from hub_worker.analysis_import import writer
from hub_worker.analysis_import.__main__ import main

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "db" / "tests"))

from helpers import Api, User, uid  # noqa: E402

DOMAIN = "example.test"
MISSING = ("990035", "990036")  # in the analysis, not in the database


def ids(files: dict[str, Any]) -> list[str]:
    return [c["lead_id"] for c in files["analysis_import_app_data.js"]["calls"]]


@pytest.fixture
def world(su, hub_db, worker_url, tmp_path):
    files = build()
    cfg = write(tmp_path, files)
    for lead_id in ids(files):
        if lead_id not in MISSING:
            su.execute(
                "insert into private.lead (lead_id, status_bucket, stage) values (%s, 'other', 'new')",
                [lead_id],
            )
    su.execute("update private.app_flag set value = %s where name = 'allowed_email_domain'", [Jsonb(DOMAIN)])
    leader = User("leader", f"leader.import@{DOMAIN}", uid("analysis-import/leader"), "leadership")
    su.execute("delete from private.app_user where email = %s", [leader.email])
    su.execute(
        "insert into private.leadership_allowlist (email, added_by) values (%s, 'test')"
        " on conflict do nothing",
        [leader.email],
    )
    su.execute(
        "insert into private.app_user (user_id, email) values (%s, %s)", [leader.user_id, leader.email]
    )
    su.execute("delete from private.rate_counter")
    env = {"HUB_DATABASE_URL": worker_url}

    def run(*args: str, env_extra: dict[str, str] | None = None) -> tuple[int, list[str]]:
        out: list[str] = []
        code = main(["--config", str(cfg), *args], env={**env, **(env_extra or {})}, out=out.append)
        return code, out

    yield {"files": files, "tmp": tmp_path, "run": run, "admin": hub_db[0], "leader": leader, "cfg": cfg}
    su.execute("delete from app.persona where pid in ('P91', 'P92', 'P93', 'P94')")
    su.execute("delete from app.taxonomy_label where taxonomy_version = 'example-taxonomy-1'")
    su.execute("delete from private.app_user where email = %s", [leader.email])
    su.execute("delete from private.leadership_allowlist where email = %s", [leader.email])
    su.execute("update private.app_flag set value = 'null'::jsonb where name = 'allowed_email_domain'")


def counts(su: psycopg.Connection) -> dict[str, int]:
    return {
        t: su.execute(f"select count(*) from private.{t}").fetchone()[0]
        for t in ("lead_persona", "lead_insight", "lead_item", "objection_exchange", "promise")
    }


def line(out: list[str], start: str) -> str:
    return next(x for x in out if x.strip().startswith(start))


def load_reference(w) -> None:
    code, out = w["run"]("reference", "--admin-url", w["admin"])
    assert code == 0, out


# ---------------------------------------------------------------- reference content
def test_reference_content_needs_an_administrator_and_shows_a_diff(world, su, wconn):
    code, out = world["run"]("reference", "--dry-run", "--admin-url", world["admin"])
    assert code == 0
    assert line(out, "app.persona:").startswith("app.persona: 4 added, 0 changed, 0 unchanged")
    assert su.execute("select count(*) from app.persona where pid like 'P9%'").fetchone()[0] == 0

    load_reference(world)
    row = su.execute(
        "select name, tier, portrait, mix_up_with, how_to_sell, discovery_questions"
        " from app.persona where pid = 'P91'"
    ).fetchone()
    assert row[0] == "Example Restarter" and row[3] == "P92" and row[4] == ["Invented selling note for P91."]
    assert len(row[5]) == 2
    n_labels = su.execute(
        "select count(*) from app.taxonomy_label where taxonomy_version = 'example-taxonomy-1'"
    ).fetchone()[0]
    assert n_labels == 13

    code, out = world["run"]("reference", "--admin-url", world["admin"])
    assert line(out, "app.persona:").startswith("app.persona: 0 added, 0 changed, 4 unchanged")
    assert line(out, "app.taxonomy_label:").startswith("app.taxonomy_label: 0 added, 0 changed, 13 unchanged")

    extras = world["tmp"] / "analysis_import_persona_extras.json"
    data = json.loads(extras.read_text(encoding="utf-8"))
    data["personas"]["P93"]["portrait"] = "Invented new portrait"
    extras.write_text(json.dumps(data), encoding="utf-8")
    code, out = world["run"]("reference", "--admin-url", world["admin"])
    assert line(out, "app.persona:").startswith("app.persona: 0 added, 1 changed, 3 unchanged")

    # the worker role cannot write reference content, by design
    with pytest.raises(psycopg.errors.InsufficientPrivilege), wconn.transaction():
        wconn.execute("insert into worker.persona (pid, name) values ('P95', 'x')")


# ---------------------------------------------------------------- per-lead results
def test_the_load_end_to_end_and_read_back_through_the_api(world, su):
    code, out = world["run"]("leads")
    assert code == 2 and "run `reference` first" in out[-1]  # personas must exist first
    assert counts(su)["lead_persona"] == 0
    load_reference(world)

    code, out = world["run"]("leads", "--batch-size", "10")
    assert code == 0, out
    assert line(out, "written:") == "written: 34 leads in 4 batches; skipped by reason: missing_lead 2"
    c = counts(su)
    assert c["lead_persona"] == c["lead_insight"] == 34 and c["promise"] == 0
    assert c["objection_exchange"] == 34  # one coded objection per lead
    assert not any("DIFFER" in x for x in out)
    assert "re-count from the database" in line(out, "re-count")
    assert "measures differ" in line(out, "all of the import")  # two leads were skipped
    assert line(out, "persona_stat:").startswith("persona_stat: 4 rows")
    assert (
        su.execute("select count(*) from private.lead where lead_id = any(%s)", [list(MISSING)]).fetchone()[0]
        == 0
    )

    leader = Api(su, world["leader"])
    page = leader.call("open_lead", p_lead_id="990007")
    assert page["persona"]["persona_code"] == "P91" and page["persona"]["method"] == "example_earlier_run"
    assert page["persona"]["placement"]["reason"] == "pain: pain PAIN_E01"
    ins = page["insight"]
    assert ins["card"]["situation"].startswith("Invented whole-lead paragraph 7")
    assert ins["prompt_version"] == "example-prompt-1" and ins["source_calls"] == [
        "EXC-990007-1",
        "EXC-990007-2",
    ]
    assert ins["analysed_through"].startswith("2026-09-30T18:29:59")  # 23:59:59 IST
    assert sorted(i["kind"] for i in page["items"]) == [
        "gap", "motivation", "objection", "outcome", "pain", "pain", "question",
    ]  # fmt: skip
    (x,) = page["exchanges"]
    assert x["objection_theme"] == "OBJ_E01" and x["advisor_reply_summary"].startswith("Invented summary")
    assert page["promises"] == []

    prov = leader.call("open_lead", p_lead_id="990025")
    assert (prov["persona"]["persona_code"], prov["persona"]["persona_suggested"]) == ("PROV", "P91")

    personas = leader.call("personas")
    by_pid = {p["pid"]: p for p in personas["personas"]}
    assert by_pid["P91"]["name"] == "Example Restarter"
    assert by_pid["P91"]["stats"]["stats"] == {
        "leads": 8, "enrolled": 2, "provisional": 2, "source": "earlier_run", "method": "example_earlier_run",
    }  # fmt: skip
    assert by_pid["P91"]["in_scope"] == {"placed": 8, "provisional": 2}
    groups = {g["code"]: g["leads"] for g in personas["groups"]}
    assert groups == {"PROV": 6, "NCP": 3, "LOG": 1, "NMP": 0, "INSUF": 0}  # two leads are missing

    # a second run changes nothing
    before = su.execute("select xmin::text, item_id from private.lead_item order by item_id").fetchall()
    code, out = world["run"]("leads")
    assert code == 0
    for table in ("lead_persona", "lead_insight", "lead_item", "objection_exchange"):
        assert line(out, table).split()[1] == "0", out
    assert (
        su.execute("select xmin::text, item_id from private.lead_item order by item_id").fetchall() == before
    )
    assert line(out, "persona_stat:").startswith("persona_stat: 0 rows")


def test_rows_naming_a_call_that_is_not_stored_are_written_and_counted(world, su):
    """Items and exchanges name the calls the earlier analysis read; a call with no row in
    private.call (made before the facts window, or a dial the facts sync did not keep) never
    stops the import: the rows are written with the call time they carry, counted, and the
    reconciliation is the same as with every call stored."""
    load_reference(world)

    def not_stored(table: str) -> int:
        return su.execute(
            f"select count(*) from private.{table} t where t.call_id is not null"
            " and not exists (select 1 from private.call c where c.call_id = t.call_id)"
        ).fetchone()[0]

    code, out = world["run"]("leads")
    assert code == 0, out
    items, exchanges = not_stored("lead_item"), not_stored("objection_exchange")
    assert items > 0 and exchanges == 34  # no call is stored in this world
    assert line(out, "rows naming a call").endswith(f"{items} items, {exchanges} exchanges")
    verdict = line(out, "all of the import")

    # the facts sync stores the two calls of one lead: those rows are no longer counted
    for n, at in ((1, "2026-09-01T05:00:00Z"), (2, "2026-09-10T05:00:00Z")):
        su.execute(
            "insert into private.call (call_id, lead_id, started_at, duration_ms, connected)"
            " values (%s, '990007', %s, 600000, true)",
            [f"EXC-990007-{n}", at],
        )
    su.execute(
        "update private.call c set call_no = r.n"
        " from (select call_id, row_number() over (order by started_at) n from private.call"
        " where lead_id = '990007') r where c.call_id = r.call_id"
    )
    code, out = world["run"]("leads")
    assert code == 0, out
    lead_items = su.execute("select count(*) from private.lead_item where lead_id = '990007'").fetchone()[0]
    assert line(out, "rows naming a call").endswith(f"{items - lead_items} items, {exchanges - 1} exchanges")
    assert line(out, "all of the import") == verdict  # the reconciliation does not depend on calls
    (x,) = Api(su, world["leader"]).call("open_lead", p_lead_id="990007")["exchanges"]
    assert x["call_no"] in (1, 2)  # now shown with its number


def test_a_dry_run_with_the_database_counts_and_writes_nothing(world, su):
    load_reference(world)
    code, out = world["run"]("leads", "--dry-run")
    assert code == 0
    assert line(out, "dry run: 34 leads would be written") == (
        "dry run: 34 leads would be written; skipped by reason: missing_lead 2"
    )
    assert counts(su)["lead_item"] == 0


def test_a_reconciliation_difference_writes_nothing(world, su):
    load_reference(world)
    expected = world["tmp"] / "analysis_import_expected.json"
    data = json.loads(expected.read_text(encoding="utf-8"))
    data["personas"]["P92"]["enrolled"] = 2
    expected.write_text(json.dumps(data), encoding="utf-8")
    code, out = world["run"]("leads")
    assert code == 1 and out[-1].endswith("P92 enrolled")
    assert counts(su) == {k: 0 for k in counts(su)}


def test_a_newer_live_result_is_never_overwritten(world, su):
    load_reference(world)
    # a lead the live pipeline analysed before the import ran
    su.execute(
        "insert into private.lead_insight (lead_id, card, model, prompt_version, analysed_at)"
        " values ('990003', '{\"summary\": \"live\"}', 'live-model', 'v6', now())"
    )
    code, out = world["run"]("leads")
    assert code == 0
    assert "newer_live_result 1" in line(out, "written:")
    assert su.execute("select card from private.lead_insight where lead_id = '990003'").fetchone()[0] == {
        "summary": "live"
    }
    assert su.execute("select count(*) from private.lead_item where lead_id = '990003'").fetchone()[0] == 0

    # the live pipeline then reads a call of a loaded lead: it writes a live item and a new card
    su.execute(
        "update private.lead_insight set model = 'live-model', prompt_version = 'v6', card = '{}'"
        " where lead_id = '990004'"
    )
    su.execute(
        "insert into private.lead_item (item_id, lead_id, call_id, kind, quote, method)"
        " values ('LIVE-C1:pain:abc', '990004', 'LIVE-C1', 'pain', 'live quote', 'v6_call_low_luna')"
    )
    snapshot = su.execute("select item_id, quote from private.lead_item where lead_id = '990004'").fetchall()
    files = world["files"]
    profile = files["analysis_import_lead_profiles.json"]["990004"]
    profile["items"]["pain_points"][0]["quote"] = "Changed invented words."
    write(world["tmp"], files)
    code, out = world["run"]("leads")
    assert code == 0 and "newer_live_result 2" in line(out, "written:")
    assert (
        su.execute("select item_id, quote from private.lead_item where lead_id = '990004'").fetchall()
        == snapshot
    )
    assert su.execute("select card from private.lead_insight where lead_id = '990004'").fetchone()[0] == {}


def test_a_failed_batch_rolls_back_alone_and_a_rerun_resumes(world, su, monkeypatch):
    load_reference(world)
    real = writer.write_batch
    calls = {"n": 0}

    def flaky(conn, batch, stamp, report):
        calls["n"] += 1
        if calls["n"] == 2:
            with conn.transaction():
                conn.execute("insert into worker.lead_item (item_id) values (null)")  # fails: not null
        return real(conn, batch, stamp, report)

    monkeypatch.setattr(writer, "write_batch", flaky)
    code, out = world["run"]("leads", "--batch-size", "10")
    assert code == 3 and "batch 2 failed and was rolled back" in out[-1]
    assert "990001" not in out[-1]
    assert counts(su)["lead_persona"] == 10  # the first batch stays

    monkeypatch.setattr(writer, "write_batch", real)
    code, out = world["run"]("leads", "--batch-size", "10")
    assert code == 0
    assert line(out, "lead_persona").split()[1] == "24"  # the ten committed leads are unchanged
    assert counts(su)["lead_persona"] == 34


def test_rows_the_input_no_longer_holds_are_removed(world, su):
    load_reference(world)
    assert world["run"]("leads")[0] == 0
    files = world["files"]
    files["analysis_import_lead_profiles.json"]["990001"]["items"]["objections"] = []
    write(world["tmp"], files)
    code, out = world["run"]("leads")
    assert code == 0
    assert line(out, "lead_item").split()[-6] == "1"  # one of the import's own items removed
    assert line(out, "objection_exchange").split()[-6] == "1"
    left = "select count(*) from private.objection_exchange where lead_id = '990001'"
    assert su.execute(left).fetchone()[0] == 0


def test_a_limited_trial_writes_some_leads_and_no_statistics(world, su):
    load_reference(world)
    code, out = world["run"]("leads", "--limit", "5")
    assert code == 0
    assert counts(su)["lead_persona"] == 5
    assert line(out, "persona_stat:") == "persona_stat: not written on a --limit run"
    assert su.execute("select count(*) from app.persona_stat where pid like 'P9%'").fetchone()[0] == 0
