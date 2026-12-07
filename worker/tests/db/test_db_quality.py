"""The quality gate and the weekly audit against a real Postgres as role hub_worker, with the stub
model runner and in-memory transcripts: the in-memory replay equals what the database gives back,
the gate's commands write nothing to the database (every table compared before and after),
resume, the limits, a usage limit, the report and sheets, the masking sample; the weekly audit
picks, stores codes only, warns, pauses on a limit and is pruned. Every id, code and text is
invented (personas P91 to P94)."""

from __future__ import annotations

import json
import shutil
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from analysis_world import ORDER, setup_lead, transcript_source
from pipeline_fixtures import STARTS, TRANSCRIPTS, StubRunner, make_deps
from psycopg.types.json import Jsonb

from hub_worker.analysis.pipeline import analyse_batch
from hub_worker.analysis.types import CallToAnalyse
from hub_worker.config import load_settings
from hub_worker.db import load_db_settings, results, transaction
from hub_worker.health import conditions
from hub_worker.model_limit import LimitReading, LimitWindow
from hub_worker.model_runner import RunStatus
from hub_worker.quality import __main__ as cli
from hub_worker.quality.folder import RunFolder, read_json, read_jsonl
from hub_worker.quality.replay import LeadReplay
from hub_worker.quality.run import STOP_WINDOW, RunLimits, run_arm
from hub_worker.quality.settings import NightWindow
from hub_worker.quality.shadow import RecordingMasker
from hub_worker.service import Service, Sources
from hub_worker.sources import InMemoryTranscriptSource, TranscriptRow
from hub_worker.sources.bq_runner import DayAccountUnavailable, TotalBytesCapExceeded
from hub_worker.workdays import IST

METHOD = "example_earlier_run"  # the method stamp of worker/private.example/analysis_import.json
EMAIL = "lead.invented@example.test"
# lead -> stored code; Q7 is removed (never a candidate), Q8 has no loaded call
STORED = {
    "Q1": "P93",
    "Q2": "P92",
    "Q3": "P93",
    "Q4": "P91",
    "Q5": "PROV",
    "Q6": "NCP",
    "Q7": "P93",
    "Q8": "P94",
}


@pytest.fixture
def private_dir(tmp_path: Path, example_dir: Path) -> Path:
    """A copy of the invented private content, so run folders never land in the repository."""
    target = tmp_path / "private"
    shutil.copytree(example_dir, target)
    return target


def env_for(private_dir: Path, worker_url: str, **extra: str) -> dict[str, str]:
    return {
        "HUB_PRIVATE_DIR": str(private_dir),
        "HUB_DATABASE_URL": worker_url,
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_ITEM_METHOD": "v6_call_low_test",
        **extra,
    }


def baseline_world(su: psycopg.Connection) -> InMemoryTranscriptSource:
    """Eight baseline leads of four calls each, stored as the import stores the earlier read."""
    source = InMemoryTranscriptSource()
    texts = dict(TRANSCRIPTS)
    texts["callB"] = texts["callB"].replace("A friend of mine", f"Write to {EMAIL}. A friend of mine")
    for lead, code in STORED.items():
        prefix = f"{lead}-"
        calls = setup_lead(su, lead_id=lead, prefix=prefix, jobs=False)
        for name in ORDER:
            cid = prefix + name
            source.add(
                TranscriptRow(cid, f"t-{cid}", lead, "completed", STARTS[name], STARTS[name]), texts[name]
            )
        if lead == "Q2":  # never seen by the poller: its keys come from the source's detect
            su.execute("delete from private.transcript_seen where hubspot_id = 'Q2'")
        source_calls = calls if lead != "Q8" else [f"Q8-gone-{i}" for i in range(2)]
        placement = {
            "source": "earlier_run",
            "how": "pain",
            "anchor": {"kind": "pain", "category": "PAIN_E03"},
        }
        su.execute(
            "insert into private.lead_persona (lead_id, persona_code, persona_suggested, placement, method)"
            " values (%s, %s, %s, %s, %s)",
            [lead, code, "P91" if code == "PROV" else None, Jsonb(placement), METHOD],
        )
        su.execute(
            "insert into private.lead_insight (lead_id, card, source_calls, model, prompt_version)"
            " values (%s, '{}', %s, 'example-model@example-run', 'example-prompt-1')",
            [lead, source_calls],
        )
        for cid, cat, outcome in ((calls[0], "OBJ_E01", "neutral"), (calls[1], "OBJ_E02", "pushback")):
            su.execute(
                "insert into private.lead_item (item_id, lead_id, call_id, call_started_at, kind, category,"
                " quote, minute, method, what, detail)"
                " values (%s, %s, %s, now(), 'objection', %s, 'invented', 2.0, %s, 'invented', %s)",
                [f"B-{cid}-{cat}", lead, cid, cat, METHOD, Jsonb({"outcome": outcome})],
            )
    su.execute("update private.lead set removed_at = now() where lead_id = 'Q7'")
    return source


