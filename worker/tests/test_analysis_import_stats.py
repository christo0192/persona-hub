"""The importer's persona_stat row without a database: the approved figures come from the input
placements, whatever could be loaded; the loaded counts sit beside them. Invented ids and codes."""

from __future__ import annotations

from hub_worker.analysis_import.mapping import Placed
from hub_worker.analysis_import.pull import PullPlan, report_lines
from hub_worker.analysis_import.writer import StatLine, approved_stats

PLACED = {
    "L1": Placed("P91", None, True),
    "L2": Placed("P91", None, False),
    "L3": Placed("P91", None, True),
    "L4": Placed("PROV", "P91", False),
    "L5": Placed("PROV", "P92", True),
    "L6": Placed("P92", None, False),
    "L7": Placed("NCP", None, False),
}


def test_the_figures_equal_the_input_when_leads_are_not_in_the_lead_list():
    in_list = {"L2", "L5", "L6", "L7"}  # L1, L3 (P91) and L4 (provisional for P91) were skipped
    stats = approved_stats(PLACED, ["P91", "P92", "P93"], in_list, "example_method")
    assert stats["P91"] == {
        "leads": 3, "enrolled": 2, "provisional": 1, "loaded": 1, "provisional_loaded": 0,
        "source": "earlier_run", "method": "example_method",
    }  # fmt: skip
    assert stats["P92"] == {
        "leads": 1, "enrolled": 0, "provisional": 1, "loaded": 1, "provisional_loaded": 1,
        "source": "earlier_run", "method": "example_method",
    }  # fmt: skip
    assert stats["P93"]["leads"] == 0 and stats["P93"]["loaded"] == 0
    # nothing loaded at all: the approved figures do not move
    nothing = approved_stats(PLACED, ["P91"], set(), "example_method")["P91"]
    assert (nothing["leads"], nothing["enrolled"], nothing["provisional"]) == (3, 2, 1)


def test_the_printed_state_of_a_row():
    row = {"leads": 3}
    assert StatLine("P91", row, None, True).state == "new"
    assert StatLine("P91", row, {"leads": 2}, True).state == "changed (leads was 2)"
    assert StatLine("P91", row, {"leads": 3, "loaded": 1}, True).state == "changed"
    assert StatLine("P91", row, row, False).state == "unchanged"


def test_pull_lines_are_counts_only():
    plan = PullPlan(input_ids=10, stored=7, erased=1, left_source=1, to_look_up=["ID-SECRET-1"])
    text = " ".join([*plan.lines("pull-leads"), *report_lines(5, {"leads_pull_looked_up": 1}, 1, 1)])
    assert "ID-SECRET-1" not in text
    assert "1 not loaded and still in the India lead-id list (to look up)" in text
    # retention on: the stored India list holds only stored leads, so the run checks its own
    named = PullPlan(
        input_ids=10, stored=7, erased=1, left_source=0, to_look_up=["ID-SECRET-1", "ID-SECRET-2"],
        run_checks_india=True,
    )  # fmt: skip
    text = " ".join(named.lines("pull-leads"))
    assert "ID-SECRET" not in text and "2 not loaded (named to the facts run" in text
