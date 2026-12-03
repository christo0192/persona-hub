"""The private files agree with each other and with the code.

Runs on `private.example` always, and on the real `worker/private` when it exists (never on CI).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hub_worker.config import DEFAULT_PRIVATE_DIR
from hub_worker.extraction.prompt import PromptBuilder
from hub_worker.extraction.schema import (
    CALL_OUTPUT,
    CONFIDENCES,
    GAP_ITEM,
    GAP_SOURCES,
    LEAD_STORY,
    PRICE,
    QUANTITY,
    STORY_FIELD,
)
from hub_worker.extraction.taxonomy import SummaryTerms, Taxonomy
from hub_worker.masking import MaskWords
from hub_worker.persona import PersonaRules
from hub_worker.private_content import PROMPT_V6, PrivateDir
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


def test_real_prompt_names_every_output_field() -> None:
    if (DEFAULT_PRIVATE_DIR / PROMPT_V6).is_file() is False:
        pytest.skip("local only: no real prompt")
    text = PrivateDir(DEFAULT_PRIVATE_DIR).text(PROMPT_V6)
    fields = _field_names(CALL_OUTPUT) | _field_names(QUANTITY) | _field_names(PRICE)
    fields |= _field_names(LEAD_STORY) | {STORY_FIELD}
    missing = sorted(f for f in fields if f'"{f}"' not in text)
    assert missing == []
