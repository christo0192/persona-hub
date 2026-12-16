"""The confirmed staff list (hub_worker.captions.roles.StaffList, reader.read_staff): exact-key
matching, a listed label is never the lead, the listed stand-in and its refusals, the shares, the
file's bounds and failures, and proof that without a list every decision is exactly what it was.
Invented, obviously fictional names only."""

from __future__ import annotations

import itertools
import json
import logging
import random
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from captions_fixtures import ADVISOR_ID, MANAGER_ID, OWNER_ID, STAFF, Cue, people, roster, vtt

from hub_worker.captions import convert as conv
from hub_worker.captions import roles as roles_mod
from hub_worker.captions.reader import read_staff, staff_file
from hub_worker.captions.roles import (
    ADVISOR,
    LEAD,
    LISTED_LEAD_SHARE,
    REFUSE_ADVISOR_AMBIGUOUS,
    REFUSE_ADVISOR_NOT_FOUND,
    REFUSE_ADVISOR_WEAK,
    REFUSE_LEAD_AMBIGUOUS,
    REFUSE_LEAD_NOT_FOUND,
    REFUSE_SINGLE_SPEAKER,
    CallPeople,
    LabelInfo,
    Roster,
    StaffList,
    decide,
    fold,
    label_info,
)

TAKER = "Dorvel Ashkin"  # listed, takes calls
EXPERT = "Quenna Marlow"  # listed, does not take calls
MANAGER = "Brexa Tumwold"  # on the roster, not the owner


def staff(*people_: tuple[Sequence[str], bool]) -> StaffList:
    return StaffList(people_, state="read")


LIST = staff(([TAKER, "dorvel.ashkin@example.org"], True), ([EXPERT], False), ([MANAGER], False))


def r_with(lst: StaffList | None = LIST) -> Roster:
    return Roster(STAFF, staff=lst)


def even(*labels: str) -> dict[str, float]:
    return {label: 1 / len(labels) for label in labels}


def roles(*labels: str, shares: dict[str, float] | None = None, lst: StaffList | None = LIST,
          advisor: int | None = ADVISOR_ID, owner: int | None = OWNER_ID):  # fmt: skip
    return decide(list(labels), people(advisor, owner), r_with(lst),
                  shares=even(*labels) if shares is None else shares)  # fmt: skip


# ------------------------------------------------------------------ the list itself


@pytest.mark.parametrize(
    ("label", "listed"),
    [
        (TAKER, True),
        ("Ashkin Dorvel", True),  # reordered: the same key
        ("dorvel ashkin", True),
        ("Dorvel Ashkin (2)", True),  # the bracket is dropped
        ("Dr. Dorvel Ashkin", True),  # the honorific is dropped
        ("dorvel.ashkin@example.org", True),  # a listed email
        ("Dorvel", False),  # one shared word is never enough
        ("Dorvel A", False),  # an initial: weak at most
        ("Dorvel Ashkins", False),  # a longer word is another key
        ("Dorv Ashkin", False),  # a prefix is another key
        ("Dorvel Ashkin Testlead", False),  # a word more is another key
        ("iPhone", False),
    ],
)
def test_a_label_is_listed_only_by_its_exact_key(label: str, listed: bool) -> None:
    assert (LIST.get(label_info(label)) is not None) is listed


def test_entries_that_are_not_two_words_or_an_email_are_ignored_and_counted() -> None:
    lst = staff((["Dorvel", "iPhone", "Guest", "Admissions Team", "x" * 300, TAKER], True))
    assert (len(lst), lst.labels, lst.ignored, lst.people) == (1, 1, 5, 1)


def test_a_key_listed_under_two_people_is_staff_that_takes_no_call() -> None:
    lst = staff(([TAKER], True), (["Ashkin Dorvel"], True))
    got = lst.get(label_info(TAKER))
    assert got is not None and not got.takes_calls
    # so it never stands in
    assert (
        roles(TAKER, "Mira Testlead", lst=lst, advisor=None, owner=None).refused == REFUSE_ADVISOR_NOT_FOUND
    )


# ------------------------------------------------------------------ a listed label is never the lead


