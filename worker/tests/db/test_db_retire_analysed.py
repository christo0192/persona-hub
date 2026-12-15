"""Removing quiet ANALYSED leads after a proof, and restoring their analysis when they come back, in
the database as role hub_worker against a fake warehouse (no network): the round trip (every column
of every analysis table equal to what it was), the proof and the database check that guard every
delete (stale proof, changed document, missing mark, mode off, hold flag, a keep reason appearing
between candidate and delete), the restore's refusals and failure states, the poller holding a
returning lead's transcripts, erasure, the facts sync keeping an analysed record for the restore,
and the migration's down file. Every id, code and text is invented."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fakes.fake_archive import FakeArchiveWriter, shape_of
from fakes.fake_archive_reads import FakeArchiveReads
from psycopg import errors
from psycopg.types.json import Jsonb

from hub_worker.archive.config import ArchiveConfig
from hub_worker.archive.doc import canonical, digest, parse_doc
from hub_worker.archive.mirror import run_archive_mirror
from hub_worker.archive.restore import restore_one, restore_pending
from hub_worker.archive.schema import ERASED, TABLE
from hub_worker.archive.writer import ArchiveTables
from hub_worker.db import connect, queue
from hub_worker.db.connection import transaction
from hub_worker.db.results import load_lead_state
from hub_worker.retention.settings import ArchiveSettings, RestoreSettings, RetentionSettings
from hub_worker.retention.step import run_retention
from hub_worker.sources import CallRow, InMemoryFactsSource, LeadRow, PersonRow
from hub_worker.sources.bq_runner import TotalBytesCapExceeded
from hub_worker.status_map import StatusMap
from hub_worker.sync import poller
from hub_worker.sync.facts import run_facts_sync
from hub_worker.sync.settings import FactsSettings
from hub_worker.workdays import IST

KEPT = lambda: None  # noqa: E731  # the archive table keeps its rows
CONFIG = ArchiveConfig("p-proj1.arch.snap_v1", "p-proj1.arch.snap_erased", "p-proj1.arch.snap_latest")
OPTS = {"months": 2, "quiet": 60, "grace": 7, "keep_enrolled": True}
ON = RetentionSettings(mode="on", analysed_mode="on")
MIRROR = ArchiveSettings(mode="on", batch=100, sweep_days=31)
USER = "00000000-0000-0000-0000-00000000000d"
T0 = datetime.now(UTC).replace(microsecond=0)
TODAY = T0.astimezone(IST).date()
DAY = timedelta(days=1)
LEAD = "T-RA-0001"

# every analysis table, keyed and ordered for a full-row comparison
TABLES = {
    "lead_insight": "lead_id",
    "lead_persona": "lead_id",
    "call_analysis": "call_id, version",
    "lead_item": "item_id",
    "objection_exchange": "exchange_id",
    "advisor_factor": "factor_id",
    "promise": "promise_key",
    "lead_signal": "lead_id",
    "lead_archive_mark": "lead_id",
}


@pytest.fixture(autouse=True)
def no_hold(su):
    su.execute("update private.app_flag set value = 'false' where name = 'retention_hold'")
    yield
    su.execute("update private.app_flag set value = 'false' where name = 'retention_hold'")


@pytest.fixture
def status_map(example_dir) -> StatusMap:
    return StatusMap.load(example_dir)


def _connect(url):
    return lambda: connect(url, application_name="hub-worker-test")


def call_start(lead_id: str, n: int) -> datetime:
    return T0 - (300 + n) * DAY


# ------------------------------------------------------------------ an invented analysed lead
def analysed_lead(su, lead_id: str, *, calls: int = 3) -> None:
    """A quiet lead (entered 400 days ago, last dialled 300 days ago) with every analysis table
    filled: its calls analysed (one version each, each with its job and seen row), a card (and an
    old card in the history), a persona, items, exchanges, advisor factors, promises, persona-change
    events and a CRM event (which is not the analysis's)."""
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage, entry_date, last_attempt_at)"
        " values (%s, 'fu', 'followup', %s, %s)",
        [lead_id, TODAY - 400 * DAY, T0 - 300 * DAY],
    )
    su.execute(
        "insert into private.india_lead_id (lead_id, in_working_set, seen_at) values (%s, false, now())",
        [lead_id],
    )
    for n in range(1, calls + 1):
        call, started = f"{lead_id}-C{n}", call_start(lead_id, n)
        su.execute(
            "insert into private.call (call_id, lead_id, started_at, duration_ms, connected, connected_3min,"
            " transcript_id, transcript_source, analysis_state)"
            " values (%s, %s, %s, %s, true, true, %s, 'bq_transcript', 'ready')",
            [call, lead_id, started, 400_000 + n * 1000, f"{lead_id}-TX{n}"],
        )
        card = {
            "summary": f"Read of call {n}",
            "next_step": {"callback_on": "2026-01-1" + str(n)},
            "price": {"discount_asks": [{"ask": "a lower fee"}] if n == 1 else []},
        }
        su.execute(
            "insert into private.call_analysis (call_id, version, lead_id, card, persona_before,"
            " persona_after,"
            " model, prompt_version, rules_version, transcript_source, timings, checks, created_at)"
            " values (%s, 1, %s, %s, 'P01', 'P07', 'model-x', 'v9', 'r3', 'bq_transcript',"
            ' \'{"read_s": 12.50}\', \'{"quotes_checked": 3, "quotes_passed": 3}\', %s)',
            [call, lead_id, Jsonb(card), started + timedelta(hours=1)],
        )
        su.execute(
            "insert into private.analysis_job (call_id, transcript_id, lead_id, state, created_at)"
            " values (%s, %s, %s, 'done', %s)",
            [call, f"{lead_id}-TX{n}", lead_id, started + timedelta(minutes=30)],
        )
        su.execute(
            "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, state, source_call_at)"
            " values (%s, %s, %s, 'job_created', %s)",
            [call, f"{lead_id}-TX{n}", lead_id, started],
        )
    latest = call_start(lead_id, 1)
    su.execute(
        "insert into private.lead_insight (lead_id, card, placement, model, prompt_version, taxonomy_version,"
        " rules_version, source_calls, analysed_through, analysed_at, not_enrolled)"
        ' values (%s, \'{"summary": "Wants a calmer role", "score": 1.10}\', \'{"anchor": "PAIN_X01"}\','
        " 'model-x', 'v9', 't1', 'r3', %s, %s, %s,"
        ' \'{"side": "lead", "lead_reason": "OBJ_X02", "advisor_reason": "none"}\')',
        [lead_id, [f"{lead_id}-C3", f"{lead_id}-C1", f"{lead_id}-C2"], latest, latest + timedelta(hours=2)],
    )
    su.execute(
        "insert into private.lead_insight_history (lead_id, analysed_at, card)"
        ' values (%s, %s, \'{"summary": "an older card"}\')',
        [lead_id, latest - 5 * DAY],
    )
    su.execute(
        "insert into private.lead_persona (lead_id, persona_code, persona_suggested, placement, qualified_at,"
        " method, rules_version, changed_at) values (%s, 'P07', 'P03', '{\"why\": \"anchor\"}', %s,"
        " 'per_call_test', 'r3', %s)",
        [lead_id, call_start(lead_id, 3), latest + timedelta(hours=1)],
    )
    for item, kind, call, minute, primary, source, detail in (
        ("I1", "pain", "C1", "3.5", True, "stated", {}),
        ("I2", "motivation", "C2", "7.0", False, "stated", {"strength": "high"}),
        ("I3", "gap", "C1", None, False, "ai_assessed", {}),
        ("I4", "question", None, None, False, "stated", {}),
    ):
        su.execute(
            "insert into private.lead_item (item_id, lead_id, call_id, call_started_at, kind,"
            " category, quote,"
            " minute, is_primary, method, provisional, what, source, detail)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'per_call_test', %s, %s, %s, %s)",
            [
                f"{lead_id}-{item}",
                lead_id,
                f"{lead_id}-{call}" if call else None,
                call_start(lead_id, int(call[1])) if call else None,
                kind,
                None if kind == "question" else f"{kind.upper()}_X01",
                "I feel stuck where I am",
                minute,
                primary,
                item == "I3",
                f"What {item} says",
                source,
                Jsonb(detail),
            ],
        )
    su.execute(
        "insert into private.objection_exchange (exchange_id, lead_id, call_id, persona_code,"
        " objection_theme,"
        " lead_quote, advisor_reply_summary, advisor_turn, outcome, approach_code, before_sale,"
        " lead_enrolled)"
        " values (%s, %s, %s, 'P07', 'OBJ_X01', 'It costs a lot', 'Explained the plan', 'We can split it',"
        " 'advanced', 'APP_X1', true, null),"
        " (%s, %s, %s, 'P07', 'OBJ_X02', 'Not now', null, null, 'pushback', null, false, false)",
        [f"{lead_id}-E1", lead_id, f"{lead_id}-C1", f"{lead_id}-E2", lead_id, f"{lead_id}-C2"],
    )
    for factor, minute in (("F1", "2.25"), ("F2", None)):
        su.execute(
            "insert into private.advisor_factor (factor_id, lead_id, call_id, call_started_at,"
            " category, what,"
            " quote, quote_speaker, minute, is_primary) values (%s, %s, %s, %s, 'ADV_X01',"
            " 'Did not ask about goals', 'Let us move on', 'advisor', %s, %s)",
            [f"{lead_id}-{factor}", lead_id, f"{lead_id}-C1", call_start(lead_id, 1), minute, factor == "F1"],
        )
    su.execute(
        "insert into private.promise (lead_id, promise_key, made_by, what, quote, call_id, call_no, minute,"
        " made_on, due_on, due_source, resolved_by_call_id, state) values"
        " (%s, 'K1', 'advisor', 'Send the brochure', 'I will send it', %s, 1, 4.5, %s, %s, 'stated',"
        " null, 'open'),"
        " (%s, 'K2', 'lead', 'Share the resume', null, %s, 2, null, %s, null, 'default_2_working_days', %s,"
        " 'kept_in_call')",
        [
            lead_id,
            f"{lead_id}-C3",
            TODAY - 302 * DAY,
            TODAY - 299 * DAY,
            lead_id,
            f"{lead_id}-C2",
            TODAY - 301 * DAY,
            f"{lead_id}-C1",
        ],
    )
    for n, source, kind in (
        (2, "persona_hub", "persona_change"),
        (1, "persona_hub", "persona_change"),
        (1, "salesforce", "task"),
    ):
        su.execute(
            "insert into private.activity_event (source, source_id, lead_id, occurred_at, kind,"
            " title, detail)"
            ' values (%s, %s, %s, %s, %s, \'Persona changed\', \'{"from": "P01", "to": "P07"}\')',
            [source, f"{kind}:{lead_id}-C{n}", lead_id, call_start(lead_id, n) + timedelta(hours=1), kind],
        )


