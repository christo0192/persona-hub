"""The caption reader (hub_worker.captions.reader, .convert): conversion, the scrub of every label's
name forms, the self-check, the refusal codes, quotes on converted text, and privacy.

The privacy tests feed many invented captions (odd labels, device names, broken characters, other
scripts, two speakers in one cue, names spoken in the speech) through the reader, the masker and
the chat store's compact form, and search the outputs, the captured log records and every raised
message for each label's name words. Others try to get around it: a label the parser does not take
as one, a name split over a line break, a name glued to punctuation, a consumer that forgets the
reader. Invented names only."""

from __future__ import annotations

import logging
import random
import re
import unicodedata
from datetime import UTC, datetime, timedelta

import pytest
from captions_fixtures import ADVISOR, LEAD, Cue, conversation, people, roster, vtt

from hub_worker.captions import convert as conv
from hub_worker.captions.ids import caption_id
from hub_worker.captions.reader import CaptionReader
from hub_worker.captions.roles import CallPeople, Person, Roster
from hub_worker.captions.settings import CaptionSettings
from hub_worker.chat.transcripts import MaskingRefused, StoredCall, compact
from hub_worker.extraction.transcript import LINE_RE, Transcript
from hub_worker.masking import Masker, MaskingGateError, MaskWords, check_sendable
from hub_worker.sources.memory import InMemoryTranscriptSource
from hub_worker.sources.transcripts import TranscriptKey, TranscriptRow, fetch_window

NOW = datetime(2026, 11, 3, 6, 0, tzinfo=UTC)
WORDS = MaskWords(frozenset())


def convert(text: str, p: CallPeople | None = None, r: Roster | None = None, **kw) -> conv.Converted:
    return conv.convert(text, p or people(), r or roster(), **kw)


def folded(text: str) -> str:
    s = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return s.casefold()


# ------------------------------------------------------------------ conversion


def test_a_conversation_becomes_turn_lines_with_role_labels_and_no_names() -> None:
    out = convert(vtt(conversation()))
    assert out.refused is None
    lines = out.text.splitlines()
    assert lines[0].startswith("Speaker Sales Rep - 1 [0:00:00.000]: Hello, this is [PA_NAME]")
    assert lines[1].startswith("Speaker Prospect - 1 [0:00:05.000]: Yes, this is [NAME]. Hi [PA_NAME]")
    for word in ("zorvan", "quillet", "mira", "testlead"):
        assert word not in out.text.lower()
    assert out.stats.speakers == 2 and out.stats.names_scrubbed >= 6 and out.stats.turns == 6


def test_the_output_parses_as_the_internal_format_and_keeps_its_labels_through_the_masker() -> None:
    out = convert(vtt(conversation()))
    parsed = Transcript.parse(out.text)
    assert parsed.roles_explicit
    assert [u.role for u in parsed.utterances] == ["advisor", "lead"] * 3
    assert all(LINE_RE.match(line) for line in out.text.splitlines())
    masked = Masker(WORDS).mask(out.text).masked
    assert [ln.split("]:")[0] for ln in masked.text.splitlines()] == [
        ln.split("]:")[0] for ln in out.text.splitlines()
    ]
    assert compact(masked.text).body.splitlines()[0].startswith("A ")


def test_cues_merge_into_turns_of_at_most_a_minute_and_1000_characters() -> None:
    cues = [Cue(i * 10, LEAD, f"part {i} of a long answer.") for i in range(10)]
    out = convert(vtt([Cue(0, ADVISOR, "Tell me more."), *[Cue(c.start + 5, c.label, c.text) for c in cues]]))
    lead_lines = [ln for ln in out.text.splitlines() if ln.startswith("Speaker Prospect")]
    assert len(lead_lines) == 2  # 100 seconds of one speaker: two turns
    assert lead_lines[1].startswith("Speaker Prospect - 1 [0:01:05.000]: part 6")
    long = [Cue(0, ADVISOR, "Go on."), *[Cue(1 + i * 0.5, LEAD, "x" * 300 + f" {i}") for i in range(8)]]
    assert all(len(ln) < 1500 for ln in convert(vtt(long)).text.splitlines())


