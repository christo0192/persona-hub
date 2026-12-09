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

Prompt v2 (`chat_prompt_v2.txt`, same format) is the template used when answers read the call
transcripts: the v1 placeholders plus {{TRANSCRIPTS}} exactly once, after {{PLAYBOOK}} and before
{{TURNS}}; its schema also names transcript refs. A missing or malformed v2 never stops the worker
or the chat: chat then answers with v1 and no transcripts (chat.settings).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from hub_worker.private_content import CHAT_PROMPT, CHAT_PROMPT_V2, PrivateContentError, PrivateDir

FORMAT = "chat_prompt/1"
PLACEHOLDERS = ("NONCE", "TODAY", "REFS", "RECORD", "GROUP", "PLAYBOOK", "TURNS", "QUESTION", "SCHEMA")
PLACEHOLDERS_V2 = (*PLACEHOLDERS, "TRANSCRIPTS")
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

# The v2 schema: the same answer, with transcript refs among the record refs.
SCHEMA_V2 = SCHEMA.replace(
    "a record ref such as C3, I2 or P1", "a record ref such as C3, I2, P1 or T3.2"
).replace(
    "Citations name record refs only (never W or B).",
    "Citations name record refs only (never W or B); record refs include the T refs of transcript passages.",
)


@dataclass(frozen=True)
class ChatPrompt:
    version: str
    template: str  # the instructions with their placeholders (the header lines removed)
    placeholders: tuple[str, ...] = PLACEHOLDERS

    @property
    def transcripts(self) -> bool:
        """A v2 template: it has the transcript part."""
        return "TRANSCRIPTS" in self.placeholders

    @property
    def schema(self) -> str:
        return SCHEMA_V2 if self.transcripts else SCHEMA

    @classmethod
    def load(cls, private_dir: Path) -> ChatPrompt:
        return cls.parse(PrivateDir(private_dir).text(CHAT_PROMPT))

    @classmethod
    def load_v2(cls, private_dir: Path) -> ChatPrompt:
        """The v2 template (`chat_prompt_v2.txt`); PrivateContentError when missing or malformed."""
        return cls.parse(PrivateDir(private_dir).text(CHAT_PROMPT_V2), PLACEHOLDERS_V2, CHAT_PROMPT_V2)

    @classmethod
    def parse(
        cls, text: str, placeholders: tuple[str, ...] = PLACEHOLDERS, name: str = CHAT_PROMPT
    ) -> ChatPrompt:
        lines = text.replace("\r\n", "\n").split("\n")
        if not lines or lines[0].strip() != f"format: {FORMAT}":
            raise PrivateContentError(f"private file {name!r}: the first line must be 'format: {FORMAT}'")
        header: dict[str, str] = {}
        i = 1
        while i < len(lines) and lines[i].strip():
            key, sep, value = lines[i].partition(":")
            if not sep:
                raise PrivateContentError(
                    f"private file {name!r}: header line {i + 1} is not 'name: value'; end the "
                    "header with a blank line"
                )
            header[key.strip()] = value.strip()
            i += 1
        version = header.get("version", "")
        if not _VERSION.fullmatch(version):
            raise PrivateContentError(
                f"private file {name!r}: needs a header line 'version: <name>' (a-z, 0-9, . _ -)"
            )
        template = "\n".join(lines[i + 1 :]).strip("\n")
        found = _SLOT.findall(template)
        unknown = sorted({p for p in found if p not in placeholders})
        if unknown:
            raise PrivateContentError(f"private file {name!r}: unknown placeholders {unknown}")
        wrong = [p for p in placeholders if found.count(p) != 1]
        if wrong:
            raise PrivateContentError(
                f"private file {name!r}: each placeholder must appear exactly once; check {wrong}"
            )
        if "TRANSCRIPTS" in placeholders and not (
            found.index("PLAYBOOK") < found.index("TRANSCRIPTS") < found.index("TURNS")
        ):
            raise PrivateContentError(
                f"private file {name!r}: {{{{TRANSCRIPTS}}}} must come after {{{{PLAYBOOK}}}} and before "
                "{{TURNS}}"
            )
        schema = SCHEMA_V2 if "TRANSCRIPTS" in placeholders else SCHEMA
        instructions = len(_SLOT.sub("", template)) + len(schema)
        if instructions > INSTRUCTIONS_MAX_CHARS:
            raise PrivateContentError(
                f"private file {name!r}: the instructions and the schema hold {instructions} "
                f"characters; at most {INSTRUCTIONS_MAX_CHARS}"
            )
        return cls(version, template, tuple(placeholders))

    def fill(self, parts: Mapping[str, str]) -> str:
        """The prompt: every placeholder replaced by its part, in one pass. `SCHEMA` is added by
        the code; every other placeholder of this template must be given."""
        values = {**parts, "SCHEMA": self.schema}
        missing = [p for p in self.placeholders if p not in values]
        if missing:
            raise ValueError(f"prompt parts missing: {missing}")
        return _SLOT.sub(lambda m: values[m.group(1)], self.template)