def snapshot(su: psycopg.Connection) -> dict[str, tuple[int, str]]:
    """Every table of schemas private and app: row count and a digest of every row."""
    tables = su.execute(
        "select n.nspname || '.' || c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace"
        " where n.nspname in ('private', 'app') and c.relkind = 'r' order by 1"
    ).fetchall()
    out = {}
    for (table,) in tables:
        out[table] = su.execute(
            f"select count(*), coalesce(md5(string_agg(t::text, '|' order by t::text)), '') from {table} t"
        ).fetchone()
    return out


class Model:
    """One stub runner shared by every run of a test, counting model runs."""

    def __init__(self, **kw: Any) -> None:
        self.runner = StubRunner(**kw)

    def factory(self, settings: Any) -> StubRunner:
        return self.runner


def gate(
    argv: list[str], env: dict[str, str], source: Any, model: Model | None = None
) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = cli.main(
        argv, env, lines.append, sources=lambda e: source, runner_factory=(model or Model()).factory
    )
    return code, lines


# ------------------------------------------------------------------ the replay equals the database
def test_replay_state_equals_what_the_database_gives_back(su, wconn, example_dir):
    calls = setup_lead(su, lead_id="R1", prefix="R1-", jobs=False)
    facts = results.load_lead_state(wconn, "R1")
    replay = LeadReplay(
        "R1",
        call_starts={c: STARTS[n] for c, n in zip(calls, ORDER, strict=True)},
        laid_off=facts.laid_off,
        qualified_at=facts.qualified_at,
        sale_date=facts.sale_date,
    )
    runner = StubRunner()
    for cid, name in zip(calls, ORDER, strict=True):
        call = CallToAnalyse(cid, f"t-{cid}", STARTS[name], TRANSCRIPTS[name], 600_000, ORDER.index(name) + 1)
        ws = analyse_batch([call], replay.state(), make_deps(example_dir, runner)).write_set
        with transaction(wconn):
            results._write(wconn, ws, {})
        replay.apply(ws)
        assert replay.state() == results.load_lead_state(wconn, "R1"), cid
    assert replay.state().persona_code == "P93" and replay.state().open_promises == ()