def test_the_advisor_and_listed_speakers_only_have_no_lead() -> None:
    assert roles("Zorvan Quillet", EXPERT).refused == REFUSE_LEAD_NOT_FOUND
    assert roles("Zorvan Quillet", TAKER).refused == REFUSE_LEAD_NOT_FOUND
    # without the list the expert would have been the lead
    assert roles("Zorvan Quillet", EXPERT, lst=None).roles[EXPERT] == LEAD


def test_a_listed_expert_beside_a_strong_advisor_is_more_staff() -> None:
    d = roles("Zorvan Quillet", EXPERT, "Mira Testlead")
    assert d.refused is None and (d.staff, d.listed_staff, d.listed_advisor) == (1, 1, False)
    assert d.roles == {"Zorvan Quillet": ADVISOR, EXPERT: "Sales Rep - 2", "Mira Testlead": LEAD}
    # without the list: two unmatched speakers, refused
    assert roles("Zorvan Quillet", EXPERT, "Mira Testlead", lst=None).refused == REFUSE_LEAD_AMBIGUOUS


def test_a_listed_roster_colleague_beside_a_strong_advisor_is_allowed() -> None:
    d = roles("Zorvan Quillet", MANAGER, "Mira Testlead")
    assert d.refused is None and d.roles[MANAGER] == "Sales Rep - 2"
    assert roles("Zorvan Quillet", MANAGER, "Mira Testlead", lst=None).refused == REFUSE_LEAD_AMBIGUOUS


def test_the_lead_must_speak_enough_when_a_listed_person_is_on_the_call() -> None:
    quiet = {"Zorvan Quillet": 0.5, EXPERT: 0.45, "Mira Testlead": 0.05}
    assert roles("Zorvan Quillet", EXPERT, "Mira Testlead", shares=quiet).refused == REFUSE_LEAD_AMBIGUOUS
    # no shares at all: a rule that needs one refuses
    d = decide(["Zorvan Quillet", EXPERT, "Mira Testlead"], people(), r_with())
    assert d.refused == REFUSE_LEAD_AMBIGUOUS
    # two labels of one lead are one speaker: their shares are summed
    split = {"Zorvan Quillet": 0.5, EXPERT: 0.38, "Mira Testlead": 0.06, "Testlead Mira": 0.06}
    ok = roles("Zorvan Quillet", EXPERT, "Mira Testlead", "Testlead Mira", shares=split)
    assert ok.refused is None and ok.roles["Testlead Mira"] == LEAD


def test_a_lead_that_matches_a_listed_name_beside_a_listed_person_is_refused() -> None:
    # the expert's second device shows the expert's first name: it is not taken for the lead
    assert roles("Zorvan Quillet", EXPERT, "Quenna").refused == REFUSE_LEAD_AMBIGUOUS
    # a lead who only shares a first name with the listed person is no match: accepted
    assert roles("Zorvan Quillet", EXPERT, "Quenna Testlead").roles["Quenna Testlead"] == LEAD


def test_the_lead_must_be_clear_beside_listed_staff() -> None:
    for lead in ("iPhone", "Мира", "Brexa"):
        assert roles("Zorvan Quillet", EXPERT, lead).refused == REFUSE_LEAD_AMBIGUOUS


def test_listed_staff_with_unlisted_roster_staff_is_refused_as_today() -> None:
    r = Roster([*STAFF, roles_mod.Person(105, None, ("Prilo Vantesh",))], staff=LIST)
    d = decide(["Zorvan Quillet", EXPERT, "Prilo Vantesh", "Mira Testlead"], people(), r,
               shares=even("Zorvan Quillet", EXPERT, "Prilo Vantesh", "Mira Testlead"))  # fmt: skip
    assert d.refused == REFUSE_LEAD_AMBIGUOUS


def test_a_weak_advisor_or_the_owner_standing_in_with_a_listed_person_is_refused() -> None:
    assert roles("Zorvan", EXPERT, "Mira Testlead").refused == REFUSE_ADVISOR_WEAK
    assert roles("Advi Sorname", EXPERT, "Mira Testlead").refused == REFUSE_ADVISOR_WEAK
    assert roles("Zorvan", EXPERT).refused == REFUSE_LEAD_NOT_FOUND


# ------------------------------------------------------------------ the listed stand-in


