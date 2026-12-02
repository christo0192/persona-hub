"""The reconciliation of design 4.4 step 6: the totals of the earlier run, counted from the input
files before anything is written and from the database after, compared with the approved figures.

Measures (each a count): `leads`, `enrolled`, `group <code>` for PROV, NCP, LOG and NMP, and for
every persona `<pid> leads`, `<pid> enrolled` and `<pid> provisional` (provisional leads whose
suggested persona it is), plus `unknown labels` (leads whose persona label maps to no code; always
expected 0). A difference names the measure only, never a lead.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from hub_worker.analysis_import.config import RUN_GROUPS, Expected
from hub_worker.analysis_import.mapping import Placed
from hub_worker.persona import PERSONA_CODE_RE, PROV

UNKNOWN = "unknown labels"


def measures(placed: Iterable[Placed]) -> dict[str, int]:
    c: Counter[str] = Counter()
    for p in placed:
        c["leads"] += 1
        c["enrolled"] += p.enrolled
        if p.code is None:
            c[UNKNOWN] += 1
        elif PERSONA_CODE_RE.fullmatch(p.code):
            c[f"{p.code} leads"] += 1
            c[f"{p.code} enrolled"] += p.enrolled
        else:
            c[f"group {p.code}"] += 1
            if p.code == PROV and p.suggested is not None:
                c[f"{p.suggested} provisional"] += 1
    return dict(c)


def expected_measures(e: Expected) -> dict[str, int]:
    out = {"leads": e.leads, "enrolled": e.enrolled, UNKNOWN: 0}
    out.update({f"group {g}": e.groups[g] for g in RUN_GROUPS})
    for pid, row in e.personas.items():
        out[f"{pid} leads"] = row.leads
        out[f"{pid} enrolled"] = row.enrolled
        out[f"{pid} provisional"] = row.provisional
    return out


@dataclass(frozen=True)
class Line:
    measure: str
    expected: int
    actual: int

    @property
    def match(self) -> bool:
        return self.expected == self.actual


_SUFFIXES = ("leads", "enrolled", "provisional")


def _order(measure: str) -> tuple[int, str, int]:
    head, _, tail = measure.partition(" ")
    if measure in ("leads", "enrolled"):
        return (0, "", _SUFFIXES.index(measure))
    if head == "group":
        return (1, "", RUN_GROUPS.index(tail) if tail in RUN_GROUPS else len(RUN_GROUPS))
    if measure == UNKNOWN:
        return (3, measure, 0)
    return (2, head, _SUFFIXES.index(tail) if tail in _SUFFIXES else len(_SUFFIXES))


def compare(expected: Mapping[str, int], actual: Mapping[str, int]) -> list[Line]:
    """Every measure either side names, in a fixed order."""
    names = sorted(set(expected) | set(actual), key=_order)
    return [Line(m, expected.get(m, 0), actual.get(m, 0)) for m in names]


def differences(lines: Iterable[Line]) -> list[Line]:
    return [line for line in lines if not line.match]


def table(lines: Iterable[Line]) -> list[str]:
    """Printable lines: measure, expected, actual, match or DIFFER (counts and codes only)."""
    out = [f"  {'measure':<22} {'expected':>9} {'actual':>9}  result"]
    for line in lines:
        out.append(
            f"  {line.measure:<22} {line.expected:>9} {line.actual:>9}  {'match' if line.match else 'DIFFER'}"
        )
    return out
