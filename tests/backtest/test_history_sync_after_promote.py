"""取り込み済みの 1 分足を履歴へ写した後の手動の同期: 一致なら行は変わらず完走し、違えば従来どおり衝突に残る。"""
from __future__ import annotations

from datetime import datetime, timedelta

from agentic_fx.backtest import history_sync as hs
from agentic_fx.core.history_promote import HistoryPromoteTick
from agentic_fx.core.market_hours import is_market_open
from agentic_fx.backtest.holdout import in_sample_until
from agentic_fx.store.db import connect
from tests.backtest.history_sync_support import (
    SYMBOL, T, UTC, Clock, FakeBridge, conn_at, grid, make_settings, values)

E = datetime(2026, 11, 11, 11, 30, tzinfo=UTC)
B1 = in_sample_until(T, 1, base_interval="15m")


def _seed_live(conn):
    """FakeBridge の 15m 足と同じ値になる 1 分足と、その 1 時間足 (照合の足) を取り込み済みの形で置く。"""
    minutes, hours = [], {}
    for t in grid(B1, E):
        if not is_market_open(t):
            continue
        o, h, low, c = values(SYMBOL, t)
        for k in range(15):
            at = t + timedelta(minutes=k)
            bar = (o if k == 0 else o + 0.01, h if k == 1 else o + 0.02, low if k == 2 else o,
                   c if k == 14 else o + 0.01, 10.0 if k == 0 else 0.0)
            minutes.append((SYMBOL, "1m", at.isoformat(), *bar, "mt5-live"))
            hours.setdefault(at.replace(minute=0), []).append(bar)
    for start, bars in hours.items():
        minutes.append((SYMBOL, "1h", start.isoformat(), bars[0][0], max(b[1] for b in bars),
                        min(b[2] for b in bars), bars[-1][3], sum(b[4] for b in bars), "mt5-live"))
    conn.executemany(
        "INSERT INTO ohlcv_cache (symbol,interval,bar_time,open,high,low,close,volume,source) "
        "VALUES (?,?,?,?,?,?,?,?,?)", minutes)
    conn.commit()


def _promote(tmp_path):
    tick = HistoryPromoteTick(open_conn=lambda: connect(tmp_path / "t.db"), pairs=[SYMBOL],
                              base_interval="15m", reconcile="1h", clock=lambda: T)
    assert tick.run_once() is True


def _rows(conn):
    return {r[0]: tuple(r[1:]) for r in conn.execute(
        "SELECT bar_time,open,high,low,close,volume,spread FROM ohlcv_history "
        "WHERE symbol=? AND interval='15m' AND source='mt5'", (SYMBOL,))}


def _sync(conn, bridge):
    clock = Clock()
    return hs.run_sync(conn, make_settings(), now=T, fetch=bridge, until_done=False,
                       rescan=False, monotonic=clock.monotonic, sleep=clock.sleep)


def test_a_sync_after_the_promotion_changes_no_row_records_no_conflict_and_advances_the_cursor(tmp_path):
    conn = conn_at(tmp_path)
    _seed_live(conn)
    _promote(tmp_path)
    promoted = _rows(conn)
    assert len(promoted) > 1000
    result = _sync(conn, FakeBridge())
    assert (result.result, result.rc) == ("ok", 0)
    assert result.conflicted == 0 and result.unchanged > 0
    assert result.cursors[SYMBOL] == E.isoformat()
    after = _rows(conn)
    assert {k: v for k, v in after.items() if k in promoted} == promoted
    assert conn.execute("SELECT COUNT(*) FROM history_conflicts").fetchone()[0] == 0
    assert result.gap_counts.get("open", 0) == 0


def test_a_bridge_bar_that_differs_from_a_promoted_row_is_recorded_as_a_conflict(tmp_path):
    conn = conn_at(tmp_path)
    _seed_live(conn)
    _promote(tmp_path)
    promoted = _rows(conn)
    changed = datetime(2026, 11, 11, 7, 0, tzinfo=UTC)
    assert changed.isoformat() in promoted
    result = _sync(conn, FakeBridge(change={(SYMBOL, changed): 0.3}))
    assert (result.result, result.rc) == ("completed_with_conflicts", 3)
    assert result.conflicted == 1
    row = conn.execute("SELECT origin, state FROM history_conflicts").fetchone()
    assert (row["origin"], row["state"]) == ("sync", "open")
    assert _rows(conn)[changed.isoformat()] == promoted[changed.isoformat()]
