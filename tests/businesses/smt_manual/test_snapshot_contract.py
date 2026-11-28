import pytest

from app.businesses.smt_manual.snapshot import SECTIONS, parse_sections
from app.core.errors import AppError, ErrorCode


def test_snapshot_sections_default_to_full_snapshot():
    assert parse_sections(None) is None


def test_snapshot_sections_parse_and_trim_values():
    assert parse_sections(" task, racks ") == {"task", "racks"}


def test_snapshot_sections_are_bounded_to_the_six_read_regions():
    assert SECTIONS == {"task", "positions", "scans", "inlet", "outlet", "racks"}


@pytest.mark.parametrize("value", ["", "unknown", "task,unknown"])
def test_snapshot_sections_reject_unknown_or_empty_values(value):
    with pytest.raises(AppError) as error:
        parse_sections(value)
    assert error.value.code == ErrorCode.INVALID_REQUEST
