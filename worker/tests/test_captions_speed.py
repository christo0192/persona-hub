"""Caption reading in linear time (hub_worker.captions): every public function on adversarial
200,000-character inputs stays under a strict bound, and a whole conversion under 5 seconds, so
a malformed file can never hold a job slot past its lease. Invented text only."""

from __future__ import annotations

import time
from collections.abc import Callable

import pytest
from captions_fixtures import ADVISOR, LEAD, Cue, people, roster, vtt

from hub_worker.captions import convert as conv
from hub_worker.captions import roles
from hub_worker.captions import vtt as vtt_mod
from hub_worker.masking import leak_scan

N = 200_000
BOUND_S = 1.5  # per call of one function on one input


def head(payload: str) -> str:
    return f"WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n{payload}\n"


ADVERSARIAL = {
    "voice_spaces": "<v" + " " * N + "x",
    "voice_spaces_open": "<v" + " " * N + "<",
    "angles": "<" * N,
    "voice_repeated": "<v a" * (N // 4),
    "colons": ":" * N,
    "label_like": "A" * 59 + " : " + "b" * N,
    "spaces_colon": " " * N + ": x",
    "timing_spaces": "00:00.000" + " " * N + "-->",
    "arrows": "-->" * (N // 3),
    "digits": "0:" * (N // 2),
    "replacement": "a�" * (N // 2),
    "words_replacement": " ".join(f"ab�{i}" for i in range(N // 8)),
    "brackets": "(" * N,
    "apostrophes": "a'" * (N // 2),
    "zero_width": "​" * N,
    "camel": "aB" * (N // 2),
    "entities": "&amp;" * (N // 5),
    "speaker_line": "Speaker A [" + "0" * N,
    "tags": "<i>" * (N // 3),
}


def timed(fn: Callable[[], object]) -> float:
    start = time.perf_counter()
    fn()
    return time.perf_counter() - start


@pytest.mark.parametrize("name", sorted(ADVERSARIAL))
def test_every_public_function_is_fast_on_adversarial_input(name: str) -> None:
    text = ADVERSARIAL[name]
    r = roster()
    calls: dict[str, Callable[[], object]] = {
        "text_format": lambda: vtt_mod.text_format(text),
        "text_format_vtt": lambda: vtt_mod.text_format(head(text)),
        "parse": lambda: vtt_mod.parse(head(text)),
        "parse_lines": lambda: vtt_mod.parse(head(text.replace(" ", "\n"))),
        "speaker_label": lambda: vtt_mod.speaker_label(text),
        "label_info": lambda: roles.label_info(text),
        "tokens": lambda: roles.tokens(text),
        "reduce_label": lambda: roles.reduce_label(text),
        "clean": lambda: roles.clean(text),
        "decide": lambda: roles.decide([text, text[::-1]], people(), r),
        "name_forms": lambda: conv.name_forms([text, LEAD], [], suspects=[text]),
        "convert": lambda: conv.convert(head(text), people(), r),
        "convert_label": lambda: conv.convert(head(f"{text[:5000]}: hello"), people(), r),
        "leak_scan": lambda: leak_scan(text),
    }
    for what, fn in calls.items():
        took = timed(fn)
        assert took < BOUND_S, f"{what} on {name}: {took:.2f} s"


def test_a_whole_large_conversion_is_bounded() -> None:
    lines = "we can look at the course fee next week, Mira and Zorvan will talk about it. " * 2
    cues = [Cue(i * 4.0, ADVISOR if i % 2 == 0 else LEAD, lines) for i in range(1300)]
    text = vtt(cues)
    assert len(text) > N
    took = timed(lambda: conv.convert(text, people(), roster(), max_chars=400_000))
    assert took < 5.0
    out = conv.convert(text, people(), roster(), max_chars=400_000)
    assert out.refused is None and "Mira" not in out.text


def test_many_labels_and_broken_words_are_refused_quickly() -> None:
    many = vtt([Cue(i, f"Kelto{i:04d} Brunwick", "hello there") for i in range(3000)])
    took = timed(lambda: conv.convert(many, people(), roster()))
    assert took < 5.0
    assert conv.convert(many, people(), roster()).refused is not None
    broken = vtt([Cue(0, ADVISOR, "hi"), Cue(3, LEAD, " ".join(f"w�{i:05d}x" for i in range(20_000)))])
    took = timed(lambda: conv.convert(broken, people(), roster(), max_chars=400_000))
    assert took < 5.0
