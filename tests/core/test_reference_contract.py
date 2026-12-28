from datetime import timedelta
import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from agentic_fx.plugin.reference import (
    align_reference,
    actual_reference_bars,
    canonical_duration_seconds,
    complete_reference_buckets,
    native_reference_bars,
    nominal_reference_bars,
    reference_window_fits,
    runtime_reference_window_reason,
    window_reference_bars,
)


def test_align_reference_uses_the_bar_closed_at_decision_time_not_one_bar_behind():
    reference = pd.DataFrame(
        {"close": [1.0]},
        index=pd.DatetimeIndex(["2026-10-26T09:00:00Z"]),
    )

    aligned = align_reference(reference, strategy_start=pd.Timestamp("2026-10-26T09:00:00Z"),
                              strategy_timeframe="1h", reference_timeframe="1h",
                              max_age_seconds=3 * 3600)

    assert aligned.row_start == pd.Timestamp("2026-10-26T09:00:00Z")
    assert aligned.age == timedelta(0)
    assert aligned.fresh is True


@pytest.mark.parametrize(("value", "seconds"), [
    ("1s", 1), ("5m", 300), ("3h", 10_800), ("7d", 604_800),
])
def test_reference_duration_is_canonical_seconds(value, seconds):
    assert canonical_duration_seconds(value) == seconds


@pytest.mark.parametrize("value", ["0s", "1.5h", "-1h", "1w", True, 1])
def test_reference_duration_rejects_non_contract_forms(value):
    with pytest.raises(ValueError):
        canonical_duration_seconds(value)


def test_align_reference_is_fresh_at_boundary_and_stale_one_second_after():
    reference = pd.DataFrame(
        {"close": [1.0]}, index=pd.DatetimeIndex(["2026-10-27T07:00:00Z"]),
    )
    fresh = align_reference(reference, strategy_start=pd.Timestamp("2026-10-27T10:00:00Z"),
                            strategy_timeframe="1h", reference_timeframe="1h",
                            max_age_seconds=3 * 3600)
    stale = align_reference(reference, strategy_start=pd.Timestamp("2026-10-27T10:00:01Z"),
                            strategy_timeframe="1h", reference_timeframe="1h",
                            max_age_seconds=3 * 3600)
    assert fresh.fresh is True
    assert stale.fresh is False


def test_align_reference_uses_latest_end_even_when_input_is_reverse_sorted():
    reference = pd.DataFrame(
        {"close": [9.0, 8.0]},
        index=pd.DatetimeIndex(["2026-10-26T09:00:00Z", "2026-10-26T08:00:00Z"]),
    )

    aligned = align_reference(reference, strategy_start=pd.Timestamp("2026-10-26T09:00:00Z"),
                              strategy_timeframe="1h", reference_timeframe="1h",
                              max_age_seconds=3600)

    assert aligned.row_start == pd.Timestamp("2026-10-26T09:00:00Z")
    assert aligned.age == timedelta(0)


def test_align_reference_rejects_duplicate_reference_timestamps():
    reference = pd.DataFrame(
        {"close": [1.0, 2.0]},
        index=pd.DatetimeIndex(["2026-10-26T09:00:00Z", "2026-10-26T09:00:00Z"]),
    )

    with pytest.raises(ValueError, match="must not contain duplicates"):
        align_reference(reference, strategy_start=pd.Timestamp("2026-10-26T09:00:00Z"),
                        strategy_timeframe="1h", reference_timeframe="1h",
                        max_age_seconds=3600)


def test_resolver_import_keeps_pandas_out_of_the_parent_process():
    root = os.fspath(Path(__file__).resolve().parents[2] / "src")
    result = subprocess.run(
        [sys.executable, "-c", "import sys; import agentic_fx.plugin.resolve; "
         "assert 'pandas' not in sys.modules"],
        env={**os.environ, "PYTHONPATH": root}, text=True, capture_output=True,
        check=False)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("strategy_tf", "rows", "reference_tf", "expected"), [
    ("4h", 100, "1h", 397),
    ("1h", 1000, "4h", 251),
])
def test_nominal_reference_bars_uses_the_inclusive_decision_window(
        strategy_tf, rows, reference_tf, expected):
    assert nominal_reference_bars(rows, strategy_tf, reference_tf) == expected


