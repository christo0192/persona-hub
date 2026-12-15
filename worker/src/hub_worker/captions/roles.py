"""Who is the advisor and who is the lead in a caption text: matching display labels to people.

Known per call: the call's advisor (`call.pa_person_id`) and the lead's owner; the roster is every
person (name, PA name, email, whether active) and every owner alias. A person's tokens are those of
the name, the PA name, each alias and the email's local part.

Every label and name is first cleaned (`clean`): NFKC (full-width letters become normal ones) and
every format character (zero-width spaces and joiners, soft hyphens, direction marks) removed.
Normalising: NFKD without combining marks, casefold, everything that is not a letter to a space,
split; honorifics and the private keep words dropped. Before that a label is reduced: a bracketed
part ("(Company)", "(2)") and a possessive "'s" (also with a broken or curly apostrophe) are
dropped; a word joined in camel case or to digits ("MiraTestlead", "mira92") is split.

Kinds of label (`label_info`):
- anonymous: nothing of a person is left once device, brand, room and generic words are dropped
  ("iPhone", "Galaxy S23", "Dell Latitude", "Conference Room B", "Guest", "Speaker 2"), or no word
  of 3+ letters is left. A label with a word mixing letters and digits, or a group of digits
  outside brackets ("LAPTOP-7QK2PLM", "Redmi Note 12"), is a device unless at least two words of
  letters only remain that are not device, brand or room words;
- other: what is left is in another script;
- named: anything else.

Matching a label to a person: every label token is one of the person's tokens, or a single letter
that starts one; and at least one full token of 3+ letters matched. A match on two or more full
tokens, on the exact email or on an exact alias of two or more words is strong; any other is
weak (a first name alone, a first name with initials).

Deciding (`decide`), per speaker (labels that normalise alike are one speaker):
  A = speakers matching the call's advisor. When none does: the one speaker that strongly matches
      the lead's owner, if active. Nobody else may stand in: a lead who shares a full name with
      any other staff member would be taken for the advisor.
  |A| = 0 -> captions_advisor_not_found      |A| > 1 -> captions_advisor_ambiguous
  one speaker in all -> captions_single_speaker
  S = the other speakers strongly matching anyone on the roster (more staff); U = the rest
  |U| = 0 -> captions_lead_not_found         |U| > 1 -> captions_lead_ambiguous
  The lead U is "clear" when it is a named label (not anonymous, not another script) that matches
  nobody on the roster, strongly or weakly; "very clear" when it is clear, has two name words of
  3+ letters, and none of them shares a 3+ letter prefix with a word of the advisor's or the
  owner's names (a nickname or a shortened name is never taken for the lead). Then:
  - the advisor matched strongly, no more staff: accepted (U may be a device, another script or one
    name), unless U matches the advisor himself (captions_advisor_ambiguous);
  - the advisor matched strongly, with more staff: the only one allowed is the lead's active owner,
    and U must be clear, else captions_lead_ambiguous (a lead who shares a full name with any other
    staff member, beside a relative or a second device of the advisor's, would be taken for staff);
  - a weak advisor match, or the owner standing in: U must be very clear and there may be no more
    staff, else captions_advisor_weak (the advisor may have joined from a device, under a nickname
    or in another script: the roles could be swapped).
  A -> Sales Rep - 1; S -> Sales Rep - 2, 3 ... in order of first speech; U -> Prospect - 1.

The advisor must be identified positively, by name; the lead is the one speaker left. Anything
uncertain is refused, never guessed. Nothing here is logged; labels and names stay in memory.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

HONORIFICS = frozenset(("mr", "mrs", "ms", "miss", "dr", "sir", "madam", "maam", "ji", "prof", "shri", "smt"))
# words of a label that name a device, a brand or a model, never a person (dropped before matching;
# scrubbed from the speech only when they come from a label that counts as a person)
DEVICE_WORDS = frozenset(
    (
        "iphone", "ipad", "ipod", "android", "galaxy", "samsung", "phone", "mobile", "pixel", "oneplus",
        "redmi", "xiaomi", "vivo", "oppo", "realme", "motorola", "moto", "nokia", "huawei", "honor",
        "poco", "tablet", "tab", "laptop", "macbook", "mac", "pc", "desktop", "computer", "windows",
        "linux", "chrome", "web", "browser", "device", "cell", "smartphone", "apple", "google", "dell",
        "lenovo", "hp", "asus", "acer", "msi", "microsoft", "surface", "thinkpad", "thinkbook", "ideapad",
        "yoga", "latitude", "inspiron", "vostro", "xps", "pavilion", "elitebook", "probook", "envy",
        "omen", "vivobook", "zenbook", "rog", "aspire", "swift", "chromebook", "notebook", "imac",
        "note", "pro", "max", "plus", "ultra", "mini", "lite", "air", "edge", "fold", "flip", "nord",
        "iqoo", "tecno", "infinix", "lava", "micromax", "itel", "sony", "xperia", "lg", "workstation",
        "server", "vm", "macmini",
    )
)  # fmt: skip
ROOM_WORDS = frozenset(
    (
        "conference", "room", "desk", "board", "boardroom", "cabin", "lobby", "office", "hall", "floor",
        "training", "admissions", "reception", "studio", "lab", "pod", "huddle", "wing", "block",
    )
)  # fmt: skip
GENERIC_WORDS = frozenset(
    (
        "guest", "host", "cohost", "user", "speaker", "unknown", "meeting", "zoom", "teams",
        "admin", "participant", "attendee", "caller", "audio", "video", "call", "dial", "dialin",
        "telephone", "external", "anonymous", "organizer", "organiser", "presenter", "me", "my",
        "the", "of", "and", "prospect", "sales", "rep", "name", "pa", "team", "support",
        "interviewer", "candidate", "student", "recorder", "notetaker", "bot",
    )
)  # fmt: skip
NOT_PERSON = DEVICE_WORDS | ROOM_WORDS | GENERIC_WORDS
_EMAIL = re.compile(r"^\s*([^@\s]{1,100})@([^@\s]{1,100}\.[^@\s]{1,50})\s*$")
_BRACKETS = re.compile(r"\([^()]{0,200}\)?|\[[^\[\]]{0,200}\]?|\{[^{}]{0,200}\}?")
_POSSESSIVE = re.compile(r"(?<=[^\W\d_])(?:['’‘`´ʼ]|�){1,3}s(?![^\W\d_])")
BRACKETS = _BRACKETS
_NON_LETTER = re.compile(r"[^\w]|[\d_]")
_PIECES = re.compile(r"[^\W_]+")
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[^\W\d_])(?=\d)|(?<=\d)(?=[^\W\d_])")
_LATIN = re.compile(r"^[a-z]+$")
LABEL_MAX = 200  # a longer label is cut (labels are short; a long one is not a person's name)

REFUSE_ADVISOR_NOT_FOUND = "captions_advisor_not_found"
REFUSE_ADVISOR_AMBIGUOUS = "captions_advisor_ambiguous"
REFUSE_ADVISOR_WEAK = "captions_advisor_weak"
REFUSE_SINGLE_SPEAKER = "captions_single_speaker"
REFUSE_LEAD_NOT_FOUND = "captions_lead_not_found"
REFUSE_LEAD_AMBIGUOUS = "captions_lead_ambiguous"

ADVISOR = "Sales Rep - 1"
LEAD = "Prospect - 1"


def clean(text: str) -> str:
    """NFKC, and every format character (category Cf: zero-width, soft hyphen, bidi) removed. Labels
    and speech are cleaned alike before any matching or scrubbing."""
    s = unicodedata.normalize("NFKC", str(text))
    if s.isascii():
        return s
    return "".join(c for c in s if unicodedata.category(c) != "Cf")


def fold(text: str) -> str:
    """Cleaned, then NFKD without combining marks, casefolded."""
    s = clean(text)
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    return s.casefold()


def split_joined(word: str) -> list[str]:
    """A word joined in camel case or to digits, in its parts ("MiraTestlead" -> Mira, Testlead)."""
    return [p for p in _CAMEL.split(word) if p]


def tokens(text: str, keep: frozenset[str] = frozenset()) -> list[str]:
    """The letter tokens of a name or label, honorifics and keep words dropped."""
    return [t for t in _NON_LETTER.sub(" ", fold(text)).split() if t not in HONORIFICS and t not in keep]


def reduce_label(label: str) -> str:
    """A label cleaned, without a bracketed part and a possessive "'s" (module text)."""
    s = clean(label)[:LABEL_MAX]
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

    @property
    def person(self) -> bool:
        """The label counts as a person (named, or a name in another script)."""
        return self.kind != "anonymous"


def _words(piece: str, keep: frozenset[str]) -> list[str]:
    """The tokens of one piece of a label: the piece whole when it is a device, brand or room
    word; else its camel-case and digit parts."""
    whole = tokens(piece, keep)
    if len(whole) == 1 and whole[0] in NOT_PERSON:
        return whole
    return [t for part in split_joined(piece) for t in tokens(part, keep)]


def label_info(label: str, keep: frozenset[str] = frozenset()) -> LabelInfo:
    s = clean(label)[:LABEL_MAX]
    m = _EMAIL.match(s)
    if m is not None:
        email = m.group(0).strip().lower()
        toks = tuple(
            t for t in tokens(re.sub(r"[._\-\d]+", " ", m.group(1)), keep) if t not in NOT_PERSON
        )
        named = any(len(t) >= 3 for t in toks)
        return LabelInfo(toks if named else (), email, "named" if named else "anonymous")
    pieces = _PIECES.findall(reduce_label(s))
    device_like = any(p.isdigit() or (any(c.isdigit() for c in p) and any(c.isalpha() for c in p))
                      for p in pieces)  # fmt: skip
    toks = tuple(t for p in pieces for t in _words(p, keep) if t not in NOT_PERSON)
    if device_like:
        pure = [t for p in pieces if p.isalpha() for t in _words(p, keep) if t not in NOT_PERSON]
        if len(pure) < 2:
            return LabelInfo((), None, "anonymous")
    latin = [t for t in toks if _LATIN.match(t)]
    if latin:
        if not any(len(t) >= 3 for t in latin):
            return LabelInfo((), None, "anonymous")
        return LabelInfo(toks, None, "named")
    if any(len(t) >= 2 for t in toks):
        return LabelInfo(toks, None, "other")
    return LabelInfo((), None, "anonymous")


@dataclass(frozen=True)
class Person:
    """One roster row: the person, the email, every name of theirs (name, PA name, aliases) and
    whether active."""

    person_id: int
    email: str | None
    names: tuple[str, ...]
    active: bool = True


@dataclass(frozen=True)
class CallPeople:
    """What the database knows of one call: its advisor and the lead's owner (person ids)."""

    advisor_id: int | None
    owner_id: int | None


