"""Settings of the quality tooling, read from the environment like `hub_worker.config`.

Pass marks of the pre-launch gate (`HUB_GATE_MARK_*`, shares from 0 to 1). The defaults are the
marks the design sets; the owner may change them, and the report always prints the mark it used.

| Variable | Default | Measure |
|---|---|---|
| HUB_GATE_MARK_PERSONA_AGREEMENT | 0.90 | arm A persona equal to the stored one (counted personas) |
| HUB_GATE_MARK_QUOTE_PASS | 0.97 | quotes that pass the verbatim check |
| HUB_GATE_MARK_OBJECTION_RECALL | 0.85 | stored objections of a call found again on that call |
| HUB_GATE_MARK_OBJECTION_PRECISION | 0.85 | objections found on a call that the stored read also has |
| HUB_GATE_MARK_OUTCOME_AGREEMENT | 0.80 | objection outcome label equal to the stored one |
| HUB_GATE_MARK_PROMISE_PRECISION | 0.90 | hand check: a found promise is a real promise |
| HUB_GATE_MARK_PROMISE_DUE_DATE | 0.95 | hand check: the due date is right |
| HUB_GATE_MARK_PROMISE_UPDATES | 0.90 | hand check: an update names the right promise and status |
| HUB_GATE_MARK_SPEAKER | 0.95 | hand check: a quoted lead line was said by the lead |
| HUB_GATE_MARK_CONFIRMED_SUMMARIES | 0.90 | hand check: a lead-confirmed summary was really confirmed |
| HUB_GATE_MARK_STORY_SUPPORTED | 0.90 | hand check: the lead story says nothing the calls do not support |
| HUB_GATE_MARK_STORY_WHAT_CHANGED | 0.90 | hand check: "what changed" is right for its call |
| HUB_GATE_MARK_BATCH_POINTS | 0.02 | batches may fall at most this far below single calls |
| HUB_GATE_MARK_MASKING_NAMES_LEFT | 0.01 | masking audit: calls with a name left, must be under |

The gate's model efforts and night window: HUB_GATE_EFFORT_A (`low`, production), HUB_GATE_EFFORT_B
(`high`), HUB_GATE_WINDOW (`22:30-07:30` in IST; a run starts no new lead outside it).

The weekly audit (`HUB_QUALITY_AUDIT*`) is off by default because it spends model capacity.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime, time

from hub_worker.config import EFFORTS, ConfigError, _bool, _float, _get, _int
from hub_worker.workdays import IST


@dataclass(frozen=True)
class PassMarks:
    persona_agreement: float = 0.90
    quote_pass: float = 0.97
    objection_recall: float = 0.85
    objection_precision: float = 0.85
    outcome_agreement: float = 0.80
    promise_precision: float = 0.90
    promise_due_date: float = 0.95
    promise_updates: float = 0.90
    speaker: float = 0.95
    confirmed_summaries: float = 0.90
    story_supported: float = 0.90
    story_what_changed: float = 0.90
    batch_points: float = 0.02
    masking_names_left: float = 0.01


def load_pass_marks(env: Mapping[str, str] | None = None) -> PassMarks:
    env = os.environ if env is None else env
    defaults = PassMarks()
    values = {
        f.name: _float(env, f"HUB_GATE_MARK_{f.name.upper()}", getattr(defaults, f.name), 0.0, 1.0)
        for f in fields(PassMarks)
    }
    return PassMarks(**values)


@dataclass(frozen=True)
class SheetSizes:
    """How many rows each hand-check sheet holds (design 7.8), picked by hash."""

    promises: int = 100
    promise_updates: int = 50
    speakers: int = 50
    confirmed_summaries: int = 50
    stories: int = 50
    story_min_calls: int = 3  # stories only of leads with this many analysed calls or more


@dataclass(frozen=True)
class NightWindow:
    """A window of the day in IST; it may cross midnight (22:30-07:30)."""

    start: time
    stop: time

    def is_open(self, at: datetime) -> bool:
        t = at.astimezone(IST).time()
        if self.start < self.stop:
            return self.start <= t < self.stop
        return t >= self.start or t < self.stop

    def text(self) -> str:
        return f"{self.start:%H:%M}-{self.stop:%H:%M}"


_WINDOW = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)-([01]?\d|2[0-3]):([0-5]\d)")


def parse_window(raw: str, name: str = "HUB_GATE_WINDOW") -> NightWindow:
    m = _WINDOW.fullmatch(raw.strip())
    if not m:
        raise ConfigError(f"{name} must look like 22:30-07:30 (IST), got {raw!r}")
    start, stop = time(int(m.group(1)), int(m.group(2))), time(int(m.group(3)), int(m.group(4)))
    if start == stop:
        raise ConfigError(f"{name} must not start and stop at the same time")
    return NightWindow(start, stop)


def _effort(env: Mapping[str, str], name: str, default: str) -> str:
    value = (_get(env, name, default) or default).lower()
    if value not in EFFORTS:
        raise ConfigError(f"{name} must be one of {', '.join(EFFORTS)}, got {value!r}")
    return value


@dataclass(frozen=True)
class GateSettings:
    effort_a: str = "low"
    effort_b: str = "high"
    window: NightWindow = field(default_factory=lambda: NightWindow(time(22, 30), time(7, 30)))
    marks: PassMarks = field(default_factory=PassMarks)
    sheets: SheetSizes = field(default_factory=SheetSizes)
    pause_s: float = 1800.0  # how long a run waits after a usage limit before the next may start


def load_gate_settings(env: Mapping[str, str] | None = None) -> GateSettings:
    env = os.environ if env is None else env
    return GateSettings(
        effort_a=_effort(env, "HUB_GATE_EFFORT_A", "low"),
        effort_b=_effort(env, "HUB_GATE_EFFORT_B", "high"),
        window=parse_window(_get(env, "HUB_GATE_WINDOW", "22:30-07:30") or "22:30-07:30"),
        marks=load_pass_marks(env),
        pause_s=_float(env, "HUB_PAUSE_BASE_S", 1800.0, 60.0, 86400.0),
    )


@dataclass(frozen=True)
class AuditSettings:
    """The weekly audit after launch (design 7.8)."""

    enabled: bool = False  # off by default: it spends model capacity
    calls: int = 40  # calls re-read per week
    effort: str = "high"
    weeks: int = 4  # the rolling window of the measures
    min_calls: int = 20  # no warning on fewer re-read calls than this in the window
    persona_min: float = 0.85  # warn when persona agreement is under this
    recall_min: float = 0.80  # warn when objection recall is under this
    max_minutes: float = 120.0  # the step starts no new call after this many minutes
    lookback_days: int = 7  # calls analysed in this many days before the audit are candidates


def load_audit_settings(env: Mapping[str, str] | None = None) -> AuditSettings:
    env = os.environ if env is None else env
    return AuditSettings(
        enabled=_bool(env, "HUB_QUALITY_AUDIT", False),
        calls=_int(env, "HUB_QUALITY_AUDIT_CALLS", 40, 1, 1000),
        effort=_effort(env, "HUB_QUALITY_AUDIT_EFFORT", "high"),
        weeks=_int(env, "HUB_QUALITY_AUDIT_WEEKS", 4, 1, 12),
        min_calls=_int(env, "HUB_QUALITY_AUDIT_MIN_CALLS", 20, 1, 10_000),
        persona_min=_float(env, "HUB_QUALITY_AUDIT_PERSONA_MIN", 0.85, 0.0, 1.0),
        recall_min=_float(env, "HUB_QUALITY_AUDIT_RECALL_MIN", 0.80, 0.0, 1.0),
        max_minutes=_float(env, "HUB_QUALITY_AUDIT_MAX_MINUTES", 120.0, 1.0, 600.0),
        lookback_days=_int(env, "HUB_QUALITY_AUDIT_LOOKBACK_D", 7, 1, 60),
    )