def test_the_one_listed_person_who_takes_calls_stands_in() -> None:
    d = roles(TAKER, "Mira Testlead", advisor=ADVISOR_ID)
    assert d.refused is None and d.listed_advisor and d.roles == {TAKER: ADVISOR, "Mira Testlead": LEAD}
    # with a listed expert beside: allowed
    d2 = roles(TAKER, EXPERT, "Mira Testlead")
    assert d2.refused is None and d2.roles[EXPERT] == "Sales Rep - 2" and d2.listed_staff == 1
    # the email label of the same person stands in too
    assert roles("dorvel.ashkin@example.org", "Mira Testlead").refused is None
    # without the list: the advisor was not found
    assert roles(TAKER, "Mira Testlead", lst=None).refused == REFUSE_ADVISOR_NOT_FOUND


@pytest.mark.parametrize(
    ("labels", "why"),
    [
        ((TAKER, "Ashkin Testlead"), "the lead shares a word with the stand-in's names"),
        ((TAKER, "Dorvelina Testlead"), "the lead's word starts with the stand-in's name"),
        ((TAKER, "Zorvana Testlead"), "a prefix of the absent advisor's name"),
        ((TAKER, "Mira"), "a one-word lead is not very clear"),
        ((TAKER, "iPhone"), "a device is not clear"),
        ((TAKER, "Мира Тестлид"), "another script is not clear"),
        ((TAKER, "Brexa Kelton", "Mira Testlead"), "two people left"),
        ((TAKER, "Prilo Vantesh", "Mira Testlead"), "roster staff beside the stand-in"),
        ((TAKER,), "one speaker"),
        ((TAKER, "Quenna", "Mira Testlead"), "two people left"),
    ],
)
def test_the_stand_in_is_refused_when_anything_is_uncertain(labels: tuple[str, ...], why: str) -> None:
    r = Roster([*STAFF, roles_mod.Person(105, None, ("Prilo Vantesh",))], staff=LIST)
    assert decide(list(labels), people(), r, shares=even(*labels)).refused == REFUSE_ADVISOR_NOT_FOUND, why


def test_a_listed_roster_colleague_who_takes_no_call_may_sit_beside_the_stand_in() -> None:
    d = roles(TAKER, MANAGER, "Mira Testlead")
    assert d.refused is None and d.roles[MANAGER] == "Sales Rep - 2" and d.listed_staff == 1


def test_the_stand_in_is_refused_with_two_candidates_or_a_quiet_lead() -> None:
    two = staff(([TAKER], True), (["Kelto Brunwick"], True))
    assert roles(TAKER, "Kelto Brunwick", "Mira Testlead", lst=two).refused == REFUSE_ADVISOR_NOT_FOUND
    quiet = {TAKER: 0.95, "Mira Testlead": 0.05}
    assert roles(TAKER, "Mira Testlead", shares=quiet).refused == REFUSE_ADVISOR_NOT_FOUND
    at_bar = {TAKER: 1 - LISTED_LEAD_SHARE, "Mira Testlead": LISTED_LEAD_SHARE}
    assert roles(TAKER, "Mira Testlead", shares=at_bar).refused is None


def test_the_advisor_or_the_owner_on_the_call_wins_over_the_stand_in() -> None:
    d = roles("Zorvan Quillet", TAKER, "Mira Testlead")
    assert d.refused is None and d.roles[TAKER] == "Sales Rep - 2" and not d.listed_advisor
    # the owner standing in, with a listed person: refused as without the list (more staff)
    assert roles("Advi Sorname", TAKER, "Mira Testlead").refused == REFUSE_ADVISOR_WEAK
    # the advisor matched weakly: the stand-in is not used, more staff refuses
    assert roles("Zorvan", TAKER, "Mira Testlead").refused == REFUSE_ADVISOR_WEAK


def test_a_listed_label_that_matches_the_advisor_is_the_advisor() -> None:
    lst = staff((["Zorvan Quillet"], True))
    d = roles("Zorvan Quillet", "Mira Testlead", lst=lst)
    assert d.refused is None and d.roles["Zorvan Quillet"] == ADVISOR and not d.listed_advisor


# ------------------------------------------------------------------ no list: exactly as before


