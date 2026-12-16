"""The caption check command and `sync.poller.would_queue` against a real Postgres as role hub_worker:
the poller's own decision for the rows the check reads (and nothing written), the staff list read
with the roster and dropped by the same invalidate, the left-out counts, the ROLES UNCLEAR line, the
staff label candidates, the listed staff in effect, the byte stop, and the names census. In-memory
source; invented ids, names and text only."""

from __future__ import annotations

import csv
import json
import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from captions_fixtures import Cue, conversation, vtt
from factories import add_call, add_india_ids, add_lead

from hub_worker.captions import __main__ as cli
from hub_worker.captions import convert as conv
from hub_worker.captions.ids import caption_id
from hub_worker.captions.reader import DbPeople, staff_file
from hub_worker.captions.settings import CaptionSettings
from hub_worker.config import load_settings
from hub_worker.db import connect
from hub_worker.sources import InMemoryTranscriptSource, TranscriptRow
from hub_worker.sync import poller
from hub_worker.sync.settings import PollerSettings

NOW = datetime(2026, 11, 3, 6, 0, tzinfo=UTC)
S = PollerSettings()
NAMES = ("Zorvan", "Quillet", "Mira", "Testlead", "Orvel", "Pobble", "Tessa", "Fennick", "Ilvy", "Dunmere",
         "Faxen", "Lisk", "Selka", "Trask", "Advi", "Sorname")  # fmt: skip


def snapshot(su) -> tuple:
    return (
        su.execute(
            "select call_id, transcript_id, state, reason from private.transcript_seen order by 1, 2"
        ).fetchall(),
        su.execute("select call_id, transcript_id, state from private.analysis_job order by 1, 2").fetchall(),
        su.execute("select call_id, analysis_state, transcript_id from private.call order by 1").fetchall(),
    )


def people_world(su) -> int:
    for email, name in (
        ("zorvan.quillet@example.org", "Zorvan Quillet"),
        ("advi.sorname@example.org", "Advi Sorname"),
    ):
        su.execute("insert into private.person (email, name) values (%s, %s)", [email, name])
    return int(su.execute("select person_id from private.person where name = 'Zorvan Quillet'").fetchone()[0])


def lead(
    su, lead_id: str, *calls: str, advisor: int | None = None, at: datetime = NOW - timedelta(days=2)
) -> None:
    add_lead(su, lead_id)
    add_india_ids(su, lead_id)
    su.execute("update private.lead set owner_person_id = (select person_id from private.person"
               " where name = 'Advi Sorname') where lead_id = %s", [lead_id])  # fmt: skip
    for c in calls:
        add_call(su, c, lead_id, at)
        if advisor is not None:
            su.execute("update private.call set pa_person_id = %s where call_id = %s", [advisor, c])


def cap_row(
    call: str, lead_id: str, processed: datetime = NOW - timedelta(days=1), at=NOW - timedelta(days=2)
):
    return TranscriptRow(call, None, lead_id, "completed", processed, at)  # type: ignore[arg-type]


# ------------------------------------------------------------------ would_queue


def test_would_queue_gives_the_pollers_own_decisions_and_writes_nothing(wconn, su):
    people_world(su)
    at, processed = NOW - timedelta(hours=20), NOW - timedelta(hours=10)  # inside the poll's window
    lead(su, "L1", "C1", "C2", "C3", at=at)
    lead(su, "L2", "C4", at=at)
    su.execute(
        "update private.lead set sale_date = %s where lead_id = 'L2'", [(NOW - timedelta(days=5)).date()]
    )
    lead(su, "L3")
    add_call(su, "C6", "L3", at, duration_ms=60_000)  # the lead never qualifies

    def row(call: str, lead_id: str) -> TranscriptRow:
        return TranscriptRow(call, caption_id(call, processed), lead_id, "completed", processed, at)

    rows = [
        row("C1", "L1"),  # queued
        row("C2", "L1"),  # a real transcript wins
        row("C4", "L2"),  # after the sale
        row("C5", "L1"),  # no call row
        row("C6", "L3"),  # not qualified
        row("C9", "L9"),  # an unknown lead
    ]
    real = TranscriptRow("C2", "t-real", "L1", "completed", NOW - timedelta(days=3), at)
    before = snapshot(su)
    got = poller.would_queue(wconn, rows, NOW, S, context=[real])
    assert snapshot(su) == before  # nothing written
    assert [r.call_id for r in got.queued] == ["C1"] and got.short == 0
    assert got.left_out == {"superseded": 1, "after_sale": 1, "call_not_loaded": 1, "lead_not_qualified": 1,
                            "unknown_lead": 1}  # fmt: skip
    # the poller itself, with the mode on, decides the same for the same rows
    src = InMemoryTranscriptSource(captions_mode="on")
    for r in rows:
        src.add(TranscriptRow(r.call_id, None, r.hubspot_id, r.status, r.processing_timestamp,  # type: ignore[arg-type]
                              r.source_call_at), "WEBVTT")  # fmt: skip
    src.add(real, "a real transcript")
    poller.poll(wconn, src, S, now=NOW, captions=CaptionSettings(mode="on"))
    seen = {(c, t): (state, reason) for c, t, state, reason in snapshot(su)[0]}
    for r in rows:
        state, reason = seen[(r.call_id, r.transcript_id)]
        if r.call_id == "C1":
            assert state == "job_created"
        else:
            assert got.left_out[reason] >= 1, (r.call_id, reason)


