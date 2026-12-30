"""改善ループの commit が標本数を通貨ごとに見ること。足りない通貨は activity に
だけ出し、agent の面は変えない。"""
from __future__ import annotations

import json
import sqlite3

import pytest

from agentic_fx.plugin import strategy_gate
from tests.loops.test_improve_gate_excess import _commit, _config

_TWO = _config(pairs="[USDJPY, EURUSD]")


def _run(root, usdjpy, eurusd):
    return _commit(root, config=_TWO,
                   trades_by_pair={"USDJPY": usdjpy, "EURUSD": eurusd})


@pytest.mark.parametrize("usdjpy, eurusd, least, short", [
    (40, 0, 0, "EURUSD:0"),
    (15, 15, 15, "USDJPY:15,EURUSD:15"),
    (30, 29, 29, "EURUSD:29"),
])
def test_commit_does_not_submit_when_one_pair_is_short(
        tmp_path, usdjpy, eurusd, least, short):
    got = _run(tmp_path / "root", usdjpy, eurusd)

    assert got.approvals == 0
    assert got.calls.holdout == 0
    assert (f"reason=insufficient_trades:{least} short_pairs={short}"
            in got.activity)
    assert got.agent["outcomes"] == [{"outcome_class": "insufficient_trades"}]
    surface = json.dumps([got.agent, got.monitor], ensure_ascii=False)
    assert "short_pairs" not in surface
    with sqlite3.connect(tmp_path / "root" / "data" / "agentic.db") as conn:
        saved = {pair: json.loads(metrics)["trades"] for pair, metrics in conn.execute(
            "SELECT pair, metrics_json FROM backtest_runs")}
    assert saved == {"USDJPY": usdjpy, "EURUSD": eurusd}


def test_a_one_sided_shortfall_looks_like_any_shortfall_to_the_agent(tmp_path):
    # 合計も 30 に届かない候補と、agent の面が同じ
    one_sided = _run(tmp_path / "one", 40, 0)
    both_short = _run(tmp_path / "both", 10, 10)

    assert one_sided.agent == both_short.agent
    assert one_sided.monitor["runs"] == both_short.monitor["runs"]


def test_commit_submits_when_every_pair_has_the_sample(tmp_path, monkeypatch):
    # 上乗せの計算は換算の履歴を要るので偽装する (標本の判定には関係しない)
    monkeypatch.setattr(
        strategy_gate, "_measure_excess",
        lambda proposals, **kw: {
            "rules": 1, "value": 0.1, "reason": None, "interval": [0.0, 0.2],
            "scored": len(proposals) * 10, "spread_filled_share": 0.0})
    got = _run(tmp_path / "root", 30, 30)

    assert got.approvals == 1
    assert "short_pairs" not in got.activity