# ------------------------------------------------------------------ the gate end to end
def test_gate_commands_write_nothing_to_the_database_and_resume(su, worker_url, private_dir):
    source = baseline_world(su)
    env = env_for(private_dir, worker_url)
    before = snapshot(su)

    code, out = gate(
        [
            "sample",
            "--run",
            "g1",
            "--persona-quota",
            "2",
            "--arm-b-quota",
            "1",
            "--group-total",
            "2",
            "--batch-calls",
            "6",
            "--groups",
            "PROV,NCP,LOG,NMP",
            "--personas",
            "P91,P92,P93,P94",
        ],
        env,
        source,
    )
    assert code == 0, out
    folder = RunFolder(private_dir, "g1")
    sample = folder.sample()
    a = [e["lead_id"] for e in sample["arms"]["A"]]
    assert sorted(a) == ["Q1", "Q2", "Q3", "Q4", "Q5", "Q6"]  # Q7 removed, Q8 without a loaded call
    assert sample["baseline_leads"] == 7 and sample["baseline_leads_without_loaded_calls"] == 1
    assert {s["stratum"]: s["picked_a"] for s in sample["strata"]}["P94"] == 0
    assert any("SHORT" in line for line in out)
    baseline = folder.baseline()["leads"]
    assert baseline["Q1"]["code"] == "P93" and len(baseline["Q1"]["items"]) == 2
    assert "quote" not in json.dumps(baseline)
    # a second sample of the same run is refused
    assert gate(["sample", "--run", "g1"], env, source)[0] == 2

    model = Model()
    code, out = gate(["run", "--run", "g1", "--arm", "A", "--any-time", "--limit", "2"], env, source, model)
    assert code == 0 and "lead_limit" in out[0], out
    assert len(folder.done("A")) == 2 and len(model.runner.prompts) == 8
    code, out = gate(["run", "--run", "g1", "--arm", "A", "--any-time"], env, source, model)
    assert code == 0 and "stopped (done)" in out[0] and "4 leads read this run, 2 done before" in out[0], out
    assert folder.done("A") == set(a) and len(model.runner.prompts) == 24  # nothing read twice
    code, out = gate(["run", "--run", "g1", "--arm", "A", "--any-time"], env, source, model)
    assert "0 leads read this run, 6 done before" in out[0] and len(model.runner.prompts) == 24
    runs = read_jsonl(folder.runs_path("A"))
    assert [r["stop"] for r in runs] == ["lead_limit", "done", "done"]
    assert runs[0]["tokens"]["input_tokens"] == 8000 and runs[0]["calls_read"] == 8

    q2 = read_json(folder.lead_path("A", "Q2"))  # keys found through detect
    assert [c["outcome"] for c in q2["calls"]] == ["ready"] * 4
    keys = read_json(folder.keys_path)["keys"]
    assert keys["Q2-callA"]["transcript_id"] == "t-Q2-callA"
    q1 = read_json(folder.lead_path("A", "Q1"))
    assert q1["final"]["persona_code"] == "P93" and q1["effort"] == "low"
    raw = (folder.root / "arm_A" / "leads" / "Q1.json").read_text(encoding="utf-8")
    assert EMAIL not in raw and "[EMAIL]" in raw

    assert gate(["run", "--run", "g1", "--arm", "B", "--any-time"], env, source, model)[0] == 0
    assert read_json(folder.lead_path("B", next(iter(folder.done("B")))))["effort"] == "high"
    batch_model = Model()
    assert gate(["run", "--run", "g1", "--arm", "batch", "--any-time"], env, source, batch_model)[0] == 0
    batch_leads = folder.done("batch")
    assert batch_leads and len(batch_model.runner.prompts) == 2 * len(batch_leads)  # 3 + 1 calls per lead

    # nothing in the database changed: not the lead tables, the queue, the flags or the bookkeeping
    assert snapshot(su) == before

    code, out = gate(["report", "--run", "g1"], env, source)
    assert code == 0, out
    report = read_json(folder.report_json)
    x = {m["key"]: m for m in report["measures"]}
    # Q1, Q3 (P93) agree, Q2 (P92) and Q4 (P91) do not: every lead reads as P93
    assert x["persona_agreement_a"]["n"] == 4 and x["persona_agreement_a"]["value"] == 0.5
    assert sorted(c["lead_id"] for c in x["persona_agreement_a"]["detail"]["changed"]) == ["Q2", "Q4"]
    # stored: E01 on call A (found, same outcome) and E02 on call B (not found)
    assert x["objection_recall_a"]["value"] == 0.5 and x["objection_precision_a"]["value"] == 1.0
    assert x["outcome_agreement_a"]["value"] == 1.0
    assert x["batch_wrong_call"]["result"] == "pass"
    assert (folder.sheets_dir / "promises.csv").is_file() and (folder.sheets_dir / "stories.csv").is_file()
    assert gate(["score-sheets", "--run", "g1"], env, source)[0] == 0
    assert snapshot(su) == before


