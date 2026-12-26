"""先の test が残した循環参照の fd が、後の test の測定中に閉じられないこと。"""
from __future__ import annotations

import gc
import os

import pytest

_left: dict[str, int] = {}


@pytest.fixture(autouse=True, scope="module")
def _no_automatic_collection():
    gc.disable()
    yield
    gc.enable()


def test_leaves_an_open_file_in_a_reference_cycle(tmp_path):
    class Holder:
        pass

    holder = Holder()
    holder.me = holder
    holder.file = open(tmp_path / "left", "w")  # noqa: SIM115
    _left["fd"] = holder.file.fileno()
    os.fstat(_left["fd"])


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_it_is_closed_before_the_next_test_counts():
    before = set(os.listdir("/proc/self/fd"))
    gc.collect()
    assert set(os.listdir("/proc/self/fd")) == before
