"""Who is the advisor and who is the lead (hub_worker.captions.roles): matching display labels to the
invented roster, and every refusal. The advisor must be found positively; anything uncertain is
refused, never guessed. Invented names only."""

from __future__ import annotations

import pytest
from captions_fixtures import ADVISOR_ID, MANAGER_ID, OWNER_ID, STAFF, people, roster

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
    Roster,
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
    # neither the advisor nor the owner is known: a staff name alone decides nothing
    d = roles("Zorvan Quillet", "Mira Testlead", advisor=None, owner=None)
    assert d.refused == REFUSE_ADVISOR_NOT_FOUND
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


def test_the_owner_beside_the_advisor_is_sales_rep_2() -> None:
    d = roles("Mira Testlead", "Advi Sorname", "Zorvan Quillet")
    assert d.refused is None and d.staff == 1
    assert d.roles == {"Zorvan Quillet": ADVISOR, "Advi Sorname": "Sales Rep - 2", "Mira Testlead": LEAD}


def test_the_owner_who_took_the_call_is_the_advisor_on_a_strong_match() -> None:
    d = roles("Advi Sorname", "Mira Testlead")  # the call's advisor is not on it; the owner is
    assert d.refused is None and d.owner_fallback
    assert d.roles == {"Advi Sorname": ADVISOR, "Mira Testlead": LEAD}
    # a weak match never counts in the fallback
    assert roles("Advi", "Mira Testlead").refused == REFUSE_ADVISOR_NOT_FOUND
    # more staff beside the owner standing in: refused (who is who is no longer certain)
    assert roles("Advi Sorname", "Brexa Tumwold", "Mira Testlead").refused == REFUSE_ADVISOR_WEAK
    # any other staff member never stands in for the advisor
    assert roles("Brexa Tumwold", "Mira Testlead").refused == REFUSE_ADVISOR_NOT_FOUND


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


# ------------------------------------------------------------------ the owner fallback

PRILO = Person(105, "prilo.vantesh@example.org", ("Prilo Vantesh",))  # staff the lead shares a name with


def test_a_lead_with_a_staff_members_name_is_never_taken_for_the_advisor() -> None:
    """The call's advisor matches no label and the LEAD's label is a full staff name: the lead must
    never be taken for the advisor. Every case is refused."""
    r = roster(PRILO)
    devanagari = "ज़ोरवन"
    assert roles("iPhone", "Prilo Vantesh", r=r).refused == REFUSE_ADVISOR_NOT_FOUND  # on a device
    assert roles(devanagari, "Prilo Vantesh", r=r).refused == REFUSE_ADVISOR_NOT_FOUND  # other script
    # a stale advisor id (pointing at the owner): the real advisor joins with the first name only
    assert roles("Zorvan", "Prilo Vantesh", advisor=OWNER_ID, r=r).refused == REFUSE_ADVISOR_NOT_FOUND
    # the advisor joins under a nickname nobody has: the speaker left is named and matches nobody
    assert roles("Zed", "Prilo Vantesh", r=r).refused == REFUSE_ADVISOR_NOT_FOUND


def test_only_an_active_owner_with_a_clear_lead_stands_in() -> None:
    def with_owner(owner: Person) -> Roster:
        return Roster([STAFF[0], owner, STAFF[2]])

    owner = Person(OWNER_ID, "advi.sorname@example.org", ("Advi Sorname",))
    d = roles("Advi Sorname", "Mira Testlead", r=with_owner(owner))
    assert d.refused is None and d.owner_fallback and d.roles["Mira Testlead"] == LEAD
    inactive = Person(OWNER_ID, "advi.sorname@example.org", ("Advi Sorname",), active=False)
    assert roles("Advi Sorname", "Mira Testlead", r=with_owner(inactive)).refused == REFUSE_ADVISOR_NOT_FOUND
    # the speaker left matches someone, even weakly: refused
    assert roles("Advi Sorname", "Brexa", r=with_owner(owner)).refused == REFUSE_ADVISOR_WEAK


def test_a_strong_advisor_with_a_second_strong_staff_match_finds_no_lead() -> None:
    assert roles("Zorvan Quillet", "Prilo Vantesh", r=roster(PRILO)).refused == REFUSE_LEAD_NOT_FOUND


# ------------------------------------------------------------------ devices, rooms, hidden characters


