"""The pod mapping (teams from pods): normalising and validating what the source read, deciding
whether a read may replace the last good mapping, and placing people by their names. Pure: no
database, no source; `sync.facts` reads and writes around it.

A spelling is matched to a person by name keys only (`alias_key`: trimmed, single spaces, case
ignored), in this order, and never by a guess:
1. an admin's manual alias for that exact key that names one person;
2. the HR `pa_name` of exactly one person (two or more people: nobody, the key is ambiguous);
3. the other aliases the sync keeps (`owner_lookup`): one person, or nobody when the key is
   shared (ambiguous).
No first-name, prefix, "contains" or similarity match is ever made. A mapping row never creates a
person: HR is the only source of who exists.

Nothing here logs; counts never hold a name or a label.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from hub_worker.sources.facts import PodMapRow
from hub_worker.workdays import IST

KEY_MAX = 200
NAME_MAX = 200
LABEL_MAX = 100

POD_STATES = ("ok", "empty", "conflict")
MATCH_STATES = ("pa_name", "alias", "ambiguous", "none")
MAP_STATES = ("not_loaded", "pa_name", "alias", "no_row", "empty_pod", "conflict", "ambiguous")
PLACED = ("pa_name", "alias")
COUNT_NAMES = (
    "active_by_pa_name", "active_by_alias", "active_no_row", "active_empty_pod", "active_conflict",
    "active_ambiguous", "spellings_unmatched", "spellings_ambiguous",
)  # fmt: skip


def alias_key(text: str | None) -> str | None:
    """The sync's name key (`sync.facts.alias_key`): trimmed, single spaces, case ignored."""
    if text is None:
        return None
    key = " ".join(text.split()).casefold()
    return key or None


def pod_key(label: str | None) -> str | None:
    """A pod label's key, as `private.pod_key` in the database: trimmed, single spaces, lower
    case; None for an empty label."""
    if label is None:
        return None
    key = " ".join(label.split()).lower()
    return key or None


def _clip_label(text: str | None) -> str | None:
    if text is None:
        return None
    label = " ".join(text.split())[:LABEL_MAX].strip()
    return label or None


@dataclass(frozen=True)
class MemberRow:
    """One spelling of the mapping, as stored in `pod_member`."""

    pa_key: str
    pa_name: str
    pod: str | None  # the label when pod_state is ok
    pod_state: str  # ok (one label), empty (none), conflict (two or more; pod None)


def normalise_mapping(rows: Iterable[PodMapRow]) -> tuple[list[MemberRow], Counter[str]]:
    """The source's rows as members, one per key (`alias_key` applied again: Python's casefold
    can merge two of the source's keys, whose labels are then united). A key over 200
    characters, or one the database would not hold as lower case, is rejected; a label is
    clipped to 100. Labels are compared by `pod_key`, so two spellings of one label are one pod.
    Counts: spellings, with_pod, empty, conflicts, labels (distinct pod keys), rejected."""
    labels: dict[str, set[str]] = defaultdict(set)  # key -> labels as written
    conflict: set[str] = set()
    names: dict[str, str] = {}
    rejected = 0
    for row in rows:
        key = alias_key(row.pa_key) or alias_key(row.pa_name)
        if key is None or len(key) > KEY_MAX or key != key.lower():
            rejected += 1
            continue
        name = " ".join((row.pa_name or row.pa_key).split())[:NAME_MAX].strip() or key
        names[key] = min(names.get(key, name), name)
        labels.setdefault(key, set())
        if row.pods >= 2:
            conflict.add(key)
        elif row.pods == 1:
            label = _clip_label(row.pod)
            if label is not None:
                labels[key].add(label)
    members: list[MemberRow] = []
    for key in sorted(labels):
        found = labels[key]
        keys = {pod_key(lb) for lb in found}
        if key in conflict or len(keys) > 1:
            members.append(MemberRow(key, names[key], None, "conflict"))
        elif found:
            members.append(MemberRow(key, names[key], min(found), "ok"))
        else:
            members.append(MemberRow(key, names[key], None, "empty"))
    counts = mapping_counts(members)
    counts["rejected"] = rejected
    return members, counts