def test_quotes_on_the_converted_text() -> None:
    cues = [
        Cue(0, ADVISOR, "What stops you from joining?"),
        Cue(5, LEAD, "Honestly the fee is"),
        Cue(8, LEAD, "too high for me right now."),
        Cue(12, ADVISOR, "We can talk about instalments."),
    ]
    masked = Masker(WORDS).mask(convert(vtt(cues)).text).masked.text
    t = Transcript.parse(masked)
    quote = "the fee is too high for me"  # spans two merged cues of one turn
    assert t.contains(quote) and [u.role for u in t.find(quote)] == ["lead"]
    assert t.minute_of(quote) == pytest.approx(5 / 60)
    across = "right now. We can talk"  # spans two speakers: in the text, on no one line
    assert t.find(across) == [] and not t.only_in_advisor_turns(across)
    assert t.only_in_advisor_turns("talk about instalments")


def test_plain_text_passes_unchanged() -> None:
    plain = "Speaker Sales Rep - 1 [0:00:01.000]: Hello there.\nSpeaker Prospect - 1 [0:00:03.000]: Hi.\n"
    out = convert(plain)
    assert out.refused is None and out.text == plain and out.stats.fmt == "plain"


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("", conv.EMPTY),
        ("WEBVTT\n\n", conv.EMPTY),
        ("WEBVTT\n\nNOTE only a note\n", conv.EMPTY),
        ("WEBVTT\n\nsome text without a timing line\n", conv.BROKEN),
        ("WEBVTT\n\nbad --> worse\nMira Testlead: hi\n", conv.BROKEN),
        ("hello there\nhow are you\n", conv.UNKNOWN_FORMAT),
        ("Speaker Zorvan Quillet [0:00:01.000]: hi\n", conv.UNKNOWN_FORMAT),
    ],
)
def test_refusal_codes_of_the_format(text: str, code: str) -> None:
    out = convert(text)
    assert (out.refused, out.text) == (code, "")


def test_refusal_codes_of_the_content() -> None:
    unl = [
        Cue(0, ADVISOR, "Hello."),
        Cue(3, None, "a long unlabelled stretch of speech " * 5),
        Cue(9, LEAD, "Hi."),
    ]
    assert convert(vtt(unl)).refused == conv.UNLABELLED
    assert convert(vtt(conversation(lead="Pell Testkin")[:1])).refused == "captions_single_speaker"
    assert convert(vtt(conversation(advisor="Kelto Brunwick"))).refused == "captions_advisor_not_found"
    assert convert(vtt(conversation()), max_chars=200).refused == conv.TOO_LONG


def test_the_self_check_refuses_a_name_left_anywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    # a parser mistake is imitated: the role label of unlabelled speech is built from a name
    monkeypatch.setattr(conv, "UNKNOWN", "Mira")
    cues = [*conversation(), Cue(40, None, "ok")]
    out = convert(vtt(cues))
    assert (out.refused, out.text) == (conv.NAME_LEFT, "")


def test_an_exception_inside_is_captions_error_with_its_type_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise ValueError(f"cannot read {ADVISOR}")

    monkeypatch.setattr(conv, "parse", boom)
    out = convert(vtt(conversation()))
    assert out.refused == conv.ERROR and out.text == "" and out.stats.error == "ValueError"
    assert "Zorvan" not in repr(out)


def test_a_replacement_character_in_a_label_still_scrubs_the_name() -> None:
    advisor = "Zorvan Quillet"
    lead_label = "Mi�ra Testlead"
    cues = [
        Cue(0, advisor, "Hello, am I speaking with Mira? Or Miera? Or Mi�ra?"),
        Cue(4, lead_label, "Yes. Hi Zor�van, nice to meet you."),
    ]
    out = convert(vtt(cues))
    assert out.refused is None
    low = out.text.lower()
    assert "mira" not in low and "miera" not in low and "�" not in out.text and "zor" not in low


def test_the_staff_placeholder_wins_for_a_shared_word() -> None:
    cues = conversation(lead="Zorvan Testlead")  # the lead shares the advisor's first name
    out = convert(vtt(cues))
    assert out.refused is None
    assert "Am I speaking with [PA_NAME]?" in out.text and "zorvan" not in out.text.lower()


# ------------------------------------------------------------------ getting around it


