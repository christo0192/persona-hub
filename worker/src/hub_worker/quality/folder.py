"""The run folder of one gate run: `<private>/gate/<run>/`, inside the private directory (gitignored),
so lead ids and masked call text stay on the machine that runs the gate.

    sample.json                    the sample: arms A, B and batch, strata, counts
    baseline.json                  the stored baseline of the sampled leads, codes only (no quotes)
    keys.json                      transcript keys found for the sampled calls
    arm_A/leads/<lead_id>.json     one file per lead read (masked text only), arm A
    arm_A/runs.jsonl               one line per run: stop reason, leads, calls, model runs, tokens
    arm_A/pause.json               a usage limit stopped the last run; no run starts before `until`
    arm_B/..., arm_batch/...       the same for arm B and the batches-against-single run
    report.md, report.json         the comparison
    sheets/*.csv                   hand-check sheets; sheets/scores.json their scores
    masking/sheet.csv, masking/calls/*.txt, masking/sample.json   the masking audit sample

Files are written whole and then moved into place, so a stopped run never leaves half a file.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

RUN_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
ARMS = ("A", "B", "batch")
SAMPLE_FORMAT = "quality_gate_sample/1"
LEAD_FORMAT = "quality_gate_lead/1"


class FolderError(ValueError):
    """The run name, the arm or a file of the run folder is wrong or missing."""


def _default(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, set | frozenset | tuple):
        return sorted(value) if isinstance(value, set | frozenset) else list(value)
    raise TypeError(f"not JSON serialisable: {type(value).__name__}")


def dumps(data: Any) -> str:
    return json.dumps(data, default=_default, ensure_ascii=False, indent=1, sort_keys=True) + "\n"


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def write_json(path: Path, data: Any) -> None:
    write_text(path, dumps(data))


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise FolderError(f"{path.name} not found in the run folder") from None
    except json.JSONDecodeError as e:
        raise FolderError(f"{path.name} is not valid JSON (line {e.lineno})") from None


def append_jsonl(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(data, default=_default, ensure_ascii=False, sort_keys=True) + "\n")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class RunFolder:
    def __init__(self, private_dir: Path, run: str) -> None:
        if not RUN_RE.fullmatch(run or ""):
            raise FolderError(
                "the run name must be 1 to 40 of a-z, 0-9, _ and -, starting with a letter or digit"
            )
        self.run = run
        self.root = Path(private_dir) / "gate" / run

    # ---- fixed files
    @property
    def sample_path(self) -> Path:
        return self.root / "sample.json"

    @property
    def baseline_path(self) -> Path:
        return self.root / "baseline.json"

    @property
    def keys_path(self) -> Path:
        return self.root / "keys.json"

    @property
    def report_md(self) -> Path:
        return self.root / "report.md"

    @property
    def report_json(self) -> Path:
        return self.root / "report.json"

    @property
    def sheets_dir(self) -> Path:
        return self.root / "sheets"

    @property
    def masking_dir(self) -> Path:
        return self.root / "masking"

    # ---- arms
    @staticmethod
    def check_arm(arm: str) -> str:
        if arm not in ARMS:
            raise FolderError(f"the arm must be one of {', '.join(ARMS)}")
        return arm

    def arm_dir(self, arm: str) -> Path:
        return self.root / f"arm_{self.check_arm(arm)}"

    def lead_path(self, arm: str, lead_id: str) -> Path:
        return self.arm_dir(arm) / "leads" / f"{lead_id}.json"

    def runs_path(self, arm: str) -> Path:
        return self.arm_dir(arm) / "runs.jsonl"

    def pause_path(self, arm: str) -> Path:
        return self.arm_dir(arm) / "pause.json"

    def done(self, arm: str) -> set[str]:
        """Lead ids with a finished result file in this arm."""
        leads = self.arm_dir(arm) / "leads"
        if not leads.is_dir():
            return set()
        return {p.stem for p in leads.glob("*.json")}

    def lead_results(self, arm: str) -> Iterator[dict[str, Any]]:
        leads = self.arm_dir(arm) / "leads"
        if not leads.is_dir():
            return
        for p in sorted(leads.glob("*.json")):
            yield read_json(p)

    # ---- the sample
    def sample(self) -> dict[str, Any]:
        data = read_json(self.sample_path)
        if not isinstance(data, dict) or data.get("format") != SAMPLE_FORMAT:
            raise FolderError(f"sample.json is not a {SAMPLE_FORMAT} file")
        return data

    def baseline(self) -> dict[str, Any]:
        data = read_json(self.baseline_path)
        if not isinstance(data, dict) or not isinstance(data.get("leads"), dict):
            raise FolderError("baseline.json has no leads")
        return data
