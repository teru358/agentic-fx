import pytest

from agentic_fx.config import ImproveSettings


def test_model_copy_with_an_unknown_field_fails():
    with pytest.raises(AssertionError, match="indicator_duplicate_mode"):
        ImproveSettings().model_copy(update={"indicator_duplicate_mode": "enforce"})


def test_model_copy_with_a_known_field_still_works():
    copied = ImproveSettings().model_copy(update={"parallel": 3})
    assert copied.parallel == 3
