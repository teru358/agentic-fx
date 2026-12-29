import json

import pytest

from agentic_fx.loops.reflection_cycle import _reflection_facts


BASE = {"id": 1, "pair": "USDJPY", "direction": "long", "horizon": "day",
        "quantity": 1, "entry_type": "market", "avg_fill_price": 150.0,
        "close_price": 151.0, "realized_pnl": 1000, "close_reason": "tp",
        "stop_loss": 149.5, "take_profit": 152.0,
        "filled_at": "2026-07-22T00:00:00+00:00",
        "closed_at": "2026-07-22T01:30:00+00:00"}


def test_changed_protection_and_time():
    facts = _reflection_facts(BASE, {"stop_loss": 149.0, "take_profit": 151.0,
                                   "reasoning_source": "strategy", "reasoning": "根拠"}, "Asia/Tokyo")
    assert facts == {"order": {"id": 1, "pair": "USDJPY", "direction": "long", "horizon": "day",
        "quantity": 1, "entry_type": "market", "avg_fill_price": 150.0, "close_price": 151.0,
        "realized_pnl": 1000, "close_reason": "tp", "close_reason_meaning": "事前に決めた利確価格による決済。",
        "initial_stop_loss": 149.0, "initial_take_profit": 151.0, "current_stop_loss": 149.5,
        "current_take_profit": 152.0, "filled_at": "2026-07-22 09:00:00 +09:00",
        "closed_at": "2026-07-22 10:30:00 +09:00", "holding_seconds": 5400.0,
        "price_range_r": 1.0, "origin": "戦略の signal"}, "entry_reasoning": "根拠"}


def test_old_and_partial_records():
    row = {**BASE, "stop_loss": None, "take_profit": None, "filled_at": None, "close_price": None}
    facts = _reflection_facts(row, {"stop_loss": None, "take_profit": 151, "reasoning_source": "llm"}, "UTC")
    order = facts["order"]
    assert [order[k] for k in ("initial_stop_loss", "current_stop_loss", "current_take_profit", "filled_at", "holding_seconds", "price_range_r", "close_price")] == ["記録なし"] * 7
    assert order["initial_take_profit"] == 151
    assert order["origin"] == "定時の判断"
    assert facts["entry_reasoning"] == "記録なし"
    assert _reflection_facts(BASE, None, "UTC")["order"]["initial_stop_loss"] == "記録なし"


@pytest.mark.parametrize("direction,close,expected", [("long", 149, -1.0), ("short", 149, 1.0)])
def test_r_direction(direction, close, expected):
    assert _reflection_facts({**BASE, "direction": direction, "close_price": close},
                             {"stop_loss": 151 if direction == "short" else 149}, "UTC")["order"]["price_range_r"] == expected


@pytest.mark.parametrize("reason,meaning", [
    ("day_rollover", "決まりどおりの毎日の精算であり、判断の誤りではない。"),
    ("llm_close", "定時の判断による決済。"),
    ("sl", "事前に決めた損切り価格による決済。"),
    ("tp", "事前に決めた利確価格による決済。"),
    ("kill_switch", "キルスイッチによる決済。"),
    ("unknown", "記録なし"), (None, "記録なし")])
def test_close_reason(reason, meaning):
    assert _reflection_facts({**BASE, "close_reason": reason}, None, "UTC")["order"]["close_reason_meaning"] == meaning


def test_withheld_reason_never_leaks_through_new_fields():
    secret = "反応統計の秘密"
    facts = _reflection_facts(BASE, {"reasoning_source": "llm_with_reactions", "reasoning": secret,
                                    "other": secret, "stop_loss": 149}, "UTC")
    assert secret not in json.dumps(facts, ensure_ascii=False)
    assert facts["entry_reasoning"] == "この取引の判断理由は反応統計を参照したため振り返りに渡さない"
    assert facts["order"]["origin"] == "定時の判断"