def mapping_counts(members: Sequence[MemberRow]) -> Counter[str]:
    """spellings, with_pod, empty, conflicts and labels (distinct pod keys) of a mapping."""
    counts: Counter[str] = Counter()
    counts["spellings"] = len(members)
    counts["with_pod"] = sum(1 for m in members if m.pod_state == "ok")
    counts["empty"] = sum(1 for m in members if m.pod_state == "empty")
    counts["conflicts"] = sum(1 for m in members if m.pod_state == "conflict")
    counts["labels"] = len({pod_key(m.pod) for m in members if m.pod_state == "ok"})
    return counts


def mapping_verdict(
    members: Sequence[MemberRow],
    last_good_with_pod: int,
    settings: object,
    allow_shrink: bool = False,
) -> tuple[str, str | None]:
    """Whether a fresh read may replace the last good mapping: ("ok", None) or ("held", reason).
    In this order: no spelling with a pod (`empty`, even with `allow_shrink`: to stop using the
    mapping, remove its key); more distinct labels than `pod_map_max_pods` (`too_many_pods`, even
    with `allow_shrink`: a shifted column gives hundreds); fewer spellings with a pod than
    `pod_map_guard_ratio` of the last good read, once that had at least `pod_map_guard_min`
    (`shrank`, unless `allow_shrink`). A read that failed is ("error", <class name>), decided by
    the caller."""
    counts = mapping_counts(members)
    if counts["with_pod"] == 0:
        return "held", "empty"
    if counts["labels"] > int(getattr(settings, "pod_map_max_pods", 40)):
        return "held", "too_many_pods"
    ratio = float(getattr(settings, "pod_map_guard_ratio", 0.8))
    floor = int(getattr(settings, "pod_map_guard_min", 50))
    if (
        not allow_shrink
        and last_good_with_pod >= floor
        and counts["with_pod"] < ratio * last_good_with_pod
    ):
        return "held", "shrank"
    return "ok", None


@dataclass(frozen=True)
class PersonInfo:
    person_id: int
    email: str
    name: str | None
    pa_name: str | None
    is_active: bool


@dataclass(frozen=True)
class AliasInfo:
    alias: str
    person_id: int
    source: str  # hr_name, pa_name, sf_owner_id or manual


@dataclass
class MatchResult:
    # per person: (mapped pod, map state) for every person given
    people: dict[int, tuple[str | None, str]]
    # per member key: (match state, person id)
    members: dict[str, tuple[str, int | None]]
    counts: Counter[str]


def _name_owners(persons: Sequence[PersonInfo]) -> dict[str, set[int]]:
    owners: dict[str, set[int]] = defaultdict(set)
    for p in persons:
        for text in (p.name, p.pa_name):
            key = alias_key(text)
            if key:
                owners[key].add(p.person_id)
    return owners


def _alias_lookup(
    aliases: Sequence[AliasInfo], shared: set[str]
) -> tuple[dict[str, int | None], dict[str, set[int]], dict[str, set[int]]]:
    """`sync.facts.owner_lookup` over the given alias rows: key -> person (None when ambiguous;
    an admin's single manual alias wins), and the people behind each key (all, and manual)."""
    by_key: dict[str, set[int]] = defaultdict(set)
    manual: dict[str, set[int]] = defaultdict(set)
    for a in aliases:
        key = alias_key(a.alias)
        if key is None:
            continue
        by_key[key].add(a.person_id)
        if a.source == "manual":
            manual[key].add(a.person_id)
    owner_of: dict[str, int | None] = {}
    for key, pids in by_key.items():
        if len(manual.get(key, ())) == 1:
            owner_of[key] = next(iter(manual[key]))
        elif len(pids) == 1 and key not in shared:
            owner_of[key] = next(iter(pids))
        else:
            owner_of[key] = None
    return owner_of, by_key, manual


