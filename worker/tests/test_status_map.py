from __future__ import annotations

from pathlib import Path

import pytest

from hub_worker.private_content import PrivateContentError
from hub_worker.status_map import StatusMap, StatusMapper


@pytest.fixture
def smap(example_dir: Path) -> StatusMap:
    return StatusMap.load(example_dir)


@pytest.mark.parametrize(
    ("status", "bucket"),
    [
        ("First chat held", "dcd"),
        ("  first CHAT held ", "dcd"),
        ("First chat held - extra", "other"),  # bucket pattern requires the whole text
        ("Chasing", "fu"),
        ("Keen", "int"),
        ("Keen-Pay now", "int"),
        ("Keen - call back", "int"),
        ("Declined - price", "ni"),
        ("Fresh", "other"),
        ("Paid", "other"),
        ("", "other"),
        (None, "other"),
    ],
)
def test_bucket(smap: StatusMap, status: str | None, bucket: str) -> None:
    assert smap.bucket(status) == bucket


@pytest.mark.parametrize(
    ("status", "enrolled", "stage"),
    [
        ("Declined - price", False, "lost"),
        ("Declined - price", True, "enrolled"),  # the sale flag beats every pattern
        ("paid", False, "enrolled"),  # an enrolled status counts even without the flag
        ("Spam", False, "archived"),
        ("Dormant lead", False, "archived"),
        ("Keen-Pay now", False, "rte"),
        ("Keen-Pay later", False, "later"),
        ("Fresh", False, "new"),
        ("Chasing", False, "followup"),
        ("Keen", False, "followup"),  # no stage pattern: the default
        ("Something new", False, "followup"),
    ],
)
def test_stage(smap: StatusMap, status: str, enrolled: bool, stage: str) -> None:
    assert smap.stage(status, enrolled) == stage


def test_unknown_statuses_map_to_other_and_are_counted(smap: StatusMap) -> None:
    mapper = StatusMapper(smap)
    for status in ["Chasing", "Mystery", "Mystery", "On hold", "  ", "Zebra", "Fresh"]:
        mapper.classify(status, enrolled=False)
    assert mapper.classify("Mystery", False).bucket == "other"
    assert mapper.classify("Mystery", False).stage == "followup"
    # "On hold" is listed as a known "other" status; "Fresh" is known through its stage pattern
    assert mapper.unknown_report() == [("Mystery", 4), ("(empty)", 1), ("Zebra", 1)]


def test_known_flag(smap: StatusMap) -> None:
    assert smap.classify("On hold", False).known is True
    assert smap.classify("On hold", False).bucket == "other"
    assert smap.classify("Chasing", False).known is True
    assert smap.classify("Mystery", False).known is False


def test_invalid_files_are_refused() -> None:
    base = {
        "format": "status_map/1",
        "buckets": [],
        "enrolled_statuses": [],
        "stages": [],
        "default_stage": "followup",
    }
    with pytest.raises(PrivateContentError, match="bucket"):
        StatusMap.from_dict(base | {"buckets": [{"bucket": "maybe", "pattern": "^x$"}]})
    with pytest.raises(PrivateContentError, match="bad pattern"):
        StatusMap.from_dict(base | {"buckets": [{"bucket": "fu", "pattern": "^(x$"}]})
    with pytest.raises(PrivateContentError, match="stage"):
        StatusMap.from_dict(base | {"stages": [{"stage": "enrolled", "pattern": "^x"}]})
    with pytest.raises(PrivateContentError, match="default_stage"):
        StatusMap.from_dict(base | {"default_stage": "unknown"})
    with pytest.raises(PrivateContentError, match="missing"):
        StatusMap.from_dict({"format": "status_map/1"})