def test_would_queue_counts_a_short_call(wconn, su):
    people_world(su)
    lead(su, "L1", "C1")
    add_call(su, "C2", "L1", NOW - timedelta(days=2), duration_ms=120_000)
    rows = [
        TranscriptRow(c, caption_id(c, NOW), "L1", "completed", NOW, NOW - timedelta(days=2))
        for c in ("C1", "C2")
    ]
    got = poller.would_queue(wconn, rows, NOW, S)
    assert len(got.queued) == 2 and got.short == 1


# ------------------------------------------------------------------ the staff list with the roster


def test_the_staff_list_is_read_with_the_roster_and_dropped_by_the_same_invalidate(
    wconn, su, worker_url, tmp_path
):
    people_world(su)
    path = staff_file(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"version": 1, "people": [{"labels": ["Orvel Pobble"]}]}), encoding="utf-8")

    def conn():
        return connect(worker_url, application_name="hub-worker-test")

    people = DbPeople(conn, frozenset, path)
    first = people.roster()
    assert first.staff.state == "read" and len(first.staff) == 1 and len(first) == 2
    path.write_text("not json", encoding="utf-8")
    assert people.roster() is first and len(people.roster().staff) == 1  # cached with the roster
    people.invalidate()
    again = people.roster()
    assert again is not first and again.staff.state == "unusable" and len(again) == 2
    path.unlink()
    people.invalidate()
    assert people.roster().staff.state == "none"


# ------------------------------------------------------------------ the check command


@pytest.fixture
def private_dir(tmp_path: Path, example_dir: Path) -> Path:
    target = tmp_path / "private"
    shutil.copytree(example_dir, target)
    return target


def check_world(su) -> InMemoryTranscriptSource:
    """Six leads: an ordinary call, three calls with the same unknown colleague, a one-speaker call
    with a second caption row, and rows the poller would not queue."""
    advisor = people_world(su)
    for i, c in enumerate(("C1", "C2", "C3", "C4", "C5"), start=1):
        lead(su, f"L{i}", c, advisor=advisor)
    lead(su, "L6", "C8", advisor=advisor)
    src = InMemoryTranscriptSource()
    src.add(cap_row("C1", "L1"), vtt(conversation()))
    for c, lead_id, name in (
        ("C2", "L2", "Tessa Fennick"),
        ("C3", "L3", "Ilvy Dunmere"),
        ("C4", "L4", "Faxen Lisk"),
    ):
        cues = [
            Cue(0, "Zorvan Quillet", "Hello, I have a colleague with me today who explains the course."),
            Cue(5, "Orvel Pobble", "Hi, I lead the curriculum team, happy to answer what you ask."),
            Cue(
                10, name, f"Thanks. I am {name.split()[0]}, and I want to switch into data engineering soon."
            ),
            Cue(15, "Zorvan Quillet", "Great, we can talk about the fee and the instalments next."),
        ]
        src.add(cap_row(c, lead_id), vtt(cues))
    src.add(cap_row("C5", "L5"), vtt(conversation()[:1]))  # one speaker
    src.add(cap_row("C5", "L5", NOW - timedelta(days=1, hours=1)), vtt(conversation()[:1]))  # a second row
    src.add(cap_row("C7", "L1"), vtt(conversation()))  # no call row
    src.add(cap_row("C9", "L9"), vtt(conversation()))  # an unknown lead
    src.add(cap_row("C8", "L6"), vtt(conversation()))
    src.add(
        TranscriptRow("C8", "t-real", "L6", "completed", NOW - timedelta(days=3), NOW - timedelta(days=2)),
        "x",
    )
    return src