def _decide_as_before(
    labels: Sequence[str], people_: CallPeople, roster_: Roster, keep: frozenset[str] = frozenset()
) -> roles_mod.RoleDecision:
    """The rules exactly as they were before the staff list (a frozen copy, for the comparison)."""
    groups: dict[tuple[str, ...], list[str]] = {}
    infos: dict[tuple[str, ...], LabelInfo] = {}
    for label in labels:
        info = label_info(label, keep)
        key = info.key if info.kind != "anonymous" else ("~" + " ".join(fold(label[:200]).split()),)
        groups.setdefault(key, []).append(label)
        infos.setdefault(key, info)
    speakers = list(groups)
    n = len(speakers)

    def refuse(code: str, **kw: Any) -> roles_mod.RoleDecision:
        return roles_mod.RoleDecision(code, speakers=n, **kw)

    strength = {k: roster_.match(infos[k], people_.advisor_id) for k in speakers}
    advisor = [k for k in speakers if strength[k] is not None]
    fallback = False
    if not advisor:
        owner = roster_.stand_in(people_.owner_id)
        advisor = [k for k in speakers if roster_.strong_any(infos[k], owner)]
        if len(advisor) != 1:
            return refuse(REFUSE_ADVISOR_NOT_FOUND)
        strength[advisor[0]] = "strong"
        fallback = True
    if len(advisor) > 1:
        return refuse(REFUSE_ADVISOR_AMBIGUOUS)
    a = advisor[0]
    weak = strength[a] == "weak"
    if n == 1:
        return refuse(REFUSE_SINGLE_SPEAKER, owner_fallback=fallback, weak_advisor=weak)
    staff_ = [k for k in speakers if k != a and roster_.strong_any(infos[k])]
    rest = [k for k in speakers if k != a and k not in staff_]
    flags = {"owner_fallback": fallback, "weak_advisor": weak, "staff": len(staff_)}
    if not rest:
        return refuse(REFUSE_LEAD_NOT_FOUND, **flags)
    if len(rest) > 1:
        return refuse(REFUSE_LEAD_AMBIGUOUS, **flags)
    lead = infos[rest[0]]
    clear = lead.kind == "named" and not roster_.any_match(lead)

    def very_clear() -> bool:
        words = [t for t in lead.tokens if len(t) >= 3]
        if len(words) < 2:
            return False
        names = roster_.tokens_of(people_.advisor_id) | roster_.tokens_of(people_.owner_id)
        anchors = [x for x in names if len(x) >= 3]
        return not any(w.startswith(x) or x.startswith(w) for w in words for x in anchors)

    if weak or fallback:
        if staff_ or not (clear and very_clear()):
            return refuse(REFUSE_ADVISOR_WEAK, **flags)
    elif staff_:
        owner = roster_.stand_in(people_.owner_id)
        if not clear or not all(roster_.strong_any(infos[k], owner) for k in staff_):
            return refuse(REFUSE_LEAD_AMBIGUOUS, **flags)
    elif roster_.match(lead, people_.advisor_id) is not None:
        return refuse(REFUSE_ADVISOR_AMBIGUOUS, **flags)
    out: dict[str, str] = {}
    for label in groups[a]:
        out[label] = ADVISOR
    for i, k in enumerate(staff_, start=2):
        for label in groups[k]:
            out[label] = f"Sales Rep - {i}"
    for label in groups[rest[0]]:
        out[label] = LEAD
    return roles_mod.RoleDecision(None, out, n, fallback, weak, len(staff_))


POOL = (
    "Zorvan Quillet", "Zorvan", "Zorvan Q", "Quillet Zorvan", "zorvan.quillet@example.org", "iPhone",
    "ज़ोरवन", "Advi Sorname", "Advi", "Brexa Tumwold", "Brexa", "Mira Testlead", "Mira", "Мира",
    "Galaxy S23", "Zorvana Testlead", "Pell Testkin", "Kelto Brunwick", TAKER, EXPERT, "Guest",
    "Zed", "Mira Testlead (2)",
)  # fmt: skip
CASES = [
    combo
    for size in (1, 2, 3, 4)
    for combo in itertools.combinations(POOL, size)
    if size < 4 or random.Random(hash(combo) & 0xFFFF).random() < 0.05
]


@pytest.mark.parametrize("ids", [(ADVISOR_ID, OWNER_ID), (OWNER_ID, OWNER_ID), (None, OWNER_ID),
                                 (999, None), (MANAGER_ID, OWNER_ID)])  # fmt: skip
