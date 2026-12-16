"""The staff list's names in the scrub (hub_worker.captions.convert): the list's forms are built once
per list and matched only where they can occur, with exactly the results of matching every form in
every call (compared on generated texts with accents, broken characters, possessives, underscores,
joined words, phrases, emails and two-letter names), both self-checks still cover them, and a full
list costs little more than none. Invented, obviously fictional names only."""

from __future__ import annotations

import random
import re
import time
from collections.abc import Callable

import pytest
from captions_fixtures import STAFF, Cue, people, roster, vtt

from hub_worker.captions import convert as conv
from hub_worker.captions.roles import Roster, StaffList

FIRST = ("Orvel", "Tessa", "Brannoc", "Ilvy", "Quorra", "Faxen", "Merrit", "Jorund", "Selka", "Wendrik")
LAST = ("Pobble", "Grimsel", "Fennick", "Trask", "Holloway", "Dunmere", "Ketterby", "Lisk", "Vantor", "Myrr")


def full_list() -> StaffList:
    """100 people with 6 labels each: names, reordered, joined, emails, honorifics, variants."""
    return StaffList(
        [
            (
                [f"{a} {b}", f"{b} {a}x", f"{a}{b}", f"{a.lower()}.{b.lower()}@example.org", f"Dr {a} {b}y",
                 f"{a}a {b}"],
                False,
            )
            for a in FIRST
            for b in LAST
        ],
        state="read",
    )  # fmt: skip


# labels that exercise every kind of form: accents, a broken character, a possessive, an underscore,
# joined words, an email, two-letter names, everyday words, another script
ODD = [
    "Dórvel Ashkín", "Ke�lto Brunwick", "Om Prakashvel", "Jo Ferrimund", "Will Hunterson", "Mark Dawnly",
    "QuennaMarlow", "selka_trask@example.org", "Grace Hope", "Зорван Кельтов", "Miña Ostrel",
]  # fmt: skip
SMALL = StaffList([([label], False) for label in ODD], state="read")


def _old_spans(self: conv._Matcher, text: str) -> list[tuple[int, int, str]]:
    """The scrub's matching as it was before the staff list's forms were filtered (a frozen copy)."""
    folded = conv._folded(text)
    found: list[tuple[int, int, str]] = []
    for pattern, placeholder in self._patterns:
        for m in pattern.finditer(folded):
            found.append((m.start(), m.end(), placeholder))
    if self._plain and conv._FFFD in folded:
        broken: dict[str, re.Pattern[str]] = {}
        for m in conv._WORDS.finditer(folded):
            word = m.group(0)
            if conv._FFFD not in word or sum(c != conv._FFFD for c in word) < 2 or len(word) > 60:
                continue
            rx = broken.get(word)
            if rx is None:
                if len(broken) >= conv.MAX_BROKEN_WORDS:
                    raise conv._Malformed
                rx = re.compile(
                    "".join(conv._WILD if c == conv._FFFD else re.escape(c) for c in word), re.IGNORECASE
                )
                broken[word] = rx
            hit = next((f for f in self._plain if rx.fullmatch(f)), None)
            if hit is not None:
                found.append((m.start(), m.end(), self.forms.insensitive[hit]))
    found.sort(key=lambda s: (s[0], -s[1]))
    merged: list[tuple[int, int, str]] = []
    for a, b, p in found:
        if merged and a < merged[-1][1]:
            last = merged[-1]
            merged[-1] = (last[0], max(last[1], b), "[PA_NAME]" if "[PA_NAME]" in (p, last[2]) else p)
        else:
            merged.append((a, b, p))
    return merged


def _old_left(out: str, forms: conv.Forms) -> bool:
    """The independent self-check as it was (a frozen copy)."""
    words, capital, joined = forms.check, forms.check_capital, forms.joined
    for line in out.split("\n"):
        m = conv._ROLE_LINE.match(line)
        if m is None:
            return True
        for chunk in line[m.end() :].split():
            letters = conv._letters(chunk)
            if len(letters) < 4 or letters in conv._PLACEHOLDER_LETTERS:
                continue
            stem = letters[:-1] if conv._POSSESSIVE_END.search(chunk) else letters
            if letters in words or stem in words or any(j in letters for j in joined):
                return True
            if (letters in capital or stem in capital) and next(c for c in chunk if c.isalpha()).isupper():
                return True
    return False


def as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every listed form in every call's patterns, matched and checked as before."""
    monkeypatch.setattr(conv, "listed_forms", lambda staff, keep=frozenset(): staff.label_texts())
    monkeypatch.setattr(conv._Matcher, "spans", _old_spans)
    monkeypatch.setattr(conv, "_left", _old_left)


def _spoken(rng: random.Random, name: str) -> str:
    glue = rng.choice(["{}", "({})", "{}'s", "{}’s", "{},", "{}_", "_{}", "{}2", "“{}”", "-{}-", "{}."])
    form = rng.randrange(8)
    if form == 0:
        name = name.lower()
    elif form == 1:
        name = name.upper()
    elif form == 2 and len(name) > 3:
        name = name[:2] + "�" + name[3:]
    elif form == 3:
        name = name.replace(" ", ".")
    elif form == 4:
        name = name.replace(" ", "")
    elif form == 5:
        name = name.replace(" ", "_")
    return glue.format(name)