@dataclass
class _Forms:
    email: str | None
    active: bool = True
    tokens: set[str] = field(default_factory=set)
    aliases: set[tuple[str, ...]] = field(default_factory=set)


class Roster:
    """Every person's tokens, built once per roster read."""

    def __init__(self, people: Iterable[Person], keep: frozenset[str] = frozenset()) -> None:
        self._people: dict[int, _Forms] = {}
        for p in people:
            f = self._people.setdefault(
                p.person_id, _Forms((p.email or "").strip().lower() or None, p.active)
            )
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

    def tokens_of(self, person_id: int | None) -> set[str]:
        f = self._people.get(person_id) if person_id is not None else None
        return set(f.tokens) if f is not None else set()

    def stand_in(self, owner_id: int | None) -> list[int]:
        """Who may have taken a call in its advisor's place: the lead's owner, if active."""
        return [pid for pid, f in self._people.items() if pid == owner_id and f.active]

    def match(self, label: LabelInfo, person_id: int | None) -> str | None:
        """`strong`, `weak` or None (module text)."""
        if person_id is None:
            return None
        p = self._people.get(person_id)
        if p is None:
            return None
        if label.email is not None and p.email is not None and label.email == p.email:
            return "strong"
        if not label.tokens or label.kind != "named":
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

    def strong_any(self, label: LabelInfo, among: Iterable[int] | None = None) -> bool:
        return any(self.match(label, pid) == "strong" for pid in (self._people if among is None else among))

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
    staff: int = 0  # speakers taken for more staff (Sales Rep - 2 ...)