def test_without_a_list_every_decision_is_exactly_as_before(ids: tuple[int | None, int | None]) -> None:
    p = CallPeople(*ids)
    rng = random.Random(20261216)
    unreadable = StaffList(state="unusable", error="ValueError")
    for combo in CASES:
        labels = list(combo)
        before = _decide_as_before(labels, p, roster())
        shares = {label: rng.random() for label in labels}
        for r in (roster(), Roster(STAFF, staff=unreadable)):
            assert decide(labels, p, r) == before, combo
            assert decide(labels, p, r, shares=shares) == before, combo
    assert len(CASES) > 2000


def test_without_a_list_a_conversion_is_byte_identical(monkeypatch: pytest.MonkeyPatch) -> None:
    """The converter with the frozen rules and with today's, no list: the same text, code and counts."""
    from captions_fixtures import conversation

    texts = [vtt(conversation()), vtt(conversation(lead="Zorvan Testlead")),
             vtt([*conversation(), Cue(31, "Brexa Tumwold", "I am the manager, Mira.")]),
             vtt([*conversation(), Cue(31, "Pell Testkin", "Hi Mira.")])]  # fmt: skip
    now = [conv.convert(t, people(), roster()) for t in texts]
    monkeypatch.setattr(roles_mod, "decide", lambda labels, p, r, keep=frozenset(), **kw: _decide_as_before(
        labels, p, r, keep))  # fmt: skip
    before = [conv.convert(t, people(), roster()) for t in texts]
    assert [(c.text, c.refused, c.stats) for c in now] == [(c.text, c.refused, c.stats) for c in before]


# ------------------------------------------------------------------ the swap generator


FIRST = ("Orvel", "Tessa", "Brannoc", "Ilvy", "Quorra", "Faxen", "Merrit", "Jorund", "Selka", "Wendrik")
LAST = ("Pobble", "Grimsel", "Fennick", "Trask", "Holloway", "Dunmere", "Ketterby", "Lisk")


def _person(rng: random.Random) -> str:
    return f"{rng.choice(FIRST)} {rng.choice(LAST)}"


def _advisor_label(rng: random.Random) -> str:
    return rng.choice(["Zorvan Quillet", "Zorvan", "Quillet Zorvan", "zorvan.quillet@example.org",
                       "iPhone", "ज़ोरवन", "Zed", "Zorvan's iPhone"])  # fmt: skip


def _lead_label(rng: random.Random, first: str, last: str) -> str:
    shapes = [f"{first} {last}", first, f"{last} {first}", "Galaxy S23", "Мира", f"{first} {last} (2)"]
    shapes += [f"{first.lower()}{rng.randrange(10, 99)}", TAKER, EXPERT, "Zorvan", "Advi Sorname"]
    return rng.choice(shapes)


def _call(rng: random.Random) -> tuple[list[str], dict[str, str], dict[str, float]]:
    """One invented call with every speaker's true side: advisor, staff, lead or other."""
    truth: dict[str, str] = {}
    side = rng.random()
    if side < 0.55:
        truth[_advisor_label(rng)] = "advisor"
    elif side < 0.7:
        truth[rng.choice(["Advi Sorname", "Advi"])] = "advisor"  # the owner took it
    elif side < 0.88:
        truth[rng.choice([TAKER, "dorvel.ashkin@example.org"])] = "advisor"  # the listed colleague took it
    lead_first, lead_last = rng.choice(FIRST), rng.choice(LAST)
    if rng.random() < 0.9:
        label = _lead_label(rng, lead_first, lead_last)
        truth.setdefault(label, "lead")
    for _ in range(rng.choice([0, 0, 1, 1, 2])):
        extra = rng.random()
        if extra < 0.25:
            truth.setdefault(EXPERT, "staff")
        elif extra < 0.4:
            truth.setdefault(MANAGER, "staff")
        elif extra < 0.5:
            truth.setdefault(TAKER, "staff")
        elif extra < 0.6:
            truth.setdefault("Advi Sorname", "staff")
        elif extra < 0.85:
            other = _person(rng)  # a relative or a friend: never the same name as someone on the call
            if all(label_info(other).key != label_info(x).key for x in truth):
                truth.setdefault(other, "other")
        else:
            truth.setdefault(rng.choice(["iPhone", "Galaxy S23", "LAPTOP-7QK2PLM"]), "other")
    labels = list(truth)
    rng.shuffle(labels)
    weights = {label: rng.choice([0.02, 0.05, 0.1, 0.3, 0.5]) for label in labels}
    total = sum(weights.values())
    return labels, truth, {label: w / total for label, w in weights.items()}


