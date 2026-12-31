"""記事の記録は、取引判断・振り返り・改善に渡らない。

表の読み取りを拒む authorizer をすべての接続に付けて、それぞれの既存の一巡を動かす。
"""
from __future__ import annotations

import ast
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentic_fx.backtest import eval_input
from agentic_fx.store import news_records
from agentic_fx.store.db import connect, init_db
from tests.loops import test_improve_e2e, test_reflection_cycle, test_trade_loop
from tests.loops.test_improve_e2e import improve_env  # noqa: F401 - fixture

SRC = Path(__file__).resolve().parents[2] / "src" / "agentic_fx"
NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def deny(monkeypatch):
    """呼んだ後に使う接続で表の読み取りを拒み、試みを集める。

    表と索引を作る文も列を読むので、DB を作ってから呼ぶ。
    """
    attempts: list[tuple] = []
    real = sqlite3.connect

    def authorizer(action, arg1, arg2, database, trigger):
        if action == sqlite3.SQLITE_READ and arg1 == "news_records":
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
            with pytest.raises(sqlite3.DatabaseError, match="prohibited"):
                conn.execute("SELECT title FROM news_records")
        attempts.clear()
        return attempts

    return start


def _created(path: Path) -> None:
    conn = connect(path)
    init_db(conn)
    conn.close()


@pytest.mark.parametrize("run", [test_trade_loop.test_hold_mission_recorded,
                                 test_reflection_cycle.test_creates_reflection_for_closed],
                         ids=["trade", "reflection"])
def test_the_decision_and_the_reflection_do_not_read_the_table(tmp_path, deny, run):
    _created(tmp_path / "t.db")
    probe = connect(tmp_path / "t.db")
    attempts = deny(probe)
    run(tmp_path)
    assert attempts == []


def test_the_improve_run_does_not_read_the_table(improve_env, deny):  # noqa: F811
    app, _ = improve_env
    opened = [v for v in vars(app).values() if isinstance(v, sqlite3.Connection)]
    assert app.conn_core in opened
    attempts = deny(*opened)
    test_improve_e2e.test_full_cycle_discovery_to_backlog_transition(improve_env)
    assert attempts == []


def test_the_history_copy_given_to_the_improve_run_has_no_records(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    news_records.insert(conn, [news_records.make_record(
        rag_id="id", source_name="src", title="RECORDEDHEADLINE", body="b",
        published=None, known_since=NOW.isoformat(), now=NOW)])
    conn.execute(
        "INSERT INTO ohlcv_history (symbol, interval, bar_time, source, open, high, low, "
        "close, volume) VALUES ('USDJPY', '1m', ?, 'mt5', 1, 1, 1, 1, 1)", (NOW.isoformat(),))
    conn.commit()
    copy = eval_input.capture(conn, eval_now=NOW)
    try:
        assert b"RECORDEDHEADLINE" not in copy.db_path.read_bytes()
        restored = sqlite3.connect(copy.db_path)
        tables = {r[0] for r in restored.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        restored.close()
        assert "ohlcv_history" in tables and "news_records" not in tables
    finally:
        copy.release()


def test_only_the_collector_imports_the_records():
    """呼び出しの増え方を止める。読む所を足すときは、判断に渡らないことを確かめる。"""
    users = set()
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.ImportFrom):
                names = {node.module or "", *(a.name for a in node.names)}
            elif isinstance(node, ast.Import):
                names = {a.name for a in node.names}
            else:
                continue
            if any(n.rsplit(".", 1)[-1] == "news_records" for n in names):
                users.add(path.relative_to(SRC).as_posix())
        if "news_records" in text:
            users.add(path.relative_to(SRC).as_posix())
    assert users == {"datafeed/news_collector.py", "store/db.py", "store/news_records.py"}
