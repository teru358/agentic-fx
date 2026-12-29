"""口座通貨が円の EURUSD の再生を固定する golden の生成器。"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from agentic_fx.backtest.metrics import compute_metrics
from agentic_fx.backtest.runner import run_replay
from agentic_fx.store import ohlcv
from tests.backtest.factories import DATASET_1M, SETTINGS, WED, _conn
from tests.backtest.golden.generate import _json_safe

GOLDEN_PATH = Path(__file__).with_name("golden-eurusd-v1.json")
_MINUTES = 300
# USDJPY は建玉を持っている間に動く (換算率が約定時と決済時で違う)
RATE_CHANGE = 100
# 指値を出してから約定するまでにも動く
LIMIT_RATE_CHANGE = 250
TP_BAR, SL_BAR, LIMIT_BAR, LIMIT_TP_BAR = 130, 190, 260, 280


def usdjpy(minute: int) -> float:
    return 150.0 if minute < RATE_CHANGE else 160.0 if minute < LIMIT_RATE_CHANGE else 155.0


def _eurusd(minute: int) -> tuple[float, float, float, float]:
    if minute in (TP_BAR, LIMIT_TP_BAR):
        return 1.1000, 1.1060, 1.1000, 1.1000
    if minute == SL_BAR:
        return 1.1000, 1.1000, 1.0960, 1.1000
    if minute == LIMIT_BAR:
        return 1.1000, 1.1000, 1.0985, 1.1000
    return 1.1000, 1.1000, 1.1000, 1.1000


def _intent(bar):
    base = {"action": "open", "pair": "EURUSD", "direction": "long", "horizon": "day",
            "entry_type": "market", "stop_loss": 1.0970, "take_profit": 1.1050}
    if bar.ts.hour in (12, 14):
        return {**base, "reasoning": f"market-{bar.ts.hour}"}
    if bar.ts.hour == 15:
        return {**base, "entry_type": "limit", "limit_price": 1.0990,
                "stop_loss": 1.0960, "expires_in": "6h", "reasoning": "limit"}
    return None


def build() -> dict:
    with TemporaryDirectory() as tmp:
        conn = _conn(Path(tmp))
        rows = []
        for minute in range(_MINUTES):
            at = (WED + timedelta(minutes=minute)).isoformat()
            rate = usdjpy(minute)
            rows.append(("EURUSD", "1m", at, *_eurusd(minute), 10.0, 0.0001))
            rows.append(("USDJPY", "1m", at, rate, rate, rate, rate, 10.0, 0.01))
        ohlcv.import_history_bars(conn, rows, source="dukascopy")
        result = run_replay(
            SETTINGS.model_copy(update={"account_currency": "JPY", "pairs": ["EURUSD"]}),
            symbol="EURUSD", dataset=DATASET_1M, start=WED,
            end=WED + timedelta(minutes=_MINUTES), intent_source=_intent,
            eval_timeframe="1h", history_conn=conn)
    return _json_safe({
        "orders": result.orders, "metrics": compute_metrics(result),
        "equity_curve": result.equity_curve, "snapshots": result.snapshots,
        "account_currency": result.account_currency,
    })


def text(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    GOLDEN_PATH.write_text(text(build()), encoding="utf-8")
