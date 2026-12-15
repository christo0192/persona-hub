"""Who is the advisor and who is the lead in a caption text: matching display labels to people.

Known per call: the call's advisor (`call.pa_person_id`) and the lead's owner; the roster is every
person (name, PA name, email) and every owner alias. A person's tokens are those of the name, the
PA name, each alias and the email's local part.

Normalising a label or a name: NFKC, then NFKD without combining marks, casefold, everything that
is not a letter to a space, split; honorifics and the private keep words dropped. Before that a
label is reduced: a bracketed part ("(Company)", "(2)") and a possessive "'s" (also with a broken
or curly apostrophe) are dropped, and so are device and generic words ("iPhone", "Guest",
"Speaker"). A label left with no token is anonymous; one whose tokens are all in another script is
`other`; anything else is named.

Matching a label to a person: every label token is one of the person's tokens, or a single letter
that starts one; and at least one full token of 3+ letters matched. A match on two or more full
tokens, on the exact email or on an exact alias of two or more words is strong; any other is
weak (a first name alone, a first name with initials).

Deciding (`decide`), per speaker (labels that normalise alike are one speaker):
  A = speakers matching the call's advisor. When none does: the one speaker that strongly matches
      the lead's owner or any other roster person, if exactly one does (a colleague took the call).
  |A| = 0 -> captions_advisor_not_found      |A| > 1 -> captions_advisor_ambiguous
  one speaker in all -> captions_single_speaker
  S = the other speakers strongly matching anyone on the roster (more staff); U = the rest
  |U| = 0 -> captions_lead_not_found         |U| > 1 -> captions_lead_ambiguous
  a weak advisor match needs the lead to be a named label (not anonymous, not another script)
  that matches nobody on the roster, else captions_advisor_weak (the two may share a first name
  and the advisor may have joined from an unnamed device: the roles could be swapped).
  A -> Sales Rep - 1; S -> Sales Rep - 2, 3 ... in order of first speech; U -> Prospect - 1.

The advisor must be identified positively, by name; the lead is the one speaker left. Anything
uncertain is refused, never guessed. Nothing here is logged; labels and names stay in memory.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

HONORIFICS = frozenset(("mr", "mrs", "ms", "miss", "dr", "sir", "madam", "maam", "ji", "prof", "shri", "smt"))
# words of a label that name a device or a role, never a person (dropped before matching and never
# scrubbed as a name)
DEVICE_WORDS = frozenset(
    (
        "iphone", "ipad", "ipod", "android", "galaxy", "samsung", "phone", "mobile", "pixel", "oneplus",
        "redmi", "xiaomi", "vivo", "oppo", "realme", "motorola", "moto", "nokia", "huawei", "honor",
        "poco", "tablet", "tab", "laptop", "macbook", "mac", "pc", "desktop", "computer", "windows",
        "linux", "chrome", "web", "browser", "device", "cell", "smartphone",
    )
)  # fmt: skip
GENERIC_WORDS = frozenset(
    (
        "guest", "host", "cohost", "user", "speaker", "unknown", "room", "meeting", "zoom", "teams",
        "admin", "participant", "attendee", "caller", "audio", "video", "call", "dial", "dialin",
        "telephone", "external", "anonymous", "organizer", "organiser", "presenter", "me", "my",
        "the", "of", "and", "prospect", "sales", "rep", "name", "pa", "team", "support", "office",
        "conference", "interviewer", "candidate", "student", "recorder", "notetaker", "bot",
    )
)  # fmt: skip
_EMAIL = re.compile(r"^\s*([^@\s]+)@([^@\s]+\.[^@\s]+)\s*$")
_BRACKETS = re.compile(r"\([^)]*\)?|\[[^\]]*\]?|\{[^}]*\}?")
_POSSESSIVE = re.compile(r"(?<=[^\W\d_])(?:['’‘`´ʼ]|�)+s(?![^\W\d_])")
_NON_LETTER = re.compile(r"[^\w]|[\d_]")
_LATIN = re.compile(r"^[a-z]+$")

REFUSE_ADVISOR_NOT_FOUND = "captions_advisor_not_found"
REFUSE_ADVISOR_AMBIGUOUS = "captions_advisor_ambiguous"
REFUSE_ADVISOR_WEAK = "captions_advisor_weak"
REFUSE_SINGLE_SPEAKER = "captions_single_speaker"
REFUSE_LEAD_NOT_FOUND = "captions_lead_not_found"
REFUSE_LEAD_AMBIGUOUS = "captions_lead_ambiguous"

ADVISOR = "Sales Rep - 1"
LEAD = "Prospect - 1"


def fold(text: str) -> str:
    """NFKC, then NFKD without combining marks, casefolded."""
    s = unicodedata.normalize("NFKC", str(text))
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    return s.casefold()


def tokens(text: str, keep: frozenset[str] = frozenset()) -> list[str]:
    """The letter tokens of a name or label, honorifics and keep words dropped."""
    return [t for t in _NON_LETTER.sub(" ", fold(text)).split() if t not in HONORIFICS and t not in keep]


def reduce_label(label: str) -> str:
    """A label without a bracketed part and a possessive "'s" (module text)."""
    s = unicodedata.normalize("NFKC", str(label))
    s = _BRACKETS.sub(" ", s)
    return _POSSESSIVE.sub("", s)


@dataclass(frozen=True)
class LabelInfo:
    """A display label as matching sees it. Holds name tokens: memory only, never logged."""

    tokens: tuple[str, ...]
    email: str | None
    kind: str  # named | other | anonymous

    @property
    def key(self) -> tuple[str, ...]:
        return ("@" + self.email,) if self.email else tuple(sorted(self.tokens))


def label_info(label: str, keep: frozenset[str] = frozenset()) -> LabelInfo:
    m = _EMAIL.match(unicodedata.normalize("NFKC", str(label)))
    if m is not None:
        email = m.group(0).strip().lower()
        toks = tuple(t for t in tokens(m.group(1), keep) if t not in DEVICE_WORDS | GENERIC_WORDS)
        return LabelInfo(toks, email, "named" if toks else "anonymous")
    toks = tuple(t for t in tokens(reduce_label(label), keep) if t not in DEVICE_WORDS | GENERIC_WORDS)
    if not toks:
        return LabelInfo((), None, "anonymous")
    if not any(_LATIN.match(t) for t in toks):
        return LabelInfo(toks, None, "other")
    return LabelInfo(toks, None, "named")


@dataclass(frozen=True)
class Person:
    """One roster row: the person, the email, and every name of theirs (name, PA name, aliases)."""

    person_id: int
    email: str | None
    names: tuple[str, ...]


@dataclass(frozen=True)
class CallPeople:
    """What the database knows of one call: its advisor and the lead's owner (person ids)."""

    advisor_id: int | None
    owner_id: int | None