def test_a_usage_limit_stops_the_run_and_holds_the_arm(su, worker_url, private_dir):
    source = baseline_world(su)
    env = env_for(private_dir, worker_url)
    assert (
        gate(
            ["sample", "--run", "g2", "--persona-quota", "1", "--arm-b-quota", "1", "--group-total", "0"],
            env,
            source,
        )[0]
        == 0
    )
    limited = Model(status=RunStatus.LIMITED, reason="usage_limit")
    code, out = gate(["run", "--run", "g2", "--arm", "A", "--any-time"], env, source, limited)
    assert code == 0 and "stopped (paused)" in out[0] and "no run of arm A starts before" in out[1]
    folder = RunFolder(private_dir, "g2")
    assert folder.done("A") == set() and folder.pause_path("A").is_file()
    assert len(limited.runner.prompts) == 1
    ok = Model()
    code, out = gate(["run", "--run", "g2", "--arm", "A", "--any-time"], env, source, ok)
    assert "stopped (still_paused)" in out[0] and ok.runner.prompts == []
    assert (
        su.execute("select count(*) from private.app_flag where name = 'codex_paused_until'").fetchone()[0]
        == 0
    )


def test_the_window_and_the_call_limit_stop_cleanly(su, wconn, worker_url, private_dir, example_dir):
    source = baseline_world(su)
    env = env_for(private_dir, worker_url)
    assert (
        gate(
            ["sample", "--run", "g3", "--persona-quota", "2", "--arm-b-quota", "1", "--group-total", "0"],
            env,
            source,
        )[0]
        == 0
    )
    folder = RunFolder(private_dir, "g3")
    runner = StubRunner()
    masker = RecordingMasker(make_deps(example_dir, runner).masker)
    deps = make_deps(example_dir, runner, masker=masker)
    noon = datetime(2026, 12, 2, 12, 0, tzinfo=IST)
    night = NightWindow(datetime(2026, 1, 1, 22, 30).time(), datetime(2026, 1, 1, 7, 30).time())
    r = run_arm(
        folder,
        "A",
        conn=wconn,
        source=source,
        deps=deps,
        masker=masker,
        effort="low",
        limits=RunLimits(window=night),
        pause_s=60,
        clock=lambda: noon,
    )
    assert r.stop == STOP_WINDOW and r.leads_read == 0 and runner.prompts == []
    r = run_arm(
        folder,
        "A",
        conn=wconn,
        source=source,
        deps=deps,
        masker=masker,
        effort="low",
        limits=RunLimits(max_calls=5),
        pause_s=60,
    )
    assert r.stop == "call_limit" and r.leads_read == 1 and r.calls_read == 4


def test_masking_sample_writes_masked_text_only(su, worker_url, private_dir):
    source = baseline_world(su)
    env = env_for(private_dir, worker_url)
    code, out = gate(["masking-sample", "--run", "g4", "--calls", "6"], env, source)
    assert code == 0, out
    folder = RunFolder(private_dir, "g4")
    files = sorted((folder.masking_dir / "calls").glob("*.txt"))
    assert len(files) == 6
    texts = "".join(f.read_text(encoding="utf-8") for f in files)
    sheet = (folder.masking_dir / "sheet.csv").read_text(encoding="utf-8-sig")
    assert EMAIL not in texts and EMAIL not in sheet
    assert sheet.splitlines()[0].endswith("file,names_left,notes")
    assert read_json(folder.masking_dir / "sample.json")["written"] == 6
    # the same seed picks the same calls; an existing sheet is never overwritten
    assert gate(["masking-sample", "--run", "g4", "--calls", "6"], env, source)[0] == 2