def snapshot(su, lead_id: str) -> dict[str, list]:
    """Every analysis row of the lead, as full rows (jsonb), plus the analysis columns of its calls
    and its persona-change events. Not restorable, so not compared: the card history, older
    call_analysis versions (none here), when a call's state last changed."""
    out: dict[str, list] = {}
    for table, key in TABLES.items():
        out[table] = [
            r[0]
            for r in su.execute(
                f"select to_jsonb(t) from private.{table} t where t.lead_id = %s order by {key}", [lead_id]
            ).fetchall()
        ]
    out["call"] = su.execute(
        "select call_id, transcript_id, transcript_source, analysis_state from private.call"
        " where lead_id = %s and transcript_id is not null order by call_id",
        [lead_id],
    ).fetchall()
    out["events"] = [
        r[0]
        for r in su.execute(
            "select to_jsonb(e) from private.activity_event e where e.lead_id = %s and e.source ="
            " 'persona_hub'"
            " order by e.source_id",
            [lead_id],
        ).fetchall()
    ]
    return out


def ready_writer() -> FakeArchiveWriter:
    return FakeArchiveWriter(tables={CONFIG.table: shape_of(TABLE), CONFIG.erased: shape_of(ERASED)})


def mirror(
    su, worker_url, reads: FakeArchiveReads | None = None, *, every_lead: bool = False
) -> FakeArchiveReads:
    """The nightly mirror against a fake writer; what it loaded becomes the fake warehouse.
    `every_lead`: the full check visits every analysed lead tonight."""
    writer = ready_writer()
    settings = ArchiveSettings(mode="on", batch=100, sweep_days=1) if every_lead else MIRROR
    run_archive_mirror(_connect(worker_url), settings, ArchiveTables(CONFIG, writer))
    reads = reads or FakeArchiveReads()
    reads.load(writer.rows(CONFIG.table))
    return reads


def record(su, lead_id: str = LEAD) -> dict | None:
    row = su.execute(
        "select to_jsonb(r) from private.lead_retired r where r.lead_id = %s", [lead_id]
    ).fetchone()
    return None if row is None else row[0]


def stored(su, lead_id: str = LEAD) -> bool:
    return su.execute("select exists (select 1 from private.lead where lead_id = %s)", [lead_id]).fetchone()[
        0
    ]


def returning_source(lead_id: str = LEAD, *, calls: int = 3, new_call: bool = True) -> InMemoryFactsSource:
    """The lead dialled two days ago (working again) with its whole call history and, optionally,
    one new call yesterday."""
    rows = [
        CallRow(f"{lead_id}-C{n}", lead_id, call_start(lead_id, n), 400_000 + n * 1000, True, True)
        for n in range(1, calls + 1)
    ]
    if new_call:
        rows.append(CallRow(f"{lead_id}-C9", lead_id, T0 - DAY, 600_000, True, True))
    return InMemoryFactsSource(
        people_rows=[PersonRow("advisor.one@example.test", "Advisor One", pod="Pod A")],
        lead_rows=[
            LeadRow(
                lead_id,
                owner_name="Advisor One",
                lead_status="chasing",
                entry_date=TODAY - 400 * DAY,
                last_attempt_at=T0 - 2 * DAY,
            )
        ],
        call_rows=rows,
        india_ids={lead_id},
    )


def retire_analysed(wconn, ids, proofs, opts=None) -> dict:
    with transaction(wconn):
        return wconn.execute(
            "select worker.retire_analysed(%s, %s, %s)", [ids, Jsonb(proofs), Jsonb(opts or OPTS)]
        ).fetchone()[0]


def mark_of(su, lead_id: str = LEAD) -> tuple:
    return su.execute(
        "select content_digest, archived_at from private.lead_archive_mark where lead_id = %s", [lead_id]
    ).fetchone()


