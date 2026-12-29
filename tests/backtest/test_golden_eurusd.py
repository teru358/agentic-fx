"""円口座の EURUSD の再生を逐語固定し、金額と R を手計算と照合する。"""
import json

import pytest

from tests.backtest.golden.generate_eurusd import GOLDEN_PATH, build, text


def test_the_eurusd_replay_is_verbatim():
    assert text(build()) == GOLDEN_PATH.read_text(encoding="utf-8")


def test_the_recorded_amounts_match_a_hand_calculation():
    golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    tp, sl, limit = golden["orders"]
    # 買値は終値 + spread の半分。(決済 - 約定) × 数量 × 10 万 × 決済時の USDJPY
    assert tp["realized_pnl"] == pytest.approx((1.1050 - 1.10005) * 10_000 * 160)
    assert sl["realized_pnl"] == pytest.approx((1.0970 - 1.10005) * 9_000 * 160)
    assert (limit["entry_quote_rate"], limit["fill_quote_rate"]) == (160.0, 155.0)
    lots = limit["quantity"] * 100_000
    assert limit["realized_pnl"] == pytest.approx((1.1050 - 1.0990) * lots * 155)
    # R の分母は約定時の率: 150 → 160 に動いた 1 件目だけ、値幅の比から外れる
    first = (1.1050 - 1.10005) * 160 / ((1.10005 - 1.0970) * 150)
    assert golden["metrics"]["avg_r"] == pytest.approx((first - 1 + 2.0) / 3)
    assert golden["metrics"]["trades"] == 3