def test_a_label_the_parser_does_not_take_as_one_is_still_scrubbed() -> None:
    cues = [*conversation(), Cue(31, LEAD, "and then\nKelto Brunwick!: said hello to me")]
    out = convert(vtt(cues))
    assert out.refused is None
    assert "kelto" not in out.text.lower() and "brunwick" not in out.text.lower()


def test_a_name_split_over_a_line_break() -> None:
    text = vtt(conversation()) + "\n99\n00:01:00.000 --> 00:01:02.000\nMira\nTestlead: one more thing.\n"
    out = convert(text)
    assert out.refused is None and "mira" not in out.text.lower()
    assert out.text.splitlines()[-1].startswith("Speaker Prospect - 1")


@pytest.mark.parametrize(
    "spoken", ["(Mira)", "Mira's", "Mira,", "-Mira-", "Mira_", "Mira2", "MIRA", "mira.", "“Mira”"]
)
def test_a_name_glued_to_punctuation(spoken: str) -> None:
    cues = [*conversation(), Cue(31, ADVISOR, f"Thank you {spoken} for your time.")]
    out = convert(vtt(cues))
    assert out.refused is None and "mira" not in out.text.lower()


def test_a_consumer_that_forgets_the_reader_is_refused_by_every_gate() -> None:
    raw = vtt(conversation())
    masked = Masker(WORDS).mask(raw).masked
    assert masked.leaks.get("RAW_CAPTIONS")
    with pytest.raises(MaskingGateError) as e:
        check_sendable(masked, require_ner=False)
    assert "Zorvan" not in str(e.value) and "Mira" not in str(e.value)
    with pytest.raises(MaskingRefused) as e2:
        StoredCall.from_masked(masked, call_id="c1", transcript_id="t1", require_ner=False)
    assert e2.value.code == "gate"
    # a header-less caption text is caught by its timing lines
    assert Masker(WORDS).mask(vtt(conversation(), header=False)).masked.leaks.get("RAW_CAPTIONS")
    # converted text is not
    assert "RAW_CAPTIONS" not in Masker(WORDS).mask(convert(raw).text).masked.leaks


# ------------------------------------------------------------------ names that try to slip past


@pytest.mark.parametrize(
    ("lead_label", "spoken", "gone"),
    [
        ("Mi​ra Test​lead", "Yes this is Mira Testlead.", ("mira", "testlead")),  # zero-width
        ("MiraTestlead", "Yes this is Mira, mira here.", ("mira", "testlead")),  # camel case
        ("mira92", "Yes this is Mira.", ("mira",)),  # a username: letters joined to digits
        ("Mi­ra Testlead", "Yes this is Mira.", ("mira",)),  # soft hyphen
        ("June Testlead", "Yes this is June, JUNE Testlead.", ("june", "testlead")),  # a month
        ("June", "Yes this is June.", ("june",)),  # a month alone
        ("Mac Testlead", "Yes this is Mac.", ("mac",)),  # a device word as a name
        ("Mira Testlead", "Yes this is Ｍｉｒａ.", ("mira",)),  # full-width speech
        ("Ｍｉｒａ Testlead", "Yes this is Mira.", ("mira",)),  # full-width label
        ("Mira Testlead", "Yes this is Mi​ra and mira's plan.", ("mira",)),  # hidden in speech
    ],
)
def test_names_that_tried_to_slip_past_are_scrubbed(
    lead_label: str, spoken: str, gone: tuple[str, ...]
) -> None:
    cues = [Cue(0, ADVISOR, "Hello, is that you? We spoke last week."), Cue(4, lead_label, spoken)]
    out = convert(vtt(cues))
    assert out.refused is None, out.refused
    low = out.text.lower()
    for word in gone:
        assert word not in low


def test_a_common_word_of_a_name_stays_in_lower_case() -> None:
    cues = [Cue(0, ADVISOR, "Can you join in june?"), Cue(4, "June Testlead", "Yes, June here, june works.")]
    out = convert(vtt(cues))
    assert out.refused is None
    assert "in june?" in out.text and "June here" not in out.text and "june works" in out.text


