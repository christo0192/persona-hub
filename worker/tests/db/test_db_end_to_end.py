"""End to end on a real Postgres: the facts sync loads people, leads and calls; the poller sees the
transcripts and creates jobs; the job runner analyses them through the fake model CLI; then the
lead's PA, signed in through the database tests' `Api` helper, sees the result and another PA does
not. And one failure path: a usage limit pauses the queue, nothing is lost, and the same calls
complete once the pause is over. Every person, lead, call and sentence here is invented."""

from __future__ import annotations

import json
import shlex
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pipeline_fixtures import empty_section
from psycopg.types.json import Jsonb

from hub_worker.config import load_settings
from hub_worker.db import load_db_settings
from hub_worker.model_runner import CodexRunner
from hub_worker.service import Service, Sources
from hub_worker.sources import CallRow, InMemoryFactsSource, InMemoryTranscriptSource, LeadRow, PersonRow
from hub_worker.sources.transcripts import TranscriptRow

REPO = Path(__file__).resolve().parents[3]
WORKER = REPO / "worker"
sys.path.insert(0, str(REPO / "db" / "tests"))

from helpers import Api, User, expect_error, uid  # noqa: E402

DOMAIN = "example.test"
LEAD_ONE = "910001"  # owned by PA One
LEAD_TWO = "910002"  # owned by PA Two
FAKE = WORKER / "tests" / "fakes" / "fake_codex.py"

TEXT = (
    "Speaker Sales Rep [0:00:02.000]: Good morning, thank you for taking the call today.\n"
    "Speaker Prospect [0:00:06.000]: Sure, I have some time now, go ahead with the questions please.\n"
    "Speaker Prospect [0:01:00.000]: My salary has not moved in three years and it worries me a lot.\n"
    "Speaker Sales Rep [0:03:00.000]: I will send you the fee plan in writing.\n"
    "Speaker Prospect [0:03:20.000]: Okay, please do send it across to me.\n"
)


def reply() -> str:
    """The fake model's answer: one section for the prompt's one call (batches of 1 here), valid
    for every call above because they share the quoted lines."""
    s = empty_section("Call about pay and the fee plan.")
    s["pain_points"] = [
        {
            "what": "pay has not moved",
            "quote": "My salary has not moved in three years",
            "minute": 1.0,
            "category": "PAIN_E02",
            "is_primary": True,
        }
    ]
    s["promises"] = [
        {
            "made_by": "advisor",
            "what": "send the fee plan in writing",
            "quote": "I will send you the fee plan in writing.",
            "minute": 3.0,
            "due_text": None,
        }
    ]
    return json.dumps({"calls": [s]})


class Ctx:
    def stopping(self) -> bool:
        return False

    def beat(self) -> None:
        pass


