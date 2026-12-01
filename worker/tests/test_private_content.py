from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from hub_worker.private_content import ALL_FILES, FORMATS, PrivateContentError, PrivateDir

WORKER = Path(__file__).resolve().parents[1]


def test_example_dir_holds_every_private_file(example_dir: Path) -> None:
    for name in ALL_FILES:
        assert (example_dir / name).is_file(), name


def test_example_json_files_have_the_expected_format(example_dir: Path) -> None:
    d = PrivateDir(example_dir)
    for name in FORMATS:
        assert d.json(name)["format"] == FORMATS[name]


def test_missing_file_is_named(tmp_path: Path) -> None:
    with pytest.raises(PrivateContentError, match=r"status_map\.json"):
        PrivateDir(tmp_path).json("status_map.json")


def test_wrong_format_is_refused(tmp_path: Path) -> None:
    (tmp_path / "status_map.json").write_text(json.dumps({"format": "other/9"}), encoding="utf-8")
    with pytest.raises(PrivateContentError, match="format"):
        PrivateDir(tmp_path).json("status_map.json")


def test_bad_json_is_refused(tmp_path: Path) -> None:
    (tmp_path / "taxonomy.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(PrivateContentError, match="not valid JSON"):
        PrivateDir(tmp_path).json("taxonomy.json")


def test_private_dir_is_ignored_by_git() -> None:
    """worker/private must never be committed (the repository is public)."""
    try:
        r = subprocess.run(
            ["git", "check-ignore", "-q", "private/x.json"],
            cwd=WORKER,
            capture_output=True,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pytest.skip("git not available")
    if r.returncode == 128:
        pytest.skip("not inside a git work tree")
    assert r.returncode == 0, "worker/private/ is not ignored by git"
