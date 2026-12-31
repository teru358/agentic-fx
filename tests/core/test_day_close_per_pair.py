"""精算の時刻を銘柄ごとに置いたとき、保護・再生・採点・prompt がそれぞれの値を使う。

USDJPY と EURUSD に違う値 (20 分前と 40 分前) を置く。取り違えと配線漏れは
どちらかの銘柄の期待が外れる。
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agentic_fx.backtest.excess import Proposal, _ArrayFeed, _score_one
from agentic_fx.config import (ConfigError, PairRule, Settings, day_close_before,
                               load_settings, load_settings_text)
from agentic_fx.core import market_hours, sizing, time_cutover
from agentic_fx.core.contracts import Bar
from agentic_fx.core.paper_fills import day_close_deadline, price_offsets
from agentic_fx.datafeed.price_provider import _SPECS
from agentic_fx.setup import last_good
from agentic_fx.setup.settings_edit import edit_settings
from agentic_fx.setup.settings_migrate import migrate
from agentic_fx.store import order_protection, orders
from agentic_fx.store.db import connect, init_db

UTC = timezone.utc
EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "settings.yaml.example"
MINUTES = {"USDJPY": 20, "EURUSD": 40}
BEFORE = {pair: timedelta(minutes=value) for pair, value in MINUTES.items()}


def per_pair_settings(base=None) -> Settings:
    base = base or load_settings(EXAMPLE)
    settings = base.model_copy(deep=True)
    for pair, minutes in MINUTES.items():
        settings.risk.pair_rules[pair] = settings.risk.pair_rules[pair].model_copy(
            update={"day_close_before_min": minutes})
    settings.pairs = list(MINUTES)
    return settings


def _dt(*args):
    return datetime(*args, tzinfo=UTC)


# ---- 設定 --------------------------------------------------------------------

def _rule(**over):
    return {"sl_distance_min_pips": 5, "sl_distance_max_pips": 200,
            "assumed_spread_pips": 1.0, **over}


@pytest.mark.parametrize("minutes", [5, 10, 15, 45])
def test_setting_accepts_multiples_of_five_from_5_to_45(minutes):
    assert PairRule(**_rule(day_close_before_min=minutes)).day_close_before_min == minutes


@pytest.mark.parametrize("minutes", [0, 4, 7, 16, 46, 50, -5])
def test_setting_refuses_other_values(minutes):
    with pytest.raises(ValueError):
        PairRule(**_rule(day_close_before_min=minutes))


def test_default_is_fifteen_minutes_also_for_a_pair_without_rules():
    assert day_close_before(PairRule(**_rule())) == timedelta(minutes=15)
    assert day_close_before(None) == timedelta(minutes=15)


# ---- 再生の足の幅との組み合わせ ----------------------------------------------

def _text(base_interval, usdjpy=15, eurusd=15, version=11):
    """example の文書で、再生の足の幅と 2 銘柄の値だけを替える。EURUSD は取引しない銘柄。"""
    text = EXAMPLE.read_text(encoding="utf-8")
    for old, new in [('base_interval: "1m"', f'base_interval: "{base_interval}"'),
                     ("day_close_before_min: 15}", f"day_close_before_min: {usdjpy}}}"),
                     ("schema_version: 11", f"schema_version: {version}")]:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    eur = next(line for line in text.splitlines() if line.startswith("    EURUSD: {"))
    return text.replace(eur, eur.replace("}", f", day_close_before_min: {eurusd}}}", 1))


@pytest.mark.parametrize(("base", "usdjpy", "eurusd"), [
    ("1m", 20, 40), ("5m", 20, 40), ("1m", 15, 15), ("5m", 15, 15), ("15m", 15, 45),
])
def test_values_divisible_by_the_replay_bar_width_are_accepted(base, usdjpy, eurusd):
    load_settings_text(_text(base, usdjpy, eurusd))


@pytest.mark.parametrize(("usdjpy", "eurusd", "pair"), [
    (20, 15, "USDJPY"),       # 取引する銘柄
    (15, 40, "EURUSD"),       # pair_rules にだけある銘柄
])
def test_a_value_the_replay_bar_cannot_split_is_refused(usdjpy, eurusd, pair):
    with pytest.raises(ConfigError) as caught:
        load_settings_text(_text("15m", usdjpy, eurusd))
    message = str(caught.value)
    assert f"risk.pair_rules.{pair}.day_close_before_min" in message
    assert "15 の倍数" in message and "backtest.base_interval" in message and "5m" in message


def test_editing_the_settings_refuses_the_same_combination():
    result = edit_settings(_text("1m", 20), {"backtest.base_interval": "15m"})
    assert not result.ok and "day_close_before_min" in result.reason


def test_migration_refuses_the_same_combination():
    result = migrate(_text("15m", 20, version=9))
    assert not result.ok and "day_close_before_min" in result.reason


def test_startup_does_not_use_a_file_with_the_same_combination(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "config" / "settings.yaml").write_text(_text("15m", 20), encoding="utf-8")
    start = last_good.choose(tmp_path)
    assert start.running is None and start.error.startswith("afx: settings_invalid: ")


def test_startup_does_not_fall_back_to_a_record_with_the_same_combination(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "config" / "settings.yaml").write_text("x: [", encoding="utf-8")
    last_good.write_record(tmp_path, _text("5m", 20), _dt(2026, 12, 27))
    assert last_good.choose(tmp_path).running is not None      # 通る控えなら使う
    last_good.write_record(tmp_path, _text("15m", 20), _dt(2026, 12, 27))
    start = last_good.choose(tmp_path)
    assert start.running is None and start.error.startswith("afx: settings_invalid: ")


# ---- 期限の両側 (夏・冬・切替の週・金曜・祝日) ----------------------------------

@pytest.mark.parametrize("boundary", [
    _dt(2026, 7, 22, 21, 0),    # 夏
    _dt(2026, 12, 2, 22, 0),    # 冬
    _dt(2026, 3, 9, 21, 0),     # 夏時間へ切り替わった週の月曜
    _dt(2026, 11, 2, 22, 0),    # 冬時間へ切り替わった週の月曜
    _dt(2026, 7, 24, 21, 0),    # 金曜
    _dt(2026, 12, 25, 22, 0),   # 祝日 (区切りは同じ)
])
def test_deadline_on_both_sides(boundary):
    before = timedelta(minutes=15)
    deadline = boundary - before
    second = timedelta(seconds=1)
    for origin in (deadline - second, deadline, boundary - second):
        assert day_close_deadline(origin, before) == deadline
    assert day_close_deadline(boundary, before) > boundary


def test_cutover_keeps_the_old_rule_five_minutes_before():
    """切替の窓の中の旧規則は、銘柄の値でなく 5 分前のまま。"""
    t_c = _dt(2026, 11, 3, 21, 30)
    window = (t_c, _dt(2026, 11, 4, 22, 0))
    anchor = _dt(2026, 11, 3, 12, 0)
    for before in (timedelta(minutes=15), timedelta(minutes=45)):
        assert time_cutover.day_close_deadline(window, anchor, before) == _dt(2026, 11, 3, 20, 55)
        assert time_cutover.earliest_day_close_deadline(anchor, before) == _dt(2026, 11, 3, 20, 55)
    # 旧規則より新規則が早い夏は、新規則の期限が勝つ
    summer = _dt(2026, 7, 22, 12, 0)
    assert time_cutover.earliest_day_close_deadline(summer, timedelta(minutes=15)) \
        == _dt(2026, 7, 22, 20, 45)


def test_capture_records_the_value_of_each_pair(tmp_path):
    conn = connect(tmp_path / "c.db")
    init_db(conn)
    now = _dt(2026, 11, 4, 12, 0)
    for pair in MINUTES:
        orders.insert(conn, pair=pair, direction="long", entry_type="market", horizon="day",
                      status="open", now=now, requested_price=1.0, stop_loss=0.5,
                      take_profit=2.0, filled_at=now.isoformat())
    capture = time_cutover.build_capture(conn, now, now, lambda pair: BEFORE[pair])
    got = {row["pair"]: row["day_deadline"] for row in capture["orders"]}
    assert got["USDJPY"]["new"] == _dt(2026, 11, 4, 21, 40).isoformat()
    assert got["EURUSD"]["new"] == _dt(2026, 11, 4, 21, 20).isoformat()
    assert got["USDJPY"]["legacy"] == got["EURUSD"]["legacy"] \
        == _dt(2026, 11, 4, 20, 55).isoformat()


# ---- 保護 (scheduler が組み立てる reader) --------------------------------------

def test_protection_uses_the_value_of_the_order_pair(tmp_path, monkeypatch):
    from tests.core import test_scheduler

    monkeypatch.setattr(test_scheduler, "SETTINGS", per_pair_settings(test_scheduler.SETTINGS))
    env = test_scheduler.Env(tmp_path)
    now = test_scheduler.WED
    boundary = market_hours.next_rollover(now)
    for pair in MINUTES:
        oid = orders.insert(env.conn, pair=pair, direction="long", entry_type="market",
                            horizon="day", status="open", now=now, requested_price=1.0,
                            stop_loss=0.5, take_profit=2.0, filled_at=now.isoformat())
        look = env.sched.protection.held(orders.get(env.conn, oid), now + timedelta(minutes=1))
        assert look.deadline == boundary - BEFORE[pair], pair


# ---- 後着足の照合 -------------------------------------------------------------

def _reader(tmp_path):
    from agentic_fx.core.protection_reader import ProtectionReader

    conn = connect(tmp_path / "l.db")
    init_db(conn)
    reader = ProtectionReader(
        conn=conn, bars_from_fn=lambda *a: [], offsets_fn=lambda _bar: (0.0, 0.0),
        width=timedelta(minutes=1), before_fn=lambda pair: timedelta(minutes=15),
        deadline_fn=lambda opened, now, before: day_close_deadline(opened, before))
    return conn, reader


@pytest.mark.parametrize(("status", "saved", "expected"), [
    # 保存があれば必ずそれ (前に 16:55 で閉じた注文は食い違いにならない)
    ("closed", _dt(2026, 12, 2, 21, 55), _dt(2026, 12, 2, 21, 55)),
    ("closed", _dt(2026, 12, 2, 21, 30), _dt(2026, 12, 2, 21, 30)),
    # 保存の無い閉じた注文は 5 分前
    ("closed", None, _dt(2026, 12, 2, 21, 55)),
    ("closing", None, _dt(2026, 12, 2, 21, 55)),
    ("close_unknown", None, _dt(2026, 12, 2, 21, 55)),
    # 開いている注文は今の設定
    ("open", None, _dt(2026, 12, 2, 21, 45)),
])
def test_late_check_deadline_order(tmp_path, monkeypatch, status, saved, expected):
    from agentic_fx.core import protection_reader

    conn, reader = _reader(tmp_path)
    at = _dt(2026, 12, 2, 12, 0)
    oid = orders.insert(conn, pair="USDJPY", direction="long", entry_type="market",
                        horizon="day", status="open", now=at, requested_price=100.0,
                        stop_loss=99.0, take_profit=103.0, filled_at=at.isoformat())
    conn.execute("UPDATE orders SET status=? WHERE id=?", (status, oid))
    if saved is not None:
        order_protection.advance(conn, oid, now=at, deadline_at=saved)
    seen = []
    monkeypatch.setattr(protection_reader, "compare_late_bars",
                        lambda row, bars, **kw: seen.append(kw["deadline"]) or [])
    reader._late = lambda pair: [Bar("USDJPY", "1m", at, 100, 100, 100, 100, 1)]
    reader.late_differences(orders.get(conn, oid), at + timedelta(hours=12))
    assert seen == [expected]


def test_late_check_gives_a_swing_order_no_deadline(tmp_path, monkeypatch):
    from agentic_fx.core import protection_reader

    conn, reader = _reader(tmp_path)
    at = _dt(2026, 12, 2, 12, 0)
    oid = orders.insert(conn, pair="USDJPY", direction="long", entry_type="market",
                        horizon="swing", status="open", now=at, requested_price=100.0,
                        stop_loss=99.0, take_profit=103.0, filled_at=at.isoformat())
    conn.execute("UPDATE orders SET status='closed' WHERE id=?", (oid,))
    seen = []
    monkeypatch.setattr(protection_reader, "compare_late_bars",
                        lambda row, bars, **kw: seen.append(kw["deadline"]) or [])
    reader._late = lambda pair: [Bar("USDJPY", "1m", at, 100, 100, 100, 100, 1)]
    reader.late_differences(orders.get(conn, oid), at + timedelta(hours=12))
    assert seen == [None]


# ---- 再生 ---------------------------------------------------------------------

@pytest.mark.parametrize("symbol", list(MINUTES))
def test_replay_closes_at_the_value_of_the_replayed_pair(tmp_path, symbol):
    from agentic_fx.store import ohlcv
    from agentic_fx.backtest.runner import run_replay
    from tests.backtest.factories import DATASET_1M, SETTINGS, WED, _conn, _row_at

    settings = per_pair_settings(SETTINGS).model_copy(update={"account_currency": "USD"
                                                              if symbol == "EURUSD" else "JPY"})
    hist = _conn(tmp_path)
    start = WED + timedelta(hours=7)                    # 19:00 UTC
    ohlcv.import_history_bars(hist, [
        _row_at(start + timedelta(minutes=i), o=1.5, h=1.6, l=1.4, c=1.5, symbol=symbol)
        for i in range(150)], source="dukascopy")
    fired = []

    def source(bar):
        if fired:
            return None
        fired.append(bar.ts)
        return {"action": "open", "pair": symbol, "direction": "long", "entry_type": "market",
                "horizon": "day", "stop_loss": 1.0 if symbol == "EURUSD" else 0.5,
                "take_profit": 4.5, "reasoning": "t"}

    for pair in MINUTES:
        settings.risk.pair_rules[pair] = settings.risk.pair_rules[pair].model_copy(
            update={"sl_distance_max_pips": 1_000_000})
    res = run_replay(settings, symbol=symbol, dataset=DATASET_1M, start=start,
                     end=start + timedelta(minutes=150), intent_source=source,
                     eval_timeframe="1h", history_conn=hist)
    (order,) = res.orders
    assert (order["status"], order["close_reason"]) == ("closed", "day_rollover")
    deadline = _dt(2026, 7, 22, 21, 0) - BEFORE[symbol]
    closed = datetime.fromisoformat(order["closed_at"])
    assert deadline <= closed <= deadline + timedelta(minutes=2), closed


def test_live_and_replay_close_the_same_position_at_the_same_bar_and_price(tmp_path, monkeypatch):
    """同じ 1m 足と同じ設定なら、稼働中の scheduler と再生は同じ足の同じ価格で精算する。"""
    from agentic_fx.backtest.runner import run_replay
    from agentic_fx.store import ohlcv
    from tests.backtest.factories import DATASET_1M, SETTINGS, WED, _conn, _row_at
    from tests.core import test_scheduler
    from tests.core.test_scheduler_protection import World

    settings = per_pair_settings(SETTINGS)
    start = WED + timedelta(hours=7)                    # 19:00 UTC
    prices = [148.0 + i * 0.001 for i in range(150)]    # 足が違えば価格も違う

    hist = _conn(tmp_path)
    ohlcv.import_history_bars(hist, [
        _row_at(start + timedelta(minutes=i), o=p, h=p, l=p, c=p)
        for i, p in enumerate(prices)], source="dukascopy")
    fired = []

    def source(bar):
        if fired:
            return None
        fired.append(bar.ts)
        return {"action": "open", "pair": "USDJPY", "direction": "long",
                "entry_type": "market", "horizon": "day", "stop_loss": 147.0,
                "take_profit": 150.0, "reasoning": "t"}

    res = run_replay(settings, symbol="USDJPY", dataset=DATASET_1M, start=start,
                     end=start + timedelta(minutes=150), intent_source=source,
                     eval_timeframe="1h", history_conn=hist)
    (replayed,) = res.orders

    monkeypatch.setattr(test_scheduler, "SETTINGS", per_pair_settings(test_scheduler.SETTINGS))
    (tmp_path / "live").mkdir()
    filled = datetime.fromisoformat(replayed["filled_at"])
    world = World(tmp_path / "live", base=filled)
    oid = world.held(at=filled, horizon="day", sl=147.0, tp=150.0)
    for i, price in enumerate(prices):
        world.add(start + timedelta(minutes=i), price)
    now = filled
    while now < start + timedelta(minutes=150) and world.row(oid)["status"] == "open":
        now += timedelta(minutes=1)
        world.tick(now)
    live = world.row(oid)

    deadline = _dt(2026, 7, 22, 21, 0) - BEFORE["USDJPY"]
    assert (live["close_reason"], replayed["close_reason"]) == ("day_rollover", "day_rollover")
    assert world.mark(oid)["close_price_at"] == deadline
    assert deadline <= datetime.fromisoformat(replayed["closed_at"]) <= deadline + timedelta(minutes=2)
    assert live["close_price"] == pytest.approx(replayed["close_price"])


# ---- 上乗せの採点 -------------------------------------------------------------

@pytest.mark.parametrize("pair", list(MINUTES))
def test_both_excess_scorers_use_the_value_of_the_pair(pair):
    width = timedelta(minutes=5)
    start = _dt(2026, 7, 22, 18, 0)
    # 終値が 1 本ごとに上がるので、決済の足がずれると R が変わる
    bars = [Bar(pair, "5m", start + i * width, 100 + i, 100 + i + .5, 100 + i - .5,
                100 + i + .25, 1, spread=0) for i in range(48)]
    by_time = {b.ts: b for b in bars}
    feed = SimpleNamespace(_ordered=bars, latest_completed=lambda t: by_time.get(t - width))
    rule = per_pair_settings().risk.pair_rules[pair]
    proposal = Proposal(pair, start, "long", "market", 50.0, 500.0, 100.25)
    single = _score_one(proposal, feed, width, "test", rule, _SPECS[pair])
    (array,) = _ArrayFeed(feed, width, "test", rule, _SPECS[pair]).score([proposal])
    deadline = _dt(2026, 7, 22, 21, 0) - BEFORE[pair]
    first_after = next(b for b in bars if b.ts >= deadline)
    spread, _ = sizing.bar_spread(bars[0], rule, _SPECS[pair])
    bid, ask = price_offsets("test", spread)
    exit_spread, _ = sizing.bar_spread(first_after, rule, _SPECS[pair])
    entry = bars[0].close + ask
    expected = (first_after.open + price_offsets("test", exit_spread)[0] - entry) / (entry - 50.0)
    assert single.r == pytest.approx(expected)
    assert array.r == pytest.approx(expected)


def test_a_replay_width_that_splits_the_deadline_is_refused(tmp_path):
    """足の幅は設定と別に渡せる。期限が足の途中に来る組は、再生も上乗せの採点もしない。"""
    from agentic_fx.backtest.dataset import HistoryDataset
    from agentic_fx.backtest.excess import measure_excess
    from agentic_fx.backtest.runner import run_replay
    from tests.backtest.factories import SETTINGS, WED, _conn

    settings, hist = per_pair_settings(SETTINGS), _conn(tmp_path)
    wide = HistoryDataset(source="dukascopy", base_interval="15m")
    end = WED + timedelta(hours=8)
    with pytest.raises(ValueError, match="day_close_before_min"):
        run_replay(settings, symbol="USDJPY", dataset=wide, start=WED, end=end,
                   intent_source=lambda bar: None, eval_timeframe="1h", history_conn=hist)
    with pytest.raises(ValueError, match="day_close_before_min"):
        measure_excess([], history_conn=hist, settings=settings, dataset=wide,
                       pairs=["USDJPY"], eval_timeframe="1h", start=WED, end=end,
                       content_hash="h")


# ---- signal の採点 ------------------------------------------------------------

def _shadow_row(pair, decided):
    import json
    return {"id": 1, "pair": pair, "pip_size": 0.01, "spread_pips": 1.0,
            "decided_at": decided.isoformat(), "state": "pending_entry", "set_id": None,
            "entry_price": None, "entry_at": None,
            "payload_json": json.dumps({"direction": "long", "entry_type": "market",
                                        "stop_loss": 99.0, "take_profit": 103.0})}


def test_service_wires_the_value_of_each_pair_into_the_shadow_worker(tmp_path):
    """build_app が組んだ worker が、銘柄ごとの期限で「約定なし」を分ける。"""
    from unittest.mock import patch

    from agentic_fx.core.econ_slice_worker import _EmptyPlan
    from tests.test_service_time_cutover import _build as _app, _init

    _init(tmp_path)
    path = tmp_path / "config" / "settings.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["pairs"] = ["USDJPY"]
    for pair, minutes in MINUTES.items():
        raw["risk"]["pair_rules"][pair]["day_close_before_min"] = minutes
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    app = _app(tmp_path, _dt(2026, 7, 22, 12, 0))
    decided = _dt(2026, 7, 22, 20, 30)      # NY 16:30。16:20 の後で 16:40 の前
    plans = {pair: app.econ_worker._shadow_plan(_shadow_row(pair, decided),
                                                _dt(2026, 7, 22, 20, 35))
             for pair in MINUTES}
    assert plans["USDJPY"] is None          # まだ期限の前で、確定を待つ
    assert isinstance(plans["EURUSD"], _EmptyPlan)
    assert app.scheduler.protection._before("EURUSD") == BEFORE["EURUSD"]


# ---- 定時の判断の prompt ------------------------------------------------------

def test_prompt_shows_one_line_per_pair_when_the_values_differ(tmp_path):
    from tests.loops.test_trade_loop import _loop

    _, loop, _, _ = _loop(tmp_path, [])
    loop.settings = per_pair_settings(loop.settings)
    prompt = loop._build_prompt("system", _dt(2026, 7, 22, 20, 30))
    section = prompt.split("## day 建玉期限\n")[1].split("\n\n")[0]
    usd, eur = section.splitlines()
    assert usd.startswith("USDJPY: day 建玉の強制決済 20:40:00 UTC (残り 10 分")
    assert eur.startswith("EURUSD: 当日の day 期限 20:20:00 UTC は経過")
    assert "21:00 UTC より前" in eur


def test_prompt_shows_one_line_when_the_values_are_the_same(tmp_path):
    from tests.loops.test_trade_loop import _loop

    _, loop, _, _ = _loop(tmp_path, [])
    loop.settings = loop.settings.model_copy(deep=True)
    loop.settings.pairs = ["USDJPY", "EURUSD"]
    prompt = loop._build_prompt("system", _dt(2026, 7, 22, 20, 30))
    section = prompt.split("## day 建玉期限\n")[1].split("\n\n")[0]
    assert len(section.splitlines()) == 1
    assert section.startswith("day 建玉の強制決済 20:45:00 UTC (残り 15 分")


def test_prompt_keeps_a_day_line_when_no_pair_is_traded(tmp_path):
    from tests.loops.test_trade_loop import _loop

    _, loop, _, _ = _loop(tmp_path, [])
    loop.settings = loop.settings.model_copy(deep=True)
    loop.settings.pairs = []
    prompt = loop._build_prompt("system", _dt(2026, 7, 22, 20, 30))
    section = prompt.split("## day 建玉期限\n")[1].split("\n\n")[0]
    assert section.startswith("day 建玉の強制決済 20:45:00 UTC")


def test_prompt_shows_the_pair_of_a_held_day_order_outside_the_traded_pairs(tmp_path):
    from tests.loops.test_trade_loop import _loop

    _, loop, _, _ = _loop(tmp_path, [])
    loop.settings = per_pair_settings(loop.settings)
    loop.settings.pairs = ["USDJPY"]
    now = _dt(2026, 7, 22, 20, 30)
    orders.insert(loop.conn, pair="EURUSD", direction="long", entry_type="limit",
                  horizon="day", status="pending_fill", now=now, requested_price=1.0,
                  stop_loss=0.5, take_profit=2.0)
    prompt = loop._build_prompt("system", now)
    section = prompt.split("## day 建玉期限\n")[1].split("\n\n")[0]
    usd, eur = section.splitlines()
    assert usd.startswith("USDJPY: ") and "20:40:00" in usd
    assert eur.startswith("EURUSD: ") and "20:20:00" in eur


@pytest.mark.parametrize(("horizon", "status"), [("swing", "open"), ("day", "closed")])
def test_prompt_adds_no_line_for_orders_without_a_coming_day_close(tmp_path, horizon, status):
    from tests.loops.test_trade_loop import _loop

    _, loop, _, _ = _loop(tmp_path, [])
    loop.settings = per_pair_settings(loop.settings)
    loop.settings.pairs = ["USDJPY"]
    now = _dt(2026, 7, 22, 20, 30)
    orders.insert(loop.conn, pair="EURUSD", direction="long", entry_type="market",
                  horizon=horizon, status=status, now=now, requested_price=1.0,
                  stop_loss=0.5, take_profit=2.0)
    prompt = loop._build_prompt("system", now)
    section = prompt.split("## day 建玉期限\n")[1].split("\n\n")[0]
    assert "EURUSD" not in section and len(section.splitlines()) == 1


# ---- 監理の設定の表示 ---------------------------------------------------------

def test_settings_view_shows_the_value_of_each_pair(tmp_path):
    from agentic_fx.ops.mcp_server import settings_view as mcp_view
    from agentic_fx.ops.settings_view import SettingsView

    settings = per_pair_settings()
    running = SimpleNamespace(settings=settings, fallback=None, sha256="x", text="")
    view = SettingsView(tmp_path, running, connect=lambda: None,
                        clock=lambda: _dt(2026, 7, 22, 0, 0))
    shown = view.config()
    assert shown["day_close_before_min"] == MINUTES
    assert mcp_view(shown)["day_close_before_min"] == MINUTES


# ---- 過去の記録 ---------------------------------------------------------------

def test_overdue_deadline_uses_the_day_boundary_not_the_setting():
    from agentic_fx.store.ohlcv_slices import FINALIZE_GRACE
    from agentic_fx.store.signal_forward import shadow_deadline

    decided = _dt(2026, 7, 22, 12, 0)
    boundary = _dt(2026, 7, 22, 21, 0)
    assert shadow_deadline("market", decided, None) == boundary + FINALIZE_GRACE
    assert shadow_deadline("limit", decided, decided + timedelta(hours=1)) \
        == boundary + FINALIZE_GRACE
    assert shadow_deadline("limit", decided, None) == boundary + FINALIZE_GRACE


def test_replay_rules_version():
    from agentic_fx.backtest.metrics import REPLAY_RULES
    assert REPLAY_RULES == 7
