"""Phone numbers typed in groups ("98765 43210", "+91 98765-43210", "9876 543 210"), which the
shared transcript patterns (masking.PATTERNS) do not catch because they look for unbroken digit
runs. Chat applies this pass wherever it masks or scans typed or model-written text: the question
(before the full masker), each peer reply summary, the rendered prompt's leak scan, and the
answer's re-mask (text, next steps, what-worked text, citation reasons). The database's port of
the same rule masks the question when it is stored; shared vectors keep the two in step.

Rule: 10 to 13 digits in groups of 3 to 5 digits joined by single spaces, hyphens or dots, with an
optional leading "+" and country code of 1 to 3 digits. Groups of 1 or 2 digits (dates, times,
small counts) never take part, and nothing glued to a letter, digit or further separator matches.
"""

from __future__ import annotations

import re

PLACEHOLDER = "[PHONE]"  # the placeholder of the PHONE pattern in masking.PATTERNS
_GROUPED = re.compile(r"(?<![\w+.-])(?:\+\d{1,3}[ .-])?\d{3,5}(?:[ .-]\d{3,5}){1,3}(?![\w]|[ .-]\d)")
_MIN_DIGITS, _MAX_DIGITS = 10, 13


def _is_phone(m: re.Match[str]) -> bool:
    return _MIN_DIGITS <= sum(c.isdigit() for c in m.group(0)) <= _MAX_DIGITS


def mask_grouped_phones(text: str) -> tuple[str, int]:
    """(text with grouped phone numbers replaced by the PHONE placeholder, how many)."""
    count = 0

    def sub(m: re.Match[str]) -> str:
        nonlocal count
        if not _is_phone(m):
            return m.group(0)
        count += 1
        return PLACEHOLDER

    return _GROUPED.sub(sub, text), count


def grouped_phones(text: str) -> int:
    """How many grouped phone numbers `text` holds (a leak scan)."""
    return sum(1 for m in _GROUPED.finditer(text) if _is_phone(m))
