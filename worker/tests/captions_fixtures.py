"""Invented meeting captions for the caption tests: WebVTT texts built from obviously fictional names,
a roster of invented staff, and the people of an invented call. No real name, device string or
caption file is copied here."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from hub_worker.captions.convert import stamp
from hub_worker.captions.roles import CallPeople, Person, Roster

ADVISOR_ID = 101
OWNER_ID = 102
MANAGER_ID = 103

# the invented staff: the call's advisor, the lead's owner, a manager
STAFF = (
    Person(ADVISOR_ID, "zorvan.quillet@example.org", ("Zorvan Quillet", "Zorvan Q")),
    Person(OWNER_ID, "advi.sorname@example.org", ("Advi Sorname",)),
    Person(MANAGER_ID, "brexa.tumwold@example.org", ("Brexa Tumwold",)),
)
ADVISOR = "Zorvan Quillet"
LEAD = "Mira Testlead"


def roster(*extra: Person) -> Roster:
    return Roster([*STAFF, *extra])


def people(advisor: int | None = ADVISOR_ID, owner: int | None = OWNER_ID) -> CallPeople:
    return CallPeople(advisor, owner)


@dataclass(frozen=True)
class Cue:
    start: float
    label: str | None
    text: str
    end: float | None = None
    ident: str | None = None


def cue_time(seconds: float, *, short: bool = False) -> str:
    if short:
        m, s = divmod(seconds, 60)
        return f"{int(m):02d}:{s:06.3f}"
    return "0" + stamp(seconds) if seconds < 36_000 else stamp(seconds)


def vtt(
    cues: Sequence[Cue],
    *,
    header: bool = True,
    bom: bool = False,
    crlf: bool = False,
    ids: bool = True,
    voice_tags: bool = False,
) -> str:
    """A WebVTT text of `cues` (labels as `Name: text`, or `<v Name>` tags)."""
    lines: list[str] = []
    if header:
        lines += ["WEBVTT", ""]
    for i, c in enumerate(cues, start=1):
        if c.ident is not None:
            lines.append(c.ident)
        elif ids:
            lines.append(str(i))
        end = c.end if c.end is not None else c.start + 3
        lines.append(f"{cue_time(c.start)} --> {cue_time(end)}")
        if c.label is None:
            lines.append(c.text)
        elif voice_tags:
            lines.append(f"<v {c.label}>{c.text}</v>")
        else:
            lines.append(f"{c.label}: {c.text}")
        lines.append("")
    text = "\n".join(lines)
    if crlf:
        text = text.replace("\n", "\r\n")
    return ("﻿" if bom else "") + text


def conversation(advisor: str = ADVISOR, lead: str = LEAD, *, turns: int = 6, gap: float = 5.0) -> list[Cue]:
    """An invented sales conversation: the advisor and the lead in turn, each naming the other."""
    a_first, l_first = advisor.split()[0], lead.split()[0]
    lines = [
        (advisor, f"Hello, this is {a_first} from the admissions desk. Am I speaking with {l_first}?"),
        (lead, f"Yes, this is {l_first}. Hi {a_first}, I was laid off last month and want to switch roles."),
        (advisor, "I see. What kind of role are you aiming for after the program?"),
        (lead, "Something in data engineering. The fee worries me, to be honest."),
        (advisor, f"That is fair, {l_first}. We have instalment options for that."),
        (lead, f"Thanks {a_first}. Let me speak to my family and get back to you."),
    ]
    out = []
    for i in range(turns):
        label, text = lines[i % len(lines)]
        out.append(Cue(i * gap, label, text))
    return out