# ------------------------------------------------------------------ the round trip
def test_the_round_trip_puts_every_analysis_row_back_exactly(su, wconn, worker_url, status_map):
    analysed_lead(su, LEAD)
    reads = mirror(su, worker_url)
    before = snapshot(su, LEAD)
    state_before = load_lead_state(wconn, LEAD)
    assert all(before[t] for t in TABLES) and len(before["call"]) == 3 and len(before["events"]) == 2
    digest, archived_at = mark_of(su)

    # the night: proven, removed with its removal record and its text-free exchanges
    got = run_retention(_connect(worker_url), ON, reader=reads, archive_check=KEPT)
    assert got["analysed"]["retired"] == 1 and got["analysed"]["proven"] == 1 and got["retired"] == 0
    assert reads.proof_calls == [([LEAD], archived_at.astimezone(UTC).date())]  # one day partition
    assert not stored(su)
    kept = record(su)
    assert (
        kept["content_digest"] == digest and kept["restore_state"] is None and kept["persona_code"] == "P07"
    )
    assert (kept["enrolled"], kept["prior_customer"], kept["removed"], kept["persona_method"]) == (
        False,
        False,
        False,
        "per_call_test",
    )
    exchanges = su.execute(
        "select exchange_id, objection_theme, approach_code, outcome, has_reply, before_sale, raised_at"
        " from private.retired_exchange order by 1"
    ).fetchall()
    assert [e[:6] for e in exchanges] == [
        (f"{LEAD}-E1", "OBJ_X01", "APP_X1", "advanced", True, True),
        (f"{LEAD}-E2", "OBJ_X02", None, "pushback", False, False),
    ]
    assert exchanges[0][6] == call_start(LEAD, 1)
    # nothing of the lead is left in any table that points at a lead (read from the catalog)
    for table, column in su.execute(
        "select c.conrelid::regclass::text, a.attname from pg_constraint c"
        " join pg_attribute a on a.attrelid = c.conrelid and a.attnum = c.conkey[1]"
        " where c.contype = 'f' and c.confrelid = 'private.lead'::regclass"
    ).fetchall():
        n = su.execute(f"select count(*) from {table} where {column} = %s", [LEAD]).fetchone()[0]
        assert n == 0, table
    # the jobs and the seen rows stay: an old call is never queued again
    assert (
        su.execute("select count(*) from private.analysis_job where lead_id = %s", [LEAD]).fetchone()[0] == 3
    )

    # it comes back: a dial two days ago, its whole call history, one new call with a transcript
    su.execute(
        "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, state, reason,"
        " source_call_at,"
        " first_seen_at) values (%s, %s, %s, 'pending_lead', 'unknown_lead', %s, now() - interval '3 days')",
        [f"{LEAD}-C9", f"{LEAD}-TX9", LEAD, T0 - DAY],
    )
    report = run_facts_sync(
        wconn, returning_source(), status_map, FactsSettings(retention=RetentionSettings(mode="on")), now=T0
    )
    assert report.ok and stored(su) and report.counts["restore_marked_pending"] == 1
    assert record(su)["restore_state"] == "pending"  # the facts run keeps an analysed record
    # its new call's transcript waits for the restore, past the 48 hours
    poller.recheck_open(wconn)
    seen = su.execute(
        "select state, reason from private.transcript_seen where call_id = %s", [f"{LEAD}-C9"]
    ).fetchone()
    assert seen == ("pending_lead", "restore_pending")

    out = restore_pending(wconn, reads, RestoreSettings())
    assert (out["asked"], out["restored"], out["exact"], out["failed"]) == (1, 1, 1, {})
    assert out["rows"]["call_analysis"] == 3 and out["rows"]["lead_item"] == 4 and out["pending"] == 0
    after = snapshot(su, LEAD)
    for table in (*TABLES, "call", "events"):
        assert after[table] == before[table], table
    assert (
        record(su) is None and su.execute("select count(*) from private.retired_exchange").fetchone()[0] == 0
    )
    assert (
        su.execute("select count(*) from private.lead_insight_history where lead_id = %s", [LEAD]).fetchone()[
            0
        ]
        == 0
    )  # not restorable, on purpose
    # the analysis the next run starts from is the one the lead had
    assert load_lead_state(wconn, LEAD) == state_before

    # released: the new call's transcript is queued; an old call's never again
    poller.recheck_open(wconn)
    seen = su.execute(
        "select state from private.transcript_seen where call_id = %s", [f"{LEAD}-C9"]
    ).fetchone()
    assert seen[0] == "job_created"
    assert (
        queue.enqueue(
            wconn,
            call_id=f"{LEAD}-C1",
            transcript_id=f"{LEAD}-TX1",
            lead_id=LEAD,
            priority=queue.PRIORITY_BACKLOG,
        )
        is False
    )
    # proven again at once if it goes quiet again: the mark is back, the same as at removal
    assert mark_of(su) == (digest, archived_at)


def test_only_the_latest_version_of_a_call_and_present_calls_are_restored(su, wconn, worker_url):
    analysed_lead(su, LEAD)
    su.execute(
        "insert into private.call_analysis (call_id, version, lead_id, card, created_at)"
        ' values (%s, 2, %s, \'{"summary": "a newer read"}\', %s)',
        [f"{LEAD}-C2", LEAD, call_start(LEAD, 2) + timedelta(hours=3)],
    )
    reads = mirror(su, worker_url)
    assert (
        run_retention(_connect(worker_url), ON, reader=reads, archive_check=KEPT)["analysed"]["retired"] == 1
    )
    # it comes back without one of its old calls
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage, entry_date) values (%s, 'fu',"
        " 'followup', %s)",
        [LEAD, TODAY],
    )
    for n in (1, 2):
        su.execute(
            "insert into private.call (call_id, lead_id, started_at, duration_ms, connected)"
            " values (%s, %s, %s, 400000, true)",
            [f"{LEAD}-C{n}", LEAD, call_start(LEAD, n)],
        )
    with transaction(wconn):
        assert wconn.execute("select worker.restore_mark_pending(%s)", [[LEAD]]).fetchone()[0] == 1
    out = restore_pending(wconn, reads, RestoreSettings())
    assert (out["restored"], out["partial"], out["calls_missing"]) == (1, 1, 1)
    versions = su.execute(
        "select call_id, version from private.call_analysis where lead_id = %s order by 1", [LEAD]
    ).fetchall()
    assert versions == [(f"{LEAD}-C1", 1), (f"{LEAD}-C2", 2)]
    # not exact: the record stays, partial, with what was left out; never re-tried, not counted twice
    kept = record(su)
    assert (kept["restore_state"], kept["restore_calls_missing"], kept["restore_events_skipped"]) == (
        "partial",
        1,
        0,
    )
    assert restore_pending(wconn, reads, RestoreSettings())["asked"] == 0
    assert restore_one(wconn, reads, LEAD) == {"result": "partial"}
    with transaction(wconn):
        counts = wconn.execute("select worker.retired_counts(false)").fetchone()[0]
        listed = wconn.execute("select count(*) from worker.retired_persona_counts()").fetchone()[0]
    assert counts["partial"] == 1 and listed == 0  # a stored lead counts from its live rows only
    # the mark is the archived one, so the next mirror sends the lead again (its document changed)
    with transaction(wconn):
        stale = wconn.execute("select current from worker.retire_check(%s)", [[LEAD]]).fetchone()[0]
    assert stale is False
    # removed again later with a new proof: the partial record is replaced normally
    su.execute(
        "update private.lead set entry_date = %s, last_attempt_at = %s where lead_id = %s",
        [TODAY - 400 * DAY, T0 - 300 * DAY, LEAD],
    )
    reads = mirror(su, worker_url, reads, every_lead=True)
    got = run_retention(_connect(worker_url), ON, reader=reads, archive_check=KEPT)["analysed"]
    assert got["retired"] == 1 and record(su)["restore_state"] is None
    assert (
        record(su)["restore_calls_missing"] is None
        and record(su)["content_digest"] == reads.rows[-1]["content_digest"]
    )


def test_a_call_moved_on_by_a_newer_transcript_is_left_and_the_restore_is_partial(su, wconn, worker_url):
    reads = _retired(su, worker_url)
    _back(su, wconn)
    # before the restore, a newer transcript of call 2 was queued (as the poller or a job would)
    su.execute(
        "update private.call set transcript_id = 'T-RA-NEWER', transcript_source = 'bq_transcript',"
        " analysis_state = 'analysing' where call_id = %s",
        [f"{LEAD}-C2"],
    )
    out = restore_pending(wconn, reads, RestoreSettings())
    assert (out["restored"], out["partial"], out["calls_kept"]) == (1, 1, 1)
    calls = su.execute(
        "select call_id, transcript_id, analysis_state from private.call where lead_id = %s order by 1",
        [LEAD],
    ).fetchall()
    assert calls == [
        (f"{LEAD}-C1", f"{LEAD}-TX1", "ready"),
        (f"{LEAD}-C2", "T-RA-NEWER", "analysing"),
        (f"{LEAD}-C3", f"{LEAD}-TX3", "ready"),
    ]
    assert record(su)["restore_state"] == "partial"