def run_check(private_dir: Path, worker_url: str, src: Any, **kw: Any) -> tuple[int, list[str]]:
    env = {
        "HUB_PRIVATE_DIR": str(private_dir),
        "HUB_DATABASE_URL": worker_url,
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_MIN_TRANSCRIPT_CHARS": "50",
    }
    settings = load_settings(env)
    lines: list[str] = []

    def conn():
        return connect(worker_url, application_name="hub-worker-test")

    args = {"days": 30, "limit": 500, "write_masked": 0, **kw}
    code = cli.check(
        settings,
        CaptionSettings(mode="off"),
        env,
        lines.append,
        source=src,
        connect=conn,
        now=NOW,
        poller_settings=S,
        nlp_loader=lambda m: (None, "off"),
        **args,
    )
    return code, lines


def no_names(lines: list[str]) -> None:
    words = set(re.findall(r"[a-z]+", "\n".join(lines).lower()))
    for word in NAMES:
        assert word.lower() not in words, word


def test_the_check_counts_the_queue_population_and_suggests_staff(wconn, su, worker_url, private_dir):
    src = check_world(su)
    before = snapshot(su)
    code, lines = run_check(private_dir, worker_url, src, suggest_staff=True, write_masked=3)
    assert code == 0 and snapshot(su) == before  # nothing recorded or queued
    text = "\n".join(lines)
    assert "caption rows 9; one per call 8" in lines[0]
    assert "call_not_loaded 1" in lines[1] and "duplicate_caption_row 1" in lines[1]
    assert "superseded 1" in lines[1] and "unknown_lead 1" in lines[1] and "eligible 5" in lines[1]
    assert "sample: 5 of 5 eligible (all); texts 5 found" in text
    assert "ROLES UNCLEAR (advisor_not_found + advisor_ambiguous + advisor_weak + lead_ambiguous): " \
           "3 of 5 read = 60.0%" in text  # fmt: skip
    assert "with single_speaker and lead_not_found added: 4 of 5 read = 80.0%" in text
    assert "staff list: none" in text
    assert "label words left 0 (in 0 texts); roster words left 0 (in 0 texts)" in text
    assert "staff candidates: 1 written" in text
    no_names(lines)
    rows = list(
        csv.reader((private_dir / "gate" / "captions-check" / "staff-candidates.csv").open(encoding="utf-8"))
    )
    assert rows[1][:5] == ["Orvel Pobble", "3", "3", "1", "3"] and rows[1][6] == "no"
    written = sorted((private_dir / "gate" / "captions-check" / "masked").glob("*.txt"))
    assert written and all(p.name.startswith("c-clean-") for p in written)
    for p in written:
        body = p.read_text(encoding="utf-8").lower()
        assert all(w.lower() not in body for w in NAMES)

    # the owner confirms the colleague: the same calls now convert, the colleague as Sales Rep - 2
    path = staff_file(private_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "people": [{"labels": ["Orvel Pobble"]}]}), encoding="utf-8")
    code, lines = run_check(private_dir, worker_url, src, suggest_staff=True)
    text = "\n".join(lines)
    assert code == 0 and "0 of 5 read = 0.0%" in text
    assert "staff list: 1 people, 1 labels in use, 0 ignored" in text
    assert "calls with listed staff 3, listed stand-in 0" in text
    assert "staff candidates: 0 written" in text
    no_names(lines)


