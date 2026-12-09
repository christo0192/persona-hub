"""Loader for content that must not be in the public repository.

The prompt text, the taxonomy descriptions, persona codes and names, the category-to-persona rule
tables, the lead-status map and the masking word lists live in the directory named by
HUB_PRIVATE_DIR (default `worker/private`, which git ignores). `worker/private.example` holds the
same file shapes with invented content; the tests use it.

Each JSON file carries a `format` field ("<name>/<version>") so a file of the wrong shape is
refused with a clear message instead of being half read.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

STATUS_MAP = "status_map.json"
PERSONA_RULES = "persona_rules.json"
TAXONOMY = "taxonomy.json"
PROMPT_V6 = "prompt_v6.txt"
MASK_WORDS = "mask_words.json"
SUMMARY_TERMS = "summary_terms.json"

ALL_FILES = (STATUS_MAP, PERSONA_RULES, TAXONOMY, PROMPT_V6, MASK_WORDS, SUMMARY_TERMS)

# The lead chat's prompt (hub_worker.chat.prompt). Not in ALL_FILES: an install with HUB_CHAT off
# needs no such file; with HUB_CHAT on, load_settings refuses to start without a valid one.
CHAT_PROMPT = "chat_prompt_v1.txt"
# Its version 2, used when answers read the call transcripts (HUB_CHAT_TX=on). Never required: a
# missing or malformed v2 leaves chat on v1 without transcripts.
CHAT_PROMPT_V2 = "chat_prompt_v2.txt"

FORMATS = {
    STATUS_MAP: "status_map/1",
    PERSONA_RULES: "persona_rules/1",
    TAXONOMY: "taxonomy/1",
    MASK_WORDS: "mask_words/1",
    SUMMARY_TERMS: "summary_terms/1",
}


class PrivateContentError(RuntimeError):
    """A private file is missing or has the wrong shape."""


@dataclass(frozen=True)
class PrivateDir:
    root: Path

    def path(self, name: str) -> Path:
        p = self.root / name
        if not p.is_file():
            raise PrivateContentError(
                f"private file {name!r} not found in {self.root}; set HUB_PRIVATE_DIR or copy the "
                f"shape from worker/private.example"
            )
        return p

    def text(self, name: str) -> str:
        return self.path(name).read_text(encoding="utf-8")

    def json(self, name: str) -> dict[str, Any]:
        try:
            data = json.loads(self.text(name))
        except json.JSONDecodeError as e:
            raise PrivateContentError(f"private file {name!r} is not valid JSON (line {e.lineno})") from e
        if not isinstance(data, dict):
            raise PrivateContentError(f"private file {name!r} must hold a JSON object")
        want = FORMATS.get(name)
        if want is not None and data.get("format") != want:
            raise PrivateContentError(
                f"private file {name!r} has format {data.get('format')!r}, expected {want!r}"
            )
        return data


def require_keys(name: str, obj: dict[str, Any], keys: tuple[str, ...]) -> None:
    missing = [k for k in keys if k not in obj]
    if missing:
        raise PrivateContentError(f"private file {name!r} is missing {', '.join(missing)}")