@pytest.fixture
def world(su, worker_url, example_dir, tmp_path, monkeypatch) -> dict[str, Any]:
    now = datetime.now(UTC)
    calls = [
        CallRow("E2E-C1", LEAD_ONE, now - timedelta(hours=3), 600_000, True, True, pa_name="PA One"),
        CallRow("E2E-C2", LEAD_ONE, now - timedelta(hours=2), 120_000, True, False, pa_name="PA One"),
        CallRow("E2E-C3", LEAD_TWO, now - timedelta(hours=1), 900_000, True, True, pa_name="PA Two"),
    ]
    facts = InMemoryFactsSource(
        people_rows=[
            PersonRow(f"manager.one@{DOMAIN}", "Manager One", level="L4", role_hr="Manager"),
            PersonRow(f"pa.one@{DOMAIN}", "PA One", manager_email=f"manager.one@{DOMAIN}"),
            PersonRow(f"pa.two@{DOMAIN}", "PA Two", manager_email=f"manager.one@{DOMAIN}"),
        ],
        lead_rows=[
            LeadRow(LEAD_ONE, owner_name="PA One", lead_status="chasing", n_attempts=2, n_connected=2),
            LeadRow(LEAD_TWO, owner_name="PA Two", lead_status="chasing", n_attempts=1, n_connected=1),
        ],
        call_rows=calls,
    )
    transcripts = InMemoryTranscriptSource()
    for c in calls:
        transcripts.add(
            TranscriptRow(
                c.call_id,
                f"tx-{c.call_id}",
                c.lead_id,
                "completed",
                now - timedelta(minutes=30),
                c.started_at,
            ),
            TEXT,
        )

    # the fake model CLI, run by this interpreter; its answer and call counter come from the environment
    monkeypatch.setenv("FAKE_CODEX_REPLY", reply())
    monkeypatch.setenv("FAKE_CODEX_STATE", str(tmp_path / "fake-state"))
    monkeypatch.setenv("FAKE_CODEX_LOG", str(tmp_path / "fake-log.jsonl"))
    env = {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": worker_url,
        "HUB_CODEX_BIN": sys.executable,
        "HUB_CODEX_BIN_ARGS": shlex.join([str(FAKE)]),
        "HUB_CODEX_BACKOFF_S": "0",
        "HUB_CODEX_MAX_ATTEMPTS": "1",
        "HUB_CODEX_TIMEOUT_S": "60",
        "HUB_BATCH_MAX_CALLS": "1",
        "HUB_CODEX_ENV_PASS": (
            "FAKE_CODEX_MODE,FAKE_CODEX_STATE,FAKE_CODEX_LOG,FAKE_CODEX_REPLY,FAKE_CODEX_STORY,FAKE_CODEX_CHANGED"
        ),
    }
    settings = load_settings(env)
    service = Service(
        settings, load_db_settings(env), Sources(transcripts, facts), env=env, model=CodexRunner(settings)
    )

    # sign-in side (what the hooks and provisioning would have written)
    su.execute("update private.app_flag set value = %s where name = 'allowed_email_domain'", [Jsonb(DOMAIN)])
    users = {}
    for key in ("pa.one", "pa.two"):
        user = User(key, f"{key}@{DOMAIN}", uid(f"e2e/{key}"), "pa")
        su.execute("delete from private.app_user where email = %s", [user.email])
        su.execute(
            "insert into private.app_user (user_id, email) values (%s, %s)", [user.user_id, user.email]
        )
        users[key] = user
    su.execute("delete from private.rate_counter")
    yield {"service": service, "users": users, "log": tmp_path / "fake-log.jsonl"}
    su.execute("delete from private.app_user where email like %s", [f"%@{DOMAIN}"])
    su.execute("update private.app_flag set value = 'null'::jsonb where name = 'allowed_email_domain'")


def fake_calls(log: Path) -> int:
    return len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0


def test_from_facts_to_the_pa_s_lead_page(su, world):
    svc: Service = world["service"]
    svc.sync_facts(Ctx())
    assert su.execute("select count(*) from private.person").fetchone()[0] == 3
    assert su.execute("select count(*) from private.call").fetchone()[0] == 3

    svc.poll(Ctx())
    jobs = su.execute("select call_id, state from private.analysis_job order by call_id").fetchall()
    assert jobs == [("E2E-C1", "queued"), ("E2E-C2", "queued"), ("E2E-C3", "queued")]

    report = svc.runner.tick()
    assert report.actions["done"] == 3
    assert fake_calls(world["log"]) == 3  # one model run per call, through the fake CLI
    assert {r[0] for r in su.execute("select state from private.analysis_job").fetchall()} == {"done"}

    pa_one = Api(su, world["users"]["pa.one"])
    page = pa_one.call("open_lead", p_lead_id=LEAD_ONE)
    assert page["lead"]["lead_id"] == LEAD_ONE
    pains = [i for i in page["items"] if i["kind"] == "pain"]
    assert len(pains) == 2  # one per call
    assert {(i["category"], i["source"], i["what"]) for i in pains} == {
        ("PAIN_E02", "stated", "pay has not moved")
    }
    assert len(page["promises"]) == 2 and {p["state"] for p in page["promises"]} == {"open"}
    assert page["persona"]["persona_code"] == "P92"
    assert page["insight"]["card"]["summary"] == "Call about pay and the fee plan."
    assert {c["analysis_state"] for c in page["calls"]} == {"ready"}

    pa_two = Api(su, world["users"]["pa.two"])
    expect_error("not_found", pa_two.call, "open_lead", p_lead_id=LEAD_ONE)

    recent = pa_one.call("recent_calls")["rows"]
    assert {r["call_id"]: r["analysis_state"] for r in recent} == {"E2E-C1": "ready", "E2E-C2": "ready"}
    assert all(r["summary"] == "Call about pay and the fee plan." for r in recent)


STORY = "The lead says pay has not moved and waits for the fee plan quokkaword."
CHANGED = "The lead asked again for the fee plan quokkaword."


