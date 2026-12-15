"""Who is the advisor and who is the lead (hub_worker.captions.roles): matching display labels to the
invented roster, and every refusal. The advisor must be found positively; anything uncertain is
refused, never guessed. Invented names only."""

from __future__ import annotations

import pytest
from captions_fixtures import ADVISOR_ID, MANAGER_ID, OWNER_ID, people, roster

from hub_worker.captions.roles import (
    ADVISOR,
    LEAD,
    REFUSE_ADVISOR_AMBIGUOUS,
    REFUSE_ADVISOR_NOT_FOUND,
    REFUSE_ADVISOR_WEAK,
    REFUSE_LEAD_AMBIGUOUS,
    REFUSE_LEAD_NOT_FOUND,
    REFUSE_SINGLE_SPEAKER,
    Person,
    decide,
    label_info,
)

R = roster()


def match(label: str, person: int = ADVISOR_ID) -> str | None:
    return R.match(label_info(label), person)


@pytest.mark.parametrize(
    ("label", "strength"),
    [
        ("Zorvan Quillet", "strong"),  # exact
        ("zorvan quillet", "strong"),
        ("Quillet Zorvan", "strong"),  # reordered
        ("Zorvan", "weak"),  # shortened
        ("Zorvan Q", "weak"),  # initials
        ("Z Quillet", "weak"),
        ("Z. Q.", None),  # initials only: no full word
        ("zorvan.quillet@example.org", "strong"),  # the exact email
        ("Mr. Zorvan Quillet", "strong"),  # honorific dropped
        ("Zorvan Quillet (2)", "strong"),  # rejoined
        ("Zorvan Quillet (Acme Learning)", "strong"),  # bracketed part dropped
        ("Zorvan's iPhone", "weak"),  # possessive and device word dropped
        ("Zorvan’s iPad", "weak"),  # a curly apostrophe
        ("Zorvan�s Galaxy", "weak"),  # a broken apostrophe
        ("Zorván Quillet", "strong"),  # accents folded
        ("Zorvan Verma", None),  # a word that is not the advisor's breaks the match
        ("iPhone", None),
        ("Guest", None),
        ("ज़ोरवन", None),  # another script never matches
        ("Speaker 2", None),
    ],
)
def test_matching_the_advisor(label: str, strength: str | None) -> None:
    assert match(label) == strength


def test_label_kinds() -> None:
    assert label_info("iPhone").kind == "anonymous"
    assert label_info("Guest (2)").kind == "anonymous"
    assert label_info("Мира").kind == "other"
    assert label_info("Mira Testlead").kind == "named"


def roles(*labels: str, advisor: int | None = ADVISOR_ID, owner: int | None = OWNER_ID, r=R):
    return decide(list(labels), people(advisor, owner), r)


def test_advisor_and_lead() -> None:
    d = roles("Zorvan Quillet", "Mira Testlead")
    assert d.refused is None
    assert d.roles == {"Zorvan Quillet": ADVISOR, "Mira Testlead": LEAD}


def test_the_same_person_under_two_labels_is_one_speaker() -> None:
    d = roles("Zorvan Quillet", "Mira Testlead", "Zorvan Quillet (2)", "Quillet Zorvan")
    assert d.refused is None and d.speakers == 2
    assert {d.roles[x] for x in ("Zorvan Quillet", "Zorvan Quillet (2)", "Quillet Zorvan")} == {ADVISOR}


def test_a_lead_in_another_script_or_on_a_device_is_the_lead_when_the_advisor_is_strong() -> None:
    assert roles("Zorvan Quillet", "Мира").roles["Мира"] == LEAD
    assert roles("Zorvan Quillet", "iPhone").roles["iPhone"] == LEAD


def test_advisor_not_found() -> None:
    assert roles("Kelto Brunwick", "Mira Testlead").refused == REFUSE_ADVISOR_NOT_FOUND
    assert roles("Zorvan Quillet", "Mira Testlead", advisor=None, owner=None).refused is None  # strong staff
    # the advisor's label in another script: no positive match, refused
    assert roles("ज़ोरवन", "Mira Testlead").refused == REFUSE_ADVISOR_NOT_FOUND