def _wrong(d: roles_mod.RoleDecision, truth: dict[str, str]) -> bool:
    """A role given wrongly. With no true lead on the call, the one other person taken for the lead
    is what the rules do whatever the list (the lead is the one speaker left), not a swap; with no
    one on the advisor side, likewise a staff member taken for it."""
    has_lead = "lead" in truth.values()
    has_advisor = "advisor" in truth.values()
    for label, role in d.roles.items():
        want = truth[label]
        # with nobody on the advisor side, a staff member doing the call is that side: no swap
        if role == ADVISOR and want != "advisor" and (has_advisor or want != "staff"):
            return True
        if role == LEAD and want != "lead" and (has_lead or want != "other"):
            return True
        if role.startswith("Sales Rep - ") and role != ADVISOR and want not in ("staff", "advisor"):
            return True
        if want == "advisor" and role != ADVISOR:
            return True
    return False


@pytest.mark.parametrize("seed", [1, 20261216, 77])
def test_the_list_adds_no_role_swap_but_the_documented_namesake(seed: int) -> None:
    """Calls with known true roles: every call the list newly gets wrong (wrong with it, not wrong
    without it) is a lead whose label is a listed person's, with one more unknown person talking."""
    rng = random.Random(seed)
    accepted = new_wrong = namesakes = 0
    for _ in range(4000):
        labels, truth, shares = _call(rng)
        # the call's advisor is the invented advisor, or unknown (the true sides above follow these ids)
        ids = rng.choice([(ADVISOR_ID, OWNER_ID), (ADVISOR_ID, None), (None, OWNER_ID), (None, None)])
        p = CallPeople(*ids)
        with_list = decide(labels, p, r_with(), shares=shares)
        without = decide(labels, p, roster(), shares=shares)
        if with_list.refused is None:
            accepted += 1
        wrong_without = without.refused is None and _wrong(without, truth)
        if with_list.refused is None and _wrong(with_list, truth) and not wrong_without:
            new_wrong += 1
            lead_label = next(lab for lab, role in with_list.roles.items() if role == LEAD)
            namesake = [
                lab for lab in labels if truth[lab] == "lead" and LIST.get(label_info(lab)) is not None
            ]
            assert namesake, (labels, truth)  # only the documented coincidence
            assert truth[lead_label] == "other"  # the extra unknown person was taken for the lead
            namesakes += 1
    assert accepted > 200
    assert new_wrong == namesakes


# ------------------------------------------------------------------ the scrub and the converter


def test_listed_names_are_scrubbed_as_staff_spoken_or_speaking() -> None:
    cues = [
        Cue(0, "Zorvan Quillet", "Hello Mira, Quenna joins us today, and Dorvel sends regards."),
        Cue(5, EXPERT, "Hi Mira, I will explain the curriculum."),
        Cue(10, "Mira Testlead", "Thanks Quenna and Zorvan, I am Mira, I want to switch roles soon."),
    ]
    out = conv.convert(vtt(cues), people(), r_with())
    assert out.refused is None and out.stats.listed_staff == 1
    for word in ("quenna", "marlow", "dorvel", "mira", "zorvan"):
        assert word not in out.text.lower()
    assert "Quenna joins" not in out.text and "[PA_NAME] joins us today, and [PA_NAME] sends" in out.text
    assert "Speaker Sales Rep - 2 [" in out.text


def test_a_listed_stand_in_converts_with_its_counts() -> None:
    cues = [Cue(0, TAKER, "Hello, this is Dorvel covering for your advisor."),
            Cue(5, "Mira Testlead", "Hi Dorvel, thanks. I want to move into data engineering.")]  # fmt: skip
    out = conv.convert(vtt(cues), people(), r_with())
    assert out.refused is None and out.stats.listed_advisor and out.stats.listed_staff == 0
    assert out.text.startswith("Speaker Sales Rep - 1 [") and "dorvel" not in out.text.lower()