@dataclass
class _Forms:
    email: str | None
    tokens: set[str] = field(default_factory=set)
    aliases: set[tuple[str, ...]] = field(default_factory=set)


class Roster:
    """Every person's tokens, built once per roster read."""

    def __init__(self, people: Iterable[Person], keep: frozenset[str] = frozenset()) -> None:
        self._people: dict[int, _Forms] = {}
        for p in people:
            f = self._people.setdefault(p.person_id, _Forms((p.email or "").strip().lower() or None))
            for name in p.names:
                if not name:
                    continue
                toks = [t for t in tokens(name, keep) if len(t) >= 2]
                f.tokens.update(toks)
                if len(toks) >= 2:
                    f.aliases.add(tuple(toks))
            if f.email:
                local = f.email.split("@", 1)[0]
                f.tokens.update(t for t in tokens(re.sub(r"[._\-\d]+", " ", local), keep) if len(t) >= 2)

    def __len__(self) -> int:
        return len(self._people)

    def ids(self) -> list[int]:
        return list(self._people)

    def match(self, label: LabelInfo, person_id: int | None) -> str | None:
        """`strong`, `weak` or None (module text)."""
        if person_id is None:
            return None
        p = self._people.get(person_id)
        if p is None:
            return None
        if label.email is not None and p.email is not None and label.email == p.email:
            return "strong"
        if not label.tokens or label.kind == "other":
            return None
        full: set[str] = set()
        for t in label.tokens:
            if t in p.tokens:
                full.add(t)
            elif len(t) == 1 and any(pt.startswith(t) for pt in p.tokens):
                continue
            else:
                return None
        if not any(len(t) >= 3 for t in full):
            return None
        if len(full) >= 2 or label.tokens in p.aliases:
            return "strong"
        return "weak"

    def strong_any(self, label: LabelInfo) -> bool:
        return any(self.match(label, pid) == "strong" for pid in self._people)

    def any_match(self, label: LabelInfo) -> bool:
        return any(self.match(label, pid) is not None for pid in self._people)