def test_a_bad_staff_list_is_reported_and_changes_nothing(wconn, su, worker_url, private_dir):
    src = check_world(su)
    path = staff_file(private_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ Orvel Pobble", encoding="utf-8")
    code, lines = run_check(private_dir, worker_url, src)
    text = "\n".join(lines)
    assert code == 0 and "staff list: not usable (JSONDecodeError)" in text and "3 of 5 read = 60.0%" in text
    no_names(lines)


class Metered:
    """The in-memory source with a dry run and a room: each text query 'scans' 1 MB per key."""

    def __init__(self, inner: InMemoryTranscriptSource, room: int) -> None:
        self.inner = inner
        self.runner = self
        self.poll_reserve_bytes = 0
        self._room = room
        self.queries = 0

    @property
    def captions_mode(self) -> str:
        return self.inner.captions_mode

    @captions_mode.setter
    def captions_mode(self, mode: str) -> None:
        self.inner.captions_mode = mode

    @property
    def last_detect_counts(self) -> dict[str, int]:
        return self.inner.last_detect_counts

    def detect(self, **kw: Any) -> Any:
        return self.inner.detect(**kw)

    def probe_text(self, keys, **kw: Any) -> int:
        return 1_000_000 * len(keys)

    def room(self, *, keep: int = 0) -> int:
        return self._room

    def fetch_text(self, keys, **kw: Any) -> Any:
        self.queries += 1
        self._room -= 1_000_000 * len(keys)
        return self.inner.fetch_text(keys, **kw)

    def take_stats(self) -> list:
        return []


def test_the_check_reads_in_slices_and_stops_cleanly_at_the_allowance(wconn, su, worker_url, private_dir):
    advisor = people_world(su)
    src = InMemoryTranscriptSource()
    for i in range(12):  # 12 calls over 24 days: slices of at most 7 days
        at = NOW - timedelta(days=25 - 2 * i)
        lead(su, f"L{i}", f"C{i}", advisor=advisor, at=at)
        src.add(cap_row(f"C{i}", f"L{i}", at + timedelta(hours=1), at), vtt(conversation()))
    metered = Metered(src, room=7_000_000)
    code, lines = run_check(private_dir, worker_url, metered)
    text = "\n".join(lines)
    assert code == 0 and metered.queries >= 1
    assert "sample: 12 of 12 eligible (all)" in text
    assert "not read for byte limits: " in text and "(the day's allowance above the poll reserve)" in text
    read = int(text.split("texts ")[1].split(" found")[0])
    assert 0 < read < 12 and f"not read for byte limits: {12 - read}" in text
    # the share covers only the part read, and says so
    assert f"(only the part read: {read} of 12 calls)" in text.split("ROLES UNCLEAR")[1].split("\n")[0]


def test_every_listed_stand_in_call_is_written_first_to_be_read(wconn, su, worker_url, private_dir):
    """A listed person who takes calls stood in: every such call is written (outside N), before
    the census hits and the clean ones, and counted."""
    advisor = people_world(su)
    src = InMemoryTranscriptSource()
    for i in range(4):
        lead(su, f"L{i}", f"C{i}", advisor=advisor)
        if i < 3:  # the advisor is absent; the listed colleague takes the call
            cues = [
                Cue(0, "Selka Trask", "Hello, I am covering for your advisor today, how can I help?"),
                Cue(
                    5,
                    ("Tessa Fennick", "Ilvy Dunmere", "Faxen Lisk")[i],
                    "Thanks. I want to switch roles soon.",
                ),
                Cue(10, "Selka Trask", "Great, let us look at the course and the fee together."),
            ]
            src.add(cap_row(f"C{i}", f"L{i}"), vtt(cues))
        else:
            src.add(cap_row(f"C{i}", f"L{i}"), vtt(conversation()))
    path = staff_file(private_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "people": [{"labels": ["Selka Trask"], "takes_calls": True}]}),
                    encoding="utf-8")  # fmt: skip
    code, lines = run_check(private_dir, worker_url, src, write_masked=1)
    text = "\n".join(lines)
    assert code == 0 and "listed stand-in calls: 3 converted, 3 written to be read" in text
    assert "written: 4 masked texts" in text and "3 with a listed stand-in" in text
    names = sorted(p.name for p in (private_dir / "gate" / "captions-check" / "masked").glob("*.txt"))
    assert names[:3] == ["a-standin-001.txt", "a-standin-002.txt", "a-standin-003.txt"] and len(names) == 4
    for name in names:
        body = (private_dir / "gate" / "captions-check" / "masked" / name).read_text(encoding="utf-8")
        assert "selka" not in body.lower() and "trask" not in body.lower()
    no_names(lines)


def test_the_census_reports_a_name_left_by_file_and_line_only(
    wconn, su, worker_url, private_dir, monkeypatch
):
    src = check_world(su)
    # the scrub and its self-check are broken on purpose: the lead's name is left in the text
    monkeypatch.setattr(conv._Matcher, "scrub", lambda self, text: (text, 0))
    monkeypatch.setattr(conv._Matcher, "spans", lambda self, text: [])
    monkeypatch.setattr(conv, "_left", lambda out, forms: False)
    code, lines = run_check(private_dir, worker_url, src, write_masked=2)
    text = "\n".join(lines)
    assert code == 0 and "names census on 1 masked texts: label words left " in text
    assert "label words left 0" not in text
    flagged = [line for line in lines if "b-flagged-001.txt line " in line]
    assert flagged and all(line.strip().endswith(("(label word)", "(roster word)")) for line in flagged)
    assert "written: 2 masked texts" in text or "written: 1 masked texts" in text
    no_names(lines)
