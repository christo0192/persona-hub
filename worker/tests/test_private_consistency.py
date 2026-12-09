"""The private files agree with each other and with the code.

Runs on `private.example` always, and on the real `worker/private` when it exists (never on CI).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hub_worker.chat.prompt import PLACEHOLDERS, PLACEHOLDERS_V2, ChatPrompt
from hub_worker.config import DEFAULT_PRIVATE_DIR
from hub_worker.extraction.prompt import PromptBuilder
from hub_worker.extraction.schema import (
    CALL_OUTPUT,
    CONFIDENCES,
    GAP_ITEM,
    GAP_SOURCES,
    LEAD_STORY,
    NOT_ENROLLED,
    NOT_ENROLLED_FIELD,
    NOTE_CONFIDENCES,
    PRICE,
    QUANTITY,
    QUOTE_SPEAKERS,
    SIDES,
    STORY_FIELD,
)
from hub_worker.extraction.taxonomy import SummaryTerms, Taxonomy
from hub_worker.masking import MaskWords
from hub_worker.persona import PersonaRules
from hub_worker.private_content import CHAT_PROMPT, CHAT_PROMPT_V2, PROMPT_V6, PrivateDir
from hub_worker.status_map import StatusMap

EXAMPLE = Path(__file__).resolve().parents[1] / "private.example"
DIRS = [pytest.param(EXAMPLE, id="example")]
if (DEFAULT_PRIVATE_DIR / "persona_rules.json").is_file():
    DIRS.append(pytest.param(DEFAULT_PRIVATE_DIR, id="real"))


def _field_names(schema: dict[str, Any]) -> set[str]:
    names = set()
    for key, sub in (schema.get("properties") or {}).items():
        names.add(key)
        names |= _field_names(sub)
    if "items" in schema:
        names |= _field_names(schema["items"])
    return names


@pytest.mark.parametrize("private_dir", DIRS)
def test_every_file_loads(private_dir: Path) -> None:
    StatusMap.load(private_dir)
    PersonaRules.load(private_dir)
    Taxonomy.load(private_dir)
    MaskWords.load(private_dir)
    SummaryTerms.load(private_dir)
    PromptBuilder.from_dir(private_dir, require_ner=False)


@pytest.mark.parametrize("private_dir", DIRS)
def test_rule_categories_exist_in_the_taxonomy(private_dir: Path) -> None:
    rules = PersonaRules.load(private_dir)
    tax = Taxonomy.load(private_dir)
    pains, mots = tax.codes("pain_points"), tax.codes("motivations")
    assert set(rules.pain_rules) | set(rules.pain_by_motivation) <= pains
    assert set(rules.motivation_rules) <= mots
    for rule in rules.pain_by_motivation.values():
        assert set(rule.by_motivation) <= mots
    assert rules.form_laid_off_category in pains


@pytest.mark.parametrize("private_dir", DIRS)
def test_prompt_names_every_skill_gap_source_and_confidence(private_dir: Path) -> None:
    """Prompt v6.1: the template must explain every value the schema accepts for a skill gap, so the
    schema and the prompt cannot drift apart (the example mirrors the real wording)."""
    text = PrivateDir(private_dir).text(PROMPT_V6)
    values = [*GAP_SOURCES, *CONFIDENCES, "confidence"]
    assert [v for v in values if f'"{v}"' not in text] == []
    assert GAP_ITEM["properties"]["source"]["enum"] == list(GAP_SOURCES)
    assert GAP_ITEM["properties"]["confidence"]["enum"] == list(CONFIDENCES)


@pytest.mark.parametrize("private_dir", DIRS)
def test_prompt_explains_advisor_factors_and_why_not_enrolled(private_dir: Path) -> None:
    """Prompt v6.2: the template must name the new lists and fields and every value the schema
    accepts for them, so the schema and the prompt cannot drift apart (the example mirrors the
    real wording), and the taxonomy must carry the advisor dimension the codes come from."""
    text = PrivateDir(private_dir).text(PROMPT_V6)
    fields = ["advisor_factors", "quote_speaker", NOT_ENROLLED_FIELD, *NOT_ENROLLED["required"]]
    values = [*QUOTE_SPEAKERS, *SIDES, *NOTE_CONFIDENCES]
    assert [v for v in fields + values if f'"{v}"' not in text] == []
    assert Taxonomy.load(private_dir).codes("advisor_factors")


CHAT_DIRS = [pytest.param(EXAMPLE, id="example")]
if (DEFAULT_PRIVATE_DIR / CHAT_PROMPT).is_file():
    CHAT_DIRS.append(pytest.param(DEFAULT_PRIVATE_DIR, id="real"))


@pytest.mark.parametrize("private_dir", CHAT_DIRS)
def test_chat_prompt_loads_and_fits(private_dir: Path) -> None:
    """The lead chat's prompt (only where it exists: an install with chat off needs none) has its
    header, every placeholder once, and fits the instructions budget; the example is always
    checked."""
    prompt = ChatPrompt.load(private_dir)
    assert prompt.version
    filled = prompt.fill({p: "" for p in PLACEHOLDERS if p != "SCHEMA"})
    for key in ('"not_in_record"', '"citations"', '"what_worked"', '"coverage"', '"confidence"'):
        assert key in filled


CHAT_V2_DIRS = [pytest.param(EXAMPLE, id="example")]
if (DEFAULT_PRIVATE_DIR / CHAT_PROMPT_V2).is_file():
    CHAT_V2_DIRS.append(pytest.param(DEFAULT_PRIVATE_DIR, id="real"))


@pytest.mark.parametrize("private_dir", CHAT_V2_DIRS)
def test_chat_prompt_v2_loads_and_fits(private_dir: Path) -> None:
    """Prompt v2 (the call transcripts; only where it exists) has every placeholder once, the
    transcript part between the playbook and the turns, and fits the instructions budget."""
    prompt = ChatPrompt.load_v2(private_dir)
    assert prompt.version and prompt.transcripts
    filled = prompt.fill({p: f"<{p}>" for p in PLACEHOLDERS_V2 if p != "SCHEMA"})
    assert filled.index("<PLAYBOOK>") < filled.index("<TRANSCRIPTS>") < filled.index("<TURNS>")
    assert "T3.2" in filled  # the v2 schema names transcript refs


def test_real_prompt_names_every_output_field() -> None:
    if (DEFAULT_PRIVATE_DIR / PROMPT_V6).is_file() is False:
        pytest.skip("local only: no real prompt")
    text = PrivateDir(DEFAULT_PRIVATE_DIR).text(PROMPT_V6)
    fields = _field_names(CALL_OUTPUT) | _field_names(QUANTITY) | _field_names(PRICE)
    fields |= _field_names(LEAD_STORY) | {STORY_FIELD}
    fields |= _field_names(NOT_ENROLLED) | {NOT_ENROLLED_FIELD}
    missing = sorted(f for f in fields if f'"{f}"' not in text)
    assert missing == []