@pytest.mark.parametrize(
    "label",
    [
        "LAPTOP-7QK2PLM", "DESKTOP-AB12CD", "Galaxy S23", "Redmi Note 12", "Dell Latitude",
        "Lenovo ThinkPad", "HP EliteBook", "Conference Room B", "Training Room", "Admissions Desk",
        "Pixel 7 Pro", "Zorvan 2", "iPhone (2)", "Board Room 3",
    ],
)  # fmt: skip
def test_devices_hosts_and_rooms_are_anonymous(label: str) -> None:
    assert label_info(label).kind == "anonymous"
    # the advisor's first name with such a lead label: the A1 swap through a device, refused
    assert roles("Zorvan", label).refused == REFUSE_ADVISOR_WEAK


def test_two_name_words_beside_digits_are_still_a_person() -> None:
    assert label_info("Mira Testlead 2").kind == "named"
    assert label_info("Mira Testlead (Acme 2)").kind == "named"


@pytest.mark.parametrize(
    "label",
    [
        "Zor​van Quil‍let", "Zor­van Quillet", "Ｚｏｒｖａｎ Quillet",
        "ZorvanQuillet", "‎Zorvan Quillet‏",
    ],
)
def test_hidden_characters_camel_case_and_full_width_labels_match(label: str) -> None:
    assert match(label) == "strong"


# ------------------------------------------------------------------ one rule for the speaker left


def test_more_staff_beside_a_strong_advisor_is_the_owner_or_the_call_is_refused() -> None:
    """A lead who shares a full name with staff, beside a second device of the advisor's (or of the
    lead's, or a named relative): the lead would become Sales Rep - 2. Refused unless the extra
    staff member is the lead's active owner and the speaker left is clear."""
    r = roster(PRILO)
    assert roles("Zorvan Quillet", "Prilo Vantesh", "iPhone", r=r).refused == REFUSE_LEAD_AMBIGUOUS
    assert roles("Zorvan Quillet", "Prilo Vantesh", "Galaxy S23", r=r).refused == REFUSE_LEAD_AMBIGUOUS
    # the lead has an active staff member's name and a named relative is on the call
    assert roles("Zorvan Quillet", "Prilo Vantesh", "Kelto Brunwick", r=r).refused == REFUSE_LEAD_AMBIGUOUS
    # a manager who is not the owner looks the same as that: refused too
    assert roles("Zorvan Quillet", "Brexa Tumwold", "Mira Testlead").refused == REFUSE_LEAD_AMBIGUOUS
    # the owner beside a second device: the speaker left is not clear
    assert roles("Zorvan Quillet", "Advi Sorname", "iPhone").refused == REFUSE_LEAD_AMBIGUOUS


@pytest.mark.parametrize("nickname", ["Zed", "Zor", "Zorv"])
def test_a_weak_advisor_beside_a_nickname_is_refused(nickname: str) -> None:
    # the lead is labelled with the advisor's first name, the advisor joins under a nickname
    assert roles("Zorvan", nickname).refused == REFUSE_ADVISOR_WEAK


def test_the_owners_namesake_and_a_stale_advisor_id_are_refused() -> None:
    # the lead shares the owner's full name, the advisor (unknown to the call) joins as "Zed"
    assert roles("Advi Sorname", "Zed", advisor=None).refused == REFUSE_ADVISOR_WEAK
    # the advisor id is stale (the owner); the lead shares the owner's first name; advisor "Zed"
    assert roles("Advi", "Zed", advisor=OWNER_ID).refused == REFUSE_ADVISOR_WEAK
    # a lead with two words, one of them sharing a prefix with the advisor's name
    assert roles("Zorvan", "Zorvana Testlead").refused == REFUSE_ADVISOR_WEAK


def test_the_ordinary_good_cases_are_accepted() -> None:
    a = roles("Zorvan Quillet", "Mira")  # advisor's full name, lead's first name only
    assert a.refused is None and a.roles["Mira"] == LEAD
    b = roles("Zorvan Quillet", "iPhone")  # the lead on a phone
    assert b.refused is None and b.roles["iPhone"] == LEAD
    c = roles("Zorvan", "Mira Testlead")  # advisor's first name, lead's full name
    assert c.refused is None and c.weak_advisor and c.roles["Mira Testlead"] == LEAD
