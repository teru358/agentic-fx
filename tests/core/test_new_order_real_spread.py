"""MT5 の応答から gate の却下まで。成行の 2 経路は同じ気配から同じ結果になる。"""
from datetime import timedelta

import pytest

from agentic_fx.core.contracts import FixedClock, Quote
from agentic_fx.datafeed import sources
from agentic_fx.store import orders
from tests.core.test_executor_snapshot import (
    NOW, _insert_intent, _make_executor, _open_intent, _start_trade_mission)
from tests.datafeed.test_observed_spread import mt5


def quote(observed):
    return Quote("USDJPY", 148.49, 148.51, NOW, "mt5", observed_spread=observed)


def both_routes(tmp_path, q, **intent):
    """(_open の結果, open_from_snapshot の結果) と、それぞれの注文と記録。"""
    out = []
    for route in ("open", "snapshot"):
        ex = _make_executor(tmp_path / route, quote_fn=lambda p: q)
        mission = _start_trade_mission(ex.conn)
        it = _open_intent(**intent)
        if route == "open":
            result = ex.handle_intent(it, mission)
        else:
            snapshot = ex.gather_open_snapshot(it, exposure_pairs=[])
            result = ex.open_from_snapshot(
                it, _insert_intent(ex.conn, mission, it), snapshot,
                max_snapshot_age_sec=10)
        row = None if result["order_id"] is None else orders.get(ex.conn, result["order_id"])
        log = (tmp_path / route / "activity.log").read_text(encoding="utf-8")
        out.append((result, row, log))
    return out


@pytest.mark.parametrize("observed,note", [
    (None, "(spread 1.0pips configured)"), (0.05, "(spread 5.0pips measured)")])
def test_both_routes_size_from_the_same_quote_and_record_the_spread(
        tmp_path, observed, note):
    (a, row_a, log_a), (b, row_b, log_b) = both_routes(tmp_path, quote(observed))
    assert a["result"] == b["result"] == "opened"
    assert row_a["quantity"] == row_b["quantity"]
    assert note in log_a and note in log_b


def test_a_wider_observation_shrinks_the_order(tmp_path):
    narrow = both_routes(tmp_path / "n", quote(None))[0][1]["quantity"]
    wide = both_routes(tmp_path / "w", quote(0.10))[0][1]["quantity"]
    assert wide < narrow


def test_a_limit_order_records_the_spread_it_was_sized_with(tmp_path):
    for result, _row, log in both_routes(
            tmp_path, quote(0.03), entry_type="limit", limit_price=148.20,
            expires_in="4h", take_profit=149.00):
        assert result["result"] == "pending"
        assert "(spread 3.0pips measured)" in log


def test_an_mt5_response_reaches_the_rejection_text(tmp_path, monkeypatch):
    q = mt5(monkeypatch, 148.45, 148.55)
    for result, _row, _log in both_routes(tmp_path, q, take_profit=149.40):
        assert result["result"] == "rejected"
        assert result["reasons"] == ["rr 1.15 < 1.5 (spread 10.0pips measured)"]


def test_an_mt5_response_without_width_is_judged_at_the_configured_value(
        tmp_path, monkeypatch):
    q = mt5(monkeypatch, 148.51, 148.51)
    for result, _row, log in both_routes(tmp_path, q, take_profit=149.40):
        assert result["result"] == "opened"
        assert "(spread 1.0pips configured)" in log


@pytest.mark.parametrize("later,opened", [(1, True), (2, False)])
def test_a_quote_that_ages_out_after_the_gather_is_not_executed(tmp_path, later, opened):
    # 取得の時点で 19 分 59 秒前の気配。取得からの経過は上限内のまま境目をまたぐ
    q = Quote("USDJPY", 148.49, 148.51, NOW - timedelta(minutes=19, seconds=59), "mt5",
              observed_spread=None)
    ex = _make_executor(tmp_path, quote_fn=lambda p: q)
    mission = _start_trade_mission(ex.conn)
    it = _open_intent()
    snapshot = ex.gather_open_snapshot(it, exposure_pairs=[])
    ex.clock = FixedClock(NOW + timedelta(seconds=later))
    iid = _insert_intent(ex.conn, mission, it)
    result = ex.open_from_snapshot(it, iid, snapshot, max_snapshot_age_sec=10)
    assert (result["result"] == "opened") is opened
    if not opened:
        assert result["reasons"][0].startswith("execution snapshot quote is unusable")
        assert "quote stale" in result["reasons"][0]
        row = ex.conn.execute(
            "SELECT reject_category FROM trade_intents WHERE id=?", (iid,)).fetchone()
        assert row[0] == "execution"
        assert orders.list_by_status(ex.conn, "open") == []