def match_people(
    members: Sequence[MemberRow],
    persons: Sequence[PersonInfo],
    aliases: Sequence[AliasInfo],
) -> MatchResult:
    """Place people by the mapping (module docstring for the order). Per person: the spellings
    found through a manual alias or the HR `pa_name` win over those found through the other
    aliases; among the winning ones, a conflicting spelling or two different labels give
    `conflict` (no pod), all empty gives `empty_pod`, else the one label with state `pa_name` or
    `alias`. A person no spelling reaches is `ambiguous` when a spelling they share with someone
    was left unplaced, else `no_row`. Counts (numbers only): active_by_pa_name, active_by_alias,
    active_no_row, active_empty_pod, active_conflict, active_ambiguous, spellings_unmatched,
    spellings_ambiguous."""
    pa_owners: dict[str, set[int]] = defaultdict(set)
    for p in persons:
        key = alias_key(p.pa_name)
        if key:
            pa_owners[key].add(p.person_id)
    name_owners = _name_owners(persons)
    shared = {k for k, v in name_owners.items() if len(v) > 1}
    owner_of, by_key, manual = _alias_lookup(aliases, shared)
    known = {p.person_id for p in persons}

    member_out: dict[str, tuple[str, int | None]] = {}
    strong: dict[int, list[tuple[str, MemberRow]]] = defaultdict(list)  # rules 1 and 2
    weak: dict[int, list[tuple[str, MemberRow]]] = defaultdict(list)  # rule 3
    ambiguous_people: set[int] = set()
    counts: Counter[str] = Counter()
    for m in members:
        key = m.pa_key
        admin = manual.get(key, set()) & known
        if len(admin) == 1:
            pid = next(iter(admin))
            member_out[key] = ("alias", pid)
            strong[pid].append(("alias", m))
            continue
        hr = pa_owners.get(key, set())
        if len(hr) == 1:
            pid = next(iter(hr))
            member_out[key] = ("pa_name", pid)
            strong[pid].append(("pa_name", m))
            continue
        if len(hr) > 1:
            member_out[key] = ("ambiguous", None)
            ambiguous_people |= hr
            counts["spellings_ambiguous"] += 1
            continue
        pid = owner_of.get(key)
        if key in shared or (key in owner_of and pid is None):
            # a name two people share is never resolved to one of them
            member_out[key] = ("ambiguous", None)
            ambiguous_people |= name_owners.get(key, set()) | (by_key.get(key, set()) & known)
            counts["spellings_ambiguous"] += 1
            continue
        if pid is not None and pid in known:
            member_out[key] = ("alias", pid)
            weak[pid].append(("alias", m))
            continue
        member_out[key] = ("none", None)
        if m.pod_state == "ok":
            counts["spellings_unmatched"] += 1

    people: dict[int, tuple[str | None, str]] = {}
    for p in persons:
        found = strong.get(p.person_id) or weak.get(p.person_id) or []
        if not found:
            people[p.person_id] = (None, "ambiguous" if p.person_id in ambiguous_people else "no_row")
            continue
        states = [m.pod_state for _, m in found]
        labels = {m.pod for _, m in found if m.pod_state == "ok" and m.pod is not None}
        if "conflict" in states or len({pod_key(lb) for lb in labels}) > 1:
            people[p.person_id] = (None, "conflict")
        elif not labels:
            people[p.person_id] = (None, "empty_pod")
        else:
            how = "pa_name" if any(rule == "pa_name" for rule, _ in found) else "alias"
            people[p.person_id] = (min(labels), how)

    for p in persons:
        if not p.is_active:
            continue
        state = people[p.person_id][1]
        name = {"pa_name": "active_by_pa_name", "alias": "active_by_alias", "no_row": "active_no_row",
                "empty_pod": "active_empty_pod", "conflict": "active_conflict",
                "ambiguous": "active_ambiguous"}[state]  # fmt: skip
        counts[name] += 1
    for name in COUNT_NAMES:
        counts[name] += 0
    return MatchResult(people=people, members=member_out, counts=counts)


def _when(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    if at.tzinfo is None:
        return None
    local = at.astimezone(IST)
    return f"{local.day} {local.strftime('%b %H:%M')}"


def _n(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def check_line(configured: bool, detail: dict[str, Any] | None) -> str:
    """The `--check` line, from sync_state facts / pod_mapping: counts and codes only,
    never a name or a label. Times in IST."""
    if not configured:
        return "pod mapping: not configured"
    if not detail:
        return "pod mapping: configured, not read yet"
    status = detail.get("status") if detail.get("status") in ("ok", "held", "error", "off") else "unknown"
    good = _when(detail.get("last_good_at"))
    head = f"pod mapping: configured, last ok {good}" if good else "pod mapping: configured, never read ok"
    counts = f" ({_n(detail.get('spellings'))} names, {_n(detail.get('labels'))} pods)"
    reason = detail.get("reason")
    why = f" ({reason})" if isinstance(reason, str) and reason and status != "ok" else ""
    source = detail.get("team_source") if detail.get("team_source") in ("hr", "pod") else "unknown"
    return f"{head}{counts}, status {status}{why}; teams from {source}"
