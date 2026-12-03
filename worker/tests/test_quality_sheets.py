"""Hand-check sheets: written by hash with the masked evidence and empty verdicts, never overwritten,
read back and scored into the report; the masking audit sheet too. Invented data only."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from hub_worker.quality.folder import SAMPLE_FORMAT, RunFolder, write_json
from hub_worker.quality.report import write_report
from hub_worker.quality.settings import PassMarks, SheetSizes
from hub_worker.quality.sheets import (
    SheetError,
    evidence,
    promise_rows,
    read_sheet,
    score_sheets,
    speaker_rows,
    story_rows,
    write_sheets,
)

TEXT = (
    "Speaker Sales Rep [0:01:00.000]: So you are stuck in support?\n"
    "Speaker Prospect [0:01:05.000]: Yes, exactly, nothing moves there.\n"
    "Speaker Sales Rep [0:03:00.000]: I will send you the fee plan in writing.\n"
)


def ready_call(n: int, lead: str) -> dict:
    cid = f"{lead}-c{n}"
    return {
        "call_id": cid,
        "call_no": n,
        "started_at": f"2026-11-0{n}T10:00:00+00:00",
        "outcome": "ready",
        "masked_text": TEXT,
        "card": {
            "summary": f"Invented call {n}.",
            "promise_updates": []
            if n == 1
            else [
                {"promise_key": f"{lead}-c1:pr:abc", "status": "delivered", "quote": "nothing moves there"}
            ],
        },
        "items": [
            {
                "item_id": f"{cid}:pain:1",
                "kind": "pain",
                "category": "PAIN_E03",
                "quote": "nothing moves there",
                "what": "stuck",
                "minute": 1.1,
                "source": "stated",
                "detail": {"speaker": "lead"},
            },
            {
                "item_id": f"{cid}:pain:2",
                "kind": "pain",
                "category": "PAIN_E03",
                "quote": "So you are stuck in support?",
                "what": "stuck",
                "minute": 1.0,
                "source": "confirmed_summary",
                "detail": {"lead_quote": "Yes, exactly", "speaker": "advisor"},
            },
        ],
        "promises": []
        if n != 1
        else [
            {
                "promise_key": f"{lead}-c1:pr:abc",
                "made_by": "advisor",
                "what": "send the fee plan",
                "quote": "I will send you the fee plan in writing.",
                "minute": 3.0,
                "due_on": None,
                "due_source": "default_2_working_days",
            }
        ],
    }


def folder_with_results(tmp_path: Path, leads: int = 6) -> RunFolder:
    folder = RunFolder(tmp_path, "gate-sheets")
    ids = [f"L{i}" for i in range(leads)]
    write_json(
        folder.sample_path,
        {
            "format": SAMPLE_FORMAT,
            "spec": {"seed": "sheet-seed", "batch_size": 3},
            "strata": [],
            "groups": {},
            "arms": {"A": [{"lead_id": x} for x in ids], "B": [], "batch": []},
        },
    )
    write_json(folder.baseline_path, {"leads": {x: {"code": "P93", "items": []} for x in ids}})
    for i, lead in enumerate(ids):
        calls = [ready_call(n, lead) for n in range(1, 2 + i % 3)]  # 1 to 3 calls
        write_json(
            folder.lead_path("A", lead),
            {
                "lead_id": lead,
                "ready_calls": len(calls),
                "calls": calls,
                "final": {"persona_code": "P93"},
                "story": {
                    "text": "Invented story.",
                    "what_changed": "Invented change.",
                    "as_of_call_id": calls[-1]["call_id"],
                    "stale": False,
                },
                "runs": [],
                "tokens": {},
            },
        )
    return folder


def fill(path: Path, column: str, values: list[str]) -> None:
    rows = read_sheet(path)
    for row, v in zip(rows, values, strict=False):
        row[column] = v
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def test_evidence_is_the_masked_text_around_the_quote():
    text = "x" * 2000 + "\nSpeaker Prospect [0:05:00.000]: the   fee is\n high for me\n" + "y" * 2000
    ev = evidence(text, "The fee is high for me")
    assert "the   fee is\n high for me" in ev and ev.startswith("...") and ev.endswith("...")
    assert len(ev) < 1400
    assert evidence(None, "q") == "" and evidence("short text", "missing") == "short text"


def test_a_gap_the_model_assessed_is_checked_as_a_lead_line_and_marked_in_the_story_sheet():
    c = ready_call(1, "L9")
    c["items"].append(
        {
            "item_id": "L9-c1:gap:1",
            "kind": "gap",
            "category": "GAP_E01",
            "quote": "nothing moves there",
            "what": "cannot plan a move",
            "minute": 1.1,
            "source": "ai_assessed",
            "detail": {"speaker": "lead", "gap_source": "ai_assessed", "confidence": "high"},
        }
    )
    record = {"lead_id": "L9", "ready_calls": 1, "calls": [c], "story": {"text": "Invented story."}}
    rows = speaker_rows([record])
    assert [(r["kind"], r["source"]) for r in rows] == [("pain", "stated"), ("gap", "ai_assessed")]
    (story,) = story_rows([record], min_calls=1)
    assert 'call 1 gap (AI assessed) GAP_E01: cannot plan a move | "nothing moves there"' in story["items"]
    assert "call 1 pain PAIN_E03" in story["items"]


def test_sheets_are_written_by_hash_with_the_wanted_sizes_and_never_overwritten(tmp_path):
    folder = folder_with_results(tmp_path)
    sizes = SheetSizes(promises=4, promise_updates=50, speakers=5, confirmed_summaries=50, stories=50)
    written = write_sheets(folder, sizes)
    # 6 leads with 1, 2, 3, 1, 2, 3 calls: 6 promises, 6 updates, 12 lead lines, 12 summaries,
    # stories only of the 2 leads with 3 calls
    assert written == {
        "promises": 4,
        "promise_updates": 6,
        "speakers": 5,
        "confirmed_summaries": 12,
        "stories": 2,
    }
    rows = read_sheet(folder.sheets_dir / "promises.csv")
    assert list(rows[0])[-3:] == ["is_promise", "due_date_right", "notes"]
    assert all(r["is_promise"] == "" for r in rows)
    assert "fee plan in writing" in rows[0]["evidence"]
    # by hash: the same folder gives the same rows
    again = folder_with_results(tmp_path / "again")
    write_sheets(again, sizes)
    assert read_sheet(again.sheets_dir / "promises.csv") == rows
    # an existing sheet is kept as it is
    fill(folder.sheets_dir / "promises.csv", "is_promise", ["y"])
    assert write_sheets(folder, sizes)["promises"] == -1
    assert read_sheet(folder.sheets_dir / "promises.csv")[0]["is_promise"] == "y"
    stories = read_sheet(folder.sheets_dir / "stories.csv")
    assert {r["analysed_calls"] for r in stories} == {"3"} and "Invented call 2." in stories[0][
        "call_summaries"
    ]


def test_filled_sheets_are_scored_into_the_report(tmp_path):
    folder = folder_with_results(tmp_path)
    write_sheets(folder, SheetSizes())
    fill(folder.sheets_dir / "promises.csv", "is_promise", ["y", "yes", "n", "Y", "1", "0"])
    fill(folder.sheets_dir / "promises.csv", "due_date_right", ["y", "n/a", "", "y", "y", "y"])
    fill(folder.sheets_dir / "speakers.csv", "said_by_lead", ["y"] * 12)
    fill(folder.sheets_dir / "stories.csv", "no_unsupported_statement", ["y", "n"])
    scores = score_sheets(folder)
    assert scores["promise_precision"] == {
        "rows": 6,
        "checked": 6,
        "yes": 4,
        "no": 2,
        "unchecked": 0,
        "value": pytest.approx(4 / 6),
    }
    assert scores["promise_due_date"]["checked"] == 4 and scores["promise_due_date"]["value"] == 1.0
    assert scores["speaker"]["value"] == 1.0
    assert scores["story_supported"]["value"] == 0.5
    assert scores["promise_updates"]["checked"] == 0 and scores["promise_updates"]["value"] is None
    report = write_report(folder, PassMarks())
    hand = {x["key"]: x for x in report["measures"] if x["by"] == "hand"}
    assert hand["promise_precision"]["result"] == "fail"
    assert hand["promise_due_date"]["result"] == "pass"
    assert hand["speaker"]["result"] == "pass"
    assert hand["promise_updates"]["result"] == "not measured"
    assert "check the call" in hand["promise_precision"]["if_fails"]


def test_a_value_that_is_not_a_verdict_stops_the_scoring(tmp_path):
    folder = folder_with_results(tmp_path)
    write_sheets(folder, SheetSizes())
    fill(folder.sheets_dir / "speakers.csv", "said_by_lead", ["y", "maybe"])
    with pytest.raises(SheetError, match=r"speakers\.csv row 2, column said_by_lead"):
        score_sheets(folder)


def test_masking_sheet_scoring(tmp_path):
    folder = folder_with_results(tmp_path)
    path = folder.masking_dir / "sheet.csv"
    path.parent.mkdir(parents=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["ref", "call_id", "names_left", "notes"], lineterminator="\n")
        w.writeheader()
        for i, v in enumerate(["0", "0", "2", "", "0"]):
            w.writerow({"ref": f"m{i:03d}", "call_id": f"c{i}", "names_left": v})
    scores = score_sheets(folder)
    assert scores["masking_names_left"] == {
        "rows": 5,
        "checked": 4,
        "calls_with_a_name_left": 1,
        "unchecked": 1,
        "value": 0.25,
    }
    hand = {x["key"]: x for x in write_report(folder, PassMarks())["measures"] if x["by"] == "hand"}
    assert hand["masking_names_left"]["result"] == "fail"
    fill(path, "names_left", ["one"])
    with pytest.raises(SheetError, match="whole number"):
        score_sheets(folder)


def test_rows_come_only_from_analysed_calls(tmp_path):
    folder = folder_with_results(tmp_path, leads=3)
    records = list(folder.lead_results("A"))
    records[0]["calls"][0]["outcome"] = "failed"
    assert len(promise_rows(records)) == 2
    assert story_rows(records, 3) == [r for r in story_rows(records, 3) if r["analysed_calls"] >= 3]
