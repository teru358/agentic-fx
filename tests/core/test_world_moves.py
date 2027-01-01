"""世界の値動き: 終値の選び方、式、期限、大きさ、表示。"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.core import market_map_build, world_moves
from agentic_fx.core.market_hours import is_market_open
from agentic_fx.ops.market_map_view import ASSETS_MISSING, ASSETS_NOTE, _assets
from agentic_fx.ops.mcp_server import MAX_RESPONSE_BYTES, _market_result, _size
from agentic_fx.store import world_moves as world_closes
from agentic_fx.store.db import connect, init_db
from tests.market_map_fixtures import SYMBOLS

UTC = timezone.utc
HOUR, DAY = timedelta(hours=1), timedelta(days=1)
FIVE = timedelta(minutes=5)
END = datetime(2026, 7, 22, 12, tzinfo=UTC)                     # 水曜
#: 冬時間の週末。金曜の閉場と日曜の開場
CLOSE = datetime(2026, 12, 18, 22, tzinfo=UTC)
REOPEN = datetime(2026, 12, 20, 22, tzinfo=UTC)
SEVEN = tuple(SYMBOLS)


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "world.db")
    init_db(c)
    yield c
    c.close()


def _asset(conn, symbol, end, price):
    """`end` に終わる 5 分足。"""
    conn.execute("INSERT INTO ohlcv_history VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (symbol, "5m", (end - FIVE).isoformat(), price, price, price, price, 1, "mt5",
                  None))


def _currencies(conn, end, prices=None, skip=()):
    """`end` に終わる 7 通貨の 1 時間足。"""
    for currency, symbol in SYMBOLS.items():
        if currency in skip:
            continue
        price = (prices or {}).get(currency, 1.0)
        conn.execute("INSERT INTO market_map_bars VALUES (?,?,?,?,?,?,?,?,?)",
                     (symbol, (end - HOUR).isoformat(), price, price, price, price, 1, None,
                      end.isoformat()))


def _load(conn, *watch, now=END, currencies=SYMBOLS, monotonic=time.monotonic):
    conn.commit()
    return market_map_build._assets(
        conn, watch_symbols=list(watch), currencies=currencies, interval="5m", now=now,
        run_deadline=math.inf, monotonic=monotonic)


def _reader(bars: dict[datetime, float]):
    def read(symbol, first_end, last_end):
        found = [t for t in bars if first_end <= t <= last_end]
        return (max(found), bars[max(found)]) if found else None
    return read


# ---------------------------------------------------------------- 値段の決まり

@pytest.mark.parametrize("t,expected", [
    (CLOSE, CLOSE),
    (CLOSE + DAY, CLOSE),
    (REOPEN, CLOSE),                        # 開場の時刻に終わる足は、閉場中の足
    (REOPEN + HOUR, REOPEN + HOUR),
], ids=["close", "weekend", "reopen", "first-hour"])
def test_the_price_around_the_weekend(t, expected):
    read = _reader({CLOSE - HOUR: 1.0, CLOSE: 2.0, REOPEN + HOUR: 3.0})
    assert world_moves.price_at(read, "X", t)[0] == expected


def test_the_first_hour_without_a_bar_has_no_price():
    read = _reader({CLOSE: 2.0, REOPEN + 2 * HOUR: 3.0})
    assert world_moves.price_at(read, "X", REOPEN + HOUR) is None


@pytest.mark.parametrize("t", [CLOSE, REOPEN])
def test_the_price_before_the_close_reaches_back_two_hours(t):
    assert world_moves.price_at(_reader({CLOSE - 2 * HOUR: 1.0}), "X", t)[0] == CLOSE - 2 * HOUR
    assert world_moves.price_at(_reader({CLOSE - 2 * HOUR - FIVE: 1.0}), "X", t) is None


# ---------------------------------------------------------------- 式

def test_the_average_of_eight_currencies():
    legs = dict.fromkeys(SEVEN, 0.0) | {"JPY": math.log(0.9)}
    history = [math.log(1.05)] * 40
    nikkei = world_moves.movement(math.log(1.1), "JPY", legs, history)
    assert nikkei["average_change"] == pytest.approx(math.log(1.1) + math.log(0.9) * 7 / 8)
    assert nikkei["vs_usual"] == pytest.approx(math.log(1.1) / math.log(1.05))
    assert nikkei["direction"] == "up"
    gold = world_moves.movement(math.log(1.1), "USD", legs, history)
    assert gold["average_change"] == pytest.approx(math.log(1.1) - math.log(0.9) / 8)


def test_what_cannot_be_known():
    legs = dict.fromkeys(SEVEN, 0.0)
    assert world_moves.movement(None, "USD", legs, []) == {"reason": "missing_price"}
    short = world_moves.movement(0.1, "USD", {}, [1.0] * 39)
    assert short["reason"] == "missing_currency" and short["average_change"] is None
    assert short["usual_reason"] == "insufficient_history"
    assert world_moves.movement(0.1, "USD", legs, [0.0] * 40)["usual_reason"] == "zero_median"
    assert world_moves.movement(0.1, "USD", legs, [1.0] * 40)["direction"] == "flat"


@pytest.mark.parametrize("sign,name", [(1, "up"), (-1, "down")])
def test_the_direction_starts_at_half_the_usual(sign, name):
    def direction(size):
        return world_moves.movement(sign * size, "USD", dict.fromkeys(SEVEN, 0.0),
                                    [1.0] * 40)["direction"]
    assert [direction(size) for size in (0.49, 0.5, 0.51)] == ["flat", name, name]


def test_the_sixty_weekdays():
    dates = world_moves.weekdays_before(datetime(2026, 7, 27, 12, tzinfo=UTC))   # 月曜
    assert len(dates) == 60 and dates[0] == datetime(2026, 7, 24, 12, tzinfo=UTC)
    assert all(d.weekday() < 5 and d.hour == 12 for d in dates)


# ---------------------------------------------------------------- DB の足から

def test_gold_and_nikkei_by_hand(conn):
    for symbol in ("XAUUSD", "JP225"):
        _asset(conn, symbol, END - DAY, 100.0)
        _asset(conn, symbol, END, 110.0)
    _currencies(conn, END - DAY, {"JPY": 150.0, "EUR": 1.0})
    _currencies(conn, END, {"JPY": 165.0, "EUR": 1.02})
    items = _load(conn, "XAUUSD", "JP225")["items"]
    yen, euro = -math.log(1.1), math.log(1.02)
    average = (yen + euro) / 8
    gold, nikkei = (items[s]["periods"]["24h"] for s in ("XAUUSD", "JP225"))
    assert gold["change"] == nikkei["change"] == pytest.approx(math.log(1.1))
    assert gold["average_change"] == pytest.approx(math.log(1.1) - average)
    assert nikkei["average_change"] == pytest.approx(math.log(1.1) + yen - average)
    assert items["XAUUSD"]["end"] == END.isoformat()
    assert gold["start_price_at"] == (END - DAY).isoformat()
    assert gold["end_price_at"] == END.isoformat()


def test_no_bar_after_the_time_is_used(conn):
    start = END - DAY
    _asset(conn, "XAUUSD", start - 6 * FIVE, 100.0)
    _asset(conn, "XAUUSD", start + 6 * FIVE, 999.0)
    _asset(conn, "XAUUSD", END, 110.0)
    _asset(conn, "XAUUSD", END + 6 * FIVE, 900.0)
    _currencies(conn, start - HOUR, {"EUR": 1.0})
    _currencies(conn, start + HOUR, {"EUR": 5.0})
    _currencies(conn, END, {"EUR": 1.02})
    gold = _load(conn, "XAUUSD", now=END + HOUR)["items"]["XAUUSD"]["periods"]["24h"]
    assert gold["start_price_at"] == (start - 6 * FIVE).isoformat()
    assert gold["change"] == pytest.approx(math.log(1.1))
    assert gold["average_change"] == pytest.approx(math.log(1.1) - math.log(1.02) / 8)


@pytest.mark.parametrize("late", ["asset", "currency"])
def test_the_end_is_the_hour_both_have(conn, late):
    for t in (END - DAY, END - HOUR, END):
        if late != "asset" or t != END:
            _asset(conn, "XAUUSD", t, 100.0)
        _currencies(conn, t, skip=("CHF",) if late == "currency" and t == END else ())
    item = _load(conn, "XAUUSD", now=END + HOUR)["items"]["XAUUSD"]
    assert item["end"] == (END - HOUR).isoformat()
    assert item["periods"]["24h"]["end_price_at"] == item["end"]


@pytest.mark.parametrize("end,now", [
    (END - DAY, END),
    # 金曜の閉場の 14 時間前から、月曜の開場の 10 時間後まで
    (CLOSE - 14 * HOUR, REOPEN + 10 * HOUR),
], ids=["weekday", "weekend"])
def test_the_end_is_searched_for_24_open_hours(conn, end, now):
    _asset(conn, "XAUUSD", end, 100.0)
    _currencies(conn, end)
    assert _load(conn, "XAUUSD", now=now)["items"]["XAUUSD"]["end"] == end.isoformat()
    assert _load(conn, "XAUUSD", now=now + HOUR)["items"]["XAUUSD"]["reason"] == "missing_common_end"


def test_a_weekend_and_a_missing_start(conn):
    friday = datetime(2026, 7, 24, 21, tzinfo=UTC)
    end = datetime(2026, 7, 27, 21, tzinfo=UTC)       # 24 時間前は、日曜の開場の時刻
    for t, value in ((friday, 100.0), (end, 110.0)):
        _asset(conn, "XAUUSD", t, value)
        _currencies(conn, t)
    periods = _load(conn, "XAUUSD", now=end)["items"]["XAUUSD"]["periods"]
    assert periods["24h"]["start_price_at"] == friday.isoformat()
    assert periods["24h"]["change"] == pytest.approx(math.log(1.1))
    assert periods["7d"]["reason"] == "missing_price"
    assert periods["7d"]["start_price_at"] is None


def test_a_currency_missing_at_the_start(conn):
    _asset(conn, "XAUUSD", END - DAY, 100.0)
    _asset(conn, "XAUUSD", END, 110.0)
    _currencies(conn, END - DAY, skip=("CHF",))
    _currencies(conn, END)
    period = _load(conn, "XAUUSD")["items"]["XAUUSD"]["periods"]["24h"]
    assert period["reason"] == "missing_currency" and period["average_change"] is None
    assert period["change"] == pytest.approx(math.log(1.1))
    fewer = {k: v for k, v in SYMBOLS.items() if k != "JPY"}
    assert _load(conn, "XAUUSD", currencies=fewer)["items"]["XAUUSD"]["reason"] == "missing_currency"


@pytest.mark.parametrize("slope", [0.001, 0.0])
def test_the_usual_size_from_the_history(conn, slope):
    for hour in range(100 * 24):
        t = END - hour * HOUR
        if is_market_open(t - FIVE):
            _asset(conn, "XAUUSD", t, math.exp(-hour * slope))
    for t in (END - DAY, END):
        _currencies(conn, t)
    period = _load(conn, "XAUUSD")["items"]["XAUUSD"]["periods"]["24h"]
    if slope:
        assert period["vs_usual"] == pytest.approx(1.0)
    else:
        assert period["usual_reason"] == "zero_median"


# ---------------------------------------------------------------- 期限

def test_the_deadline_is_checked_at_every_read():
    reads, checks = [], []

    def read(symbol, first_end, last_end):
        reads.append(symbol)
        return last_end, 100.0

    def check():
        checks.append(1)
        if len(checks) > 5:
            raise TimeoutError

    with pytest.raises(TimeoutError):
        world_moves.calculate(read, read, watch_symbols=["XAUUSD"], currencies=SYMBOLS,
                              now=END, check=check)
    assert len(reads) == 5


def test_a_statement_past_the_deadline_is_stopped_and_the_handler_removed(conn):
    heavy = ("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<100000) "
             "SELECT count(*) FROM n")
    with pytest.raises(TimeoutError):
        with world_closes.closes(conn, interval="5m", expired=lambda: True):
            conn.execute(heavy).fetchone()
    assert conn.execute(heavy).fetchone()[0] == 100000
    with pytest.raises(sqlite3.OperationalError):
        with world_closes.closes(conn, interval="5m", expired=lambda: False):
            conn.execute("SELECT * FROM no_such_table")
    # SQLite を経ずに作られた例外は、番号の欄を持たない
    with pytest.raises(sqlite3.OperationalError):
        with world_closes.closes(conn, interval="5m", expired=lambda: False):
            raise sqlite3.OperationalError("refused")


def test_the_deadline_gives_a_fixed_reason_and_removes_the_handler(conn):
    ticks = iter(range(0, 1000, 3))
    assert _load(conn, "XAUUSD", monotonic=lambda: next(ticks)) == {
        "version": 1, "reason": "deadline"}
    assert conn.execute(
        "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<100000) "
        "SELECT count(*) FROM n").fetchone()[0] == 100000


# ---------------------------------------------------------------- 大きさ

def _worst(history: bool, currency: bool):
    """4 銘柄 × 2 期間。数値の字が長くなる値で埋める。"""
    def read_asset(symbol, first_end, last_end):
        if not history and last_end < END - 8 * DAY:
            return None
        # 起点ごとに違う、ごく小さい変化
        return last_end - timedelta(minutes=7), 1.0 - (END - last_end) / DAY * 1.2345678912345e-6

    def read_currency(symbol, first_end, last_end):
        if not currency and last_end < END:
            return None
        return last_end, 1.0 - (END - last_end) / DAY * 7.654321987654e-6

    return world_moves.calculate(
        read_asset, read_currency, watch_symbols=list(world_moves.ASSETS), currencies=SYMBOLS,
        now=END, check=lambda: None)


@pytest.mark.parametrize("history,currency", [(True, True), (False, False), (False, True),
                                              (True, False)])
def test_the_largest_shape_fits(history, currency):
    assets = _worst(history, currency)
    assert set(assets["items"]) == set(world_moves.ASSETS)
    assert all(len(item["periods"]) == 2 for item in assets["items"].values())
    assert len(json.dumps(assets, ensure_ascii=False).encode()) <= 4096
    response = _market_result({"assets": _assets(assets, END, UTC)})
    assert _size(response) <= MAX_RESPONSE_BYTES and "truncated" not in response


def test_too_large_is_replaced_by_the_reason(monkeypatch):
    monkeypatch.setattr(world_moves, "MAX_BYTES", 100)
    assert _worst(True, True) == {"version": 1, "reason": "too_large"}


# ---------------------------------------------------------------- 表示

def _stored(end):
    period = {"change": 0.012345678, "average_change": -0.001, "vs_usual": 1.23456,
              "direction": "up", "start_price_at": (end - DAY).isoformat(),
              "end_price_at": end.isoformat()}
    return {"version": 1, "items": {"XAUUSD": {
        "group": "金", "currency": "USD", "end": end.isoformat(), "periods": {"24h": period}}}}


def test_the_values_are_shown_in_percent():
    period = _assets(_stored(END), END, UTC)["items"]["XAUUSD"]["periods"]["24h"]
    assert period["change_pct"] == 1.2422 and period["average_change_pct"] == -0.1
    assert period["vs_usual"] == 1.23
    assert period["end_price_at"]["utc"] == END.isoformat()
    assert not {"change", "average_change"} & set(period)


@pytest.mark.parametrize("end,now,group", [
    (END, END + timedelta(hours=2, minutes=59), "items"),
    (END, END + 3 * HOUR, "delayed"),
    (CLOSE - HOUR, CLOSE + DAY, "items"),                   # 閉場中は開場の時間で数える
    (CLOSE - 3 * HOUR, CLOSE + DAY, "delayed"),
    (CLOSE, REOPEN + HOUR, "delayed"),                      # 開場中は暦の時間
])
def test_the_age_is_counted_when_viewed(end, now, group):
    view = _assets(_stored(end), now, UTC)
    assert list(view[group]) == ["XAUUSD"]
    assert view[group]["XAUUSD"]["end"]["utc"] == end.isoformat()
    assert ("delayed_name" in view) == (group == "delayed")


def test_only_the_fixed_texts_keep_their_punctuation():
    assert _assets(None, END, UTC) == {"message": ASSETS_MISSING}
    outside = "外の文。https://user:pass@example.com/private"
    result = _market_result({"assets": {"note": ASSETS_NOTE, "other": outside,
                                        "near": ASSETS_NOTE + "外の文。",
                                        "items": {"XAUUSD": {"group": outside}}}})
    assert result["assets"]["note"] == ASSETS_NOTE
    text = json.dumps(result, ensure_ascii=False)
    assert "外の文。" not in text and "user:pass" not in text
    assert result["assets"]["near"] != ASSETS_NOTE + "外の文。"
