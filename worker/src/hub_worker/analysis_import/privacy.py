"""The checks every text field passes before the import writes it: the masking leak scan, and the
length and character rules the live pipeline applies to the same fields.

A field that fails is never written; the caller drops the row (or, for a lead-level paragraph or a
call summary, leaves the field out) and counts the drop by `<field>:<reason>`. Reasons:
  empty          blank where the field is required
  not_text       not a string
  too_long       over the live limit for that field
  personal_data  the leak scan found an email, phone, card, id number or a run of digits
  unsafe_text    a control character, a prompt template token or a prompt block marker (text a
                 later prompt's lead digest would refuse)
The text itself is never logged or printed.
"""

from __future__ import annotations

import re
from collections import Counter

from hub_worker.extraction.prompt import MARKER
from hub_worker.extraction.schema import MAX_QUOTE, MAX_STORY, MAX_TEXT
from hub_worker.masking import leak_scan

# the live limits (extraction.schema): one-line texts 200, quotes 600, a lead paragraph 600
LIMITS = {
    "what": MAX_TEXT,
    "quote": MAX_QUOTE,
    "lead_quote": MAX_QUOTE,
    "reply": MAX_QUOTE,
    "call_summary": MAX_TEXT,
    "situation": MAX_STORY,
}
_TEMPLATE_TOKEN = re.compile(r"\{\{[A-Z_]+\}\}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def text_problem(value: object, field: str, *, required: bool = True) -> str | None:
    """Why `value` may not be written as `field`, or None when it may (None and blank are fine
    for a field that is not required)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return "empty" if required else None
    if not isinstance(value, str):
        return "not_text"
    if len(value) > LIMITS[field]:
        return "too_long"
    if leak_scan(value):
        return "personal_data"
    if _CONTROL.search(value) or _TEMPLATE_TOKEN.search(value) or MARKER in value:
        return "unsafe_text"
    return None


class Drops:
    """Rows and fields left out, by `<field>:<reason>` or a plain reason. Counts only."""

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()

    def add(self, reason: str, n: int = 1) -> None:
        self.counts[reason] += n

    def check(self, value: object, field: str, *, required: bool = True) -> bool:
        """True when the field may be written; otherwise the reason is counted."""
        why = text_problem(value, field, required=required)
        if why is not None:
            self.add(f"{field}:{why}")
            return False
        return True

    def clean(self, value: object, field: str) -> str | None:
        """An optional field: its text when it passes, None when blank or when it fails (counted)."""
        if not self.check(value, field, required=False):
            return None
        return value.strip() if isinstance(value, str) and value.strip() else None
