"""scheduler thread の長い処理が、段の終わりごとに進みを記録すること。"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from agentic_fx.plugin.signal_producer import SignalProducer
from agentic_fx.store import news_sources, orders
from tests.core.test_scheduler import WED, Env
from tests.datafeed.test_news_collector import NOW, _env
from tests.plugin.test_signal_producer import (
    H, SETTINGS, SOURCE, _conn, _FakeSandbox, _meta, _resolved_by_identity, _seed_flat)


def _count(env) -> list[str]:
    marks: list[str] = []
    env.sched._progress = lambda: marks.append("m")
    return marks


def test_each_data_hook_is_recorded_even_when_it_fails(tmp_path):
    env = Env(tmp_path)
    marks = _count(env)
    env.sched._run_data_hook("x", lambda: None)

    def broken():
        raise RuntimeError("boom")
    env.sched._run_data_hook("x", broken)
    assert len(marks) == 2


def test_each_protected_and_pending_and_unresolved_order_is_recorded(tmp_path):
    env = Env(tmp_path)
    marks = _count(env)
    rows = [{"id": 1, "pair": "USDJPY"}, {"id": 2, "pair": "USDJPY"}]
    with patch.object(env.sched, "_apply_protection", return_value=True):
        for row in rows:
            env.sched._protect(row, WED)
    assert len(marks) == 2
    marks.clear()
    with patch.object(orders, "list_by_status", return_value=rows), \
         patch.object(env.sched, "_advance_pending"):
        env.sched._process_pending(WED)
    assert len(marks) == 2
    marks.clear()
    unknown = [{"id": 3, "pair": "USDJPY", "status": "submit_unknown"}]
    with patch.object(orders, "list_by_status",
                      side_effect=[unknown, [{"id": 4}, {"id": 5}]]), \
         patch.object(env.executor.broker, "reconcile", side_effect=RuntimeError("x")), \
         patch.object(env.sched, "_retry_close"):
        env.sched._resolve_unknowns(WED)
    assert len(marks) == 3


def test_each_priced_position_is_recorded(tmp_path):
    env = Env(tmp_path)
    marks = _count(env)
    with patch.object(orders, "list_by_status",
                      return_value=[{"id": 1, "pair": "USDJPY"}, {"id": 2, "pair": "USDJPY"}]):
        env.sched._evaluate_positions(WED)
    assert len(marks) == 2


def test_each_news_source_is_recorded(tmp_path):
    conn, _rag, collector = _env(tmp_path)
    for name in ("a", "b"):
        news_sources.add(conn, name=name, fetcher="feed", url=f"https://ex.com/{name}",
                         added_by="user", now=NOW, enabled=True)
    seen: list[str] = []
    collector.progress = lambda: seen.append("mark")

    def fetch(url, name, **_kw):
        seen.append(name)
        return []
    with patch("agentic_fx.datafeed.news_collector.fetch_feed", fetch):
        collector.collect()
    assert seen == ["mark", "a", "mark", "b"]


def test_each_signal_bucket_is_recorded_including_a_failed_one(tmp_path):
    conn = _conn(tmp_path)
    _seed_flat(conn, H - timedelta(hours=6), 12 * 60 + 1)
    meta = _meta(kind="signal", timeframe="1h")
    producer = SignalProducer()
    marks: list[str] = []
    producer.progress = lambda: marks.append("m")
    fake = _FakeSandbox()

    def evaluate(now):
        producer.evaluate_due_plugins(
            conn, plugins=[meta], now=now, source=SOURCE, sandbox_run=fake, settings=SETTINGS,
            resolved_by_identity=_resolved_by_identity(meta))
    evaluate(H + timedelta(hours=1, seconds=31))
    assert (len(marks), len(fake.calls)) == (1, 1)
    # 2 本分まとめて追いつくときは 1 本ずつ
    evaluate(H + timedelta(hours=3, seconds=31))
    assert len(marks) == len(fake.calls) >= 2
    marks.clear()
    fake.raise_once(meta.name, RuntimeError("plugin broke"))
    evaluate(H + timedelta(hours=4, seconds=31))
    assert marks == ["m"]


def test_each_session_close_is_recorded(tmp_path, monkeypatch):
    conn = _conn(tmp_path)
    _seed_flat(conn, H - timedelta(hours=6), 12 * 60 + 1)
    meta = _meta(kind="signal", timeframe="1h")
    events: list[str] = []

    class Session:
        def __init__(self, *_a, **_kw):
            pass

        def __enter__(self):
            return self

        def call(self, _payload):
            events.append("call")
            return {"signals": []}

        def close(self):
            events.append("close")
    monkeypatch.setattr("agentic_fx.plugin.signal_producer.plugin_sandbox.PluginSession", Session)
    producer = SignalProducer()
    producer.progress = lambda: events.append("mark")
    producer.evaluate_due_plugins(
        conn, plugins=[meta], now=H + timedelta(hours=1, seconds=31), source=SOURCE,
        settings=SETTINGS, resolved_by_identity=_resolved_by_identity(meta))
    assert events[-3:] == ["mark", "close", "mark"]
