"""Raw CRM lead status to `status_bucket` and `stage` (design 5.1, R9, R12).

Ported from the prototype's one mapping table (STATUS_BUCKETS) and its stage rule (`stageOf`).
The patterns are real content and live in the private file `status_map.json`:

    {"format": "status_map/1",
     "buckets": [{"bucket": "dcd", "pattern": "^...$"}, ...],      first match wins
     "enrolled_statuses": ["^...$"],                                a status meaning enrolled
     "stages": [{"stage": "lost", "pattern": "^..."}, ...],         first match wins
     "default_stage": "followup",
     "other_statuses": ["^...$"]}                                   known, deliberately "other"

Every pattern is matched case-insensitively against the status with surrounding spaces removed,
at the start of the text (`re.match`; a pattern ends with `$` to require the whole text).

Order of the stage rule, as in the prototype: enrolled (the sale flag, or an enrolled status)
beats every pattern; then the listed patterns in order; then the default stage.

Unknown statuses: a status that no pattern in the file mentions (no bucket, enrolled, stage or
other_statuses pattern) maps to bucket `other` and the default stage, and is counted by
`StatusMapper`, so the facts sync can report each unknown value and how often it was seen.
A known status outside My leads (for example a "new" lead) also maps to `other`, but is not
counted as unknown.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hub_worker.private_content import STATUS_MAP, PrivateContentError, PrivateDir, require_keys

BUCKETS = ("dcd", "fu", "int", "ni")
OTHER = "other"
STAGES = ("new", "followup", "rte", "later", "lost", "archived", "enrolled")


@dataclass(frozen=True)
class _Rule:
    value: str
    pattern: re.Pattern[str]


def _compile(name: str, pattern: object) -> re.Pattern[str]:
    if not isinstance(pattern, str) or not pattern:
        raise PrivateContentError(f"{STATUS_MAP}: {name} needs a non-empty pattern")
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        raise PrivateContentError(f"{STATUS_MAP}: bad pattern for {name}: {e}") from e


@dataclass(frozen=True)
class StatusResult:
    bucket: str
    stage: str
    known: bool  # False when no pattern in the file mentions the status


@dataclass(frozen=True)
class StatusMap:
    buckets: tuple[_Rule, ...]
    enrolled: tuple[re.Pattern[str], ...]
    stages: tuple[_Rule, ...]
    default_stage: str
    other: tuple[re.Pattern[str], ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StatusMap:
        require_keys(STATUS_MAP, data, ("buckets", "enrolled_statuses", "stages", "default_stage"))
        buckets = []
        for r in data["buckets"]:
            b = r.get("bucket")
            if b not in BUCKETS:
                raise PrivateContentError(f"{STATUS_MAP}: bucket {b!r} is not one of {BUCKETS}")
            buckets.append(_Rule(b, _compile(f"bucket {b}", r.get("pattern"))))
        stages = []
        for r in data["stages"]:
            s = r.get("stage")
            if s not in STAGES or s == "enrolled":
                raise PrivateContentError(f"{STATUS_MAP}: stage {s!r} is not a pattern stage")
            stages.append(_Rule(s, _compile(f"stage {s}", r.get("pattern"))))
        if data["default_stage"] not in STAGES or data["default_stage"] == "enrolled":
            raise PrivateContentError(f"{STATUS_MAP}: default_stage {data['default_stage']!r} is invalid")
        enrolled = tuple(_compile("enrolled status", p) for p in data["enrolled_statuses"])
        other = tuple(_compile("other status", p) for p in data.get("other_statuses", []))
        return cls(tuple(buckets), enrolled, tuple(stages), data["default_stage"], other)

    @classmethod
    def load(cls, private_dir: Path) -> StatusMap:
        return cls.from_dict(PrivateDir(private_dir).json(STATUS_MAP))

    @staticmethod
    def _clean(status: str | None) -> str:
        return (status or "").strip()

    def bucket(self, status: str | None) -> str:
        s = self._clean(status)
        for rule in self.buckets:
            if rule.pattern.match(s):
                return rule.value
        return OTHER

    def is_enrolled_status(self, status: str | None) -> bool:
        s = self._clean(status)
        return any(p.match(s) for p in self.enrolled)

    def stage(self, status: str | None, enrolled: bool) -> str:
        s = self._clean(status)
        if enrolled or self.is_enrolled_status(s):
            return "enrolled"
        for rule in self.stages:
            if rule.pattern.match(s):
                return rule.value
        return self.default_stage

    def is_known(self, status: str | None) -> bool:
        s = self._clean(status)
        return (
            any(r.pattern.match(s) for r in self.buckets)
            or any(p.match(s) for p in self.enrolled)
            or any(r.pattern.match(s) for r in self.stages)
            or any(p.match(s) for p in self.other)
        )

    def classify(self, status: str | None, enrolled: bool) -> StatusResult:
        return StatusResult(self.bucket(status), self.stage(status, enrolled), self.is_known(status))


@dataclass
class StatusMapper:
    """Maps statuses and counts the ones no bucket pattern knows, for the sync report."""

    status_map: StatusMap
    unknown: Counter[str] = field(default_factory=Counter)

    def classify(self, status: str | None, enrolled: bool) -> StatusResult:
        result = self.status_map.classify(status, enrolled)
        if not result.known:
            self.unknown[(status or "").strip() or "(empty)"] += 1
        return result

    def unknown_report(self) -> list[tuple[str, int]]:
        """Unknown status values, most frequent first, ties by text."""
        return sorted(self.unknown.items(), key=lambda kv: (-kv[1], kv[0]))
