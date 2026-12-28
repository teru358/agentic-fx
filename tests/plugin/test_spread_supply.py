"""plugin の入力の 6 列目 spread (価格単位、足の中の最小値、無ければ NaN)。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from agentic_fx.backtest import timeframes
from agentic_fx.core.contracts import Bar
from agentic_fx.core.plugin_contract import validate_ohlcv_passthrough
from agentic_fx.datafeed.bars import bars_to_df, df_to_bars, resample
from agentic_fx.plugin import indicator_fixture_cache as cache
from agentic_fx.plugin import reference_frames, sandbox, worker
from agentic_fx.plugin.reference import complete_reference_buckets
from agentic_fx.store.db import connect, init_db

T0 = datetime(2026, 7, 22, 0, 0, tzinfo=timezone.utc)
FIVE = ["open", "high", "low", "close", "volume"]
SIX = [*FIVE, "spread"]


def _bars(spreads, *, minutes=60):
    return [Bar("USDJPY", "1h", T0 + timedelta(minutes=minutes * i),
                150.0 + i, 151.0 + i, 149.0 + i, 150.5 + i, 10.0, s)
            for i, s in enumerate(spreads)]


def _same(actual, expected):
    np.testing.assert_array_equal(np.asarray(actual, dtype=float),
                                  np.asarray(expected, dtype=float))


@pytest.mark.parametrize("spreads", [[0.004, None], [None, None], []])
def test_bars_to_df_has_float_spread_column(spreads):
    df = bars_to_df(_bars(spreads))
    assert list(df.columns) == SIX
    assert df["spread"].dtype == "float64"
    _same(df["spread"], [np.nan if s is None else s for s in spreads])


def test_df_to_bars_maps_nan_spread_to_none():
    out = df_to_bars(bars_to_df(_bars([0.004, None])), "USDJPY", "1h")
    assert [b.spread for b in out] == [0.004, None]
    out = df_to_bars(bars_to_df(_bars([0.004])).drop(columns="spread"), "USDJPY", "1h")
    assert [b.spread for b in out] == [None]


def test_resample_takes_minimum_and_nan_wins():
    df = bars_to_df(_bars([0.006, 0.003, 0.005, 0.004, 0.002, None, 0.001, 0.001]))
    out = resample(df, "4h")
    assert list(out.columns) == SIX
    _same(out["spread"], [0.003, np.nan])


def test_resample_all_nan_spread_keeps_bars_and_values():
    df = bars_to_df(_bars([None] * 9))
    out = resample(df, "4h")
    expected = resample(df[FIVE], "4h")
    assert len(out) == 3
    pd.testing.assert_frame_equal(out[FIVE], expected)
    assert out["spread"].isna().all()


def test_resample_five_columns_stays_five():
    assert list(resample(bars_to_df(_bars([0.1] * 4))[FIVE], "4h").columns) == FIVE


def _conn(tmp_path, spreads, *, table, source, interval="1h", minutes=60):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    for i, s in enumerate(spreads):
        conn.execute(
            f"INSERT INTO {table} (symbol, interval, bar_time, open, high, low, close, "
            "volume, source, spread) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("USDJPY", interval, (T0 + timedelta(minutes=minutes * i)).isoformat(),
             150.0, 151.0, 149.0, 150.5, 10.0, source, s))
    conn.commit()
    return conn


LOADS = [("ohlcv_cache", "mt5-live"), ("ohlcv_history", "mt5")]
SPREADS = [0.006, 0.003, 0.005, 0.004, 0.002, None, 0.001, 0.001]


@pytest.mark.parametrize("table,source", LOADS)
def test_loaders_supply_spread(tmp_path, table, source):
    conn = _conn(tmp_path, SPREADS, table=table, source=source)
    until = T0 + timedelta(hours=8)
    native = [np.nan if s is None else s for s in SPREADS]
    one = timeframes.load_resampled_frame(conn, "USDJPY", "1h", source=source,
                                          base_interval="1h", until=until)
    four = timeframes.load_resampled_frame(conn, "USDJPY", "4h", source=source,
                                           base_interval="1h", until=until)
    closed = timeframes.load_closed_frame(conn, "USDJPY", "4h", source, 5, until,
                                          timedelta(0))
    assert list(one.columns) == list(four.columns) == list(closed.columns) == SIX
    _same(one["spread"], native)
    _same(four["spread"], [0.003, np.nan])
    _same(closed["spread"], [0.003, np.nan])


@pytest.mark.parametrize("table,source", LOADS)
def test_all_null_spread_column_is_float(tmp_path, table, source):
    conn = _conn(tmp_path, [None] * 4, table=table, source=source)
    until = T0 + timedelta(hours=4)
    for df in (timeframes.load_resampled_frame(conn, "USDJPY", "1h", source=source,
                                               base_interval="1h", until=until),
               timeframes.load_closed_frame(conn, "USDJPY", "1h", source, 9, until,
                                            timedelta(0))):
        assert len(df) == 4 and df["spread"].dtype == "float64"


def test_empty_frames_have_spread(tmp_path):
    conn = _conn(tmp_path, [], table="ohlcv_cache", source="mt5-live")
    for df in (timeframes.load_resampled_frame(conn, "USDJPY", "1h", source="mt5-live",
                                               base_interval="1h", until=T0),
               timeframes.load_closed_frame(conn, "USDJPY", "1h", "mt5-live", 1, T0,
                                            timedelta(0))):
        assert list(df.columns) == SIX


@pytest.mark.parametrize("table,source", LOADS)
@pytest.mark.parametrize("timeframe,expected", [
    ("1h", [0.006, 0.003, 0.005, 0.004, 0.002, np.nan, 0.001, 0.001]),
    ("4h", [0.003, np.nan])])
def test_reference_frames_supply_spread(tmp_path, table, source, timeframe, expected):
    conn = _conn(tmp_path, SPREADS, table=table, source=source)
    d_last = pd.Timestamp(T0 + timedelta(hours=8))
    live = reference_frames.load_reference_frame(
        conn, "USDJPY", reference_timeframe=timeframe, source=source, d_last=d_last,
        now=T0 + timedelta(hours=9), grace=timedelta(0), actual_bars=8,
        max_age_seconds=3600)
    history = reference_frames.load_history_reference_frame(
        conn, "USDJPY", reference_timeframe=timeframe, source=source,
        base_interval="1h", d_last=d_last, actual_bars=8, max_age_seconds=3600)
    for df in (live, history):
        assert list(df.columns) == SIX and df["spread"].dtype == "float64"
        _same(df["spread"], expected)


def test_reference_buckets_without_spread_column_stay_five():
    native = bars_to_df(_bars([0.1] * 4))[FIVE]
    out = complete_reference_buckets(native, effective_timeframe="4h", symbol="USDJPY",
                                     until=pd.Timestamp(T0 + timedelta(hours=4)))
    assert list(out.columns) == FIVE and len(out) == 1


def test_wire_round_trip_keeps_spread_and_nan():
    df = bars_to_df(_bars([0.004, None]))
    wire = sandbox._df_to_wire(df)
    assert wire["spread"] == [0.004, None]
    back = worker._wire_to_df(wire)
    pd.testing.assert_frame_equal(back, df, check_index_type=False, check_freq=False)


@pytest.mark.parametrize("columns", [FIVE, SIX])
def test_wire_spread_is_float_nan_when_absent(columns):
    df = bars_to_df(_bars([None, None]))[columns]
    back = worker._wire_to_df(sandbox._df_to_wire(df))
    assert list(back.columns) == SIX and back["spread"].dtype == "float64"
    assert back["spread"].isna().all()


def test_passthrough_accepts_input_with_nan_spread_and_detects_its_mutation():
    df = bars_to_df(_bars([0.004, None]))
    before = df.copy(deep=True)
    out = validate_ohlcv_passthrough({c: df[c].copy() for c in FIVE},
                                     df=df, original_df=before)
    assert list(out) == FIVE
    df.loc[df.index[1], "spread"] = 0.5
    with pytest.raises(ValueError, match="mutated"):
        validate_ohlcv_passthrough({c: df[c].copy() for c in FIVE},
                                   df=df, original_df=before)


def test_cache_key_separates_input_shapes(tmp_path):
    key = cache.CacheKey("a" * 64, "b" * 64, "1h")
    assert key.filename != f"{'a' * 64}-{'b' * 64}-1h.npz"
    assert cache.CacheKey("a" * 64, "b" * 64, "1h", input_shape="x1").filename != key.filename


def test_old_shape_entry_is_not_reused_and_is_collected(tmp_path):
    entry = cache.CacheEntry({"v": 1.0})
    key = cache.CacheKey("a" * 64, "b" * 64, "1h")
    cache.write(tmp_path, key, entry)
    directory = cache.cache_dir(tmp_path)
    stem = f"{'a' * 64}-{'b' * 64}-1h"
    old = directory / f"{stem}.npz"
    (directory / key.filename).rename(old)
    (directory / f"{stem}.lock").touch()
    assert cache.read(tmp_path, key) is None
    cache.write(tmp_path, key, entry)
    cache.gc_stale(tmp_path, "b" * 64)
    assert not old.exists() and not (directory / f"{stem}.lock").exists()
    assert cache.read(tmp_path, key) is not None


SPREAD_PASSTHROUGH_PY = """
def compute(df, params):
    return {"spread_out": df["spread"]}
"""


def test_the_isolated_worker_hands_spread_to_the_plugin(tmp_path):
    from agentic_fx.config import load_settings
    from tests.plugin.test_sandbox import EXAMPLE, _meta

    meta = _meta(tmp_path, "spread_probe", "indicator", SPREAD_PASSTHROUGH_PY)
    df = bars_to_df(_bars([0.004, None]))
    with sandbox.PluginSession(meta, settings=load_settings(EXAMPLE).plugin) as session:
        assert session.call({"df": df, "params": {}}) == {"spread_out": [0.004, None]}
        out = session.call({"df": df[FIVE], "params": {}})
    assert out == {"spread_out": [None, None]}