# ------------------------------------------------------------------ guards on the delete
def test_a_changed_document_a_bad_proof_or_no_mark_is_never_deleted(su, wconn, worker_url):
    for lead in ("T-RA-0001", "T-RA-0002", "T-RA-0003", "T-RA-0004"):
        analysed_lead(su, lead)
    reads = mirror(su, worker_url)
    # changed after the mirror: a new item, no stamp moved
    su.execute("update private.lead_item set what = 'Edited after the mirror' where item_id = 'T-RA-0002-I1'")
    # the warehouse row's bytes no longer hash to its digest
    for r in reads.rows:
        if r["lead_id"] == "T-RA-0003":
            r["doc_json"] = r["doc_json"].replace("I feel stuck", "I feel fine")
    # never mirrored
    su.execute("delete from private.lead_archive_mark where lead_id = 'T-RA-0004'")
    got = run_retention(_connect(worker_url), ON, reader=reads, archive_check=KEPT)["analysed"]
    assert (got["retired"], got["proven"], got["changed"], got["unproven"], got["unmarked"]) == (
        1,
        1,
        1,
        1,
        1,
    )
    assert not stored(su, "T-RA-0001")
    assert all(stored(su, lead) for lead in ("T-RA-0002", "T-RA-0003", "T-RA-0004"))


def test_the_delete_function_checks_the_proof_and_the_document_again_itself(su, wconn, worker_url):
    analysed_lead(su, "T-RA-0001")
    analysed_lead(su, "T-RA-0002")
    mirror(su, worker_url)
    d1, d2 = mark_of(su, "T-RA-0001")[0], mark_of(su, "T-RA-0002")[0]
    # a stale proof: the worker proved the lead, then its document changed before the delete
    su.execute("update private.advisor_factor set what = 'Changed' where factor_id = 'T-RA-0001-F1'")
    got = retire_analysed(
        wconn,
        ["T-RA-0001", "T-RA-0002"],
        [{"lead_id": "T-RA-0001", "digest": d1}, {"lead_id": "T-RA-0002", "digest": "e" * 64}],
    )
    assert (got["retired"], got["changed"], got["unproven"]) == (0, 1, 1)  # a wrong digest proves nothing
    got = retire_analysed(wconn, ["T-RA-0002"], [])  # no proof at all
    assert (got["retired"], got["unproven"]) == (0, 1)
    got = retire_analysed(wconn, ["T-RA-0002"], [{"lead_id": "T-RA-0001", "digest": d2}])  # another lead's
    assert (got["retired"], got["unproven"]) == (0, 1)
    assert stored(su, "T-RA-0001") and stored(su, "T-RA-0002")
    # the unanalysed path never deletes an analysed lead, proof or not
    with transaction(wconn):
        got = wconn.execute("select worker.retire_leads(%s, %s)", [["T-RA-0002"], Jsonb(OPTS)]).fetchone()[0]
    assert (got["retired"], got["refused_analysed"]) == (0, 1)
    for bad in (
        [{"lead_id": "T-RA-0002"}],
        [{"lead_id": "bad id", "digest": d2}],
        {"not": "a list"},
        [{"lead_id": "T-RA-0002", "digest": d2.upper()}],
    ):
        with pytest.raises(errors.InvalidParameterValue), transaction(wconn):
            wconn.execute(
                "select worker.retire_analysed(%s, %s, %s)", [["T-RA-0002"], Jsonb(bad), Jsonb(OPTS)]
            )
    got = retire_analysed(wconn, ["T-RA-0002"], [{"lead_id": "T-RA-0002", "digest": d2}])
    assert got["retired"] == 1 and not stored(su, "T-RA-0002")


def test_a_keep_reason_appearing_between_candidate_and_delete_keeps_the_lead(su, wconn, worker_url):
    analysed_lead(su, "T-RA-0001")
    analysed_lead(su, "T-RA-0002")
    mirror(su, worker_url)
    proofs = [{"lead_id": lead, "digest": mark_of(su, lead)[0]} for lead in ("T-RA-0001", "T-RA-0002")]
    with transaction(wconn):
        listed = [
            r[0]
            for r in wconn.execute(
                "select lead_id from worker.retention_candidates(true, 10, %s)", [Jsonb(OPTS)]
            ).fetchall()
        ]
    assert listed == ["T-RA-0001", "T-RA-0002"]
    # after the list: a user asks the lead chat about one, the other gets a new call
    su.execute(
        "insert into private.chat_request (user_id, lead_id, client_key, question)"
        " values (%s, 'T-RA-0001', gen_random_uuid(), 'What did they ask?')",
        [USER],
    )
    su.execute(
        "insert into private.call (call_id, lead_id, started_at, duration_ms, connected)"
        " values ('T-RA-0002-C8', 'T-RA-0002', now() - interval '1 day', 300000, true)"
    )
    got = retire_analysed(wconn, listed, proofs)
    assert (got["retired"], got["kept"]) == (0, 2)
    assert stored(su, "T-RA-0001") and stored(su, "T-RA-0002")


def test_the_modes_and_the_hold_flag(su, wconn, worker_url):
    analysed_lead(su, LEAD)
    reads = mirror(su, worker_url)
    assert (
        run_retention(_connect(worker_url), RetentionSettings(mode="on"), reader=reads).get("analysed")
        is None
    )
    assert run_retention(_connect(worker_url), RetentionSettings(), reader=reads) == {"mode": "off"}
    assert reads.proof_calls == [] and stored(su)
    dry = run_retention(_connect(worker_url), RetentionSettings(analysed_mode="dry_run"), reader=reads)
    assert (dry["analysed"]["proven"], dry["analysed"]["retired"], dry["analysed"]["proof"]) == (
        1,
        0,
        "configured",
    )
    assert len(reads.proof_calls) == 1 and stored(su)  # the dry run runs the read-only proof query
    blind = run_retention(_connect(worker_url), RetentionSettings(analysed_mode="dry_run"), reader=None)
    assert (blind["analysed"]["proof"], blind["analysed"]["unproven"]) == ("not configured", 1)
    # an allowance used up stops the analysed part for the night, nothing deleted
    reads.fail = TotalBytesCapExceeded("archive allowance used up")
    got = run_retention(_connect(worker_url), ON, reader=reads, archive_check=KEPT)["analysed"]
    assert (got["stopped"], got["retired"]) == ("bq_day_spent", 0) and stored(su)
    su.execute("update private.app_flag set value = 'true' where name = 'retention_hold'")
    got = retire_analysed(wconn, [LEAD], [{"lead_id": LEAD, "digest": mark_of(su)[0]}])
    assert got == {"held": True, "asked": 1, "retired": 0} and stored(su)
    got = run_retention(_connect(worker_url), ON, reader=reads, archive_check=KEPT)
    assert got["held"] is True and got["analysed"]["retired"] == 0 and stored(su)
    row = su.execute(
        "select detail from private.sync_state where lane = 'housekeeping' and source = 'retention'"
    ).fetchone()[0]
    assert row["analysed"]["held"] is True and "records" in row


# ------------------------------------------------------------------ the restore's other outcomes
def _retired(su, worker_url, lead_id: str = LEAD) -> FakeArchiveReads:
    analysed_lead(su, lead_id)
    reads = mirror(su, worker_url)
    assert (
        run_retention(_connect(worker_url), ON, reader=reads, archive_check=KEPT)["analysed"]["retired"] == 1
    )
    return reads


