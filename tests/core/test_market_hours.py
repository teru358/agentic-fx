from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.core import market_hours
from agentic_fx.core.market_hours import (
    is_friday_after, is_market_open, next_bar_confirmation, next_expected_trading_time,
    next_rollover, trading_day_start,
)


def _dt(*args):
    return datetime(*args, tzinfo=timezone.utc)


def test_weekend_closed():
    assert is_market_open(_dt(2026, 7, 22, 12, 0)) is True    # 水曜
    assert is_market_open(_dt(2026, 7, 24, 20, 59)) is True   # 金 20:59
    assert is_market_open(_dt(2026, 7, 24, 21, 0)) is False   # 金 21:00
    assert is_market_open(_dt(2026, 7, 25, 12, 0)) is False   # 土
    assert is_market_open(_dt(2026, 7, 26, 20, 59)) is False  # 日 20:59
    assert is_market_open(_dt(2026, 7, 26, 21, 0)) is True    # 日 21:00


def test_trading_day_start():
    assert trading_day_start(_dt(2026, 7, 22, 12, 0)) == _dt(2026, 7, 21, 21, 0)
    assert trading_day_start(_dt(2026, 7, 22, 22, 0)) == _dt(2026, 7, 22, 21, 0)


def test_next_rollover():
    assert next_rollover(_dt(2026, 7, 22, 12, 0)) == _dt(2026, 7, 22, 21, 0)
    assert next_rollover(_dt(2026, 7, 22, 21, 0)) == _dt(2026, 7, 23, 21, 0)


def test_friday_cutoff():
    """cutoff は NY 現地時間の hh:mm (friday_swing_cutoff_ny)。
    夏 (EDT, UTC-4) では 18:00 UTC = NY 14:00 なので、cutoff "14:00" は
    旧 UTC 固定 "18:00" と夏時間においては同じ境界になる。"""
    assert is_friday_after(_dt(2026, 7, 24, 18, 30), "14:00") is True   # NY 14:30
    assert is_friday_after(_dt(2026, 7, 24, 17, 59), "14:00") is False  # NY 13:59
    assert is_friday_after(_dt(2026, 7, 23, 19, 0), "14:00") is False   # 木曜 (NY 15:00 木)


def test_timezone_normalization():
    """非 UTC の tz-aware datetime を渡した場合、UTC に正規化して判定する"""
    jst = timezone(timedelta(hours=9))
    # 2026-07-25 05:00 JST = 2026-07-24 20:00 UTC (金曜 20:00、市場 open)
    jst_time = datetime(2026, 7, 25, 5, 0, tzinfo=jst)
    utc_time = datetime(2026, 7, 24, 20, 0, tzinfo=timezone.utc)

    # 同じ瞬間でも JST では土曜日が壁時計だが、UTC では金曜 20:00
    # → UTC に正規化すれば True (市場 open)
    assert is_market_open(jst_time) is True
    assert is_market_open(utc_time) is True

    # trading_day_start も同じ瞬間なら同じ UTC 時刻を返す
    # 20:00 は 21:00 より前なので、前日（2026-07-23）のロールオーバーを返す
    assert trading_day_start(jst_time) == _dt(2026, 7, 23, 21, 0)
    assert trading_day_start(utc_time) == _dt(2026, 7, 23, 21, 0)

    # next_rollover も同じ
    assert next_rollover(jst_time) == _dt(2026, 7, 24, 21, 0)
    assert next_rollover(utc_time) == _dt(2026, 7, 24, 21, 0)

    # is_friday_after: JST では土曜、UTC では金曜、NY (夏時間) では金曜 16:00
    # → いずれの表現でも同一の瞬間なので、NY 現地時間に正規化して判定すれば
    #   金曜 16:00 は "21:00" cutoff 前なので False
    assert is_friday_after(jst_time, "21:00") is False
    assert is_friday_after(utc_time, "21:00") is False


# --- NY 17:00 規則: 夏 21:00 UTC / 冬 22:00 UTC ---

def test_winter_weekend_boundary_is_at_22_00_utc():
    """冬の金曜 close / 日曜 open は NY 17:00 = 22:00 UTC。"""
    fri_open = _dt(2026, 1, 16, 21, 59)
    fri_close = _dt(2026, 1, 16, 22, 0)
    assert is_market_open(fri_open) is True
    assert is_market_open(fri_close) is False
    assert is_market_open(_dt(2026, 1, 18, 21, 59)) is False
    assert is_market_open(_dt(2026, 1, 18, 22, 0)) is True


def test_utc_holidays_are_closed():
    """M3: ブローカー休場日の 12/25 と 1/1 は曜日に関係なく閉場。"""
    assert is_market_open(_dt(2025, 12, 25, 12, 0)) is False
    assert is_market_open(_dt(2026, 1, 1, 12, 0)) is False