def test_actual_reference_bars_uses_real_decision_span_including_both_ends():
    assert actual_reference_bars(
        pd.Timestamp("2026-10-23T15:00:00Z"),
        pd.Timestamp("2026-10-27T23:00:00Z"), "1h") == 105


def test_actual_reference_window_over_limit_has_the_fixed_fail_closed_reason():
    actual = actual_reference_bars(
        pd.Timestamp("2026-10-23T15:00:00Z"),
        pd.Timestamp("2026-10-27T23:00:00Z"), "1h")
    assert runtime_reference_window_reason(actual, max_bars=100) == \
        "reference_window_exceeded_at_runtime"
    assert runtime_reference_window_reason(100, max_bars=100) is None


def _trading_hours(count, start="2026-10-12T00:00:00Z"):
    """``count`` consecutive 1h trading bars that skip every Saturday and Sunday."""
    stamps = []
    t = pd.Timestamp(start)
    while len(stamps) < count:
        if t.dayofweek < 5:
            stamps.append(t)
        t += pd.Timedelta(hours=1)
    return pd.DatetimeIndex(stamps)


def test_a_400_bar_main_window_over_two_weekends_fits_a_400_bar_reference():
    main = _trading_hours(400)
    wall_clock_slots = actual_reference_bars(
        main[0] + pd.Timedelta(hours=1), main[-1] + pd.Timedelta(hours=1), "1h")
    assert wall_clock_slots > 400
    window = window_reference_bars(
        main, decision_first=main[0] + pd.Timedelta(hours=1),
        decision_last=main[-1] + pd.Timedelta(hours=1), reference_timeframe="1h")
    assert window == nominal_reference_bars(400, "1h", "1h") == 400
    assert runtime_reference_window_reason(window, max_bars=400) is None


def test_a_reference_window_with_more_bars_than_allowed_is_rejected_at_runtime():
    main = _trading_hours(400)
    window = window_reference_bars(
        main, decision_first=main[0] + pd.Timedelta(hours=1),
        decision_last=main[-1] + pd.Timedelta(hours=1), reference_timeframe="1h")
    assert runtime_reference_window_reason(window, max_bars=399) == \
        "reference_window_exceeded_at_runtime"


def test_config_time_and_runtime_use_the_same_fit_comparison():
    assert reference_window_fits(400, 400) and not reference_window_fits(401, 400)


@pytest.mark.parametrize(("reference_tf", "expected"), [
    ("4h", 12), ("1d", 72),
])
def test_native_reference_bars_requires_full_hourly_inputs(reference_tf, expected):
    assert native_reference_bars(3, reference_tf, "1h") == expected


def _hourly_frame(start: str, periods: int) -> pd.DataFrame:
    index = pd.date_range(start, periods=periods, freq="1h", tz="UTC")
    values = list(range(periods))
    return pd.DataFrame({"open": values, "high": [v + 1 for v in values],
                         "low": [v - 1 for v in values], "close": values,
                         "volume": [10] * periods}, index=index)


def _buckets(frame, timeframe, *, symbol="USDJPY", until="2030-01-01T00:00:00Z"):
    return complete_reference_buckets(frame, effective_timeframe=timeframe,
                                      symbol=symbol, until=pd.Timestamp(until))


def _without(frame, *hours):
    return frame.drop([pd.Timestamp(hour) for hour in hours])


def _starts(frame):
    return [stamp.strftime("%Y-%m-%dT%H") for stamp in frame.index]