def _back(su, wconn, lead_id: str = LEAD, *, asked_hours: int = 0) -> None:
    """The lead stored again (as a facts run does) and its restore asked for."""
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage, entry_date) values (%s, 'fu',"
        " 'followup', %s)",
        [lead_id, TODAY],
    )
    for n in (1, 2, 3):
        su.execute(
            "insert into private.call (call_id, lead_id, started_at, duration_ms, connected)"
            " values (%s, %s, %s, 400000, true)",
            [f"{lead_id}-C{n}", lead_id, call_start(lead_id, n)],
        )
    with transaction(wconn):
        wconn.execute("select worker.restore_mark_pending(%s)", [[lead_id]])
    if asked_hours:
        su.execute(
            "update private.lead_retired set restore_asked_at = now() - make_interval(hours => %s)"
            " where lead_id = %s",
            [asked_hours, lead_id],
        )


def test_a_read_failure_keeps_the_restore_pending_and_counts_a_try(su, wconn, worker_url):
    reads = _retired(su, worker_url)
    _back(su, wconn)
    reads.fail = RuntimeError("the warehouse did not answer")
    out = restore_pending(wconn, reads, RestoreSettings())
    assert out["read_failed"] == 1 and out["pending"] == 1
    kept = record(su)
    assert (kept["restore_state"], kept["restore_tries"], kept["restore_error"]) == (
        "pending",
        1,
        "read_error",
    )
    out = restore_pending(wconn, reads, RestoreSettings())
    assert out["restored"] == 1 and record(su) is None


def _repairable_rows(reads: FakeArchiveReads, reason: str) -> None:
    """The archive row made to give an answer an operator can repair."""
    row = reads.rows[0]
    if reason == "archive_row_missing":  # the archive object points at a recreated table, say
        reads.rows.clear()
        return
    doc = parse_doc(row["doc_json"])
    if reason == "schema_unknown":  # this code is older than the archive
        doc["schema_version"] = 2
    else:  # rejected: a row a later constraint refuses
        doc["items"][0]["kind"] = "bogus"
    text = canonical(doc)
    row["doc_json"], row["content_digest"] = text, digest(text)


@pytest.mark.parametrize("reason", ["archive_row_missing", "schema_unknown", "rejected"])
def test_an_answer_an_operator_can_repair_keeps_the_restore_pending(su, wconn, worker_url, reason):
    reads = _retired(su, worker_url)
    _back(su, wconn)
    good = [dict(r) for r in reads.rows]
    _repairable_rows(reads, reason)
    if reason != "archive_row_missing":  # the record points at that row
        su.execute("update private.lead_retired set content_digest = %s", [reads.rows[0]["content_digest"]])
    su.execute(
        "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, state, reason,"
        " source_call_at,"
        " first_seen_at) values (%s, 'T-RA-TX9', %s, 'pending_lead', 'restore_pending', now(),"
        " now() - interval '3 days')",
        [f"{LEAD}-C1", LEAD],
    )
    su.execute(
        "insert into private.india_lead_id (lead_id, in_working_set, seen_at) values (%s, false, now())",
        [LEAD],
    )
    out = restore_pending(wconn, reads, RestoreSettings())
    assert out["failed"] == {} and out["held"] == {reason: 1}
    kept = record(su)
    assert (kept["restore_state"], kept["restore_error"]) == ("pending", reason)
    assert su.execute("select count(*) from private.lead_item where lead_id = %s", [LEAD]).fetchone()[0] == 0
    with transaction(wconn):
        counts = wconn.execute("select worker.retired_counts(false)").fetchone()[0]
    assert counts["pending_stuck"] == 1  # /healthz warns at the first such answer, not after 6 hours
    assert counts["row_missing"] == (1 if reason == "archive_row_missing" else 0)
    poller.recheck_open(wconn)
    held = su.execute("select reason from private.transcript_seen where transcript_id = 'T-RA-TX9'")
    assert held.fetchone()[0] == "restore_pending"  # its transcripts stay held
    # the operator repairs it: the next pass restores it
    reads.rows = good
    su.execute("update private.lead_retired set content_digest = %s", [good[0]["content_digest"]])
    assert restore_pending(wconn, reads, RestoreSettings())["restored"] == 1 and record(su) is None


def test_only_a_definite_answer_fails_at_once_and_the_manual_command_can_retry(su, wconn, worker_url):
    reads = _retired(su, worker_url)
    _back(su, wconn)
    # the lead got a new analysis meanwhile: conflict, at once (no merge)
    su.execute('insert into private.lead_insight (lead_id, card) values (%s, \'{"summary": "new"}\')', [LEAD])
    out = restore_pending(wconn, reads, RestoreSettings())
    assert out["failed"] == {"conflict": 1} and record(su)["restore_state"] == "failed"
    assert su.execute("select count(*) from private.lead_item where lead_id = %s", [LEAD]).fetchone()[0] == 0
    with transaction(wconn):
        counts = wconn.execute("select worker.retired_counts(false)").fetchone()[0]
    assert counts["failed"] == 1 and counts["failed_today"] == {"conflict": 1}
    assert restore_pending(wconn, reads, RestoreSettings()).get("asked") == 0  # failed: not retried
    assert restore_one(wconn, reads, LEAD) == {"result": "conflict"}
    su.execute("delete from private.lead_insight where lead_id = %s", [LEAD])
    got = restore_one(wconn, reads, LEAD)
    assert got["result"] == "restored" and got["exact"] is True and record(su) is None
    assert restore_one(wconn, reads, LEAD) == {"result": "no_record"}


def test_the_expiry_makes_one_last_read_first(su, wconn, worker_url):
    leads = ["T-RA-0001", "T-RA-0002"]
    reads = _many_retired(su, worker_url, leads)
    _back_many(su, wconn, leads)
    su.execute("update private.lead_retired set restore_asked_at = now() - interval '49 hours'")
    # one row came back in time, the other is still missing
    reads.rows = [r for r in reads.rows if r["lead_id"] == "T-RA-0001"]
    out = restore_pending(wconn, reads, RestoreSettings())
    assert (out["last_reads"], out["restored"], out["wait_expired"]) == (2, 1, 1)
    assert record(su, "T-RA-0001") is None
    assert (record(su, "T-RA-0002")["restore_state"], record(su, "T-RA-0002")["restore_error"]) == (
        "failed",
        "wait_expired",
    )
    # held: no last read, the expiry still runs
    _back_many(su, wconn, [])
    su.execute(
        "update private.lead_retired set restore_state = 'pending', restore_error = null,"
        " restore_failed_at = null where lead_id = 'T-RA-0002'"
    )
    reads.fetch_calls.clear()
    out = restore_pending(wconn, reads, RestoreSettings(mode="hold"))
    assert (out["wait_expired"], reads.fetch_calls) == (1, [])


def test_a_tampered_row_and_a_newer_schema_fail_before_anything_is_written(su, wconn, worker_url):
    reads = _retired(su, worker_url)
    _back(su, wconn)
    original = reads.rows[0]["doc_json"]
    reads.rows[0]["doc_json"] = original.replace("I feel stuck", "I feel great")
    assert restore_pending(wconn, reads, RestoreSettings())["failed"] == {"corrupt": 1}
    su.execute("update private.lead_retired set restore_state = 'pending', restore_error = null")
    reads.rows[0]["doc_json"] = original
    reads.rows[0]["content_digest"] = "f" * 64
    # the fetch asks for exactly the (lead, digest) the record points to: a row of another digest is
    # not that row, so the record waits for the row (repairable), still pending
    assert restore_pending(wconn, reads, RestoreSettings())["held"] == {"archive_row_missing": 1}
    assert record(su)["restore_state"] == "pending"
    assert su.execute("select count(*) from private.lead_item where lead_id = %s", [LEAD]).fetchone()[0] == 0