def test_holiday_follows_trading_day_label_not_utc_calendar_day():
    """祝日は NY 17:00 起点の取引日ラベルで判定する。"""
    assert is_market_open(_dt(2025, 12, 24, 21, 59)) is True
    assert is_market_open(_dt(2025, 12, 24, 22, 0)) is False
    assert is_market_open(_dt(2025, 12, 25, 21, 59)) is False
    assert is_market_open(_dt(2025, 12, 25, 22, 0)) is True
    assert is_market_open(_dt(2025, 12, 31, 22, 0)) is False
    assert is_market_open(_dt(2026, 1, 1, 22, 0)) is True


def test_trading_day_start_uses_winter_22_00_utc_boundary():
    assert trading_day_start(_dt(2026, 1, 13, 21, 59)) == _dt(2026, 1, 12, 22, 0)
    assert trading_day_start(_dt(2026, 1, 13, 22, 0)) == _dt(2026, 1, 13, 22, 0)


def test_next_rollover_uses_winter_22_00_utc_boundary():
    assert next_rollover(_dt(2026, 1, 13, 21, 59)) == _dt(2026, 1, 13, 22, 0)
    assert next_rollover(_dt(2026, 1, 13, 22, 0)) == _dt(2026, 1, 14, 22, 0)


def test_friday_cutoff_dst_invariant():
    """friday_swing_cutoff_ny のデフォルト "14:00" は NY 現地時間基準なので、
    市場クローズ (NY 金 17:00) までの残り時間が季節によってずれない。"""
    # 夏 (EDT, UTC-4): 18:30 UTC = NY 14:30 → cutoff 14:00 以降なので True
    assert is_friday_after(_dt(2026, 7, 24, 18, 30), "14:00") is True
    # 冬 (EST, UTC-5): 同じ 18:30 UTC でも NY 13:30 → cutoff 14:00 未満なので False
    #   (UTC の時刻だけで判定する旧実装なら、ここで誤って True になってしまっていた)
    assert is_friday_after(_dt(2026, 1, 16, 18, 30), "14:00") is False
    # 冬に NY 14:00 ちょうどになる UTC 時刻 (19:00 UTC) では True
    assert is_friday_after(_dt(2026, 1, 16, 19, 0), "14:00") is True


def test_friday_cutoff_utc_ny_weekday_mismatch():
    """UTC の曜日と NY の曜日が食い違うケース: 土曜 00:30 UTC (夏時間) は
    NY では金曜 20:30。市場は既にクローズしているので実害はないが、
    is_friday_after は NY 現地の曜日で判定するため True を返す
    (UTC の曜日だけで判定していた旧実装ではここが False になってしまっていた)。"""
    sat_utc = _dt(2026, 7, 25, 0, 30)
    assert sat_utc.weekday() == 5  # UTC では土曜
    assert is_friday_after(sat_utc, "20:00") is True  # NY では金曜 20:30


def test_market_boundary_follows_fall_back():
    """夏時間終了後は NY 17:00 が 22:00 UTC になる。"""
    fri_close = _dt(2026, 10, 30, 21, 0)   # 金 17:00 EDT → close
    fri_open = _dt(2026, 10, 30, 20, 59)   # 金 16:59 EDT → まだ open
    sun_open = _dt(2026, 11, 1, 22, 0)
    sun_closed = _dt(2026, 11, 1, 21, 59)
    assert is_market_open(fri_open) is True
    assert is_market_open(fri_close) is False
    assert is_market_open(sun_closed) is False
    assert is_market_open(sun_open) is True


def test_naive_datetime_rejected():
    """naive datetime (tzinfo なし) は ValueError を送出する"""
    naive = datetime(2026, 7, 24, 12, 0)  # tzinfo=None

    with pytest.raises(ValueError, match="timezone-aware"):
        is_market_open(naive)

    with pytest.raises(ValueError, match="timezone-aware"):
        trading_day_start(naive)

    with pytest.raises(ValueError, match="timezone-aware"):
        next_rollover(naive)

    with pytest.raises(ValueError, match="timezone-aware"):
        is_friday_after(naive, "18:00")


def test_next_expected_trading_time_ordinary_weekday_is_just_after_width():
    after = _dt(2026, 9, 24, 9, 59)  # Thursday
    assert next_expected_trading_time(after, timedelta(minutes=1)) == _dt(2026, 9, 24, 10, 0)


def test_next_expected_trading_time_skips_the_weekend_gap():
    # 夏の金 20:59 の次の 1m 足は週末を飛ばして日 21:00 になる
    after = _dt(2026, 7, 24, 20, 59)
    assert next_expected_trading_time(after, timedelta(minutes=1)) == _dt(2026, 7, 26, 21, 0)


def test_next_expected_trading_time_skips_the_dec25_holiday():
    # 2025 年は 12/25 が木曜 (週末と重ならない孤立した祝日) — 純粋な祝日区間の検証
    after = _dt(2025, 12, 24, 21, 59)
    assert next_expected_trading_time(after, timedelta(minutes=1)) == _dt(2025, 12, 25, 22, 0)


def test_next_expected_trading_time_skips_the_jan1_holiday():
    # 2025 年は 1/1 が水曜 (週末と重ならない孤立した祝日)
    after = _dt(2024, 12, 31, 21, 59)
    assert next_expected_trading_time(after, timedelta(minutes=1)) == _dt(2025, 1, 1, 22, 0)