FILLER = ("we", "can", "look", "at", "the", "fee", "will", "mark", "it", "hope", "grace", "om", "jo", "next",
          "week", "café", "naïve", "plan", "data", "role", "and", "so")  # fmt: skip


def _call(rng: random.Random, lst: StaffList) -> str:
    names = [*lst.label_texts(), "Mira Testlead", "Zorvan Quillet", "Kelto Brunwick", *ODD]
    lead = rng.choice(["Mira Testlead", "Pell Testkin", rng.choice(ODD), rng.choice(lst.label_texts())])
    cues = []
    for i in range(rng.randrange(4, 12)):
        words = [rng.choice(FILLER) for _ in range(rng.randrange(3, 10))]
        for _ in range(rng.randrange(0, 3)):
            words.insert(rng.randrange(len(words) + 1), _spoken(rng, rng.choice(names)))
        cues.append(Cue(i * 5.0, "Zorvan Quillet" if i % 2 == 0 else lead, " ".join(words)))
    return vtt(cues)


@pytest.mark.parametrize("lst", ["small", "full"])
@pytest.mark.parametrize("seed", [3, 20261216])
def test_the_filtered_scrub_gives_exactly_the_results_of_matching_every_form(
    monkeypatch: pytest.MonkeyPatch, lst: str, seed: int
) -> None:
    staff = SMALL if lst == "small" else full_list()
    rng = random.Random(seed)
    texts = [_call(rng, staff) for _ in range(150)]
    r = Roster(STAFF, staff=staff)
    now = [conv.convert(t, people(), r) for t in texts]
    with monkeypatch.context() as m:
        as_before(m)
        before = [conv.convert(t, people(), Roster(STAFF, staff=staff)) for t in texts]
    assert [(c.text, c.refused, c.stats) for c in now] == [(c.text, c.refused, c.stats) for c in before]
    converted = sum(1 for c in now if c.refused is None)
    assert converted > 20 and any("[PA_NAME]" in c.text for c in now)


def test_the_forms_are_built_once_per_list() -> None:
    staff = full_list()
    first = conv.listed_forms(staff, frozenset())
    assert first is not None and conv.listed_forms(staff, frozenset()) is first
    assert conv.listed_forms(staff, frozenset({"pobble"})) is not first  # other keep words: built again
    assert conv.listed_forms(StaffList(), frozenset()) is None


def test_both_self_checks_still_cover_listed_forms(monkeypatch: pytest.MonkeyPatch) -> None:
    cues = [Cue(0, "Zorvan Quillet", "Hello Mira, Orvel Pobble joins us, and OrvelPobble too."),
            Cue(4, "Mira Testlead", "Thanks, nice to meet you all.")]  # fmt: skip
    r = Roster(STAFF, staff=full_list())
    ok = conv.convert(vtt(cues), people(), r)
    assert ok.refused is None and "orvel" not in ok.text.lower() and "pobble" not in ok.text.lower()
    # the scrub broken on purpose: the independent pass still finds a listed word and a joined name
    monkeypatch.setattr(conv._Matcher, "scrub", lambda self, text: (text, 0))
    monkeypatch.setattr(conv._Matcher, "spans", lambda self, text: [])
    assert conv.convert(vtt(cues), people(), r).refused == conv.NAME_LEFT
    joined_only = [Cue(0, "Zorvan Quillet", "Hello, xOrvelPobblex is here."), Cue(4, "Mira Testlead", "Hi.")]
    assert conv.convert(vtt(joined_only), people(), r).refused == conv.NAME_LEFT
    monkeypatch.undo()
    # the scrub's own self-check: a listed form that the scrub left is found in the output
    monkeypatch.setattr(conv._Matcher, "scrub", lambda self, text: (text, 0))
    monkeypatch.setattr(conv, "_left", lambda out, forms: False)
    assert conv.convert(vtt(cues), people(), r).refused == conv.NAME_LEFT


def _best(fn: Callable[[], object], runs: int = 3) -> float:
    best = float("inf")
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - start)
    return best


def test_a_full_list_costs_little_more_than_none() -> None:
    """At the raw text cap, a list of 100 people with 6 labels each: under 1.5 times the time of no
    list (a ratio of best-of-three timings, so a slow machine slows both alike)."""
    lines = "we can look at the course fee next week, Mira and Zorvan will talk about it. " * 2
    cues = [Cue(i * 4.0, "Zorvan Quillet" if i % 2 == 0 else "Mira Testlead", lines) for i in range(2800)]
    text = vtt(cues)
    assert 500_000 < len(text) <= conv.RAW_FACTOR * 150_000  # read whole, up to the cap
    with_list = Roster(STAFF, staff=full_list())
    conv.convert(text, people(), with_list)  # the list's forms are built once
    none = _best(lambda: conv.convert(text, people(), roster()))
    full = _best(lambda: conv.convert(text, people(), with_list))
    assert full < 1.5 * none, (full, none)