def test_the_list_does_not_count_against_the_bound_on_forms() -> None:
    big = StaffList([([f"Listed{i:03d} Person{i:03d}"], False) for i in range(100)], state="read")
    out = conv.convert(vtt([Cue(0, "Zorvan Quillet", "Hello."), Cue(3, "Mira Testlead", "Hi there.")]),
                       people(), Roster(STAFF, staff=big))  # fmt: skip
    assert out.refused is None


def test_a_full_list_keeps_a_large_conversion_bounded() -> None:
    import time

    big = StaffList([([f"{a} {b}", f"{b}.{a}@example.org"], False) for a in FIRST for b in LAST][:100],
                    state="read")  # fmt: skip
    lines = "we can look at the course fee next week, Mira and Zorvan will talk about it. " * 2
    text = vtt(
        [Cue(i * 4.0, "Zorvan Quillet" if i % 2 == 0 else "Mira Testlead", lines) for i in range(1300)]
    )
    start = time.perf_counter()
    out = conv.convert(text, people(), Roster(STAFF, staff=big), max_chars=400_000)
    assert time.perf_counter() - start < 5.0
    assert out.refused is None and "Mira" not in out.text


# ------------------------------------------------------------------ the file


def write(tmp_path: Path, content: str | bytes) -> Path:
    path = staff_file(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return path


def test_no_file_is_an_empty_list_without_a_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    lst = read_staff(staff_file(tmp_path))
    assert (lst.state, len(lst), lst.error) == ("none", 0, None) and caplog.records == []
    assert read_staff(None).state == "none"


def test_a_good_file_is_read(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    doc = {"version": 1, "people": [{"labels": [TAKER, "Dorvel"], "takes_calls": True}, {"labels": [EXPERT]}]}
    lst = read_staff(write(tmp_path, "﻿" + json.dumps(doc)))
    assert (lst.state, lst.people, lst.labels, lst.ignored) == ("read", 2, 2, 1)
    got = lst.get(label_info(TAKER))
    assert got is not None and got.takes_calls
    expert = lst.get(label_info(EXPERT))
    assert expert is not None and not expert.takes_calls
    assert "2 people, 2 labels in use, 1 ignored" in caplog.text
    for word in ("Dorvel", "Ashkin", "Quenna", "Marlow"):
        assert word not in caplog.text


@pytest.mark.parametrize(
    "content",
    [
        "not json at all, Dorvel Ashkin",
        json.dumps([TAKER]),
        json.dumps({"version": 2, "people": []}),
        json.dumps({"version": True, "people": []}),
        json.dumps({"version": 1, "people": {}}),
        json.dumps({"version": 1, "people": [], "note": TAKER}),
        json.dumps({"version": 1, "people": [{"labels": TAKER}]}),
        json.dumps({"version": 1, "people": [{"labels": [TAKER], "take_calls": True}]}),
        json.dumps({"version": 1, "people": [{"labels": [TAKER], "takes_calls": "yes"}]}),
        json.dumps({"version": 1, "people": [{"labels": [1]}]}),
        json.dumps({"version": 1, "people": [{"labels": [TAKER]}] * (roles_mod.STAFF_MAX_PEOPLE + 1)}),
        json.dumps({"version": 1, "people": [{"labels": [TAKER] * (roles_mod.STAFF_MAX_LABELS + 1)}]}),
        json.dumps({"version": 1, "people": [{"labels": [TAKER + " " * roles_mod.STAFF_MAX_BYTES]}]}),
        b"\xff\xfe" + TAKER.encode("utf-16-le"),
        "[" * 100_000,
    ],
)
def test_a_file_that_cannot_be_used_gives_the_decisions_without_it_and_one_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, content: str | bytes
) -> None:
    caplog.set_level(logging.DEBUG)
    lst = read_staff(write(tmp_path, content))
    assert (lst.state, len(lst)) == ("unusable", 0) and lst.error
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and lst.error in warnings[0].getMessage()
    for word in ("Dorvel", "Ashkin", "dorvel"):
        assert word not in caplog.text
    r = Roster(STAFF, staff=lst)
    assert decide([TAKER, "Mira Testlead"], people(), r, shares=even(TAKER, "Mira Testlead")) == decide(
        [TAKER, "Mira Testlead"], people(), roster()
    )


def test_an_unreadable_path_is_unusable(tmp_path: Path) -> None:
    path = staff_file(tmp_path)
    path.mkdir(parents=True)  # a folder where the file should be
    assert read_staff(path).state == "unusable"