def test_device_words_of_a_label_are_scrubbed_only_with_a_capital() -> None:
    cues = [
        Cue(0, ADVISOR, "Is your galaxy phone better than a Dell laptop in the conference room?"),
        Cue(4, "Galaxy S23", "The Note and the Pro are fine. Galaxy here, in a training room."),
    ]
    out = convert(vtt(cues))
    assert out.refused is None
    assert "Galaxy here" not in out.text and "your galaxy phone" in out.text
    for word in ("Dell", "conference room", "Note", "Pro", "training room"):  # not words of a label
        assert word in out.text


def test_a_lead_called_meet_is_scrubbed_and_the_verb_stays() -> None:
    cues = [Cue(0, ADVISOR, "Hello Meet, nice to meet you."), Cue(4, "Meet Testlead", "Yes, Meet here.")]
    out = convert(vtt(cues))
    assert out.refused is None
    assert "Meet" not in out.text and "nice to meet you" in out.text


@pytest.mark.parametrize("label", ["Sony", "Mini", "Max Note"])
def test_a_name_that_is_also_a_brand_word_is_scrubbed(label: str) -> None:
    first = label.split()[0]
    cues = [
        Cue(0, ADVISOR, f"Hello {first}, is the {first.lower()} phone working?"),
        Cue(4, label, f"Yes, {label} here."),
    ]
    out = convert(vtt(cues))
    assert out.refused is None
    assert f"{first}," not in out.text and f"{label} here" not in out.text
    assert f"the {first.lower()} phone" in out.text  # lower case: a word, kept


def test_role_and_platform_words_are_never_scrubbed() -> None:
    cues = [
        Cue(0, ADVISOR, "Can the Guest on Zoom hear me from the iPhone?"),
        Cue(4, "Guest (Zoom iPhone)", "Yes."),
    ]
    out = convert(vtt(cues))
    assert out.refused is None and "Guest on Zoom hear me from the iPhone" in out.text


def test_a_plural_of_a_name_word_is_a_word_not_a_name_left() -> None:
    cues = [Cue(0, ADVISOR, "Hello Mark."), Cue(4, "Mark Testlead", "My marks were good, Mark's too.")]
    out = convert(vtt(cues))
    assert out.refused is None and "My marks were good, [NAME]'s too." in out.text


def test_a_bracketed_part_of_a_label_is_not_a_name() -> None:
    cues = [Cue(0, ADVISOR, "Hello."), Cue(4, "Mira Testlead (she/her)", "She said she would learn.")]
    out = convert(vtt(cues))
    assert out.refused is None and "She said she would learn." in out.text


def test_plain_text_must_be_turn_lines_throughout() -> None:
    good = "".join(f"Speaker Prospect - 1 [0:00:0{i}.000]: hi\n" for i in range(9))
    assert convert(good).refused is None
    assert convert(good + "Mira Testlead: my number\n").refused == conv.UNKNOWN_FORMAT


def test_the_independent_self_check_catches_what_the_scrub_misses(monkeypatch: pytest.MonkeyPatch) -> None:
    # the scrub is broken on purpose: the letters-only pass must still refuse the call
    monkeypatch.setattr(conv._Matcher, "scrub", lambda self, text: (text, 0))
    monkeypatch.setattr(conv._Matcher, "spans", lambda self, text: [])
    assert convert(vtt(conversation())).refused == conv.NAME_LEFT
    # and a name hidden by a hyphen inside the word, which the scrub cannot see
    monkeypatch.undo()
    cues = [*conversation(), Cue(31, ADVISOR, "Thanks Mi-ra, and Test-lead too.")]
    assert convert(vtt(cues)).refused == conv.NAME_LEFT


def test_a_raw_text_far_over_the_limit_is_refused_before_reading() -> None:
    out = convert(vtt(conversation()) + "x" * 5000, max_chars=1000)
    assert out.refused == conv.TOO_LONG and out.stats.fmt == "unknown"


# ------------------------------------------------------------------ the reader


class People:
    def __init__(self, r: Roster | None = None, fail: bool = False) -> None:
        self.r = roster() if r is None else r
        self.fail = fail
        self.reads = 0

    def roster(self) -> Roster:
        if self.fail:
            raise RuntimeError(f"no people today, {ADVISOR}")
        return self.r

    def calls(self, call_ids):
        self.reads += 1
        return {c: people() for c in call_ids}


