"""Masking tests. Every name, number and address below is invented."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from hub_worker.masking import (
    Masker,
    MaskingGateError,
    MaskWords,
    check_sendable,
    harvested_names,
    is_issued,
    leak_scan,
    load_spacy,
    mask_spoken_digits,
)


@pytest.fixture
def words(example_dir: Path) -> MaskWords:
    return MaskWords.load(example_dir)


@pytest.fixture
def masker(words: MaskWords) -> Masker:
    return Masker(words, roster_names=["Zorvan Quillby", "Tesk Morrow"], harvested_names=["Plimbo"])


def masked(m: Masker, text: str) -> str:
    return m.mask(text).masked.text


class TestPatterns:
    @pytest.mark.parametrize(
        ("text", "placeholder"),
        [
            ("mail me at qwerty.zed@examplemail.com please", "[EMAIL]"),
            ("it is qwerty dot zed at examplemail dot com ok", "[EMAIL]"),
            ("it is qwertyzed at the rate examplemail dot in ok", "[EMAIL]"),
            ("pay to qwerty@okaxis now", "[UPI]"),
            ("pay to qwerty.zed@newbank now", "[UPI]"),
            ("card 4111 1111 1111 1111 ends", "[CARD]"),
            ("aadhaar 1234 5678 9012 ok", "[AADHAAR]"),
            ("pan ABCDE1234F given", "[PAN]"),
            ("pan abcde1234f given", "[PAN]"),
            ("call +91 9876543210 now", "[PHONE]"),
            ("ref 123456789012345 ok", "[DIGITS]"),
            ("number is nine eight seven six five four three two one zero", "[DIGITS]"),
            ("it is nine eight double seven 6 5 four three", "[DIGITS]"),
        ],
    )
    def test_structured_data_is_masked(self, masker: Masker, text: str, placeholder: str) -> None:
        out = masked(masker, text)
        assert placeholder in out
        assert leak_scan(out) == {}

    def test_email_is_not_counted_as_upi(self, masker: Masker) -> None:
        r = masker.mask("write to zed@examplemail.com").masked
        assert r.counts.get("EMAIL") == 1 and "UPI" not in r.counts

    @pytest.mark.parametrize(
        "text",
        [
            "the fee is 2.5 lakh, that is 250000 rupees",
            "about 30,000 a month for 6 months",
            "two or three years, maybe four",
            "batch starts on 12 January at 10.30",
            "I have 7 years in 2 companies",
        ],
    )
    def test_amounts_and_ordinary_numbers_are_kept(self, masker: Masker, text: str) -> None:
        assert masked(masker, text) == text

    def test_spoken_digits_need_seven_digits_and_two_words(self) -> None:
        assert mask_spoken_digits("one two three four five six")[1] == 0
        assert mask_spoken_digits("one two three four five six seven")[1] == 1
        assert mask_spoken_digits("98 45 01 23")[1] == 0  # numerals only: left to the patterns
        assert mask_spoken_digits("nine eight, four-five, zero one two")[1] == 1
        assert mask_spoken_digits("nine eight lakh four five zero one two")[1] == 0


class TestNames:
    def test_roster_names_become_pa_name(self, masker: Masker) -> None:
        out = masked(masker, "Speaker Sales Rep [0:00:01.0]: I am Zorvan from the team, tesk will call")
        assert out == "Speaker Sales Rep [0:00:01.0]: I am [PA_NAME] from the team, [PA_NAME] will call"

    def test_greeting_slots_and_harvested_names(self, masker: Masker) -> None:
        r = masker.mask("Speaker Prospect [0:00:02.0]: Hi Quarnith, this is Velmora. Plimbo told me.")
        assert r.masked.text == "Speaker Prospect [0:00:02.0]: Hi [NAME], this is [NAME]. [NAME] told me."
        assert r.slot_candidates == Counter({"Quarnith": 1, "Velmora": 1})

    def test_slot_words_that_are_not_names_stay(self, masker: Masker) -> None:
        assert masked(masker, "hello there, this is Acme calling") == "hello there, this is Acme calling"
        # a stop word is never harvested, but the slot itself is still masked (pass 2 behaviour)
        r = masker.mask("hi June")
        assert r.masked.text == "hi [NAME]" and r.slot_candidates == Counter()

    def test_labels_are_never_touched(self, masker: Masker) -> None:
        text = (
            "Speaker Prospect - 1 [0:00:01.119]: am I speaking to Velmora\n"
            "Speaker A [0:00:03.5]: yes this is Velmora\n"
            "a line with no label, my name is Quarnith"
        )
        lines = masked(masker, text).split("\n")
        assert lines[0].startswith("Speaker Prospect - 1 [0:00:01.119]:")
        assert lines[1].startswith("Speaker A [0:00:03.5]:")
        assert lines[0].endswith("am I speaking to [NAME]")
        assert lines[2].endswith("my name is [NAME]")

    def test_harvest_keeps_names_seen_twice(self) -> None:
        assert harvested_names(Counter({"Velmora": 2, "Quarnith": 1})) == {"Velmora"}


@dataclass
class _Ent:
    start_char: int
    end_char: int
    label_: str
    text: str


@dataclass
class _Doc:
    text: str
    ents: list[_Ent]


class _FakeNlp:
    """Stands in for a spaCy pipeline: tags the invented names it is told about."""

    def __init__(self, names: list[str]) -> None:
        self.names = names
        self.seen: list[str] = []

    def pipe(self, texts: list[str], batch_size: int = 0) -> list[_Doc]:
        docs = []
        for t in texts:
            self.seen.append(t)
            ents = []
            for n in self.names:
                i = t.find(n)
                if i >= 0:
                    ents.append(_Ent(i, i + len(n), "PERSON", n))
            ents.append(_Ent(0, 0, "ORG", ""))
            docs.append(_Doc(t, ents))
        return docs


class TestNameModel:
    def test_person_entities_are_masked_and_keep_words_survive(self, words: MaskWords) -> None:
        nlp = _FakeNlp(["Orrin Vale", "Brightpath"])
        m = Masker(words, nlp=nlp, ner_note="fake")
        r = m.mask("Speaker Prospect [0:00:05.0]: Orrin Vale said Brightpath was fine").masked
        assert r.text == "Speaker Prospect [0:00:05.0]: [NAME] said Brightpath was fine"
        assert r.ner_applied is True and r.counts["NAME"] == 1
        # the model only ever sees utterance bodies, after the pattern and roster passes
        assert all(not s.startswith("Speaker") for s in nlp.seen)

    def test_without_a_model_the_flag_says_so(self, masker: Masker) -> None:
        r = masker.mask("hello").masked
        assert r.ner_applied is False and r.ner_note
        assert masker.ner_available is False

    def test_load_spacy_reports_why_it_is_missing(self) -> None:
        nlp, note = load_spacy("no_such_model_xyz")
        assert nlp is None and note


class TestGate:
    def test_issued_text_without_name_model(self, masker: Masker) -> None:
        r = masker.mask("hello there").masked
        assert is_issued(r)
        assert check_sendable(r, require_ner=False) is r
        with pytest.raises(MaskingGateError, match="name detection"):
            check_sendable(r, require_ner=True)

    def test_forged_text_is_refused(self, masker: Masker) -> None:
        r = masker.mask("hello").masked
        with pytest.raises(MaskingGateError, match="not produced"):
            check_sendable(replace(r, text="call 9876543210"), require_ner=False)
        with pytest.raises(MaskingGateError, match="not produced"):
            check_sendable(replace(r, ner_applied=True), require_ner=True)
        with pytest.raises(MaskingGateError, match="not produced"):
            check_sendable("plain text", require_ner=False)

    def test_leaking_text_is_refused(self, masker: Masker, monkeypatch: pytest.MonkeyPatch) -> None:
        # simulate a pattern pass that missed something: the leak scan must still stop it
        monkeypatch.setattr(Masker, "_patterns", lambda self, body, counts: body)
        r = masker.mask("call 9876543210").masked
        assert is_issued(r) and r.leaks
        with pytest.raises(MaskingGateError, match="PHONE"):
            check_sendable(r, require_ner=False)

    def test_leak_scan_finds_what_masking_removes(self) -> None:
        assert leak_scan("call 9876543210 or nine eight seven six five four three") == {
            "PHONE": 1,
            "DIGITS": 1,
            "SPOKEN_DIGITS": 1,
        }