@dataclass(frozen=True)
class RoleDecision:
    """The roles of a call's labels, or the refusal code. `roles` maps each display label to its
    role label (memory only); counts and codes are the only things to log."""

    refused: str | None
    roles: dict[str, str] = field(default_factory=dict, repr=False)
    speakers: int = 0
    owner_fallback: bool = False
    weak_advisor: bool = False


def decide(
    labels: Sequence[str], people: CallPeople, roster: Roster, keep: frozenset[str] = frozenset()
) -> RoleDecision:
    """The roles of `labels` (the distinct display labels, in order of first speech): module text."""
    groups: dict[tuple[str, ...], list[str]] = {}
    infos: dict[tuple[str, ...], LabelInfo] = {}
    for label in labels:
        info = label_info(label, keep)
        key = info.key if info.kind != "anonymous" else ("~" + " ".join(fold(label).split()),)
        groups.setdefault(key, []).append(label)
        infos.setdefault(key, info)
    speakers = list(groups)
    n = len(speakers)

    def refuse(code: str, **kw: bool) -> RoleDecision:
        return RoleDecision(code, speakers=n, **kw)

    strength = {k: roster.match(infos[k], people.advisor_id) for k in speakers}
    advisor = [k for k in speakers if strength[k] is not None]
    fallback = False
    if not advisor:
        advisor = [k for k in speakers if roster.strong_any(infos[k])]
        if len(advisor) != 1:
            return refuse(REFUSE_ADVISOR_NOT_FOUND)
        strength[advisor[0]] = "strong"
        fallback = True
    if len(advisor) > 1:
        return refuse(REFUSE_ADVISOR_AMBIGUOUS)
    a = advisor[0]
    weak = strength[a] == "weak"
    if n == 1:
        return refuse(REFUSE_SINGLE_SPEAKER, owner_fallback=fallback, weak_advisor=weak)
    staff = [k for k in speakers if k != a and roster.strong_any(infos[k])]
    rest = [k for k in speakers if k != a and k not in staff]
    if not rest:
        return refuse(REFUSE_LEAD_NOT_FOUND, owner_fallback=fallback, weak_advisor=weak)
    if len(rest) > 1:
        return refuse(REFUSE_LEAD_AMBIGUOUS, owner_fallback=fallback, weak_advisor=weak)
    lead = rest[0]
    if weak and (infos[lead].kind != "named" or roster.any_match(infos[lead])):
        return refuse(REFUSE_ADVISOR_WEAK, owner_fallback=fallback, weak_advisor=weak)
    roles: dict[str, str] = {}
    for label in groups[a]:
        roles[label] = ADVISOR
    for i, k in enumerate(staff, start=2):
        for label in groups[k]:
            roles[label] = f"Sales Rep - {i}"
    for label in groups[lead]:
        roles[label] = LEAD
    return RoleDecision(None, roles, n, fallback, weak)