def test_the_database_checks_the_texts_digest_before_it_parses_it(su, wconn, worker_url):
    reads = _retired(su, worker_url)
    _back(su, wconn)
    text = reads.rows[0]["doc_json"]

    def call(lead_id, doc_text):
        with transaction(wconn):
            return wconn.execute(
                "select worker.restore_lead_analysis(%s, %s)", [lead_id, doc_text]
            ).fetchone()[0]

    # the text must hash to the record's digest: one changed character is refused, nothing parsed
    assert call(LEAD, text.replace("I feel stuck", "I feel great")) == {
        "restored": False,
        "error": "digest_mismatch",
    }
    assert call(LEAD, "not json at all") == {"restored": False, "error": "digest_mismatch"}
    # a text that does hash to the record's digest but is not this lead's document
    other = text.replace(LEAD, "T-RA-OTHER")
    su.execute(
        "update private.lead_retired set content_digest = %s where lead_id = %s",
        [hashlib.sha256(other.encode()).hexdigest(), LEAD],
    )
    assert call(LEAD, other) == {"restored": False, "error": "bad_doc"}
    su.execute(
        "update private.lead_retired set content_digest = %s, restore_state = null,"
        " restore_asked_at = null where lead_id = %s",
        [hashlib.sha256(text.encode()).hexdigest(), LEAD],
    )
    assert call(LEAD, text) == {"restored": False, "error": "not_pending"}
    assert call("T-RA-NONE", text) == {"restored": False, "error": "no_record"}
    assert su.execute("select count(*) from private.lead_item where lead_id = %s", [LEAD]).fetchone()[0] == 0


def test_the_wait_expires_and_releases_the_transcripts(su, wconn, worker_url):
    _retired(su, worker_url)
    _back(su, wconn, asked_hours=49)
    su.execute(
        "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, state, reason,"
        " source_call_at,"
        " first_seen_at) values (%s, 'T-RA-TXN', %s, 'pending_lead', 'restore_pending', now(),"
        " now() - interval '50 hours')",
        [f"{LEAD}-C1", LEAD],
    )
    # held mode reads nothing, but the wait still runs out
    out = restore_pending(wconn, None, RestoreSettings(mode="hold"))
    assert (out["wait_expired"], out["skipped"]) == (1, "hold")
    assert (record(su)["restore_state"], record(su)["restore_error"]) == ("failed", "wait_expired")
    poller.recheck_open(wconn)
    state = su.execute("select state, reason from private.transcript_seen where transcript_id = 'T-RA-TXN'")
    assert state.fetchone() != ("pending_lead", "restore_pending")


def test_hold_and_the_day_cap_read_nothing(su, wconn, worker_url):
    reads = _retired(su, worker_url)
    _back(su, wconn)
    assert restore_pending(wconn, reads, RestoreSettings(mode="hold"))["skipped"] == "hold"
    assert restore_pending(wconn, None, RestoreSettings())["skipped"] == "not configured"
    su.execute(
        "insert into private.sync_state (lane, source, detail) values ('facts', 'restore', %s)"
        " on conflict (lane, source) do update set detail = excluded.detail",
        [Jsonb({"day": TODAY.isoformat(), "done": 5})],
    )
    assert restore_pending(wconn, reads, RestoreSettings(day_max=5))["skipped"] == "day_max"
    assert reads.fetch_calls == [] and record(su)["restore_state"] == "pending"
    out = restore_pending(wconn, reads, RestoreSettings(day_max=6))
    assert out["restored"] == 1
    detail = su.execute("select detail from private.sync_state where lane = 'facts' and source = 'restore'")
    assert detail.fetchone()[0]["done"] == 6


# ------------------------------------------------------------------ the facts sync and the prune
def test_the_facts_sync_clears_unanalysed_records_and_keeps_analysed_ones(su, wconn, worker_url, status_map):
    _retired(su, worker_url)
    su.execute("insert into private.lead_retired (lead_id) values ('T-RA-PLAIN')")
    with transaction(wconn):
        assert wconn.execute("select worker.clear_retired(%s)", [[LEAD, "T-RA-PLAIN"]]).fetchone()[0] == 1
    assert record(su) is not None and record(su, "T-RA-PLAIN") is None
    # mode off: the lead still comes back with its whole history, and its restore is asked for
    report = run_facts_sync(wconn, returning_source(new_call=False), status_map, FactsSettings(), now=T0)
    assert report.ok and stored(su) and report.counts["restore_marked_pending"] == 1
    assert report.counts["retired_cleared"] == 0 and record(su)["restore_state"] == "pending"


def test_the_prune_asks_for_the_restore_of_a_lead_stored_by_another_path(su, wconn, worker_url):
    _retired(su, worker_url)
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage, entry_date) values (%s, 'fu',"
        " 'followup', %s)",
        [LEAD, TODAY],
    )
    with transaction(wconn):
        got = wconn.execute("select worker.prune_india_ids()").fetchone()[0]
    assert (got["retired_stored"], got["restore_marked"]) == (0, 1)
    assert record(su)["restore_state"] == "pending"


def test_a_pending_or_failed_record_keeps_its_lead_and_is_never_overwritten(su, wconn, worker_url):
    _retired(su, worker_url)
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage, entry_date, last_attempt_at)"
        " values (%s, 'fu', 'followup', %s, %s)",
        [LEAD, TODAY - 400 * DAY, T0 - 300 * DAY],
    )
    with transaction(wconn):
        wconn.execute("select worker.restore_mark_pending(%s)", [[LEAD]])
    before = record(su)
    for state in ("pending", "failed"):
        su.execute(
            "update private.lead_retired set restore_state = %s, restore_error = %s where lead_id = %s",
            [state, None if state == "pending" else "wait_expired", LEAD],
        )
        with transaction(wconn):
            got = wconn.execute("select worker.retire_leads(%s, %s)", [[LEAD], Jsonb(OPTS)]).fetchone()[0]
            preview = wconn.execute("select worker.retention_preview(%s, %s)", [[], Jsonb(OPTS)]).fetchone()[
                0
            ]
            listed = wconn.execute(
                "select count(*) from worker.retention_candidates(false, 10, %s)", [Jsonb(OPTS)]
            ).fetchone()[0]
        assert (got["retired"], got["kept"], listed) == (0, 1, 0) and stored(su)
        assert preview["kept"] == {"restore": 1}
        assert (
            record(su)["content_digest"] == before["content_digest"] and record(su)["restore_state"] == state
        )
    # the analysed path keeps it too, even with a proof for its digest
    su.execute(
        "insert into private.lead_item (item_id, lead_id, kind, method) values ('T-RA-NEW', %s,"
        " 'question', 'read')",
        [LEAD],
    )
    got = retire_analysed(wconn, [LEAD], [{"lead_id": LEAD, "digest": before["content_digest"]}])
    assert (got["retired"], got["kept"]) == (0, 1) and record(su)["restore_state"] == "failed"


# ------------------------------------------------------------------ erasure, reach, the down file
def test_an_erasure_deletes_the_record_and_its_text_free_rows(su, wconn, worker_url):
    _retired(su, worker_url)
    assert su.execute("select count(*) from private.retired_exchange").fetchone()[0] == 2
    su.execute("insert into private.erasure_suppression (lead_id, requested_by) values (%s, 'ops')", [LEAD])
    assert (
        record(su) is None and su.execute("select count(*) from private.retired_exchange").fetchone()[0] == 0
    )


def test_the_records_are_reached_only_through_the_worker_functions(su, wconn, worker_url):
    _retired(su, worker_url)
    for statement in (
        "select * from private.lead_retired",
        "select * from private.retired_exchange",
        "delete from private.retired_exchange",
    ):
        with pytest.raises(errors.InsufficientPrivilege), transaction(wconn):
            wconn.execute(statement)
    with transaction(wconn):
        counts = wconn.execute("select worker.retired_counts(true)").fetchone()[0]
    assert (counts["records"], counts["analysed"], counts["pending"]) == (1, 1, 0)
    assert counts["mirror_lag"] == {"unmarked": 0, "behind": 0}


MIGRATION = "20261224003100_retire_analysed.sql"
SUPABASE = Path(__file__).resolve().parents[3] / "supabase"