def test_commands_refuse_missing_settings(su, worker_url, private_dir):
    source = InMemoryTranscriptSource()
    env = env_for(private_dir, worker_url)
    (private_dir / "analysis_import.json").unlink()
    code, out = gate(["sample", "--run", "g5"], env, source)
    assert code == 2 and "--baseline-method" in out[-1]
    assert gate(["run", "--run", "g5", "--arm", "A"], env, source)[0] == 2  # no sample
    assert gate(["sample", "--run", "Bad Name", "--baseline-method", METHOD], env, source)[0] == 2
    bad = env_for(private_dir, "postgresql://nobody@127.0.0.1:1/none")
    assert gate(["sample", "--run", "g5", "--baseline-method", METHOD], bad, source)[0] == 3


# ------------------------------------------------------------------ the weekly audit
def closed_hours() -> dict[str, str]:
    """Working hours that are closed now, so the audit may run."""
    hour = datetime.now(IST).hour
    return (
        {"HUB_WORK_START": "01:00", "HUB_WORK_STOP": "02:00"}
        if hour >= 12 or hour < 1
        else {"HUB_WORK_START": "20:00", "HUB_WORK_STOP": "21:00"}
    )


def analysed_lead(
    su: psycopg.Connection, wconn: psycopg.Connection, example_dir: Path, lead: str
) -> list[str]:
    """A lead whose four calls the live job analysed (rows written as production writes them)."""
    calls = setup_lead(su, lead_id=lead, prefix=f"{lead}-", jobs=False)
    runner = StubRunner()
    for cid, name in zip(calls, ORDER, strict=True):
        state = results.load_lead_state(wconn, lead)
        call = CallToAnalyse(cid, f"t-{cid}", STARTS[name], TRANSCRIPTS[name], 600_000, ORDER.index(name) + 1)
        ws = analyse_batch([call], state, make_deps(example_dir, runner)).write_set
        with transaction(wconn):
            results._write(wconn, ws, {})
    su.execute("update private.call set analysis_state = 'ready' where lead_id = %s", [lead])
    return calls


def audit_service(
    worker_url: str, example_dir: Path, source: Any, runner: StubRunner, **extra: str
) -> Service:
    env = {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": worker_url,
        "HUB_ITEM_METHOD": "v6_call_low_test",
        **closed_hours(),
        **extra,
    }
    return Service(
        load_settings(env),
        load_db_settings(env),
        Sources(source),
        env=env,
        clock=lambda: 5000.0,
        audit_runner=lambda s: runner,
    )


AUDIT_ON = {"HUB_QUALITY_AUDIT": "true", "HUB_QUALITY_AUDIT_CALLS": "5", "HUB_QUALITY_AUDIT_MIN_CALLS": "2"}


def test_weekly_audit_is_off_by_default(su, wconn, worker_url, example_dir):
    runner = StubRunner()
    svc = audit_service(worker_url, example_dir, InMemoryTranscriptSource(), runner)
    assert svc.quality_audit() == {"skipped": "off"}
    assert runner.prompts == []
    assert su.execute("select count(*) from private.quality_audit").fetchone()[0] == 0


def test_weekly_audit_rereads_stores_codes_only_and_changes_no_lead(su, wconn, worker_url, example_dir):
    analysed_lead(su, wconn, example_dir, "W1")
    analysed_lead(su, wconn, example_dir, "W2")
    source = transcript_source(("W1", "W1-"), ("W2", "W2-"))
    before = snapshot(su)
    runner = StubRunner()
    svc = audit_service(worker_url, example_dir, source, runner, **AUDIT_ON)
    out = svc.quality_audit()
    assert out["stop"] == "sample_done" and out["audited"] == 5 and len(runner.prompts) == 5
    rows = su.execute(
        "select stratum, outcome, persona_stored, persona_reread, persona_agrees, objections_stored,"
        " objections_matched, quotes_checked > 0, effort, tokens ->> 'input_tokens'"
        " from private.quality_audit"
    ).fetchall()
    assert len(rows) == 5 and {r[0] for r in rows} == {"P93"}
    assert all(
        r[1:5] == ("ready", "P93", "P93", True) and r[7] and r[8] == "high" and r[9] == "1000" for r in rows
    )
    # nothing of the re-read reached the lead tables: only the audit rows and the step's state are new
    after = snapshot(su)
    changed = {t for t in after if after[t] != before[t]}
    assert changed == {"private.quality_audit", "private.sync_state"}
    detail = su.execute(
        "select detail from private.sync_state where lane = 'housekeeping' and source = 'quality_audit'"
    ).fetchone()[0]
    assert detail["persona_agreement"] == 1.0 and detail["calls"] == 5 and detail["persona_low"] is False
    text_columns = su.execute(
        "select column_name from information_schema.columns where table_schema = 'private'"
        " and table_name = 'quality_audit' and data_type = 'text'"
    ).fetchall()
    assert {c[0] for c in text_columns} == {
        "call_id",
        "lead_id",
        "stratum",
        "model",
        "effort",
        "outcome",
        "persona_stored",
        "persona_reread",
    }
    # the same week again: nothing more is read
    again = svc.quality_audit()
    assert again["stop"] == "done_this_week" and len(runner.prompts) == 5