def source_with(
    text: str, *, real: str | None = None
) -> tuple[InMemoryTranscriptSource, list[TranscriptKey]]:
    src = InMemoryTranscriptSource(captions_mode="on")
    processed = NOW - timedelta(hours=1)
    src.add(TranscriptRow("c1", None, "L1", "completed", processed, NOW), text)  # type: ignore[arg-type]
    src.add(TranscriptRow("c1", None, "L1", "completed", processed, NOW), "WEBVTT\n\n")  # type: ignore[arg-type]
    keys = [TranscriptKey("c1", caption_id("c1", processed), "L1", NOW)]
    if real is not None:
        src.add(TranscriptRow("c2", "t2", "L1", "completed", processed, NOW), real)
        keys.append(TranscriptKey("c2", "t2", "L1", NOW))
    return src, keys


def fetch(reader: CaptionReader, keys: list[TranscriptKey]):
    start, end = fetch_window(keys)
    return reader.fetch_text(keys, call_window_start=start, call_window_end=end)


def test_the_reader_converts_caption_keys_and_leaves_real_ones_alone() -> None:
    real = "Speaker Prospect - 1 [0:00:01.000]: a real transcript"
    src, keys = source_with(vtt(conversation()), real=real)
    got = fetch(CaptionReader(src, CaptionSettings(mode="on"), People()), keys)
    cap = got[(keys[0].call_id, keys[0].transcript_id)]
    assert cap.refused is None and cap.text.startswith("Speaker Sales Rep - 1")  # the longest row won
    assert got[("c2", "t2")].text == real and got[("c2", "t2")].refused is None


def test_without_caption_keys_the_source_is_called_exactly_as_before() -> None:
    src, keys = source_with("x", real="Speaker A [0:00:01.000]: hi")
    people_ = People()
    got = fetch(CaptionReader(src, CaptionSettings(mode="on"), people_), keys[1:])
    assert list(got) == [("c2", "t2")] and people_.reads == 0


def test_with_the_mode_off_caption_keys_are_not_read() -> None:
    src, keys = source_with(vtt(conversation()), real="Speaker A [0:00:01.000]: hi")
    got = fetch(CaptionReader(src, CaptionSettings(mode="off"), People()), keys)
    assert got[(keys[0].call_id, keys[0].transcript_id)].refused == conv.OFF
    assert [k.call_id for k in src.fetch_calls[-1][0]] == ["c2"]