def test_the_lead_story_reaches_the_card_and_stays_out_of_search(su, world, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_STORY", STORY)
    monkeypatch.setenv("FAKE_CODEX_CHANGED", CHANGED)
    svc: Service = world["service"]
    svc.sync_facts(Ctx())
    svc.poll(Ctx())
    assert svc.runner.tick().actions["done"] == 3
    entries = [json.loads(line) for line in world["log"].read_text(encoding="utf-8").splitlines()]
    assert [e["story_keys"] for e in entries] == [["C1"]] * 3  # asked once per prompt (batches of 1)

    pa_one = Api(su, world["users"]["pa.one"])
    page = pa_one.call("open_lead", p_lead_id=LEAD_ONE)
    story = page["insight"]["card"]["story"]  # passed through by the database unchanged
    assert set(story) == {
        "text", "what_changed", "as_of_call_id", "as_of_call_at", "calls_covered", "model", "stale",
    }  # fmt: skip
    assert story["text"] == STORY and story["what_changed"] == CHANGED
    assert story["as_of_call_id"] in ("E2E-C1", "E2E-C2") and story["calls_covered"] == 2
    assert story["stale"] is False and story["model"] == svc.settings.model
    stored = su.execute("select card -> 'story' from private.lead_insight where lead_id = %s", [LEAD_ONE])
    assert stored.fetchone()[0] == story
    # the lead's first analysed call wrote a story with nothing changed; that card is in the history
    (old,) = su.execute(
        "select card -> 'story' from private.lead_insight_history where lead_id = %s", [LEAD_ONE]
    ).fetchall()
    assert old[0]["calls_covered"] == 1 and old[0]["what_changed"] is None
    # display only: the searched text leaves the story out, the quotes stay searchable
    tsv = "jsonb_to_tsvector('simple'::regconfig, card - 'story', '[\"string\"]'::jsonb)"
    found = su.execute(
        f"select {tsv} @@ to_tsquery('simple', 'quokkaword'),"
        f" {tsv} @@ to_tsquery('simple', 'salary') from private.lead_insight where lead_id = %s",
        [LEAD_ONE],
    ).fetchone()
    assert found == (False, True)
    assert pa_one.call("search_leads", p_q="quokkaword")["rows"] == []
    assert [r["lead_id"] for r in pa_one.call("search_leads", p_q="salary")["rows"]] == [LEAD_ONE]
    # the persona is the same as without a story (test_from_facts_to_the_pa_s_lead_page)
    assert page["persona"]["persona_code"] == "P92"


def test_a_usage_limit_pauses_and_nothing_is_lost(su, world, monkeypatch):
    svc: Service = world["service"]
    # the first model run hits the usage limit, every later one answers
    monkeypatch.setenv("FAKE_CODEX_MODE", "limit,ok")
    # one slot, so the fake's sequence of answers meets the calls in a known order
    svc.runner.settings = replace(svc.runner.settings, slots=1)
    svc.sync_facts(Ctx())
    svc.poll(Ctx())
    svc.runner.tick()

    jobs = su.execute("select state, attempts from private.analysis_job").fetchall()
    assert {s for s, _ in jobs} == {"delayed"} and {a for _, a in jobs} == {0}
    flag = su.execute("select value from private.app_flag where name = 'codex_paused_until'").fetchone()[0]
    assert datetime.fromisoformat(flag) > datetime.now(UTC) + timedelta(minutes=25)
    assert fake_calls(world["log"]) == 1  # claiming stopped after the limit
    assert {r[0] for r in su.execute("select analysis_state from private.call").fetchall()} == {"analysing"}
    assert svc.runner.tick().batches == 0  # still paused
    calls_seen = Api(su, world["users"]["pa.one"]).call("recent_calls")["rows"]
    assert {r["delayed"] for r in calls_seen} == {True}  # the page can say "analysis delayed"

    # the pause runs out (here the clock is moved instead of waiting 30 minutes)
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    su.execute("update private.app_flag set value = %s where name = 'codex_paused_until'", [Jsonb(past)])
    su.execute("update private.analysis_job set next_attempt_at = now() - interval '1 minute'")
    report = svc.runner.tick()
    assert report.actions["done"] == 3
    assert {r[0] for r in su.execute("select state from private.analysis_job").fetchall()} == {"done"}
    assert {r[0] for r in su.execute("select analysis_state from private.call").fetchall()} == {"ready"}
    page = Api(su, world["users"]["pa.one"]).call("open_lead", p_lead_id=LEAD_ONE)
    assert page["persona"]["persona_code"] == "P92"