def test_weekly_audit_warns_when_agreement_falls(su, wconn, worker_url, example_dir):
    analysed_lead(su, wconn, example_dir, "W3")
    source = transcript_source(("W3", "W3-"))
    svc = audit_service(worker_url, example_dir, source, StubRunner(), **AUDIT_ON)
    svc.quality_audit()
    su.execute(
        "update private.quality_audit"
        " set persona_reread = 'P91', persona_agrees = false, objections_matched = 0"
    )
    out = svc.quality_audit()  # recomputes the rolling measures
    assert out["persona_low"] is True and out["recall_low"] is True
    reading = svc.read_monitor()
    assert reading.quality_persona_low and reading.quality_recall_low
    warnings = conditions(reading, reading.read_at, svc.monitor_limits)["warnings"]
    assert "quality_persona_low" in warnings and "quality_objection_recall_low" in warnings
    # switched off: the flags no longer warn
    off = audit_service(worker_url, example_dir, source, StubRunner())
    assert off.quality_audit() == {"skipped": "off"}
    assert not off.read_monitor().quality_persona_low


def test_weekly_audit_pauses_the_queue_on_a_usage_limit(su, wconn, worker_url, example_dir):
    analysed_lead(su, wconn, example_dir, "W4")
    source = transcript_source(("W4", "W4-"))
    runner = StubRunner(status=RunStatus.LIMITED, reason="usage_limit")
    svc = audit_service(worker_url, example_dir, source, runner, **AUDIT_ON)
    out = svc.quality_audit()
    assert out["stop"] == "paused" and out["audited"] == 0 and len(runner.prompts) == 1
    flag = su.execute("select value from private.app_flag where name = 'codex_paused_until'").fetchone()
    assert flag is not None and datetime.fromisoformat(flag[0]) > datetime.now(UTC)
    # while paused the step does not run at all
    assert svc.quality_audit()["stop"] == "model_paused" and len(runner.prompts) == 1


def test_weekly_audit_stops_for_the_weekly_limit_floor_without_pausing_the_queue(
    su, wconn, worker_url, example_dir
):
    analysed_lead(su, wconn, example_dir, "W5")
    source = transcript_source(("W5", "W5-"))
    runner = StubRunner(status=RunStatus.HELD, reason="held_floor")
    svc = audit_service(worker_url, example_dir, source, runner, **AUDIT_ON)
    out = svc.quality_audit()
    assert out["stop"] == "model_held" and out["audited"] == 0 and len(runner.prompts) == 1
    flag = su.execute("select value from private.app_flag where name = 'codex_paused_until'").fetchone()
    assert flag is None  # the floor never pauses the queue
    assert su.execute("select count(*) from private.quality_audit").fetchone()[0] == 0

    # with the floor on and already reached, the step stops before it fetches or calls anything
    ok = StubRunner()
    svc = audit_service(worker_url, example_dir, source, ok, **AUDIT_ON, HUB_MODEL_WEEKLY_MIN_LEFT_PCT="33")
    guard = svc.limit_guard
    assert guard is not None
    resets = int(time.time()) + 86400
    guard._reader = lambda: LimitReading((LimitWindow(90.0, 10080, resets),), None, time.time())
    assert guard.admit() is not None
    assert svc.quality_audit()["stop"] == "model_held" and ok.prompts == []


