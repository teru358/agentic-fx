"""plugin の test で使えない fixture を、理由を書いた失敗に置き換える pytest plugin。
gate と `run_plugin_tests` の両方が `-p` で読み、同じ失敗が先に見えるようにする。
"""
from __future__ import annotations

import pytest

REASON = ("plugin の test では使えません。gate の test は file を書けない隔離の中で"
          "動きます。入力の表を組み立てて返り値を確かめる形にしてください")


def _refuse(name: str) -> None:
    pytest.fail(f"fixture '{name}' は {REASON}", pytrace=False)


@pytest.fixture
def tmp_path():
    _refuse("tmp_path")


@pytest.fixture
def tmpdir():
    _refuse("tmpdir")


@pytest.fixture
def capfd():
    _refuse("capfd")


@pytest.fixture
def capfdbinary():
    _refuse("capfdbinary")