def test_complete_reference_buckets_drops_incomplete_head_and_tail_4h():
    # 01:00 starts inside the 00:00 bucket (head is unavailable); 12:00--14:00
    # are a partial tail.  Only UTC buckets [04:00,08:00) and [08:00,12:00)
    # are valid reference rows.
    frame = _hourly_frame("2026-10-26T01:00:00Z", 13)
    got = _buckets(frame, "4h")
    assert list(got.index) == [pd.Timestamp("2026-10-26T04:00:00Z"),
                               pd.Timestamp("2026-10-26T08:00:00Z")]
    assert list(got["open"]) == [3, 7]
    assert list(got["close"]) == [6, 10]


def test_complete_reference_buckets_uses_utc_midnight_and_drops_partial_day():
    frame = _hourly_frame("2026-10-25T23:00:00Z", 27)
    got = _buckets(frame, "1d")
    assert list(got.index) == [pd.Timestamp("2026-10-26T00:00:00Z")]
    assert got.iloc[0].to_dict() == {"open": 1, "high": 25, "low": 0,
                                      "close": 24, "volume": 240}


# New York 17:00 is 21:00 UTC in summer and 22:00 UTC in winter.
@pytest.mark.parametrize(("day", "pause"), [("2026-07-15", 21), ("2026-12-16", 22)])
@pytest.mark.parametrize("symbol", ["US500", "JP225", "USOIL", "XAUUSD"])
def test_a_daily_pause_does_not_make_the_reference_day_incomplete(day, pause, symbol):
    frame = _without(_hourly_frame(f"{day}T00:00:00Z", 24), f"{day}T{pause}:00:00Z")
    got = _buckets(frame, "1d", symbol=symbol)
    assert _starts(got) == [f"{day}T00"]
    assert got.iloc[0]["volume"] == 230


@pytest.mark.parametrize(("day", "pause"), [("2026-07-15", 21), ("2026-12-16", 22)])
def test_any_other_missing_hour_still_drops_the_reference_day(day, pause):
    full = _hourly_frame(f"{day}T00:00:00Z", 24)
    for hour in set(range(24)) - {pause}:
        frame = _without(full, f"{day}T{hour:02d}:00:00Z")
        assert _buckets(frame, "1d", symbol="US500").empty, hour


@pytest.mark.parametrize(("day", "pause"), [("2026-07-15", 21), ("2026-12-16", 22)])
def test_a_currency_pair_needs_the_rollover_hour(day, pause):
    full = _hourly_frame(f"{day}T00:00:00Z", 24)
    assert not _buckets(full, "1d", symbol="EURUSD").empty
    frame = _without(full, f"{day}T{pause}:00:00Z")
    assert _buckets(frame, "1d", symbol="EURUSD").empty


def test_a_bar_inside_the_daily_pause_is_used_when_present():
    frame = _hourly_frame("2026-12-16T00:00:00Z", 24)
    pause = pd.Timestamp("2026-12-16T22:00:00Z")
    frame.loc[pause, ["high", "low"]] = [999, -999]
    row = _buckets(frame, "1d", symbol="XAUUSD").iloc[0]
    assert (row["high"], row["low"], row["volume"]) == (999, -999, 240)


@pytest.mark.parametrize(("friday", "close"), [("2026-07-17", 21), ("2026-12-18", 22)])
@pytest.mark.parametrize("symbol", ["USDJPY", "US500"])
def test_friday_makes_a_day_and_sunday_alone_does_not(friday, close, symbol):
    week_end = _hourly_frame(f"{friday}T00:00:00Z", close)
    sunday = pd.Timestamp(friday, tz="UTC") + pd.Timedelta(days=2)
    opening = _hourly_frame((sunday + pd.Timedelta(hours=close)).isoformat(), 24 - close)
    got = _buckets(pd.concat([week_end, opening]), "1d", symbol=symbol)
    assert _starts(got) == [f"{friday}T00"]