def test_advisor_ambiguous_when_the_lead_shares_the_advisors_first_name() -> None:
    assert roles("Zorvan Quillet", "Zorvan").refused == REFUSE_ADVISOR_AMBIGUOUS


def test_single_speaker() -> None:
    assert roles("Zorvan Quillet").refused == REFUSE_SINGLE_SPEAKER


def test_lead_not_found_when_everyone_is_staff() -> None:
    assert roles("Zorvan Quillet", "Brexa Tumwold").refused == REFUSE_LEAD_NOT_FOUND


def test_two_unmatched_speakers_are_refused() -> None:
    assert roles("Zorvan Quillet", "Mira Testlead", "Pell Testkin").refused == REFUSE_LEAD_AMBIGUOUS
    assert roles("Zorvan Quillet", "Mira Testlead", "iPhone").refused == REFUSE_LEAD_AMBIGUOUS


def test_a_second_staff_member_is_sales_rep_2() -> None:
    d = roles("Mira Testlead", "Brexa Tumwold", "Zorvan Quillet")
    assert d.refused is None
    assert d.roles == {"Zorvan Quillet": ADVISOR, "Brexa Tumwold": "Sales Rep - 2", "Mira Testlead": LEAD}


def test_a_colleague_who_took_the_call_is_the_advisor_on_a_strong_match() -> None:
    d = roles("Advi Sorname", "Mira Testlead")  # the call's advisor is not on it; the owner is
    assert d.refused is None and d.owner_fallback
    assert d.roles == {"Advi Sorname": ADVISOR, "Mira Testlead": LEAD}
    # a weak match never counts in the fallback
    assert roles("Advi", "Mira Testlead").refused == REFUSE_ADVISOR_NOT_FOUND
    # two strong staff and no advisor: not exactly one, refused
    assert roles("Advi Sorname", "Brexa Tumwold", "Mira Testlead").refused == REFUSE_ADVISOR_NOT_FOUND


def test_the_swap_a_weak_advisor_match_cannot_decide_alone() -> None:
    """The advisor joins from an unnamed device and the lead's label is the first name the two
    share: the lead's label matches the advisor weakly and the advisor would be left as the lead.
    Refused, never swapped."""
    d = roles("Zorvan", "iPhone")
    assert d.refused == REFUSE_ADVISOR_WEAK
    assert roles("Zorvan", "Мира").refused == REFUSE_ADVISOR_WEAK  # other script
    assert roles("Zorvan", "Advi").refused == REFUSE_ADVISOR_WEAK  # the rest matches staff
    # a weak advisor with a named lead that matches nobody is accepted
    ok = roles("Zorvan", "Mira Testlead")
    assert ok.refused is None and ok.weak_advisor and ok.roles["Mira Testlead"] == LEAD


def test_a_single_word_alias_is_only_weak() -> None:
    r = roster(Person(104, None, ("Kelto", "Kelto Brunwick")))
    assert r.match(label_info("Kelto"), 104) == "weak"
    assert r.match(label_info("Kelto Brunwick"), 104) == "strong"


def test_an_empty_roster_matches_nobody() -> None:
    from hub_worker.captions.roles import Roster

    d = decide(["Zorvan Quillet", "Mira Testlead"], people(), Roster([]))
    assert d.refused == REFUSE_ADVISOR_NOT_FOUND


def test_keep_words_are_not_name_words() -> None:
    keep = frozenset({"acmeword"})
    d = decide(["Zorvan Quillet Acmeword", "Mira Testlead"], people(), roster(), keep)
    assert d.refused is None and d.roles["Zorvan Quillet Acmeword"] == ADVISOR


def test_manager_id_is_known() -> None:
    assert R.match(label_info("Brexa Tumwold"), MANAGER_ID) == "strong"
