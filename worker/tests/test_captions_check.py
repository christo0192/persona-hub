"""The caption check command's own parts (hub_worker.captions.__main__): one caption row per call, the
even spread, the slices, the names census (its own letter runs, never the scrub's matching), the
staff label candidates and their file. Invented names and ids only."""

from __future__ import annotations

import csv
import io
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from captions_fixtures import ADVISOR_ID, Cue, people, roster, vtt

from hub_worker.captions import __main__ as cli
from hub_worker.captions import convert as conv
from hub_worker.captions.ids import caption_id
from hub_worker.captions.roles import Person, Roster, StaffList
from hub_worker.sources.transcripts import TranscriptKey, TranscriptRow

NOW = datetime(2026, 11, 3, 6, 0, tzinfo=UTC)


def cap(call: str, processed: datetime, at: datetime = NOW, lead: str = "L1") -> TranscriptRow:
    return TranscriptRow(call, caption_id(call, processed), lead, "completed", processed, at)


def test_one_caption_row_per_call_the_greatest_by_rank() -> None:
    rows = [
        cap("c1", NOW - timedelta(hours=2)),
        cap("c1", NOW - timedelta(hours=1)),
        cap("c2", NOW),
        TranscriptRow("c3", "t3", "L1", "completed", NOW, NOW),  # a real id: not a caption row
    ]
    best, dropped = cli.one_per_call(rows)
    assert dropped == 1 and set(best) == {"c1", "c2"}
    assert best["c1"].processing_timestamp == NOW - timedelta(hours=1)


def test_the_spread_is_deterministic_and_spans_the_window() -> None:
    rows = [cap(f"c{i:03d}", NOW, NOW - timedelta(hours=i)) for i in range(300)]
    picked = cli.spread(rows, 30)
    assert picked == cli.spread(list(reversed(rows)), 30) and len({r.call_id for r in picked}) == 30
    times = [r.source_call_at for r in picked]
    assert times == sorted(times)  # type: ignore[type-var]
    assert min(times) == NOW - timedelta(hours=299)  # type: ignore[type-var]
    assert max(times) >= NOW - timedelta(hours=12)  # type: ignore[type-var]  # not only the oldest
    assert cli.spread(rows[:10], 30) == sorted(rows[:10], key=lambda r: (r.source_call_at, r.call_id))  # type: ignore[arg-type,return-value]


def test_slices_hold_at_most_50_keys_and_7_days() -> None:
    keys = [
        TranscriptKey(f"c{i}", "t", "L1", NOW - timedelta(days=60) + timedelta(hours=6 * i))
        for i in range(240)
    ]
    parts = list(cli.slices(keys))
    assert sum(len(p) for p in parts) == 240 and [k for p in parts for k in p] == keys
    for p in parts:
        assert len(p) <= cli.SLICE_KEYS
        assert p[-1].source_call_at - p[0].source_call_at <= timedelta(days=cli.SLICE_DAYS)  # type: ignore[operator]
    sparse = [TranscriptKey(f"c{i}", "t", "L1", NOW + timedelta(days=10 * i)) for i in range(5)]
    assert [len(p) for p in cli.slices(sparse)] == [1, 1, 1, 1, 1]


def test_letter_runs_skip_placeholders_and_count_lines() -> None:
    text = "Speaker Prospect - 1 [0:00:01.000]: Hi [NAME], ask [PA_NAME].\nSpeaker X: Zorván [EMAIL] ok"
    runs = list(cli.letter_runs(text))
    assert (1, "NAME") not in runs and (1, "PA") not in runs and (2, "EMAIL") not in runs
    assert (1, "Hi") in runs and (2, "Zorván") in runs and (1, "ask") in runs


def test_the_census_finds_label_and_roster_words_by_line() -> None:
    masked = (
        "Speaker Sales Rep - 1 [0:00:00.000]: Hello [NAME], how is the plan?\n"
        "Speaker Prospect - 1 [0:00:05.000]: fine, mira told me. Brexa said june is good, June too.\n"
        "Speaker Sales Rep - 1 [0:00:09.000]: brexa in lower case is no roster hit."
    )
    hits = cli.census(masked, frozenset({"mira"}), frozenset({"june"}), frozenset({"brexa"}))
    assert hits == [(2, "label word"), (2, "roster word"), (2, "label word")]


def test_roster_words_leave_out_common_keep_and_device_words() -> None:
    r = Roster([Person(1, None, ("Brexa Tumwold", "Team Lead")), Person(2, None, ("Al Ox",))],
               staff=StaffList([(["Quenna Marlow"], False)], state="read"))  # fmt: skip
    words = cli.roster_words(r, frozenset({"tumwold"}))
    assert {"brexa", "quenna", "marlow"} <= words
    assert "tumwold" not in words and "team" not in words and "al" not in words


def test_a_converted_call_carries_its_detail_only_when_asked() -> None:
    cues = [Cue(0, "Zorvan Quillet", "Hello."), Cue(3, "Mira Testlead", "Hi, I am Mira."),
            Cue(6, "Mira Testlead", "I want to switch.")]  # fmt: skip
    plain = conv.convert(vtt(cues), people(), roster())
    assert plain.detail is None
    got = conv.convert(vtt(cues), people(), roster(), detail=True)
    assert got.text == plain.text and got.stats == plain.stats and got.detail is not None
    by_label = {s.label: s for s in got.detail.speakers}
    assert by_label["Zorvan Quillet"].advisor == "strong" and by_label["Mira Testlead"].advisor is None
    assert abs(sum(s.share for s in got.detail.speakers) - 1) < 1e-9
    assert {"mira", "testlead", "zorvan", "quillet"} <= got.detail.words
    assert got.detail.advisor == ADVISOR_ID
    assert "Mira" not in repr(got) and "Mira" not in repr(got.detail)
    # a role refusal still carries it (the candidates come from refused calls too)
    refused = conv.convert(vtt([Cue(0, "Kelto Brunwick", "Hello."), Cue(3, "Mira Testlead", "Hi.")]),
                           people(), roster(), detail=True)  # fmt: skip
    assert refused.refused == "captions_advisor_not_found" and refused.detail is not None