def test_the_down_file_refuses_while_analysed_records_exist_and_round_trips(su, worker_url):
    def present() -> tuple:
        return (
            su.execute("select to_regclass('private.retired_exchange')").fetchone()[0],
            su.execute(
                "select count(*) from pg_proc where proname in ('retire_analysed', 'restore_lead_analysis',"
                " 'retired_erase')"
            ).fetchone()[0],
            su.execute(
                "select count(*) from information_schema.columns where table_schema = 'private'"
                " and table_name = 'lead_retired'"
            ).fetchone()[0],
        )

    up = present()
    assert up == ("private.retired_exchange", 3, 20)
    down = (SUPABASE / "migrations_down" / MIGRATION).read_text(encoding="utf-8")
    with su.transaction(force_rollback=True):
        su.execute(down)
        assert present() == (None, 0, 2)
        su.execute((SUPABASE / "migrations" / MIGRATION).read_text(encoding="utf-8"))
        assert present() == up
    _retired(su, worker_url)
    with pytest.raises(errors.ObjectNotInPrerequisiteState), su.transaction(force_rollback=True):
        su.execute(down)
    assert present() == up


# ------------------------------------------------------------------ writes racing the delete
PAUSE_S = 2


def _pause_inside_the_delete(su) -> None:
    """A pause between the checks and the delete of `worker.retire_analysed`: it fires when the
    removal record is written, after every lock and check of the call."""
    su.execute(
        "create or replace function public.t_retire_pause() returns trigger language plpgsql as"
        f" $$ begin perform pg_sleep({PAUSE_S}); return new; end $$"
    )
    su.execute(
        "create trigger t_retire_pause before insert on private.lead_retired"
        " for each row execute function public.t_retire_pause()"
    )


def _no_pause(su) -> None:
    su.execute("drop trigger if exists t_retire_pause on private.lead_retired")
    su.execute("drop function if exists public.t_retire_pause()")


WRITES = {
    # a user marks a promise (as api.mark_promise does: no lock on the lead)
    "promise_mark": (
        "insert into private.promise_mark (lead_id, promise_key, marked_by, mark)"
        " values ('T-RA-0001', 'K1', '00000000-0000-0000-0000-00000000000d', 'sent')"
    ),
    # the card is rewritten (as an analysis or an import does)
    "card": 'update private.lead_insight set card = \'{"summary": "rewritten"}\' where lead_id ='
    " 'T-RA-0001'",
    # a call gets a new transcript (as the queue does)
    "transcript": "update private.call set transcript_id = 'T-RA-TXN' where call_id = 'T-RA-0001-C1'",
}


def test_a_write_racing_the_delete_waits_and_then_fails_cleanly(su, wconn, worker_url, hub_db):
    import threading
    import time

    import psycopg

    analysed_lead(su, LEAD)
    mirror(su, worker_url)
    digest = mark_of(su)[0]
    outcome: dict[str, object] = {}
    _pause_inside_the_delete(su)
    try:

        def retire() -> None:
            outcome["retire"] = retire_analysed(wconn, [LEAD], [{"lead_id": LEAD, "digest": digest}])

        def write(name: str, sql: str) -> None:
            with psycopg.connect(hub_db[0], autocommit=True) as other:
                other.execute("set statement_timeout = '20s'")
                started = time.monotonic()
                try:
                    cur = other.execute(sql)
                    outcome[name] = ("rows", cur.rowcount, time.monotonic() - started)
                except psycopg.Error as exc:
                    outcome[name] = (type(exc).__name__, None, time.monotonic() - started)

        deleting = threading.Thread(target=retire)
        deleting.start()
        time.sleep(PAUSE_S / 3)  # inside the pause: every lock is held, every check done
        writers = [threading.Thread(target=write, args=item) for item in WRITES.items()]
        for w in writers:
            w.start()
        for t in (deleting, *writers):
            t.join(30)
    finally:
        _no_pause(su)
    assert outcome["retire"]["retired"] == 1 and not stored(su)
    # each write waited for the delete, then found nothing to change: nothing unarchived was lost
    kind, _, waited = outcome["promise_mark"]
    assert kind == "ForeignKeyViolation" and waited >= PAUSE_S / 3
    for name in ("card", "transcript"):
        assert outcome[name][:2] == ("rows", 0) and outcome[name][2] >= PAUSE_S / 3, name
    assert su.execute("select count(*) from private.promise_mark").fetchone()[0] == 0


def test_a_row_another_transaction_holds_keeps_the_lead(su, wconn, worker_url, hub_db):
    import psycopg

    analysed_lead(su, LEAD)
    mirror(su, worker_url)
    digest = mark_of(su)[0]
    for name, sql in WRITES.items():
        other = psycopg.connect(hub_db[0])  # a write in flight: its row is locked until it ends
        try:
            other.execute(sql)
            got = retire_analysed(wconn, [LEAD], [{"lead_id": LEAD, "digest": digest}])
            assert (got["retired"], got["locked_elsewhere"]) == (0, 1), name
        finally:
            other.rollback()
            other.close()
    assert stored(su)
    assert retire_analysed(wconn, [LEAD], [{"lead_id": LEAD, "digest": digest}])["retired"] == 1


# ------------------------------------------------------------------ archive reads at scale
def _many_retired(su, worker_url, leads: list[str]) -> FakeArchiveReads:
    for lead in leads:
        analysed_lead(su, lead)
    reads = mirror(su, worker_url)
    assert run_retention(_connect(worker_url), ON, reader=reads, archive_check=KEPT)["analysed"][
        "retired"
    ] == len(leads)
    return reads


def _back_many(su, wconn, leads: list[str]) -> None:
    for lead in leads:
        _back(su, wconn, lead)


def test_restore_reads_one_day_at_a_time(su, wconn, worker_url):
    leads = ["T-RA-0001", "T-RA-0002", "T-RA-0003", "T-RA-0004"]
    reads = _many_retired(su, worker_url, leads)
    _back_many(su, wconn, leads)
    # their marks on two different days
    for r in reads.rows:
        if r["lead_id"] in ("T-RA-0003", "T-RA-0004"):
            r["archived_at"] -= timedelta(days=40)
    su.execute(
        "update private.lead_retired set archived_at = archived_at - interval '40 days'"
        " where lead_id in ('T-RA-0003', 'T-RA-0004')"
    )
    out = restore_pending(wconn, reads, RestoreSettings())
    assert out["restored"] == 4 and out["failed"] == {}
    assert sorted(ids for ids, _ in reads.fetch_calls) == [
        ["T-RA-0001", "T-RA-0002"],
        ["T-RA-0003", "T-RA-0004"],
    ]
    assert len({day for _, day in reads.fetch_calls}) == 2  # one day partition a read


def test_a_read_refused_for_size_keeps_the_restore_pending_and_says_why(su, wconn, worker_url):
    reads = _retired(su, worker_url)
    _back(su, wconn)
    reads.max_ids = 0  # the day's partition is over the per-query cap: every read of it is refused
    out = restore_pending(wconn, reads, RestoreSettings())
    assert out["failed"] == {} and out["read_too_large"] == 1 and len(reads.fetch_calls) == 1  # no split
    kept = record(su)
    assert (kept["restore_state"], kept["restore_error"], kept["restore_tries"]) == (
        "pending",
        "read_too_large",
        1,
    )
    with transaction(wconn):
        counts = wconn.execute("select worker.retired_counts(false)").fetchone()[0]
    assert counts["pending_too_large"] == 1