def decide(
    labels: Sequence[str], people: CallPeople, roster: Roster, keep: frozenset[str] = frozenset()
) -> RoleDecision:
    """The roles of `labels` (the distinct display labels, in order of first speech): module text."""
    groups: dict[tuple[str, ...], list[str]] = {}
    infos: dict[tuple[str, ...], LabelInfo] = {}
    for label in labels:
        info = label_info(label, keep)
        key = info.key if info.kind != "anonymous" else ("~" + " ".join(fold(label[:LABEL_MAX]).split()),)
        groups.setdefault(key, []).append(label)
        infos.setdefault(key, info)
    speakers = list(groups)
    n = len(speakers)

    def refuse(code: str, **kw: Any) -> RoleDecision:
        return RoleDecision(code, speakers=n, **kw)

    strength = {k: roster.match(infos[k], people.advisor_id) for k in speakers}
    advisor = [k for k in speakers if strength[k] is not None]
    fallback = False
    if not advisor:
        owner = roster.stand_in(people.owner_id)
        advisor = [k for k in speakers if roster.strong_any(infos[k], owner)]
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
    flags = {"owner_fallback": fallback, "weak_advisor": weak, "staff": len(staff)}
    if not rest:
        return refuse(REFUSE_LEAD_NOT_FOUND, **flags)
    if len(rest) > 1:
        return refuse(REFUSE_LEAD_AMBIGUOUS, **flags)
    lead = infos[rest[0]]
    # the lead is "clear" when it is a named label that is nobody on the roster; "very clear" when it
    # also has two name words, none sharing a 3+ letter prefix with the advisor's or the owner's names
    clear = lead.kind == "named" and not roster.any_match(lead)
    if weak or fallback:
        if staff or not (clear and _very_clear(lead, roster, people)):
            return refuse(REFUSE_ADVISOR_WEAK, **flags)
    elif staff:
        owner = roster.stand_in(people.owner_id)
        if not clear or not all(roster.strong_any(infos[k], owner) for k in staff):
            return refuse(REFUSE_LEAD_AMBIGUOUS, **flags)
    elif roster.match(lead, people.advisor_id) is not None:
        return refuse(REFUSE_ADVISOR_AMBIGUOUS, **flags)
    roles: dict[str, str] = {}
    for label in groups[a]:
        roles[label] = ADVISOR
    for i, k in enumerate(staff, start=2):
        for label in groups[k]:
            roles[label] = f"Sales Rep - {i}"
    for label in groups[rest[0]]:
        roles[label] = LEAD
    return RoleDecision(None, roles, n, fallback, weak, len(staff))


def _very_clear(lead: LabelInfo, roster: Roster, people: CallPeople) -> bool:
    """At least two name words of 3+ letters, none a prefix of (or prefixed by) a 3+ letter word of
    the advisor's or the owner's names: a nickname or a shortened staff name is never the lead."""
    words = [t for t in lead.tokens if len(t) >= 3]
    if len(words) < 2:
        return False
    names = roster.tokens_of(people.advisor_id) | roster.tokens_of(people.owner_id)
    anchors = [x for x in names if len(x) >= 3]
    return not any(w.startswith(x) or x.startswith(w) for w in words for x in anchors)
