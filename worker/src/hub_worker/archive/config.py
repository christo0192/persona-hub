"""Where the archive is: the `archive` object of the private sources file.

    "archive": {
      "table":  "project.dataset.table",   the snapshot table
      "erased": "project.dataset.table",   the erased lead ids
      "latest": "project.dataset.table"    optional: the latest-snapshot view
    }                                       (default: the table's name followed by _latest)

All three in one dataset, all different. Without the object (or without the file) the archive is
not configured. Invented names in `worker/private.example/sources.json`; the real ones are only
in the private file and are never printed.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hub_worker.private_content import PrivateContentError, PrivateDir
from hub_worker.sources.settings import _TABLE_RE

SOURCES_FILE = "sources.json"
KEYS = ("table", "erased", "latest")


def _err(msg: str) -> PrivateContentError:
    return PrivateContentError(f"{SOURCES_FILE}: {msg}")


@dataclass(frozen=True)
class ArchiveConfig:
    table: str
    erased: str
    latest: str

    @property
    def dataset(self) -> str:
        """`project.dataset` of the three."""
        return self.table.rsplit(".", 1)[0]

    @classmethod
    def from_dict(cls, data: Any) -> ArchiveConfig:
        if not isinstance(data, dict):
            raise _err("archive must be an object with table and erased")
        given = {k: v for k, v in data.items() if not str(k).startswith("_")}
        if set(given) - set(KEYS) or not {"table", "erased"} <= set(given):
            raise _err("archive must name table and erased (and optionally latest), nothing else")
        if "latest" not in given and isinstance(given["table"], str):
            given["latest"] = given["table"] + "_latest"
        for key in KEYS:
            name = given[key]
            if not isinstance(name, str) or not _TABLE_RE.fullmatch(name):
                raise _err(f"archive.{key} must be project.dataset.table (letters, digits, - and _)")
        if len({given[k].rsplit(".", 1)[0] for k in KEYS}) != 1:
            raise _err("archive.table, archive.erased and archive.latest must be in one dataset")
        if len({given[k] for k in KEYS}) != len(KEYS):
            raise _err("archive.table, archive.erased and archive.latest must be different")
        return cls(given["table"], given["erased"], given["latest"])


def load_archive_config(private_dir: Path) -> ArchiveConfig | None:
    """The archive's names, or None when `sources.json` is missing or has no `archive` object. A
    present but wrong `archive` raises."""
    if not (private_dir / SOURCES_FILE).is_file():
        return None
    data = PrivateDir(private_dir).json(SOURCES_FILE)
    if data.get("archive") is None:
        return None
    return ArchiveConfig.from_dict(data["archive"])