def test_next_expected_trading_time_holiday_merged_with_weekend_extends_through_it():
    # 2026 年は 12/25 が金曜 — 祝日と週末が連続し、日曜 21:00 まで一体で閉場する
    after = _dt(2026, 12, 24, 21, 59)
    assert next_expected_trading_time(after, timedelta(minutes=1)) == _dt(2026, 12, 27, 22, 0)


def test_next_bar_confirmation_skips_closed_hours_and_matches_continuous_session():
    grace = timedelta(seconds=30)
    assert next_bar_confirmation(_dt(2026, 9, 25, 20, 45), timedelta(minutes=15), grace) == _dt(2026, 9, 27, 21, 15, 30)
    assert next_bar_confirmation(_dt(2026, 9, 25, 20, 59), timedelta(minutes=1), grace) == _dt(2026, 9, 27, 21, 1, 30)
    weekday = _dt(2026, 9, 23, 10, 0)
    assert next_bar_confirmation(weekday, timedelta(minutes=15), grace) == _dt(2026, 9, 23, 10, 30, 30)
    assert next_bar_confirmation(weekday, timedelta(minutes=15), grace) == weekday + 2 * timedelta(minutes=15) + grace
    assert next_bar_confirmation(_dt(2025, 12, 31, 21, 45), timedelta(minutes=15), grace) == _dt(2026, 1, 1, 22, 15, 30)
    assert next_bar_confirmation(_dt(2026, 12, 24, 21, 45), timedelta(minutes=15), grace) == _dt(2026, 12, 27, 22, 15, 30)


_U = timezone.utc


@pytest.mark.parametrize(("now", "expected"), [
    # 週中 → 直前の日曜 21:00
    (datetime(2026, 9, 24, 12, 0, tzinfo=_U), datetime(2026, 9, 20, 21, 0, tzinfo=_U)),
    # 開場の瞬間はその境界自身
    (datetime(2026, 9, 27, 21, 0, tzinfo=_U), datetime(2026, 9, 27, 21, 0, tzinfo=_U)),
    # 金曜 20:59:59 はまだ同じセッション
    (datetime(2026, 9, 25, 20, 59, 59, tzinfo=_U), datetime(2026, 9, 20, 21, 0, tzinfo=_U)),
    # 祝日 (2025-12-25 木) が週末と連結しない: 祝日明けの冬季 22:00
    (datetime(2025, 12, 26, 12, 0, tzinfo=_U), datetime(2025, 12, 25, 22, 0, tzinfo=_U)),
    # 2026-12-25 (金) は週末と連結: 日 27 の冬季 22:00
    (datetime(2026, 12, 28, 12, 0, tzinfo=_U), datetime(2026, 12, 27, 22, 0, tzinfo=_U)),
    # 2027-01-01 (金) も連結: 日 2027-01-03 の冬季 22:00
    (datetime(2027, 1, 4, 12, 0, tzinfo=_U), datetime(2027, 1, 3, 22, 0, tzinfo=_U)),
])
def test_session_start_is_last_closed_to_open_transition(now, expected):
    assert market_hours.session_start(now) == expected


def test_session_start_from_inside_joined_closure_is_previous_open():
    """連結休場中は閉場境界でなく直前の開場遷移を返す。"""
    now = datetime(2027, 1, 2, 12, 0, tzinfo=_U)
    assert market_hours.session_start(now) == datetime(2026, 12, 27, 22, 0, tzinfo=_U)


def test_session_start_raises_when_no_transition_is_found(monkeypatch):
    monkeypatch.setattr(market_hours, "is_market_open", lambda now: False)
    with pytest.raises(ValueError, match="no closed-to-open transition"):
        market_hours.session_start(datetime(2026, 9, 24, 12, 0, tzinfo=_U))


_W = timedelta(minutes=5)
_FRI_CLOSE = next_rollover(_dt(2026, 7, 24, 12))              # 金曜の閉場
_REOPEN = next_expected_trading_time(_FRI_CLOSE - _W, _W)     # 週明けの最初の足


def test_a_run_of_bars_continues_across_the_weekend():
    assert market_hours.continues_run(_FRI_CLOSE - _W, _REOPEN, _W)
    assert not market_hours.continues_run(_FRI_CLOSE - 2 * _W, _REOPEN, _W)    # 金曜の最後の足が無い
    assert not market_hours.continues_run(_FRI_CLOSE - _W, _REOPEN + _W, _W)   # 週明けの最初の足が無い


def test_a_run_of_bars_continues_across_a_holiday():
    close = next_rollover(_dt(2026, 12, 24, 12))              # 12/25 の取引日の始まり
    assert market_hours.continues_run(
        close - _W, next_expected_trading_time(close - _W, _W), _W)


def test_a_run_of_bars_does_not_continue_across_a_hole_in_open_hours():
    at = _dt(2026, 7, 22, 12)
    assert market_hours.continues_run(at, at + _W, _W)
    assert not market_hours.continues_run(at, at + 2 * _W, _W)
    assert not market_hours.continues_run(at, at, _W)