@pytest.mark.parametrize(("friday", "close", "symbol", "expected"), [
    # Only the 20:00 hour trades on a summer Friday, two hours do in winter.
    ("2026-07-17", 21, "USDJPY", ["19T20"]),
    ("2026-07-17", 21, "US500", ["19T20"]),
    ("2026-12-18", 22, "USDJPY", ["18T20", "20T20"]),
    ("2026-12-18", 22, "US500", ["18T20"]),
])
def test_four_hour_buckets_at_the_week_edges_need_two_trading_hours(
        friday, close, symbol, expected):
    start = pd.Timestamp(friday, tz="UTC")
    last = _hourly_frame((start + pd.Timedelta(hours=20)).isoformat(), close - 20)
    sunday = start + pd.Timedelta(days=2, hours=close)
    first = _hourly_frame(sunday.isoformat(), 24 - close)
    got = _buckets(pd.concat([last, first]), "4h", symbol=symbol)
    assert _starts(got) == [f"{friday[:8]}{day}" for day in expected]


def test_a_four_hour_bucket_across_the_daily_pause():
    frame = _without(_hourly_frame("2026-12-16T20:00:00Z", 4), "2026-12-16T22:00:00Z")
    assert _starts(_buckets(frame, "4h", symbol="US500")) == ["2026-12-16T20"]
    assert _buckets(frame, "4h", symbol="USDJPY").empty


@pytest.mark.parametrize(("before", "after"), [
    # US clocks change on 2026-03-08 and 2026-11-01: (day, pause) on each side.
    (("2026-03-05", 22), ("2026-03-09", 21)),
    (("2026-10-29", 21), ("2026-11-02", 22)),
])
def test_the_daily_pause_follows_new_york_across_the_clock_change(before, after):
    for day, pause in (before, after):
        full = _hourly_frame(f"{day}T00:00:00Z", 24)
        kept = _buckets(_without(full, f"{day}T{pause}:00:00Z"), "1d", symbol="US500")
        other = 43 - pause
        dropped = _buckets(_without(full, f"{day}T{other}:00:00Z"), "1d", symbol="US500")
        assert _starts(kept) == [f"{day}T00"] and dropped.empty


def test_a_bucket_is_withheld_until_its_own_end():
    # Every hour a December Friday needs has closed by 22:00.
    frame = _hourly_frame("2026-12-18T00:00:00Z", 22)
    assert _buckets(frame, "1d", until="2026-12-18T22:00:00Z").empty
    assert _buckets(frame, "1d", until="2026-12-18T23:59:59Z").empty
    assert len(_buckets(frame, "1d", until="2026-12-19T00:00:00Z")) == 1
    assert len(_buckets(frame, "1d", until="2026-12-19T00:00:01Z")) == 1


def test_friday_stays_fresh_until_tuesday_midnight_by_the_default_age():
    day = _buckets(_hourly_frame("2026-12-18T00:00:00Z", 22), "1d")
    for start, fresh in (("2026-12-21T00:00:00Z", True), ("2026-12-21T23:00:00Z", True),
                         ("2026-12-22T00:00:00Z", False)):
        aligned = align_reference(
            day, strategy_start=pd.Timestamp(start), strategy_timeframe="1h",
            reference_timeframe="1d", max_age_seconds=3 * 86400)
        assert aligned.fresh is fresh, start


def test_a_row_off_the_hour_grid_still_drops_the_bucket():
    frame = _hourly_frame("2026-12-16T00:00:00Z", 24)
    extra = frame.iloc[[3]].set_axis([pd.Timestamp("2026-12-16T03:30:00Z")])
    assert _buckets(pd.concat([frame, extra]), "1d").empty


@pytest.mark.parametrize("symbol", ["USDJPY", "US500"])
def test_rows_inside_the_weekend_closure_do_not_make_a_day(symbol):
    assert _buckets(_hourly_frame("2026-12-19T00:00:00Z", 24), "1d", symbol=symbol).empty


def test_no_rows_make_no_buckets_and_the_index_unit_does_not_matter():
    frame = _hourly_frame("2026-12-16T00:00:00Z", 24)
    assert _buckets(frame.iloc[:0], "1d").empty
    for unit in ("s", "us", "ns"):
        got = _buckets(frame.set_axis(frame.index.as_unit(unit)), "4h")
        assert len(got) == 6 and got["volume"].tolist() == [40] * 6
