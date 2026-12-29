"""USDJPY・5 分足の再生を固定する golden の生成器 (成行と指値)。"""
from __future__ import annotations

import json
import math
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from agentic_fx.backtest.dataset import HistoryDataset
from agentic_fx.backtest.metrics import compute_metrics
from agentic_fx.backtest.runner import run_replay
from agentic_fx.store import ohlcv
from tests.backtest.factories import SETTINGS, WED, _conn
from tests.backtest.golden.generate import _json_safe

GOLDEN_PATH = Path(__file__).with_name("golden-5m-v1.json")
_BARS = 12 * 24 * 2


def _close(i: int) -> float:
    return round(150.0 + 0.6 * math.sin(i / 17) + 0.2 * math.sin(i / 5), 3)


def _intent(bar):
    if bar.ts.hour % 3:
        return None
    long = bar.ts.hour % 2 == 0
    side = 1 if long else -1
    proposal = {"action": "open", "pair": "USDJPY", "horizon": "day",
                "direction": "long" if long else "short", "entry_type": "market",
                "stop_loss": round(bar.close - 0.3 * side, 3),
                "take_profit": round(bar.close + 0.5 * side, 3), "reasoning": "5m"}
    if bar.ts.hour % 9 == 0:
        proposal |= {"entry_type": "limit", "expires_in": "3h",
                     "limit_price": round(bar.close - 0.05 * side, 3)}
    return proposal


def build() -> dict:
    with TemporaryDirectory() as tmp:
        conn = _conn(Path(tmp))
        rows = []
        for i in range(_BARS):
            opened, closed = _close(i - 1), _close(i)
            rows.append(("USDJPY", "5m", (WED + timedelta(minutes=5 * i)).isoformat(),
                         opened, max(opened, closed) + 0.02, min(opened, closed) - 0.02,
                         closed, 10.0, 0.01))
        ohlcv.import_history_bars(conn, rows, source="mt5")
        result = run_replay(
            SETTINGS, symbol="USDJPY", dataset=HistoryDataset("mt5", "5m"), start=WED,
            end=WED + timedelta(minutes=5 * _BARS), intent_source=_intent,
            eval_timeframe="1h", history_conn=conn)
    return _json_safe({
        "orders": result.orders, "metrics": compute_metrics(result),
        "equity_curve": result.equity_curve, "snapshots": result.snapshots})


def text(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    GOLDEN_PATH.write_text(text(build()), encoding="utf-8")
