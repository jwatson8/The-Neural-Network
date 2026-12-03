"""The shared course user ID format."""

import pytest

from src.data_quality.identifiers import is_canonical_user_id


@pytest.mark.parametrize("user_id", ["1", "7", "992619", "2147067285", "9" * 255])
def test_positive_integers_are_canonical(user_id):
    assert is_canonical_user_id(user_id)


@pytest.mark.parametrize("user_id", [
    "", "0", "007", "-7", "+7", " 7", "7 ", "78 8633", "1.5", "1e3", "Jl4zsTrR6",
    "٧", "７", "9" * 256, None, 7, b"7",
])
def test_everything_else_is_rejected(user_id):
    assert not is_canonical_user_id(user_id)