def detail(advisor: int, *speakers: tuple[str, str | None, float]) -> conv.CallDetail:
    from hub_worker.captions.roles import Seen, label_info

    seen = tuple(
        Seen(label, label_info(label).key, label_info(label).kind, share, adv, False, False)
        for label, adv, share in speakers
    )
    return conv.CallDetail(seen, frozenset(), frozenset(), advisor)


def test_candidates_need_three_different_leads_and_never_the_advisor() -> None:
    c = cli.Candidates()
    for i, lead in enumerate(("L1", "L1", "L2", "L3")):
        c.add(lead, detail(100 + i, ("Zorvan Quillet", "strong", 0.4), ("Orvel Pobble", None, 0.3),
                           (f"Lead{i} Testlead", None, 0.3)))  # fmt: skip
    for lead in ("L4", "L5", "L6"):  # heard with 3 leads, but once as the call's own advisor
        c.add(lead, detail(200, ("=Selka Trask", None, 0.5), ("Tessa Fennick", None, 0.5)))
    c.add("L7", detail(200, ("=Selka Trask", "weak", 0.5)))
    picked = c.picked()
    assert [p.label for p in picked] == ["Orvel Pobble", "Tessa Fennick"]
    pobble = picked[0]
    assert (len(pobble.leads), pobble.calls, len(pobble.advisors), pobble.with_advisor) == (3, 4, 4, 4)
    rows = list(csv.reader(io.StringIO(c.csv_text())))
    assert rows[0][0] == "label" and rows[1] == ["Orvel Pobble", "3", "4", "4", "4", "0.300", "no"]


def test_a_candidate_label_is_never_a_spreadsheet_formula() -> None:
    c = cli.Candidates()
    for lead in ("L1", "L2", "L3"):
        c.add(lead, detail(1, ("=Orvel Pobble", None, 0.5), ("+Tessa Fennick", None, 0.2),
                           ("@Ilvy Dunmere", None, 0.2), ("-Faxen Lisk", None, 0.1)))  # fmt: skip
    labels = [row[0] for row in csv.reader(io.StringIO(c.csv_text()))][1:]
    assert labels and all(label.startswith("'") for label in labels)


@pytest.mark.skipif(sys.platform == "win32", reason="file modes are POSIX")
def test_private_files_are_owner_only(tmp_path: Path) -> None:
    path = tmp_path / "gate" / "captions-check" / "staff-candidates.csv"
    cli.write_private(path, "label\n")
    assert path.read_text() == "label\n"
    assert os.stat(path).st_mode & 0o777 == 0o600 and os.stat(path.parent).st_mode & 0o777 == 0o700


def test_private_files_are_written_whole(tmp_path: Path) -> None:
    path = tmp_path / "masked" / "a.txt"
    cli.write_private(path, "one")
    cli.write_private(path, "two")
    assert path.read_text() == "two" and not list(path.parent.glob("*.tmp"))


# invented names in two Indian scripts (vowel signs are marks, not letters)
DEVANAGARI = "कोरवाली थुम्बेक"
TAMIL = "கோர்வலி தும்பெக்"


@pytest.mark.parametrize("label", [DEVANAGARI, TAMIL])
def test_the_census_sees_a_name_in_an_indian_script(label: str) -> None:
    first = label.split()[0]
    assert [run for _, run in cli.letter_runs(f"Hi {first}, ok")] == ["Hi", first, "ok"]
    words, capital = conv.census_words([label])
    assert conv.census_fold(first) in words
    masked = f"Speaker Prospect - 1 [0:00:01.000]: ok\nSpeaker Sales Rep - 1 [0:00:05.000]: thanks {first}!"
    assert cli.census(masked, frozenset(words), frozenset(capital), frozenset()) == [(2, "label word")]
    # a joiner inside the word keeps it one word, folded alike
    joined = first[:2] + "\u200d" + first[2:]
    assert cli.census(f"Speaker Prospect - 1 [0:00:01.000]: {joined}", frozenset(words), frozenset(),
                      frozenset()) == [(1, "label word")]  # fmt: skip
    # as a roster or listed name: counted (a script without case counts as written with a capital)
    r = Roster([Person(1, None, (label,))], staff=StaffList([([TAMIL if label == DEVANAGARI else DEVANAGARI],
                                                               False)], state="read"))  # fmt: skip
    known = cli.roster_words(r, frozenset())
    assert cli.census(f"Speaker Prospect - 1 [0:00:01.000]: {first}", frozenset(), frozenset(), known) == [
        (1, "roster word")
    ]


@pytest.mark.parametrize("label", [DEVANAGARI, TAMIL])
def test_the_scrub_removes_a_name_in_an_indian_script(label: str) -> None:
    first, last = label.split()
    cues = [Cue(0, "Zorvan Quillet", f"Hello {first}, is {label} the right name?"),
            Cue(4, label, f"Yes, {first} here. {last} is my family name.")]  # fmt: skip
    out = conv.convert(vtt(cues), people(), roster())
    assert out.refused is None
    assert first not in out.text and last not in out.text
    assert "[NAME]" in out.text and "Speaker Prospect - 1 [" in out.text
