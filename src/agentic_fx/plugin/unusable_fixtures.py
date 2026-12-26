"""plugin の test で使えない fixture を、理由を書いた失敗に置き換える pytest plugin。
gate の pytest が `-p` で読む。改善中の `run_plugin_tests` も同じ入口なので、提出の前に
同じ失敗が見える。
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
