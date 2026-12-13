"""run_series の new_only: 絞る前の分類での遮断・重なりの判定と、既にある足と違う数。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agentic_fx.store.db import connect, init_db
from agentic_fx.store.history_import import SeriesSpec, run_series

UTC = timezone.utc
T0 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
PAIR = "JP225"
SRC = "mt5"


def _row(i, value=100.0):
    t = (T0 + timedelta(minutes=5 * i)).isoformat()
    return (PAIR, "5m", t, value, value + 1, value - 1, value + 0.5, 1.0, None)


def _conn(tmp_path, existing):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    for r in existing:
        conn.execute(
            "INSERT INTO ohlcv_history (symbol,interval,bar_time,open,high,low,close,volume,"
            "source,spread) VALUES (?,?,?,?,?,?,?,?,?,NULL)", (*r[:8], SRC))
    conn.commit()
    return conn


def _run(conn, rows, **kw):
    end = T0 + timedelta(minutes=5 * (len(rows) + 1))
    spec = SeriesSpec(source=SRC, interval="5m", symbol=PAIR, requested_start=T0,
                      requested_end=end, effective_end=end, fetch=lambda: rows)
    return run_series(conn, spec, origin="live_compare", new_only=True, **kw)


def _count(conn):
    return conn.execute("SELECT COUNT(*) FROM ohlcv_history").fetchone()[0]


def test_the_number_of_rows_that_differ_from_existing_ones_is_reported(tmp_path):
    conn = _conn(tmp_path, [_row(0, 50.0), _row(1)])
    out = _run(conn, [_row(i) for i in range(4)])
    assert (out.status, out.inserted, out.mismatched) == ("ok", 2, 1)
    assert conn.execute("SELECT COUNT(*) FROM history_conflicts").fetchone()[0] == 0


def test_without_the_guard_a_conflict_storm_does_not_stop_the_new_rows(tmp_path):
    conn = _conn(tmp_path, [_row(i, 50.0) for i in range(12)])
    out = _run(conn, [_row(i) for i in range(14)])
    assert (out.status, out.inserted, out.mismatched) == ("ok", 2, 12)


def test_the_guard_judges_the_circuit_before_the_rows_are_narrowed(tmp_path):
    conn = _conn(tmp_path, [_row(i, 50.0) for i in range(12)])
    before = _count(conn)
    out = _run(conn, [_row(i) for i in range(14)], guard_circuit=True)
    assert out.status == "conflict_circuit_open" and out.inserted == 0
    assert _count(conn) == before


def test_the_guard_passes_when_the_overlap_agrees(tmp_path):
    conn = _conn(tmp_path, [_row(i) for i in range(12)])
    out = _run(conn, [_row(i) for i in range(14)], guard_circuit=True, min_overlap=12)
    assert (out.status, out.inserted, out.mismatched) == ("ok", 2, 0)


def test_too_few_overlapping_rows_defer_the_write_and_add_nothing(tmp_path):
    conn = _conn(tmp_path, [_row(i) for i in range(11)])
    before = _count(conn)
    out = _run(conn, [_row(i) for i in range(14)], min_overlap=12)
    assert (out.status, out.deferred_reason, out.inserted) == (
        "deferred", "inspection_insufficient", 0)
    assert _count(conn) == before


def test_the_overlap_must_include_two_comparable_rows(tmp_path):
    conn = _conn(tmp_path, [_row(i) for i in range(1)])
    out = _run(conn, [_row(i) for i in range(14)], min_overlap=1)
    assert out.status == "deferred" and out.inserted == 0
