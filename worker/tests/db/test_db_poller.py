"""Transcript poller (design 7.3, 7.4) against a real Postgres, as role hub_worker, with the
in-memory transcript source."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, date, datetime, timedelta

import pytest
from factories import add_call, add_india_ids, add_lead, call_state, job_rows

from hub_worker.sources import InMemoryTranscriptSource, TranscriptRow, fetch_window_start
from hub_worker.sync import poller
from hub_worker.sync.poller import CallFact, Decision, Facts, LeadFact, SeenRow, decide
from hub_worker.sync.settings import PollerSettings

NOW0 = datetime(2026, 11, 3, 6, 0, tzinfo=UTC)
S = PollerSettings()


def seen(su) -> dict[tuple[str, str], dict]:
    cur = su.execute(
        "select call_id, transcript_id, hubspot_id, state, reason, closed_at, retries, first_seen_at"
        " from private.transcript_seen"
    )
    names = [d.name for d in cur.description]
    return {(r[0], r[1]): dict(zip(names, r, strict=True)) for r in cur.fetchall()}


def snapshot(su) -> dict[str, list]:
    """Every row (with its row version) of every table a poll can write."""
    out = {}
    for table, order in (
        ("transcript_seen", "call_id, transcript_id"),
        ("analysis_job", "call_id, transcript_id"),
        ("call", "call_id"),
        ("sync_state", "lane, source"),
    ):
        out[table] = su.execute(
            f"select xmin::text, t::text from private.{table} t order by {order}"
        ).fetchall()
    return out


def tx(call_id, transcript_id, lead_id, *, processed, call_at, status="completed"):
    return TranscriptRow(call_id, transcript_id, lead_id, status, processed, call_at)


# ---------------------------------------------------------------------------
# decide(): the pure rule
# ---------------------------------------------------------------------------


def _facts(**kw) -> Facts:
    base = Facts(
        india_ids={"L1"},
        leads={"L1": LeadFact(None, False)},
        calls={"C1": CallFact("L1", NOW0 - timedelta(hours=1), 600_000)},
        qualified={"L1"},
    )
    for k, v in kw.items():
        setattr(base, k, v)
    return base


def _row(**kw) -> SeenRow:
    values = dict(
        call_id="C1",
        transcript_id="t1",
        hubspot_id="L1",
        processing_timestamp=NOW0,
        first_seen_at=NOW0,
        state="pending_lead",
        reason="new",
        transcript_status="completed",
    )
    values.update(kw)
    return SeenRow(**values)


@pytest.mark.parametrize(
    ("row", "facts", "now", "expected"),
    [
        (_row(), _facts(), NOW0, Decision("job_created", None)),
        (
            _row(transcript_status="no_transcript"),
            _facts(),
            NOW0,
            Decision("closed", "transcript_status_no_transcript"),
        ),
        (_row(hubspot_id=None), _facts(), NOW0, Decision("closed", "invalid_lead_id")),
        (_row(hubspot_id="bad id"), _facts(), NOW0, Decision("closed", "invalid_lead_id")),
        (_row(), _facts(suppressed={"L1"}), NOW0, Decision("not_eligible", "erasure_suppressed")),
        (_row(), _facts(india_ids=set()), NOW0, Decision("pending_lead", "unknown_lead")),
        (
            _row(),
            _facts(india_ids=set()),
            NOW0 + timedelta(hours=48),
            Decision("closed", "not_india_or_unknown"),
        ),
        (_row(), _facts(leads={}), NOW0, Decision("pending_lead", "lead_not_loaded")),
        (_row(), _facts(leads={}), NOW0 + timedelta(hours=49), Decision("closed", "lead_not_loaded")),
        (_row(), _facts(leads={"L1": LeadFact(None, True)}), NOW0, Decision("not_eligible", "lead_removed")),
        (_row(), _facts(calls={}), NOW0, Decision("pending_lead", "call_not_loaded")),
        (_row(), _facts(calls={}), NOW0 + timedelta(hours=48), Decision("closed", "call_not_loaded")),
        (
            _row(),
            _facts(calls={"C1": CallFact("L2", NOW0, 1)}),
            NOW0,
            Decision("not_eligible", "call_lead_mismatch"),
        ),
        (_row(), _facts(current={"C1": ("C1", "t2")}), NOW0, Decision("closed", "superseded")),
        # sale on 2 Nov (IST); the call is on 3 Nov 10:30 IST
        (
            _row(),
            _facts(leads={"L1": LeadFact(date(2026, 11, 2), False)}),
            NOW0,
            Decision("not_eligible", "after_sale"),
        ),
        # a call on the sale date itself is kept
        (
            _row(),
            _facts(leads={"L1": LeadFact(date(2026, 11, 3), False)}),
            NOW0,
            Decision("job_created", None),
        ),
        (_row(), _facts(qualified=set()), NOW0, Decision("waiting_qualification", "lead_not_qualified")),
        (_row(), _facts(qualified=set()), NOW0 + timedelta(days=60), Decision("closed", "never_qualified")),
    ],
)
def test_decide(row, facts, now, expected):
    assert decide(row, facts, now, S) == expected


# ---------------------------------------------------------------------------
# poll() against the database
# ---------------------------------------------------------------------------


def _qualified_lead(su, lead_id, call_id, started, minutes=10):
    add_india_ids(su, lead_id)
    add_lead(su, lead_id)
    add_call(su, call_id, lead_id, started, minutes * 60_000)


def test_a_ready_row_becomes_a_job_and_moves_the_watermark(wconn, su):
    _qualified_lead(su, "LA", "LA-1", NOW0 - timedelta(hours=2))
    src = InMemoryTranscriptSource()
    src.add(tx("LA-1", "t1", "LA", processed=NOW0 - timedelta(minutes=5), call_at=NOW0 - timedelta(hours=2)))
    report = poller.poll(wconn, src, now=NOW0)
    assert (report.detected, report.new_rows, report.jobs_created) == (1, 1, 1)
    assert seen(su)[("LA-1", "t1")]["state"] == "job_created"
    job = job_rows(su)[("LA-1", "t1")]
    assert (job["state"], job["priority"], job["lead_id"]) == ("queued", 1, "LA")
    assert call_state(su, "LA-1") == ("analysing", "t1")
    wm = su.execute(
        "select watermark from private.sync_state where lane = 'analysis' and source = 'transcripts'"
    )
    assert wm.fetchone()[0] == NOW0 - timedelta(minutes=5)
    # the first poll had no watermark; the next one asks from the watermark minus the overlap
    poller.poll(wconn, src, now=NOW0 + timedelta(minutes=5))
    assert src.detect_calls[0] == (NOW0 - timedelta(hours=48), None)
    assert src.detect_calls[1] == (
        NOW0 + timedelta(minutes=5) - timedelta(hours=48),
        NOW0 - timedelta(minutes=35),
    )


def test_the_watermark_never_moves_back(wconn, su):
    _qualified_lead(su, "LA", "LA-1", NOW0 - timedelta(hours=2))
    src = InMemoryTranscriptSource()
    src.add(tx("LA-1", "t1", "LA", processed=NOW0, call_at=NOW0 - timedelta(hours=2)))
    poller.poll(wconn, src, now=NOW0)
    # a late-visible row inside the overlap with an older processing time
    src.add(tx("LA-1", "t0", "LA", processed=NOW0 - timedelta(minutes=20), call_at=NOW0 - timedelta(hours=2)))
    poller.poll(wconn, src, now=NOW0 + timedelta(minutes=5))
    wm = su.execute("select watermark from private.sync_state where lane = 'analysis'").fetchone()[0]
    assert wm == NOW0
    assert seen(su)[("LA-1", "t0")]["reason"] == "superseded"


def test_recheck_writes_a_waiting_row_only_when_it_closes(wconn, su):
    src = InMemoryTranscriptSource()
    src.add(tx("U-1", "t1", "UNKNOWN", processed=NOW0, call_at=NOW0))
    _qualified_lead(su, "LA", "LA-1", NOW0 - timedelta(hours=2))
    src.add(tx("LA-1", "t1", "LA", processed=NOW0, call_at=NOW0))
    poller.poll(wconn, src, now=NOW0)
    before = snapshot(su)
    for hours in (1, 2):
        report = poller.recheck_open(wconn, now=NOW0 + timedelta(hours=hours))
        assert report.still_open == 1 and not report.changes
    assert snapshot(su) == before
    assert seen(su)[("U-1", "t1")]["state"] == "pending_lead"
    report = poller.recheck_open(wconn, now=NOW0 + timedelta(hours=48))
    assert report.changes == {"closed": 1}
    rows = seen(su)
    assert rows[("U-1", "t1")]["reason"] == "not_india_or_unknown"
    assert rows[("U-1", "t1")]["closed_at"] == NOW0 + timedelta(hours=48)
    assert {r["retries"] for r in rows.values()} == {0}


def test_rows_without_a_usable_key_are_counted_not_recorded(wconn, su):
    src = InMemoryTranscriptSource()
    src.add(tx("", "t1", "LA", processed=NOW0, call_at=NOW0))
    src.add(tx("C" * 65, "t1", "LA", processed=NOW0, call_at=NOW0))
    report = poller.poll(wconn, src, now=NOW0)
    assert (report.detected, report.rejected, report.new_rows) == (2, 2, 0)
    assert seen(su) == {}


def test_transcript_keys_bound_the_text_fetch(wconn, su):
    from hub_worker.db import queue

    _qualified_lead(su, "LA", "LA-1", NOW0 - timedelta(hours=2))
    src = InMemoryTranscriptSource()
    call_at = NOW0 + timedelta(days=30)  # a mis-dated partition value
    src.add(tx("LA-1", "t1", "LA", processed=NOW0, call_at=call_at), text="short text")
    src.add(tx("LA-1", "t1", "LA", processed=NOW0, call_at=call_at), text="the longer text of the same row")
    poller.poll(wconn, src, now=NOW0)
    batch = queue.claim_batch(wconn, "w1")
    keys = poller.transcript_keys(wconn, batch.jobs)
    assert [(k.call_id, k.transcript_id, k.hubspot_id, k.source_call_at) for k in keys] == [
        ("LA-1", "t1", "LA", call_at)
    ]
    start = fetch_window_start(keys)
    assert start == call_at - timedelta(days=1)
    texts = src.fetch_text(keys, call_window_start=start)
    assert texts[("LA-1", "t1")].text == "the longer text of the same row"


def test_bigquery_source_is_lazy_and_partition_filtered():
    from hub_worker.sources import bigquery as bq

    # importing the source must not import the warehouse library; a fresh interpreter, because
    # another test of this run may already have loaded it
    probe = "import sys, hub_worker.sources.bigquery; sys.exit('google.cloud.bigquery' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", probe], check=False).returncode == 0
    detect = " ".join(bq._DETECT_SQL.split())
    assert "transcript_text" not in detect
    assert "hubspot_call_datetime >= @call_window_start" in detect
    assert "<" not in detect.split("WHERE", 1)[1].replace("@", "")  # no upper bound on the partition
    fetch = " ".join(bq._FETCH_SQL.split())
    for clause in (
        "hubspot_call_datetime >= @call_window_start",
        "hubspot_id IN UNNEST(@hubspot_ids)",
        "call_id IN UNNEST(@call_ids)",
    ):
        assert clause in fetch


def test_bigquery_settings_refuse_a_table_name_that_is_not_an_identifier():
    from hub_worker.config import ConfigError
    from hub_worker.sources.settings import load_bigquery_settings

    env = {"HUB_BQ_PROJECT": "example-project", "HUB_BQ_TRANSCRIPT_TABLE": "example-project.ds.t` OR 1=1 --"}
    with pytest.raises(ConfigError):
        load_bigquery_settings(env)
    env["HUB_BQ_TRANSCRIPT_TABLE"] = "example-project.some_dataset.some_table"
    assert load_bigquery_settings(env).transcript_table == "example-project.some_dataset.some_table"


# ---------------------------------------------------------------------------
# The replay requirement of design 7.3
# ---------------------------------------------------------------------------


def test_replay_every_row_ends_in_a_job_or_closed_with_a_reason(wconn, su):
    m = timedelta(minutes=1)
    h = timedelta(hours=1)
    d = timedelta(days=1)
    src = InMemoryTranscriptSource(clock=NOW0)

    # --- facts in Supabase at the start ---
    _qualified_lead(su, "LA", "LA-1", NOW0 - 3 * h)  # ordinary
    _qualified_lead(su, "LB", "LB-1", NOW0 - 3 * h, minutes=2)  # not qualified yet
    add_india_ids(su, "LD")  # India lead, row not loaded
    _qualified_lead(su, "LE", "LE-0", NOW0 - 2 * d)  # call row LE-1 arrives late
    add_india_ids(su, "LF")
    add_lead(su, "LF", sale_date=(NOW0 - 2 * d).date(), status_bucket="other", stage="enrolled")
    add_call(su, "LF-0", "LF", NOW0 - 3 * d, 600_000)  # before the sale
    add_call(su, "LF-1", "LF", NOW0 - 3 * h, 600_000)  # after the sale
    _qualified_lead(su, "LG", "LG-1", NOW0 - 3 * h)
    su.execute("insert into private.erasure_suppression (lead_id, requested_by) values ('LG', 'admin')")
    _qualified_lead(su, "LH", "LH-1", NOW0 - 3 * h)  # transcription failed
    _qualified_lead(su, "LI", "LI-1", NOW0 - 3 * h)  # re-processed transcript
    _qualified_lead(su, "LJ", "LJ-1", NOW0 - 3 * h, minutes=1)  # never qualifies
    _qualified_lead(su, "LK", "LK-1", NOW0 - 3 * h)  # mis-dated rows
    add_call(su, "LK-2", "LK", NOW0 - 4 * h, 600_000)
    _qualified_lead(su, "LL", "LL-1", NOW0 - 3 * h)  # rows visible late
    add_call(su, "LL-2", "LL", NOW0 - 4 * h, 600_000)

    # --- the source ---
    at = NOW0 - 3 * h
    src.add(tx("LA-1", "t1", "LA", processed=NOW0 - 10 * m, call_at=at))
    src.add(tx("LB-1", "t1", "LB", processed=NOW0 - 10 * m, call_at=at))
    src.add(tx("LC-1", "t1", "LC", processed=NOW0 - 10 * m, call_at=at))  # not an India lead
    src.add(tx("LD-1", "t1", "LD", processed=NOW0 - 10 * m, call_at=at))
    src.add(tx("LE-1", "t1", "LE", processed=NOW0 - 10 * m, call_at=at))
    src.add(tx("LF-0", "t1", "LF", processed=NOW0 - 10 * m, call_at=NOW0 - 3 * d))  # only the sweep sees it
    src.add(tx("LF-1", "t1", "LF", processed=NOW0 - 10 * m, call_at=at))
    src.add(tx("LG-1", "t1", "LG", processed=NOW0 - 10 * m, call_at=at))
    src.add(tx("LH-1", "t1", "LH", processed=NOW0 - 10 * m, call_at=at, status="failed"))
    src.add(tx("LI-1", "t1", "LI", processed=NOW0 - 40 * m, call_at=at))
    src.add(tx("LI-1", "t2", "LI", processed=NOW0 - 9 * m, call_at=at))
    src.add(tx("LI-1", "t0", "LI", processed=NOW0 - 35 * m, call_at=at), visible_at=NOW0 + 10 * m)
    src.add(tx("LJ-1", "t1", "LJ", processed=NOW0 - 10 * m, call_at=at))
    src.add(tx("LK-1", "t1", "LK", processed=NOW0 - 10 * m, call_at=NOW0 + 40 * d))  # future partition
    src.add(tx("LK-2", "t1", "LK", processed=NOW0 - 10 * m, call_at=NOW0 - 10 * d))  # old partition
    # visible late: LL-1 within the watermark overlap, LL-2 beyond it
    src.add(tx("LL-1", "t1", "LL", processed=NOW0 - 20 * m, call_at=at), visible_at=NOW0 + 10 * m)
    src.add(tx("LL-2", "t1", "LL", processed=NOW0 - 2 * h, call_at=at), visible_at=NOW0 + 1 * h)
    src.add(tx("LX-1", "t1", "bad id!", processed=NOW0 - 10 * m, call_at=at))

    # poll 1, the same poll again (changes nothing), and poll 2 (15 minutes later; late rows
    # inside the overlap appear)
    poller.poll(wconn, src, now=NOW0)
    first = snapshot(su)
    poller.poll(wconn, src, now=NOW0)
    assert snapshot(su) == first
    src.clock = NOW0 + 15 * m
    poller.poll(wconn, src, now=src.clock)
    rows = seen(su)
    assert rows[("LL-1", "t1")]["state"] == "job_created"
    assert rows[("LI-1", "t0")]["reason"] == "superseded"
    assert rows[("LB-1", "t1")]["state"] == "waiting_qualification"
    assert rows[("LD-1", "t1")]["reason"] == "lead_not_loaded"
    assert rows[("LE-1", "t1")]["reason"] == "call_not_loaded"
    assert rows[("LC-1", "t1")]["reason"] == "unknown_lead"
    assert ("LK-2", "t1") not in rows and ("LF-0", "t1") not in rows  # outside 48 hours: sweep only

    # an hourly facts sync loads LD's lead and call, LE's late call row and LB's qualifying call
    add_lead(su, "LD")
    add_call(su, "LD-1", "LD", NOW0 - 3 * h, 900_000)
    add_call(su, "LE-1", "LE", NOW0 - 3 * h, 200_000)
    add_call(su, "LB-2", "LB", NOW0 + 30 * m, 720_000)
    src.add(tx("LB-2", "t1", "LB", processed=NOW0 + 50 * m, call_at=NOW0 + 30 * m))
    src.clock = NOW0 + 1 * h
    poller.recheck_open(wconn, now=src.clock)
    poller.poll(wconn, src, now=src.clock)
    rows = seen(su)
    for key in (("LD-1", "t1"), ("LE-1", "t1"), ("LB-1", "t1"), ("LB-2", "t1")):
        assert rows[key]["state"] == "job_created", key
    assert ("LL-2", "t1") not in rows  # visible now, but older than the watermark overlap

    # two days on: unknown leads time out; the nightly sweep finds what the polls could not
    src.clock = NOW0 + 49 * h
    poller.poll(wconn, src, now=src.clock)
    poller.poll(wconn, src, now=src.clock, sweep=True)
    # sixty days on: the lead that never qualified is closed
    src.clock = NOW0 + 61 * d
    poller.recheck_open(wconn, now=src.clock)

    rows = seen(su)
    expected = {
        ("LA-1", "t1"): ("job_created", None),
        ("LB-1", "t1"): ("job_created", None),
        ("LB-2", "t1"): ("job_created", None),
        ("LC-1", "t1"): ("closed", "not_india_or_unknown"),
        ("LD-1", "t1"): ("job_created", None),
        ("LE-1", "t1"): ("job_created", None),
        ("LF-0", "t1"): ("job_created", None),
        ("LF-1", "t1"): ("not_eligible", "after_sale"),
        ("LG-1", "t1"): ("not_eligible", "erasure_suppressed"),
        ("LH-1", "t1"): ("closed", "transcript_status_failed"),
        ("LI-1", "t0"): ("closed", "superseded"),
        ("LI-1", "t1"): ("closed", "superseded"),
        ("LI-1", "t2"): ("job_created", None),
        ("LJ-1", "t1"): ("closed", "never_qualified"),
        ("LK-1", "t1"): ("job_created", None),
        ("LK-2", "t1"): ("job_created", None),
        ("LL-1", "t1"): ("job_created", None),
        ("LL-2", "t1"): ("job_created", None),
        ("LX-1", "t1"): ("closed", "invalid_lead_id"),
    }
    assert {k: (v["state"], v["reason"]) for k, v in rows.items()} == expected
    for key, row in rows.items():
        if row["state"] == "job_created":
            assert row["closed_at"] is None, key
        else:
            assert row["state"] in ("closed", "not_eligible") and row["reason"] and row["closed_at"], key

    jobs = job_rows(su)
    assert set(jobs) == {k for k, v in expected.items() if v[0] == "job_created"}
    assert {j["state"] for j in jobs.values()} == {"queued"}
    assert call_state(su, "LH-1") == ("no_transcript", None)
    assert call_state(su, "LI-1") == ("analysing", "t2")
    assert call_state(su, "LF-1") == ("logged", None)

    # the same poll twice changes nothing (nor does the same sweep, nor the same re-check)
    before = snapshot(su)
    poller.poll(wconn, src, now=src.clock)
    poller.poll(wconn, src, now=src.clock)
    poller.poll(wconn, src, now=src.clock, sweep=True)
    assert snapshot(su) == before
