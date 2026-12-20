from datetime import datetime, timedelta, timezone

import pytest

import agentic_fx.backtest.runner as runner_module
import agentic_fx.core.accounting as accounting
import agentic_fx.core.scheduler as scheduler_module
from agentic_fx.backtest.dataset import HistoryDataset
from agentic_fx.backtest.metrics import compute_metrics
from agentic_fx.backtest.runner import ReplayAccountError, run_replay
from agentic_fx.core.paper_dd import PaperDDRecordError
from agentic_fx.store import ohlcv
from agentic_fx.store.db import connect, init_db

from tests.backtest.factories import SETTINGS, _conn, _row_at

UTC = timezone.utc
DATASET_1M = HistoryDataset("dukascopy", "1m")
THU = datetime(2026, 7, 23, 21, 58, tzinfo=UTC)
SUN_OPEN = datetime(2026, 7, 26, 21, 0, tzinfo=UTC)

SAFE_OPEN = {
    "action": "open", "pair": "USDJPY", "direction": "long",
    "entry_type": "market", "horizon": "swing",
    "stop_loss": 147.00, "take_profit": 151.50,
    "reasoning": "weekend-release-pin",
}


def test_replay_database_initialization_includes_empty_manual_rebase_ledger(tmp_path):
    conn = connect(tmp_path / "replay-init.db")
    init_db(conn)
    assert conn.execute(
        "SELECT COUNT(*) FROM kill_switch_hwm_rebases").fetchone()[0] == 0


def _weekend_replay(tmp_path, *, stale_release_tick=False):
    """Thursday gap latch through Sunday reopen, using the real replay loop."""
    hist = _conn(tmp_path)
    rows = [
        _row_at(THU, o=148.5, h=148.6, l=148.4, c=148.5),
        _row_at(THU + timedelta(minutes=1), o=148.5, h=148.6,
                l=148.4, c=148.5),
        _row_at(THU + timedelta(minutes=2), o=147.5, h=147.55,
                l=147.4, c=147.5),
        _row_at(THU + timedelta(minutes=3), o=147.5, h=147.55,
                l=147.4, c=147.5),
        _row_at(THU + timedelta(minutes=4), o=147.5, h=147.55,
                l=147.4, c=147.5),
        _row_at(datetime(2026, 7, 25, 20, 59, tzinfo=UTC), o=147.5,
                h=147.55, l=147.45, c=147.5),
        _row_at(datetime(2026, 7, 25, 21, 0, tzinfo=UTC), o=147.5,
                h=147.55, l=147.45, c=147.5),
    ]
    if not stale_release_tick:
        rows.append(_row_at(SUN_OPEN - timedelta(minutes=1), o=147.8,
                            h=147.85, l=147.75, c=147.8))
    rows.extend([
        _row_at(SUN_OPEN, o=147.8, h=147.85, l=147.75, c=147.8),
        _row_at(SUN_OPEN + timedelta(minutes=1), o=147.8, h=147.85,
                l=147.75, c=147.8),
    ])
    ohlcv.import_history_bars(hist, rows, source="dukascopy")
    calls = []

    def source(bar):
        calls.append(bar.ts)
        return dict(SAFE_OPEN)

    settings = SETTINGS.model_copy(update={
        "risk": SETTINGS.risk.model_copy(update={"drawdown_kill_pct": 0.05})})
    result = run_replay(
        settings, symbol="USDJPY", dataset=DATASET_1M,
        start=THU, end=SUN_OPEN + timedelta(minutes=3),
        intent_source=source, eval_timeframe="1m", history_conn=hist)
    return result


def _replay(tmp_path, rows, source, *, start, minutes):
    hist = _conn(tmp_path)
    ohlcv.import_history_bars(hist, rows, source="dukascopy")
    settings = SETTINGS.model_copy(update={
        "risk": SETTINGS.risk.model_copy(update={"drawdown_kill_pct": 0.05})})
    return run_replay(
        settings, symbol="USDJPY", dataset=DATASET_1M, start=start,
        end=start + timedelta(minutes=minutes), intent_source=source,
        eval_timeframe="1m", history_conn=hist)


def _flat_row(ts, price):
    return _row_at(ts, o=price, h=price + 0.05, l=price - 0.05, c=price)


def test_a_limit_placed_after_the_trip_is_accepted_and_filled(tmp_path):
    prices = [148.5, 148.5] + [147.5] * 4 + [147.3] * 4
    rows = [_flat_row(THU + timedelta(minutes=i), p) for i, p in enumerate(prices)]

    def source(bar):
        if bar.ts == THU:
            return dict(SAFE_OPEN)
        if bar.ts == THU + timedelta(minutes=3):
            return {**SAFE_OPEN, "entry_type": "limit", "limit_price": 147.4,
                    "expires_in": "4h", "stop_loss": 146.4}
        return None

    result = _replay(tmp_path, rows, source, start=THU, minutes=len(prices))
    assert result.dd_trips == 1
    [trip] = [s["ts"] for s in result.snapshots if s["source"] == "auto_dd_cut"]
    before, after = result.orders
    assert before["created_at"] < trip < after["created_at"] < after["filled_at"]
    assert (after["entry_type"], after["status"]) == ("limit", "open")
    assert after["avg_fill_price"] == pytest.approx(147.305)
    metrics = compute_metrics(result)
    assert metrics["replay_rules"] == 3 and metrics["dd_trips"] == 1
    assert "kill_switch_latches" not in metrics


def test_a_replay_starting_while_closed_orders_only_after_the_first_valuation(tmp_path):
    start = SUN_OPEN - timedelta(minutes=2)
    rows = [_flat_row(start + timedelta(minutes=i), 148.5) for i in range(8)]
    result = _replay(tmp_path, rows, lambda bar: dict(SAFE_OPEN), start=start, minutes=8)
    first_valuation = min(s["ts"] for s in result.snapshots
                          if s["ts"] >= SUN_OPEN.isoformat())
    assert result.orders
    assert all(o["created_at"] >= first_valuation for o in result.orders)


def test_stale_ticks_are_allowed_and_counted(tmp_path):
    result = _weekend_replay(tmp_path, stale_release_tick=True)
    assert result.stale_skips > 0


def _fail_once_at(monkeypatch, name, exc, after_calls=3):
    real = getattr(scheduler_module.Scheduler, name) if name != "record" else None
    calls = {"n": 0}
    if name == "record":
        real = accounting.record_snapshot

        def patched(*a, **kw):
            calls["n"] += 1
            if calls["n"] == after_calls:
                raise exc
            return real(*a, **kw)
        monkeypatch.setattr(accounting, "record_snapshot", patched)
    else:
        def patched(self, *a, **kw):
            calls["n"] += 1
            if calls["n"] == after_calls:
                raise exc
            return real(self, *a, **kw)
        monkeypatch.setattr(scheduler_module.Scheduler, name, patched)


@pytest.mark.parametrize(("name", "exc"), [
    ("_evaluate_positions", RuntimeError("mtm boom")),
    ("record", accounting.SnapshotOutOfOrder("clock went back")),
    ("record", PaperDDRecordError("trip record failed")),
])
def test_account_failure_fails_replay_even_if_next_tick_recovers(
        tmp_path, monkeypatch, name, exc):
    _fail_once_at(monkeypatch, name, exc)
    with pytest.raises(ReplayAccountError):
        _weekend_replay(tmp_path)
