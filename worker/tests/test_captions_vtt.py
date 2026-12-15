"""Reading caption texts (hub_worker.captions.vtt): formats, cue timing, ids, tags, entities, rolling
repeats, speaker labels and the lines that only look like one. Invented names and text only."""

from __future__ import annotations

import pytest
from captions_fixtures import Cue, vtt

from hub_worker.captions.vtt import parse, speaker_label, text_format


def labels(text: str) -> list[str | None]:
    return [s.label for s in parse(text).segments]


def texts(text: str) -> list[str]:
    return [s.text for s in parse(text).segments]


def test_formats() -> None:
    assert text_format("WEBVTT\n\n") == "vtt"
    assert text_format("﻿WEBVTT\n") == "vtt"
    assert text_format("00:01.000 --> 00:02.000\nZorvan Quillet: hi\n") == "vtt"  # no header
    plain = "Speaker Prospect - 1 [0:00:01.000]: hi\nSpeaker Sales Rep - 1 [0:00:03.000]: hello\n"
    assert text_format(plain) == "plain"
    assert text_format("Speaker A [0:00:01.000]: hi\nSpeaker B [0:00:02.000]: yes\n") == "plain"
    # a turn line whose label may be a name: labels are never masked, so it is refused
    assert text_format("Speaker Zorvan Quillet [0:00:01.000]: hi\n") == "unknown"
    assert text_format("just some words\nmore words\n") == "unknown"
    assert text_format("") == "unknown"


def test_header_only_has_no_cue() -> None:
    p = parse("WEBVTT\n\n")
    assert p.segments == [] and p.timing_lines == 0 and p.content_lines == 0


@pytest.mark.parametrize("bom", [False, True])
@pytest.mark.parametrize("crlf", [False, True])
def test_bom_and_line_ends(bom: bool, crlf: bool) -> None:
    text = vtt([Cue(1, "Zorvan Quillet", "Hello there."), Cue(5, "Mira Testlead", "Hi.")], bom=bom, crlf=crlf)
    assert labels(text) == ["Zorvan Quillet", "Mira Testlead"]
    assert texts(text) == ["Hello there.", "Hi."]


def test_note_style_and_region_blocks_are_dropped() -> None:
    text = (
        "WEBVTT\n\nNOTE Zorvan said this\nsecond note line\n\nSTYLE\n::cue { color: red }\n\n"
        "REGION\nid:fred\n\n1\n00:00:01.000 --> 00:00:02.000\nMira Testlead: Hello.\n"
    )
    assert texts(text) == ["Hello."]


def test_cue_ids_numeric_text_and_missing() -> None:
    cues = [Cue(1, "Zorvan Quillet", "One.", ident="intro-cue"), Cue(5, "Mira Testlead", "Two.", ident="7")]
    assert texts(vtt(cues)) == ["One.", "Two."]
    assert texts(vtt([Cue(1, "Zorvan Quillet", "One.")], ids=False)) == ["One."]


def test_short_times_and_hours_over_a_day() -> None:
    text = (
        "WEBVTT\n\n01:05.250 --> 01:07.000\nMira Testlead: Short.\n\n"
        "25:00:01.5 --> 25:00:03,000\nMira Testlead: Long.\n"
    )
    segs = parse(text).segments
    assert [round(s.start_s, 3) for s in segs] == [65.25, 90001.5]


def test_bad_timing_takes_the_previous_start_and_no_timing_is_counted() -> None:
    text = (
        "WEBVTT\n\n00:00:04.000 --> 00:00:06.000\nMira Testlead: First.\n\n"
        "xx:yy --> zz\nMira Testlead: Second, much later.\n"
    )
    p = parse(text)
    assert p.bad_timing == 1 and p.timed == 1
    assert [s.start_s for s in p.segments] == [4.0, 4.0]
    broken = parse("WEBVTT\n\nnot a time --> nor this\nMira Testlead: hi\n")
    assert broken.timed == 0 and broken.timing_lines == 1


def test_multi_line_cues_join_with_a_space_and_tags_and_entities_go() -> None:
    text = (
        "WEBVTT\n\n00:00:01.000 --> 00:00:04.000 align:start position:10%\n"
        "<v Zorvan Quillet>We can <i>talk</i> about\nfees &amp; the <00:00:02.000>plan&nbsp;today.</v>\n"
    )
    segs = parse(text).segments
    assert [(s.label, s.text) for s in segs] == [
        ("Zorvan Quillet", "We can talk about fees & the plan today.")
    ]


def test_a_voice_tag_broken_over_two_lines_is_read_as_one_name() -> None:
    text = "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n<v Zorvan\nQuillet>Hello there.</v>\n"
    assert [(s.label, s.text) for s in parse(text).segments] == [("Zorvan Quillet", "Hello there.")]


def test_rolling_repeats_within_two_seconds_are_dropped_and_later_repeats_kept() -> None:
    cues = [
        Cue(1, "Mira Testlead", "Yes I", end=2),
        Cue(2.5, "Mira Testlead", "Yes I think so", end=4),  # grows the previous one
        Cue(4.5, "Mira Testlead", "Yes I think", end=5),  # a prefix of it, within 2 s: dropped
        Cue(70, "Mira Testlead", "Yes I think so", end=72),  # a minute later: speech, kept
    ]
    p = parse(vtt(cues))
    assert [s.text for s in p.segments] == ["Yes I think so", "Yes I think so"]
    assert p.rolled == 2


def test_note_like_lines_are_speech_not_labels() -> None:
    text = vtt([Cue(1, "Mira Testlead", "Hello.\nNote: the fee is high.\nPrice: 50,000 is a lot.")])
    p = parse(text)
    assert [(s.label, s.text) for s in p.segments] == [
        ("Mira Testlead", "Hello. Note: the fee is high. Price: 50,000 is a lot.")
    ]


def test_two_speakers_in_one_cue() -> None:
    text = vtt([Cue(1, "Zorvan Quillet", "How are you?\nMira Testlead: Fine, thanks.")])
    assert [(s.label, s.text) for s in parse(text).segments] == [
        ("Zorvan Quillet", "How are you?"),
        ("Mira Testlead", "Fine, thanks."),
    ]


def test_a_label_wrapped_onto_two_lines_is_one_label() -> None:
    text = "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nZorvan\nQuillet: Hello there.\n"
    assert [(s.label, s.text) for s in parse(text).segments] == [("Zorvan Quillet", "Hello there.")]


def test_unlabelled_cues_and_continuations() -> None:
    text = (
        "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nMira Testlead: Hello.\nand more words\n\n"
        "00:00:05.000 --> 00:00:06.000\nno label at all\n"
    )
    assert [(s.label, s.text) for s in parse(text).segments] == [
        ("Mira Testlead", "Hello. and more words"),
        (None, "no label at all"),
    ]


@pytest.mark.parametrize(
    ("line", "label"),
    [
        ("Zorvan Quillet: hi", "Zorvan Quillet"),
        ("Dr. Advi Sorname: hello", "Dr. Advi Sorname"),
        ("Note: something", None),
        ("So: what now", None),
        ("Price: 50,000", None),
        ("Really?: yes", None),
        ("Wait!: no", None),
        ("one two three four five six: too long", None),
        ("12: digits only", None),
        ("https://example.org/x", None),
        ("no colon here", None),
    ],
)
def test_speaker_label_rule(line: str, label: str | None) -> None:
    found = speaker_label(line)
    assert (found[0] if found else None) == label
