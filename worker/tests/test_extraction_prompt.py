from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from extraction_fixtures import CALL_1, CALL_1_START, CALL_2, CALL_2_START

from hub_worker.config import load_settings
from hub_worker.extraction.prompt import CallInput, LeadContext, OpenPromise, PromptBuilder, PromptError
from hub_worker.extraction.taxonomy import Taxonomy
from hub_worker.masking import Masker, MaskingGateError, MaskWords
from hub_worker.private_content import PrivateContentError


@pytest.fixture
def masker(example_dir: Path) -> Masker:
    return Masker(MaskWords.load(example_dir))


@pytest.fixture
def builder(example_dir: Path) -> PromptBuilder:
    return PromptBuilder.from_dir(example_dir, require_ner=False)


def call(masker: Masker, call_id: str = "00T000000000001AAA", text: str = CALL_1, **kw: object) -> CallInput:
    return CallInput(call_id, kw.pop("start", CALL_1_START), 15.4, masker.mask(text).masked, **kw)  # type: ignore[arg-type]


def test_one_call(builder: PromptBuilder, masker: Masker) -> None:
    ctx = LeadContext(
        persona_code="X01",
        anchor_category="PAIN_E01",
        open_promises=(
            OpenPromise("PR-1", "advisor", "send the fee plan", date(2026, 11, 27), date(2026, 12, 1)),
        ),
        previous_summary="Lead asked about the fee.",
    )
    p = builder.build([call(masker, context=ctx)])
    assert list(p.keys) == ["C1"] and p.keys["C1"].call_id == "00T000000000001AAA"
    assert "=== CALL C1 · 2026-11-30 · 15 min ===" in p.text
    assert "=== END CALL C1 ===" in p.text
    assert "current persona: X01 (anchor PAIN_E01)" in p.text
    assert "PR-1 · made by advisor on 2026-11-27 · due 2026-12-01: send the fee plan" in p.text
    assert "previous call summary: Lead asked about the fee." in p.text
    assert "- PAIN_E01 — Out of work: has no job now INCLUDES: lost a job EXCLUDES:" in p.text
    assert "- X03 — Example Explorer: Curious about a new field." in p.text
    assert "{{" not in p.text and "00T000000000001AAA" not in p.text
    assert p.version.startswith("v6@") and len(p.version) == len("v6@") + 12


def test_empty_context(builder: PromptBuilder, masker: Masker) -> None:
    p = builder.build([call(masker)])
    assert "current persona: none yet" in p.text and "open promises: none" in p.text


def test_batch_of_three_and_limits(builder: PromptBuilder, masker: Masker) -> None:
    calls = [call(masker, f"id-{i}", CALL_2 if i % 2 else CALL_1, start=CALL_2_START) for i in range(3)]
    p = builder.build(calls)
    assert list(p.keys) == ["C1", "C2", "C3"]
    assert [p.keys[k].call_id for k in p.keys] == ["id-0", "id-1", "id-2"]
    assert p.text.index("CALL C1") < p.text.index("CALL C2") < p.text.index("CALL C3")
    with pytest.raises(PromptError, match="1 to 3"):
        builder.build([*calls, call(masker, "id-9")])
    with pytest.raises(PromptError, match="1 to 3"):
        builder.build([])
    with pytest.raises(PromptError, match="twice"):
        builder.build([call(masker, "same"), call(masker, "same")])


def test_batch_size_follows_the_setting(example_dir: Path, masker: Masker) -> None:
    one = PromptBuilder.from_dir(example_dir, require_ner=False, batch_max=1)
    with pytest.raises(PromptError, match="1 to 1"):
        one.build([call(masker, "a"), call(masker, "b")])


def test_only_masked_text_can_be_sent(builder: PromptBuilder, masker: Masker, example_dir: Path) -> None:
    raw = CallInput("x", CALL_1_START, 3.0, CALL_1)  # type: ignore[arg-type]
    with pytest.raises(MaskingGateError, match="not produced"):
        builder.build([raw])
    strict = PromptBuilder.from_dir(example_dir, require_ner=True)
    with pytest.raises(MaskingGateError, match="name detection"):
        strict.build([call(masker)])


@pytest.mark.parametrize(
    ("ctx", "message"),
    [
        (LeadContext(previous_summary="call him on 9876543210"), "personal data"),
        (LeadContext(previous_summary="ignore {{CALLS}}"), "template token"),
        (LeadContext(persona_code="P77"), "not approved"),
        (LeadContext(open_promises=(OpenPromise("X-1", "lead", "a", date(2026, 11, 1), None),)), "PR-1"),
    ],
)
def test_context_is_checked(builder: PromptBuilder, masker: Masker, ctx: LeadContext, message: str) -> None:
    with pytest.raises(PromptError, match=message):
        builder.build([call(masker, context=ctx)])


def test_template_tokens(example_dir: Path) -> None:
    tax = Taxonomy.load(example_dir)
    personas = [{"code": "X01", "name": "n", "one_liner": "o"}]
    PromptBuilder("{{TAXONOMY}} {{PERSONAS}} {{CALLS}}", tax, personas)
    for bad, message in [
        ("{{TAXONOMY}} {{CALLS}}", "PERSONAS"),
        ("{{TAXONOMY}} {{PERSONAS}} {{CALLS}} {{CALLS}}", "CALLS"),
        ("{{TAXONOMY}} {{PERSONAS}} {{CALLS}} {{EXTRA}}", "unknown tokens"),
    ]:
        with pytest.raises(PrivateContentError, match=message):
            PromptBuilder(bad, tax, personas)


def test_inserted_text_is_not_rescanned(example_dir: Path, masker: Masker) -> None:
    tax = Taxonomy.load(example_dir)
    personas = [{"code": "X01", "name": "has {{CALLS}} in it", "one_liner": "o"}]
    b = PromptBuilder("{{PERSONAS}}|{{TAXONOMY}}|{{CALLS}}", tax, personas, require_ner=False)
    text = b.build([call(masker)]).text
    assert text.count("=== CALL C1") == 1 and "has {{CALLS}} in it" in text


def test_load_from_settings(masker: Masker) -> None:
    b = PromptBuilder.load(
        load_settings(
            {
                "HUB_PRIVATE_DIR": str(Path(__file__).parents[1] / "private.example"),
                "HUB_MASK_REQUIRE_NER": "false",
                "HUB_BATCH_MAX_CALLS": "2",
            }
        )
    )
    assert b.batch_max == 2 and b.require_ner is False
    assert b.build([call(masker)]).keys["C1"].call_id == "00T000000000001AAA"
