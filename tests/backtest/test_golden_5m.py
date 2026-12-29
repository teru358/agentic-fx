"""USDJPY・5 分足の再生 (成行と指値) を逐語固定する。"""
from tests.backtest.golden.generate_5m import GOLDEN_PATH, build, text


def test_the_five_minute_replay_is_verbatim():
    actual = build()
    assert {o["entry_type"] for o in actual["orders"] if o["status"] == "closed"} == {
        "market", "limit"}
    assert text(actual) == GOLDEN_PATH.read_text(encoding="utf-8")