def test_read_errors_keep_the_restore_pending_until_the_wait_runs_out(su, wconn, worker_url):
    leads = ["T-RA-0001", "T-RA-0002"]
    reads = _many_retired(su, worker_url, leads)
    _back_many(su, wconn, leads)
    su.execute(
        "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, state, reason,"
        " source_call_at, first_seen_at) values ('T-RA-0001-C9', 'T-RA-TX9', 'T-RA-0001', 'pending_lead',"
        " 'restore_pending', now(), now() - interval '3 days')"
    )
    su.execute(
        "insert into private.india_lead_id (lead_id, in_working_set, seen_at) values ('T-RA-0001',"
        " false, now())"
    )
    su.execute("update private.lead_retired set restore_tries = 3 where lead_id = 'T-RA-0001'")
    # the queue: fewest tries first, then oldest asked
    with transaction(wconn):
        first = wconn.execute("select lead_id from worker.restore_pending_list(1)").fetchone()[0]
    assert first == "T-RA-0002"
    # the allowance: the leads wait, no try is counted
    reads.fail = TotalBytesCapExceeded("archive allowance used up (invented)")
    out = restore_pending(wconn, reads, RestoreSettings())
    assert out["stopped"] == "bq_day_spent" and record(su, "T-RA-0002")["restore_tries"] == 0
    # five read errors: still pending, tries counted, the transcript still held
    reads.fail_always = RuntimeError("the warehouse did not answer (invented)")
    for _ in range(5):
        restore_pending(wconn, reads, RestoreSettings())
    for lead, tries in (("T-RA-0001", 8), ("T-RA-0002", 5)):
        kept = record(su, lead)
        assert (kept["restore_state"], kept["restore_error"], kept["restore_tries"]) == (
            "pending",
            "read_error",
            tries,
        )
    poller.recheck_open(wconn)
    held = su.execute("select state, reason from private.transcript_seen where call_id = 'T-RA-0001-C9'")
    assert held.fetchone() == ("pending_lead", "restore_pending")
    with transaction(wconn):
        counts = wconn.execute("select worker.retired_counts(false)").fetchone()[0]
    assert counts["pending_stuck"] == 2  # /healthz: restore_pending_long
    # only the one wait fails it, and then the transcript goes on
    su.execute("update private.lead_retired set restore_asked_at = now() - interval '49 hours'")
    out = restore_pending(wconn, reads, RestoreSettings())
    assert out["wait_expired"] == 2 and record(su, "T-RA-0001")["restore_state"] == "failed"
    poller.recheck_open(wconn)
    released = su.execute("select reason from private.transcript_seen where call_id = 'T-RA-0001-C9'")
    assert released.fetchone()[0] != "restore_pending"


def test_a_restore_pass_stops_reading_at_its_time_limit(su, wconn, worker_url):
    from hub_worker.archive.restore import PASS_SECONDS

    leads = ["T-RA-0001", "T-RA-0002"]
    reads = _many_retired(su, worker_url, leads)
    _back_many(su, wconn, leads)
    su.execute(
        "update private.lead_retired set archived_at = archived_at - interval '40 days' where"
        " lead_id = 'T-RA-0002'"
    )
    for r in reads.rows:
        if r["lead_id"] == "T-RA-0002":
            r["archived_at"] -= timedelta(days=40)
    ticks = iter([0.0, 0.0, PASS_SECONDS + 1.0])  # the deadline, the first day's read, then too late
    out = restore_pending(wconn, reads, RestoreSettings(), clock=lambda: next(ticks))
    assert (out["restored"], out["stopped"], len(reads.fetch_calls)) == (1, "out_of_time", 1)
    assert out["pending"] == 1  # the other waits for the next pass


def test_a_proof_refused_for_size_and_the_time_budget_leave_leads_unproven(su, wconn, worker_url):
    analysed_lead(su, LEAD)
    reads = mirror(su, worker_url)
    reads.max_ids = 0
    got = run_retention(_connect(worker_url), ON, reader=reads, archive_check=KEPT)["analysed"]
    assert (got["too_large"], got["unproven"], got["retired"]) == (1, 1, 0) and len(reads.proof_calls) == 1
    row = su.execute(
        "select detail -> 'analysed' ->> 'too_large' from private.sync_state"
        " where lane = 'housekeeping' and source = 'retention'"
    ).fetchone()
    assert row[0] == "1"  # read by the monitor: /healthz archive_query_cap_low
    reads.max_ids = None
    ticks = iter([0.0, 0.0, 9999.0, 9999.0])  # the step's deadline, the batch's look, then before the query
    got = run_retention(_connect(worker_url), ON, reader=reads, archive_check=KEPT, clock=lambda: next(ticks))
    assert (got["analysed"]["out_of_time"], got["analysed"]["retired"]) == (True, 0) and stored(su)


def test_a_failed_or_partial_restore_is_given_up_by_hand_only_for_a_stored_lead(su, wconn, worker_url):
    from hub_worker.__main__ import restore_drop
    from hub_worker.archive.restore import drop_one
    from hub_worker.db import load_db_settings

    reads = _retired(su, worker_url)
    assert drop_one(wconn, LEAD) == {"dropped": False, "reason": "not_failed_or_partial"}  # not even back
    _back(su, wconn)
    assert drop_one(wconn, LEAD)["reason"] == "not_failed_or_partial"  # pending: never dropped
    su.execute(
        "update private.lead_retired set restore_state = 'failed', restore_error = 'wait_expired',"
        " restore_failed_at = now()"
    )
    del reads
    lines: list[str] = []
    db = load_db_settings({"HUB_DATABASE_URL": worker_url})
    assert restore_drop(LEAD, db, out=lines.append) == 0
    # what is given up is printed first, then the record is deleted
    assert (
        "giving up a failed restore (reason wait_expired" in lines[0] and "2 text-free exchanges" in lines[0]
    )
    assert "archive day 20" in lines[0] and lines[1] == "restore drop: the removal record is deleted"
    assert LEAD not in lines[0]  # what is given up, never which lead or any text
    assert (
        record(su) is None and su.execute("select count(*) from private.retired_exchange").fetchone()[0] == 0
    )
    assert stored(su)  # the lead stays, only the record goes
    assert restore_drop(LEAD, db, out=lines.append) == 1 and "refused (no_record)" in lines[-1]
    assert drop_one(wconn, "T-RA-NONE") == {"dropped": False, "reason": "no_record"}


# ------------------------------------------------------------------ the night keeps going
def test_a_proof_read_error_does_not_fail_the_night_and_the_prune_still_runs(su, wconn, worker_url):
    analysed_lead(su, LEAD)
    reads = mirror(su, worker_url)
    su.execute(
        "insert into private.india_lead_id (lead_id, in_working_set, seen_at) values ('T-RA-ORPHAN',"
        " false, now())"
    )
    reads.fail = RuntimeError("a query error (invented)")
    got = run_retention(_connect(worker_url), ON, reader=reads, archive_check=KEPT)
    assert got["analysed"]["proof_errors"] == {"RuntimeError": 1} and got["analysed"]["unproven"] == 1
    assert got["orphan_india_ids_deleted"] == 1 and stored(su)
    # the next night it goes
    assert (
        run_retention(_connect(worker_url), ON, reader=reads, archive_check=KEPT)["analysed"]["retired"] == 1
    )


def test_an_expiring_archive_table_stops_the_analysed_removal(su, wconn, worker_url):
    analysed_lead(su, LEAD)
    reads = mirror(su, worker_url)
    writer = ready_writer()
    writer.expiring[CONFIG.table] = "partition expiration"
    tables = ArchiveTables(CONFIG, writer)
    got = run_retention(_connect(worker_url), ON, reader=reads, archive_check=tables.expiry_problem)
    assert (got["analysed"]["stopped"], got["analysed"]["retired"]) == ("archive_expiring", 0)
    assert reads.proof_calls == [] and stored(su)
    got = run_retention(_connect(worker_url), ON, reader=reads)  # no way to check: nothing removed either
    assert (got["analysed"]["stopped"], got["analysed"]["retired"]) == ("archive_unchecked", 0)
    # the dry run still counts
    dry = run_retention(
        _connect(worker_url),
        RetentionSettings(analysed_mode="dry_run"),
        reader=reads,
        archive_check=tables.expiry_problem,
    )
    assert dry["analysed"]["proven"] == 1
    # and the mirror refuses to send
    from hub_worker.archive.writer import ArchiveExpiring

    with pytest.raises(ArchiveExpiring):
        run_archive_mirror(_connect(worker_url), MIRROR, tables)
    assert writer.loads == []
