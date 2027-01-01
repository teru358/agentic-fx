"""見取り図の価格は、取引判断・signal・改善・振り返り・評価用の写しに渡らず、銘柄の一覧も広げない。

表の読み取りを拒む authorizer をすべての接続に付けて、それぞれの既存の一巡を動かす。
"""
from __future__ import annotations

import ast
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from agentic_fx import symbols
from agentic_fx.backtest import analysis, eval_input, history_sync
from agentic_fx.config import Settings
from agentic_fx.core import history_reference, market_map_fetch
from agentic_fx.store import market_maps
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.market_map_bars import Progress, insert_bars, save_progress
from agentic_fx.ops import mcp_server
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.tools import market_tools
from tests import test_e2e_plugin_signal
from tests.loops import test_improve_e2e, test_reflection_cycle, test_trade_loop
from tests.loops.test_improve_e2e import improve_env  # noqa: F401 - fixture

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "agentic_fx"
NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
TABLES = ("market_map_bars", "market_map_progress", "market_maps")


@pytest.fixture
def deny(monkeypatch):
    """呼んだ後に使う接続で 3 表の読み取りを拒み、試みを集める。

    表と索引を作る文も列を読むので、DB を作ってから呼ぶ。
    """
    attempts: list[tuple] = []
    real = sqlite3.connect

    def authorizer(action, arg1, arg2, database, trigger):
        if action == sqlite3.SQLITE_READ and arg1 in TABLES:
            attempts.append((arg1, arg2))
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def start(*already_open):
        def guarded(*args, **kwargs):
            conn = real(*args, **kwargs)
            conn.set_authorizer(authorizer)
            return conn

        monkeypatch.setattr(sqlite3, "connect", guarded)
        for conn in already_open:
            conn.set_authorizer(authorizer)
            for table in TABLES:
                with pytest.raises(sqlite3.DatabaseError, match="prohibited"):
                    conn.execute(f"SELECT * FROM {table}")
        attempts.clear()
        return attempts

    return start


def _created(path: Path) -> None:
    conn = connect(path)
    init_db(conn)
    conn.close()


@pytest.mark.parametrize("name,run", [
    ("t.db", test_trade_loop.test_hold_mission_recorded),
    ("t.db", test_reflection_cycle.test_creates_reflection_for_closed),
], ids=["trade", "reflection"])
def test_the_decision_and_the_reflection_do_not_read_the_tables(tmp_path, deny, name, run):
    _created(tmp_path / name)
    probe = connect(tmp_path / name)
    attempts = deny(probe)
    run(tmp_path)
    assert attempts == []


def test_the_signal_and_its_decision_do_not_read_the_tables(tmp_path, deny, monkeypatch):
    """起動 (表を作る) の後から拒み、signal の生成と、その判断までを動かす。"""
    build = test_e2e_plugin_signal._build_app
    watched = []

    def build_then_deny(*args, **kwargs):
        app = build(*args, **kwargs)
        opened = [v for v in vars(app).values() if isinstance(v, sqlite3.Connection)]
        watched.append(deny(*opened))
        return app

    monkeypatch.setattr(test_e2e_plugin_signal, "_build_app", build_then_deny)
    test_e2e_plugin_signal.test_approved_strategy_signal_starts_dedicated_mission(tmp_path)
    assert watched == [[]]


def test_the_improve_run_does_not_read_the_tables(improve_env, deny):  # noqa: F811
    app, _ = improve_env
    opened = [v for v in vars(app).values() if isinstance(v, sqlite3.Connection)]
    assert app.conn_core in opened
    attempts = deny(*opened)
    test_improve_e2e.test_full_cycle_discovery_to_backlog_transition(improve_env)
    assert attempts == []


def test_the_history_copy_given_to_the_improve_run_has_no_market_map(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    progress = Progress("RECORDEDSYMBOL")
    insert_bars(conn, progress, [(NOW.isoformat(), 1, 1, 1, 1, 1, None)],
                received_at=NOW.isoformat())
    save_progress(conn, progress)
    market_maps.insert(conn, created_at=NOW.isoformat(), last_bar_at=NOW.isoformat(),
                       result={"rules_version": 1, "strength": {}, "mark": "RECORDEDMAP"},
                       quotes={})
    conn.execute(
        "INSERT INTO ohlcv_history (symbol, interval, bar_time, source, open, high, low, "
        "close, volume) VALUES ('USDJPY', '1m', ?, 'mt5', 1, 1, 1, 1, 1)", (NOW.isoformat(),))
    conn.commit()
    copy = eval_input.capture(conn, eval_now=NOW)
    try:
        assert b"RECORDEDSYMBOL" not in copy.db_path.read_bytes()
        assert b"RECORDEDMAP" not in copy.db_path.read_bytes()
        restored = sqlite3.connect(copy.db_path)
        tables = {r[0] for r in restored.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        restored.close()
        assert "ohlcv_history" in tables and not tables & set(TABLES)
    finally:
        copy.release()


def _settings(market_map: dict) -> Settings:
    raw = yaml.safe_load((ROOT / "config" / "settings.yaml.example").read_text(encoding="utf-8"))
    raw["market_map"] = {"symbols": market_map}
    return Settings.model_validate(raw)


def test_a_market_map_symbol_joins_no_list_of_symbols():
    settings, without = _settings({"GBP": "GBPUSD"}), _settings({})
    assert "GBPUSD" not in settings.pairs
    lists = [
        lambda s: list(s.pairs), lambda s: list(s.datafeed.watch_symbols),
        symbols.readable_symbols, symbols.priced_pairs,
        history_reference.reference_symbols,
        lambda s: history_sync.split_targets(s),
        lambda s: market_tools.pair_param(s), lambda s: market_tools.read_symbol_param(s),
    ]
    for listed in lists:
        assert listed(settings) == listed(without)
        assert "GBPUSD" not in str(listed(settings))
    request = {"kind": "rolling_corr_summary", "timeframe": "1h", "window": 20,
               "a": "USDJPY", "b": "GBPUSD"}
    assert analysis.request_error(settings, request) == {"error": "unknown_symbol"}


def test_afx_market_is_not_a_tool_of_the_trade_decision(tmp_path):
    test_e2e_plugin_signal._install_settings(tmp_path)
    app = test_e2e_plugin_signal._build_app(tmp_path, runner=FakeRunner([]), bars={})
    decision = set(app.registry._tools)
    harness = set(mcp_server.build_registry(mcp_server.Reader(tmp_path))._tools)
    assert "afx_market" in harness and "get_ohlcv" in decision
    assert not decision & harness


def test_only_the_market_map_reads_the_tables_and_the_setting():
    """読む所の増え方を止める。足すときは、判断・改善・発注に渡らないことを確かめる。"""
    tables, setting = set(), set()
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        relative = path.relative_to(SRC).as_posix()
        if any(table in text for table in TABLES):
            tables.add(relative)
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Attribute) and node.attr == "market_map":
                setting.add(relative)
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = {a.name for a in node.names} | {getattr(node, "module", None) or ""}
                if any(n.rsplit(".", 1)[-1] in ("market_map_bars", "market_maps")
                       for n in names):
                    tables.add(relative)
    assert tables == {"core/market_map_build.py", "core/market_map_fetch.py",
                      "ops/market_map_view.py", "store/db.py", "store/market_map_bars.py",
                      "store/market_maps.py", "store/world_moves.py"}
    assert setting == {"core/market_map_fetch.py", "ops/service.py", "service.py"}
    assert market_map_fetch.eligible(_settings({})) is False
