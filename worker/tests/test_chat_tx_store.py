"""The chat transcript store's write side (chat.transcripts, chat.tx_store): the compact form,
passages and their offsets, the sealed-only constructor, the grouped-number passes and the shared
vectors with the database. Invented text only."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest
from chat_fixtures import CALL_B
from tx_fixtures import RAW_B, masked, stored_call

from hub_worker.chat.transcripts import (
    BODY_MAX,
    CUT_NOTE,
    MASK_VERSION,
    MaskingRefused,
    StoredCall,
    compact,
    final_findings,
    mask_numbers,
    mask_sql_grouped,
)
from hub_worker.chat.tx_store import DbTxStore
from hub_worker.extraction.transcript import norm
from hub_worker.masking import PATTERNS

VECTORS = Path(__file__).parent / "fixtures" / "mask_vectors.json"


def passages_of(c: StoredCall) -> list[str]:
    bounds = [*c.starts, len(c.body)]
    return [c.body[bounds[i] : bounds[i + 1]] for i in range(len(c.starts))]


def test_compact_keeps_utterance_text_and_item_quotes_match() -> None:
    c = stored_call(CALL_B, RAW_B)
    lines = c.body.split("\n")
    assert lines[0] == "A Hello, thanks for joining the call today."
    assert lines[1].startswith("L Hi. I have been in manual testing")
    assert all(line[:2] in ("L ", "A ") for line in lines) and c.turns == len(lines) == 6
    # a quote the analysis checked against the masked text is still found in the stored body
    assert norm("the fee is a lot for me right now") in norm(c.body)
    assert "Speaker" not in c.body and "[0:" not in c.body  # labels and times are not stored
    assert c.masker == MASK_VERSION and c.as_json()["starts"][0] == 0


def test_generic_and_missing_labels_get_their_own_codes() -> None:
    raw = (
        "Speaker A [0:00:01.000]: one\nSpeaker B [0:00:02.000]: two\nSpeaker A [0:00:03.000]: three\nno label"
    )
    body = compact(raw).body
    assert body.split("\n") == ["S1 one", "S2 two", "S1 three", "- no label"]


def test_passages_offsets_and_long_turn_split() -> None:
    sentence = "This is one plain sentence about the course. "
    raw = "\n".join(f"Speaker Prospect - 1 [0:{i:02d}:00.000]: {sentence * 6}" for i in range(20))
    raw += "\nSpeaker Sales Rep [0:30:00.000]: " + sentence * 80  # one turn far over twice the size
    c = stored_call(CALL_B, raw, passage_chars=600)
    assert c.starts[0] == 0 and list(c.starts) == sorted(set(c.starts)) and c.starts[-1] < len(c.body)
    for p in passages_of(c):
        assert len(p.strip("\n")) <= 2 * 600 + 2
        assert not p.startswith(" ")
    long_lines = [x for x in c.body.split("\n") if x.startswith("A ")]
    assert len(long_lines) > 1 and all(len(x) <= 2 * 600 + 2 for x in long_lines)  # cut into continuations
    # every passage starts at a line
    assert all(c.starts[i] == 0 or c.body[c.starts[i] - 1] == "\n" for i in range(len(c.starts)))


def test_at_s_from_timestamps_and_unknown() -> None:
    raw = "Speaker Prospect - 1 [0:06:20.000]: first\nSpeaker Sales Rep [1:02:03.000]: second"
    c = stored_call(CALL_B, raw, passage_chars=600)
    assert c.at_s == (380,)
    no_time = stored_call(CALL_B, "a line without any label at all")
    assert no_time.at_s == (-1,) and no_time.body == "- a line without any label at all"


def test_a_call_over_the_cap_is_cut_at_a_line_and_says_so() -> None:
    line = "Speaker Prospect - 1 [0:01:00.000]: " + "word " * 300
    c = stored_call(CALL_B, "\n".join([line] * 60))
    assert c.too_long and len(c.body) <= BODY_MAX and c.body.endswith(CUT_NOTE)
    assert len(c.starts) <= 200


def test_stored_call_only_from_sealed_masked_text() -> None:
    with pytest.raises(TypeError):
        StoredCall.from_masked(RAW_B, call_id=CALL_B, transcript_id="t", require_ner=False)  # type: ignore[arg-type]
    forged = dataclasses.replace(masked(RAW_B), text="L my number is 98765 43210")
    with pytest.raises(MaskingRefused) as e:
        StoredCall.from_masked(forged, call_id=CALL_B, transcript_id="t", require_ner=False)
    assert e.value.code == "not_issued" and "98765" not in str(e.value)
    with pytest.raises(TypeError):
        StoredCall(CALL_B, "t", "L text", (0,), (-1,), 1, MASK_VERSION)  # not through from_masked
    # the masking gate: name detection required but not run
    with pytest.raises(MaskingRefused) as e:
        StoredCall.from_masked(masked(RAW_B), call_id=CALL_B, transcript_id="t", require_ner=True)
    assert e.value.code == "gate"
    with pytest.raises(MaskingRefused):
        StoredCall.from_masked(masked("   \n  "), call_id=CALL_B, transcript_id="t", require_ner=False)


def test_the_store_takes_stored_calls_only() -> None:
    with pytest.raises(TypeError):
        DbTxStore().put(None, 1, "w", "tok", ["L plain text"])  # type: ignore[list-item]
    with pytest.raises(TypeError):
        DbTxStore().handoff_put(None, ["L plain text"])  # type: ignore[list-item]


def test_stored_call_masks_grouped_numbers_and_scans() -> None:
    raw = (
        "Speaker Prospect - 1 [0:00:05.000]: call me on 98765 43210 or 5 10 15 20 25 30 later\n"
        "Speaker Sales Rep [0:00:09.000]: we spoke on 2026-12-09 14:30 about 1,50,000"
    )
    c = stored_call(CALL_B, raw)
    assert "98765" not in c.body and c.body.count("[PHONE]") == 2 and c.numbers_masked == 2
    assert "2026-12-09 14:30" in c.body and "1,50,000" in c.body
    assert final_findings(c.body) == 0


def test_the_sql_port_of_grouped_numbers() -> None:
    assert mask_sql_grouped("ref 12 34 56 78 90 ok") == ("ref [PHONE] ok", 1)  # small groups count too
    assert mask_sql_grouped("on 2026-12-09 14:30") == ("on 2026-12-09 14:30", 0)  # continued by a colon
    assert mask_sql_grouped("on 10/12 2026 1234") == ("on 10/12 2026 1234", 0)  # preceded by a slash
    assert mask_sql_grouped("batch 12 34") == ("batch 12 34", 0)  # too few digits
    assert mask_numbers("L 15000 20000 is a lot")[0] == "L [PHONE] is a lot"


def _vectors(key: str) -> list[dict[str, str]]:
    if not VECTORS.is_file():
        pytest.skip("tests/fixtures/mask_vectors.json is not there")
    data = json.loads(VECTORS.read_text(encoding="utf-8"))
    if key not in data:
        pytest.skip(f"mask_vectors.json has no {key} yet (the database side adds them)")
    return list(data[key])


def test_tx_vectors_agree_with_the_sql_check() -> None:
    """Worker and database agree on every compact body of `tx_vectors`: the worker's passes (the
    shared patterns, then both grouped-number passes) give the database's result, except where the
    worker is stricter (spelled digits, which the masker removes and the final scan refuses); and
    every body the worker would offer is one the database keeps unchanged."""
    vectors = _vectors("tx_vectors")
    assert vectors
    for v in vectors:
        text = v["input"]
        for _, placeholder, pattern in PATTERNS:
            text = pattern.sub(placeholder, text)
        text, _ = mask_numbers(text)
        if final_findings(v["input"]) == 0:
            assert v["expected"] == v["input"], v["name"]  # offered unchanged, kept unchanged
        if "spelled" in v["name"]:
            assert final_findings(v["expected"]) > 0, v["name"]  # the worker refuses it (safe side)
            continue
        assert text == v["expected"], v["name"]
        assert final_findings(v["expected"]) == 0, v["name"]