def test_the_reader_fails_closed_without_the_roster(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    for p in (People(fail=True), People(Roster([])), None):
        src, keys = source_with(vtt(conversation()))
        got = fetch(CaptionReader(src, CaptionSettings(mode="on"), p), keys)
        t = got[(keys[0].call_id, keys[0].transcript_id)]
        assert (t.refused, t.text) == (conv.ERROR, "")
    assert "Zorvan" not in caplog.text and "people today" not in caplog.text


def test_the_reader_logs_counts_only(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    src, keys = source_with(vtt(conversation()))
    fetch(CaptionReader(src, CaptionSettings(mode="on"), People()), keys)
    assert "1 caption texts: 1 converted" in caplog.text
    for word in ("Zorvan", "Quillet", "Mira", "Testlead", keys[0].transcript_id):
        assert word not in caplog.text


def test_fetch_ahead_converts_too() -> None:
    from hub_worker.sources.transcripts import AheadFetch

    class Ahead:
        def __init__(self, inner):
            self.inner = inner

        def fetch_text(self, keys, **kw):
            return self.inner.fetch_text(keys, **kw)

        def fetch_text_ahead(self, keys, **kw):
            return AheadFetch(self.inner.fetch_text(keys, **kw), 10, 10)

    src, keys = source_with(vtt(conversation()))
    reader = CaptionReader(Ahead(src), CaptionSettings(mode="on"), People())
    start, end = fetch_window(keys)
    got = reader.fetch_text_ahead(keys, call_window_start=start, call_window_end=end)  # type: ignore[attr-defined]
    assert got is not None and got.texts[(keys[0].call_id, keys[0].transcript_id)].text.startswith("Speaker")
    assert not hasattr(CaptionReader(src, CaptionSettings(mode="on"), People()), "fetch_text_ahead")


# ------------------------------------------------------------------ the privacy property

SYLL = (
    "zor", "quil", "vex", "dra", "kyl", "thu", "brun", "wick", "pell", "orm", "yask", "fenn", "gorv", "lix",
)  # fmt: skip
FILLER = (
    "we", "can", "look", "at", "the", "course", "fee", "next", "week", "job", "switch", "family", "plan",
    "data", "engineering", "interview", "offer", "salary", "batch", "mentor", "yes", "sure", "okay",
)
DEVICES = ("iPhone", "iPad", "Galaxy S21", "Android", "Pixel 7")
OTHER = ("Зорван", "Φεννας", "किलान")


def make_name(rng: random.Random) -> str:
    return "".join(rng.choice(SYLL) for _ in range(2)).capitalize()


# names that are also months or brand words: scrubbed where written with a capital
MONTHS = ("June", "May", "April", "August", "Sony", "Mini", "Honor")
DEVICE_LEADS = ("Galaxy S23", "LAPTOP-7QK2PLM", "Conference Room B", "Dell Latitude", "Redmi Note 12")


def wide(text: str) -> str:
    """Full-width letters."""
    return "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in text)


def odd_label(rng: random.Random, first: str, last: str) -> str:
    form = rng.randrange(14)
    if form == 9:
        return f"{first[:2]}\u200b{first[2:]} {last}"  # zero-width space inside
    if form == 10:
        return f"{first[:3]}\u00ad{first[3:]} {last}"  # soft hyphen inside
    if form == 11:
        return f"{first}{last}"  # camel case
    if form == 12:
        return f"{wide(first)} {last}"  # full-width letters
    if form == 13:
        return f"{first.lower()}{rng.randrange(10, 99)}"  # a username
    if form == 0:
        return f"{first} {last}"
    if form == 1:
        return f"{first}'s {rng.choice(DEVICES)}"
    if form == 2:
        return f"{first} {last} ({rng.choice(['Acme', 'Home'])})"
    if form == 3:
        return f"{first.lower()}.{last.lower()}@example.net"
    if form == 4:
        return f"{first[:2]}�{first[2:]} {last}"
    if form == 5:
        return f"{last} {first}"
    if form == 6:
        return f"Dr. {first} {last} (2)"
    if form == 7:
        return f"{first}’s phone"
    return f"{first} {last[0]}."


def secrets_of(*names: str) -> set[str]:
    return {folded(n) for n in names if len(n) >= 3}


def spoken(rng: random.Random, name: str, *, lower: bool = True) -> str:
    glue = rng.choice(
        ["{}", "({})", "{}'s", "{},", "{}.", "-{}-", "{}_", "{}2", "\u201c{}\u201d", "{}\u2019s"]
    )
    form = rng.randrange(6)
    if form == 0 and lower:
        name = name.lower()  # lower case, possessive or not
    elif form == 1:
        name = wide(name)
    elif form == 2 and len(name) > 3:
        name = f"{name[:2]}\u200b{name[2:]}"
    elif form == 3:
        name = name.upper()
    return glue.format(name)


def build_call(rng: random.Random, staff_first: str, staff_last: str) -> tuple[str, set[str]]:
    lead_first, lead_last = make_name(rng), make_name(rng)
    month = rng.random() < 0.1
    if month:
        lead_first = rng.choice(MONTHS)  # a month as a name: scrubbed when written with a capital
    other = rng.random() < 0.15
    device = not other and rng.random() < 0.1
    if other:
        lead_label = rng.choice(OTHER)
    elif device:
        lead_label = rng.choice(DEVICE_LEADS)
    else:
        lead_label = odd_label(rng, lead_first, lead_last)
    adv_label = rng.choice(
        [f"{staff_first} {staff_last}", f"{staff_last} {staff_first}", f"{staff_first} {staff_last} (2)"]
    )
    secrets = secrets_of(staff_first, staff_last)
    if other:
        secrets |= secrets_of(lead_label)
    elif device:
        pass  # a device label carries no name: the lead's name is only spoken (the masker's part)
    elif lead_label[:1].islower() and lead_label[-2:].isdigit():
        secrets |= secrets_of(lead_first)  # a username: its letters are the name
    else:
        secrets |= secrets_of(lead_first, lead_last)
    cues: list[str] = ["WEBVTT", ""]
    t = 0.0
    for i in range(rng.randrange(4, 14)):
        who = adv_label if i % 2 == 0 else lead_label
        partner = (lead_first if not other else lead_label) if i % 2 == 0 else staff_first
        words = [rng.choice(FILLER) for _ in range(rng.randrange(3, 12))]
        words.insert(rng.randrange(len(words) + 1), spoken(rng, partner, lower=not month))
        if rng.random() < 0.3:
            words.insert(0, spoken(rng, (staff_first if i % 2 == 0 else lead_first), lower=not month))
        line = f"{who}: {' '.join(words)}"
        if rng.random() < 0.1:  # two speakers in one cue
            line += f"\n{lead_label if i % 2 == 0 else adv_label}: {rng.choice(FILLER)} {rng.choice(FILLER)}"
        if rng.random() < 0.05:  # a broken character in the speech
            line += f" {staff_first[:2]}�{staff_first[3:]}"
        timing = f"00:{int(t // 60):02d}:{t % 60:06.3f} --> 00:{int((t + 3) // 60):02d}:{(t + 3) % 60:06.3f}"
        cues += [str(i + 1), timing]
        cues += [line, ""]
        t += rng.uniform(4, 30)
    return "\n".join(cues), secrets


@pytest.mark.parametrize("seed", [20261215, 7, 4242])
def test_no_label_word_reaches_any_output_log_or_error(seed: int, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    rng = random.Random(seed)
    masker = Masker(WORDS)
    converted = refused = 0
    for n in range(300):
        staff_first, staff_last = make_name(rng), make_name(rng)
        email = f"{staff_first.lower()}.{staff_last.lower()}@example.org"
        r = Roster([Person(1, email, (f"{staff_first} {staff_last}",))])
        text, secrets = build_call(rng, staff_first, staff_last)
        src = InMemoryTranscriptSource(captions_mode="on")
        src.add(TranscriptRow(f"c{n}", None, "L1", "completed", NOW, NOW), text)  # type: ignore[arg-type]
        key = TranscriptKey(f"c{n}", caption_id(f"c{n}", NOW), "L1", NOW)

        class P:
            def __init__(self, r: Roster) -> None:
                self.r = r

            def roster(self):
                return self.r

            def calls(self, ids):
                return {i: CallPeople(1, None) for i in ids}

        outputs: list[str] = []
        try:
            got = fetch(CaptionReader(src, CaptionSettings(mode="on"), P(r)), [key])
            t = got[(key.call_id, key.transcript_id)]
            outputs += [t.text, repr(t)]
            if t.refused is None:
                converted += 1
                masked = masker.mask(t.text).masked
                outputs.append(masked.text)
                try:
                    stored = StoredCall.from_masked(
                        masked, call_id="c1", transcript_id="t1", require_ner=False
                    )
                    outputs.append(stored.body)
                except MaskingRefused as e:
                    outputs.append(str(e))
            else:
                refused += 1
        except Exception as e:  # nothing should raise; if it does, its message must hold no name
            outputs.append(str(e))
        blob = folded("\n".join(outputs))
        for s in secrets:
            assert s not in blob, f"call {n}: a label word reached an output"
    logs = folded(caplog.text)
    assert converted > 100 and converted + refused == 300
    # every name the generator can make: none in any log record
    for a in SYLL:
        for b in SYLL:
            assert (a + b) not in logs


def test_other_scripts_and_device_labels_are_scrubbed_from_the_speech() -> None:
    lead = "Зорвана"
    cues = [Cue(0, ADVISOR, f"Hello {lead}, can you hear me?"), Cue(4, lead, "Yes I can, thank you.")]
    out = convert(vtt(cues))
    assert out.refused is None and lead.lower() not in out.text.lower()
    dev = [Cue(0, ADVISOR, "Hello, is that Kelto? Kelto's phone?"), Cue(4, "Kelto's iPhone", "Yes, hello.")]
    out2 = convert(vtt(dev))
    assert out2.refused is None and "kelto" not in out2.text.lower()
    assert re.search(r"\bphone\b", out2.text.lower())  # device words are not names: kept
