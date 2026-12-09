"""The chat prompt template (private content) and how it is filled.

The template lives in the private directory as `chat_prompt_v1.txt` (never in the repository;
`worker/private.example` holds a file of the same shape with invented wording). Shape:

    format: chat_prompt/1
    version: chat-v1
    <blank line>
    <instructions, holding each placeholder below exactly once>

Placeholders: {{NONCE}} {{TODAY}} {{REFS}} {{RECORD}} {{GROUP}} {{PLAYBOOK}} {{TURNS}} {{QUESTION}}
{{SCHEMA}}. The code fills them in ONE pass over the template, so text inside a filled part is
never searched for placeholders again. {{SCHEMA}} is the output schema, owned by the code so the
schema and the answer checks (chat.validate) cannot drift apart. The instructions and the schema
together may hold at most `INSTRUCTIONS_MAX_CHARS` characters.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from hub_worker.private_content import CHAT_PROMPT, PrivateContentError, PrivateDir

FORMAT = "chat_prompt/1"
PLACEHOLDERS = ("NONCE", "TODAY", "REFS", "RECORD", "GROUP", "PLAYBOOK", "TURNS", "QUESTION", "SCHEMA")
INSTRUCTIONS_MAX_CHARS = 6000
_VERSION = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
_SLOT = re.compile(r"\{\{([A-Z_]{1,20})\}\}")

# The answer the model must return (chat.validate checks exactly this).
SCHEMA = """{
  "answer": "plain text, 1 to 1200 characters; lines may start with '- '",
  "not_in_record": false,
  "citations": [{"ref": "a record ref such as C3, I2 or P1", "why": "at most 120 characters"}],
  "what_worked": null,
  "next_steps": ["at most 3, each at most 160 characters"],
  "coverage": "full | partial | none",
  "confidence": "high | medium | low"
}
what_worked is null, or {"text": "1 to 600 characters", "refs": ["W and B refs only, at most 6"]}.
At most 8 citations. Citations name record refs only (never W or B)."""


@dataclass(frozen=True)
class ChatPrompt:
    version: str
    template: str  # the instructions with their placeholders (the header lines removed)

    @classmethod
    def load(cls, private_dir: Path) -> ChatPrompt:
        return cls.parse(PrivateDir(private_dir).text(CHAT_PROMPT))

    @classmethod
    def parse(cls, text: str) -> ChatPrompt:
        lines = text.replace("\r\n", "\n").split("\n")
        if not lines or lines[0].strip() != f"format: {FORMAT}":
            raise PrivateContentError(
                f"private file {CHAT_PROMPT!r}: the first line must be 'format: {FORMAT}'"
            )
        header: dict[str, str] = {}
        i = 1
        while i < len(lines) and lines[i].strip():
            key, sep, value = lines[i].partition(":")
            if not sep:
                raise PrivateContentError(
                    f"private file {CHAT_PROMPT!r}: header line {i + 1} is not 'name: value'; end the "
                    "header with a blank line"
                )
            header[key.strip()] = value.strip()
            i += 1
        version = header.get("version", "")
        if not _VERSION.fullmatch(version):
            raise PrivateContentError(
                f"private file {CHAT_PROMPT!r}: needs a header line 'version: <name>' (a-z, 0-9, . _ -)"
            )
        template = "\n".join(lines[i + 1 :]).strip("\n")
        found = _SLOT.findall(template)
        unknown = sorted({p for p in found if p not in PLACEHOLDERS})
        if unknown:
            raise PrivateContentError(f"private file {CHAT_PROMPT!r}: unknown placeholders {unknown}")
        wrong = [p for p in PLACEHOLDERS if found.count(p) != 1]
        if wrong:
            raise PrivateContentError(
                f"private file {CHAT_PROMPT!r}: each placeholder must appear exactly once; check {wrong}"
            )
        instructions = len(_SLOT.sub("", template)) + len(SCHEMA)
        if instructions > INSTRUCTIONS_MAX_CHARS:
            raise PrivateContentError(
                f"private file {CHAT_PROMPT!r}: the instructions and the schema hold {instructions} "
                f"characters; at most {INSTRUCTIONS_MAX_CHARS}"
            )
        return cls(version, template)

    def fill(self, parts: Mapping[str, str]) -> str:
        """The prompt: every placeholder replaced by its part, in one pass. `SCHEMA` is added by
        the code; every other placeholder must be given."""
        values = {**parts, "SCHEMA": SCHEMA}
        missing = [p for p in PLACEHOLDERS if p not in values]
        if missing:
            raise ValueError(f"prompt parts missing: {missing}")
        return _SLOT.sub(lambda m: values[m.group(1)], self.template)