@pytest.mark.parametrize(
    ("refusal", "stop"),
    [
        (
            lambda: TotalBytesCapExceeded("spent", resets_at=datetime.now(IST) + timedelta(hours=1)),
            "bq_day_spent",
        ),
        (lambda: DayAccountUnavailable("cannot be saved"), "bq_day_unsaved"),
    ],
)
def test_weekly_audit_stops_and_says_so_when_the_bigquery_day_refuses(
    su, wconn, worker_url, example_dir, refusal, stop
):
    analysed_lead(su, wconn, example_dir, "W6")

    class Refused(InMemoryTranscriptSource):
        def fetch_text(self, keys, *, call_window_start):
            raise refusal()

    runner = StubRunner()
    svc = audit_service(worker_url, example_dir, Refused(), runner, **AUDIT_ON)
    out = svc.quality_audit()
    assert out["stop"] == stop and out["audited"] == 0 and runner.prompts == []
    assert su.execute("select count(*) from private.quality_audit").fetchone()[0] == 0


def test_weekly_audit_waits_for_the_queue_and_working_hours(su, wconn, worker_url, example_dir):
    analysed_lead(su, wconn, example_dir, "W5")
    source = transcript_source(("W5", "W5-"))
    runner = StubRunner()
    su.execute(
        "insert into private.analysis_job (call_id, transcript_id, lead_id, state) values"
        " ('W5-callA', 't-W5-callA', 'W5', 'queued')"
    )
    assert (
        audit_service(worker_url, example_dir, source, runner, **AUDIT_ON).quality_audit()["stop"]
        == "queue_busy"
    )
    su.execute("delete from private.analysis_job")
    open_now = {"HUB_WORK_START": "00:00", "HUB_WORK_STOP": "23:59"}
    svc = audit_service(worker_url, example_dir, source, runner, **AUDIT_ON)
    svc.settings = load_settings(
        {"HUB_PRIVATE_DIR": str(example_dir), "HUB_MASK_REQUIRE_NER": "false", **open_now}
    )
    assert svc.quality_audit()["stop"] == "working_hours" and runner.prompts == []


def test_old_audit_rows_are_pruned(su, wconn, worker_url, example_dir):
    analysed_lead(su, wconn, example_dir, "W6")
    for i, days in enumerate((91, 89)):
        su.execute(
            "insert into private.quality_audit (audit_week, call_id, lead_id, stratum, outcome, audited_at)"
            " values (current_date - %s, %s, 'W6', 'P93', 'ready', now() - make_interval(days => %s))",
            [days, f"W6-{ORDER[i]}", days],
        )
    with transaction(wconn):
        counts = wconn.execute("select worker.prune_retention()").fetchone()[0]
    assert counts["quality_audit"] == 1
    assert su.execute("select count(*) from private.quality_audit").fetchone()[0] == 1


def test_the_worker_reads_and_inserts_audit_rows_but_never_changes_them(su, wconn, worker_url, example_dir):
    analysed_lead(su, wconn, example_dir, "W7")
    with transaction(wconn):
        wconn.execute(
            "insert into worker.quality_audit (audit_week, call_id, lead_id, stratum, outcome)"
            " values (current_date, 'W7-callA', 'W7', 'P93', 'ready')"
        )
    for statement in (
        "update worker.quality_audit set outcome = 'failed'",
        "delete from worker.quality_audit",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), transaction(wconn):
            wconn.execute(statement)
    assert su.execute("select count(*) from private.quality_audit").fetchone()[0] == 1
    assert (
        timedelta(0)
        <= datetime.now(UTC) - su.execute("select audited_at from private.quality_audit").fetchone()[0]
        < timedelta(minutes=5)
    )
