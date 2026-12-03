"""The approved taxonomy (private file `taxonomy.json`) and the summary check word list
(`summary_terms.json`)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hub_worker.private_content import SUMMARY_TERMS, TAXONOMY, PrivateContentError, PrivateDir, require_keys

DIMENSIONS = ("pain_points", "motivations", "objections", "skill_gaps", "target_outcomes", "advisor_factors")
# Advisor-side factors (prompt v6.2, owner decision of 3 December 2026): what the ADVISOR said or
# failed to do on a call that made enrolling less likely. Its codes carry their own prefix, so an
# advisor factor can never be read as something the lead said.
ADVISOR_FACTORS = "advisor_factors"
ADVISOR_PREFIX = "ADV_"


@dataclass(frozen=True)
class Category:
    id: str
    name: str
    definition: str
    includes: str
    excludes: str


@dataclass(frozen=True)
class Dimension:
    key: str
    label: str
    definition: str
    categories: tuple[Category, ...]

    @property
    def codes(self) -> frozenset[str]:
        return frozenset(c.id for c in self.categories)


@dataclass(frozen=True)
class Taxonomy:
    version: str
    dimensions: Mapping[str, Dimension]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Taxonomy:
        require_keys(TAXONOMY, data, ("version", "dimensions"))
        dims: dict[str, Dimension] = {}
        seen: set[str] = set()
        for key in DIMENSIONS:
            d = data["dimensions"].get(key)
            if not isinstance(d, dict):
                if key == ADVISOR_FACTORS:
                    # a taxonomy written before prompt v6.2: refuse to start rather than half-work
                    raise PrivateContentError(
                        f"{TAXONOMY}: dimension {key} is missing. Prompt v6.2 asks the model for the "
                        f"advisor-side factors of each call and why a lead has not enrolled; add the "
                        f"approved {key} categories (codes starting {ADVISOR_PREFIX}) to the taxonomy "
                        f"before starting the worker"
                    )
                raise PrivateContentError(f"{TAXONOMY}: dimension {key} is missing")
            cats = []
            for c in d.get("categories", []):
                try:
                    cat = Category(c["id"], c["name"], c["definition"], c["includes"], c["excludes"])
                except KeyError as e:
                    raise PrivateContentError(f"{TAXONOMY}: a {key} category lacks {e}") from e
                if cat.id in seen or cat.id == "none":
                    raise PrivateContentError(f"{TAXONOMY}: category id {cat.id} is repeated or reserved")
                if (key == ADVISOR_FACTORS) != cat.id.startswith(ADVISOR_PREFIX):
                    raise PrivateContentError(
                        f"{TAXONOMY}: category id {cat.id}: only {ADVISOR_FACTORS} codes "
                        f"start {ADVISOR_PREFIX}"
                    )
                seen.add(cat.id)
                cats.append(cat)
            if not cats:
                raise PrivateContentError(f"{TAXONOMY}: dimension {key} has no categories")
            dims[key] = Dimension(key, d.get("label", key), d.get("definition", ""), tuple(cats))
        return cls(str(data["version"]), dims)

    @classmethod
    def load(cls, private_dir: Path) -> Taxonomy:
        return cls.from_dict(PrivateDir(private_dir).json(TAXONOMY))

    def codes(self, dimension: str) -> frozenset[str]:
        return self.dimensions[dimension].codes

    def render(self) -> str:
        """The category list for the prompt, in the approved tagging-brief wording."""
        blocks = []
        for d in self.dimensions.values():
            lines = [f"{d.key} ({d.label}: {d.definition})"]
            lines += [
                f"- {c.id} — {c.name}: {c.definition} INCLUDES: {c.includes} EXCLUDES: {c.excludes}"
                for c in d.categories
            ]
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)


@dataclass(frozen=True)
class SummaryTerms:
    """Words a one-line summary may only use when the call itself contains them."""

    program_names: tuple[str, ...]

    @classmethod
    def load(cls, private_dir: Path) -> SummaryTerms:
        data = PrivateDir(private_dir).json(SUMMARY_TERMS)
        require_keys(SUMMARY_TERMS, data, ("program_names",))
        names = data["program_names"]
        if not all(isinstance(n, str) and n.strip() for n in names):
            raise PrivateContentError(f"{SUMMARY_TERMS}: program_names must be non-empty strings")
        return cls(tuple(n.strip() for n in names))
