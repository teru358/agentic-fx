"""ニュースの収集が DB へ書く順番の取り方、書込みの失敗、停止。"""
from __future__ import annotations

import sqlite3
import threading

import pytest

from agentic_fx.activity import ActivityLog
from agentic_fx.core.writer_admission import WriterAdmission
from agentic_fx.datafeed.econ_fetch import FetchCancelled
from agentic_fx.datafeed.news_collector import NewsCollector
from agentic_fx.ops import news_freshness_notices
from agentic_fx.store import fetch_attempts, news_health
from agentic_fx.store.db import connect
from tests.datafeed.news_support import (
    FakeRag, MutableClock, activity_lines, add_source, article, make_env)

WAIT = 10


def _collector(tmp_path, *, rag=None, factory=sqlite3.Connection, **kwargs):
    opened = []

    def open_conn():
        conn = connect(tmp_path / "t.db", factory=factory)
        opened.append(conn)
        return conn

    collector = NewsCollector(
        open_conn, rag if rag is not None else FakeRag(), ActivityLog(tmp_path / "a.log"),
        MutableClock(), timeout_sec=10, record_freshness=news_freshness_notices.record, **kwargs)
    return collector, opened


def _sources(tmp_path, *names):
    conn = make_env(tmp_path)[0]
    for name in names:
        add_source(conn, name, url=f"https://example.invalid/{name}")
    return conn


def _is_closed(conn) -> bool:
    try:
        conn.execute("SELECT 1")
    except sqlite3.ProgrammingError:
        return True
    return False


def _dump(conn):
    return [tuple(r) for r in conn.execute("SELECT key, value FROM alert_state ORDER BY key")]


class _Ticking:
    """呼ぶたびに 1 秒進む単調時計。"""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 1.0
        return self.t


def test_every_cycle_opens_its_own_connection_and_closes_it(tmp_path, monkeypatch):
    _sources(tmp_path, "a")
    collector, opened = _collector(tmp_path)
    monkeypatch.setattr("agentic_fx.datafeed.news_collector.fetch_source",
                        lambda row, **_: [article()])
    collector.collect()
    collector.collect()
    assert len(opened) == 2 and all(map(_is_closed, opened))


def test_nothing_is_held_while_fetching_or_storing(tmp_path, monkeypatch):
    other = _sources(tmp_path, "a")
    admission = WriterAdmission(drain_wait_sec=0)
    seen = []

    class Rag(FakeRag):
        def add_news(self, rows, now):
            seen.append(("store", admission.stats().beginning, opened[-1].in_transaction))
            return super().add_news(rows, now)

    collector, opened = _collector(tmp_path, rag=Rag(), write_scope=admission.deferred_write)

    def fetch(row, **_):
        seen.append(("fetch", admission.stats().beginning, opened[-1].in_transaction))
        return [article()]

    monkeypatch.setattr("agentic_fx.datafeed.news_collector.fetch_source", fetch)
    collector.collect()
    assert seen == [("fetch", 0, False), ("store", 0, False)]
    assert admission.stats().admitted == 4    # 試行の記録、記事の記録、健康記録、更新の状態
    assert news_health.read(other, "a").record.last_outcome == "ok"


def test_a_row_waits_thirty_seconds_for_its_turn_then_the_next_source_is_tried(
        tmp_path, monkeypatch):
    other = _sources(tmp_path, "a", "b")
    admission = WriterAdmission()
    clock = _Ticking()
    collector, _ = _collector(tmp_path, write_scope=admission.deferred_write, monotonic=clock)
    fetched = []

    def fetch(row, **_):
        fetched.append(row["name"])
        return [article()]

    monkeypatch.setattr("agentic_fx.datafeed.news_collector.fetch_source", fetch)
    with admission.scheduler_write():
        collector.collect()
    assert fetched == ["a", "b"]
    assert _dump(other) == []
    # 源ごとの試行と健康の 2 行と、最初の 1 回だけの記事の記録と更新の状態を、それぞれ 30 秒まで待つ
    assert 6 * 30 <= clock.t <= 6 * 32
    assert set(collector._health_overlay) == {"a", "b"}


def test_a_row_is_written_once_the_turn_is_given_back(tmp_path, monkeypatch):
    other = _sources(tmp_path, "a")
    admission = WriterAdmission()
    collector, _ = _collector(tmp_path, write_scope=admission.deferred_write)
    admission.request()
    release = threading.Timer(0.2, admission.release)
    release.start()
    monkeypatch.setattr("agentic_fx.datafeed.news_collector.fetch_source",
                        lambda row, **_: [article()])
    collector.collect()
    release.join()
    assert news_health.read(other, "a").record.last_outcome == "ok"


def test_a_locked_database_is_retried(tmp_path, monkeypatch):
    other = _sources(tmp_path, "a")
    collector, _ = _collector(tmp_path)
    other.execute("BEGIN IMMEDIATE")
    started = threading.Event()

    def fetch(row, **_):
        return [article()]

    monkeypatch.setattr("agentic_fx.datafeed.news_collector.fetch_source", fetch)

    def run():
        started.set()
        collector.collect()

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert started.wait(WAIT)
        worker.join(0.3)
        assert worker.is_alive()
    finally:
        other.rollback()
        worker.join(WAIT)
    assert not worker.is_alive()
    assert news_health.read(other, "a").record.last_outcome == "ok"


class _FailingCommit(sqlite3.Connection):
    failures = 0

    def commit(self):
        if type(self).failures > 0:
            type(self).failures -= 1
            raise sqlite3.OperationalError("disk I/O error")
        super().commit()


def test_a_failed_write_leaves_no_transaction_and_others_can_write(tmp_path, monkeypatch):
    other = _sources(tmp_path, "a", "b")
    other.execute("PRAGMA busy_timeout=0")
    _FailingCommit.failures = 0
    collector, _ = _collector(tmp_path, factory=_FailingCommit)
    probes = []
    real_load = news_health.load_attempt

    def load_attempt(conn, key):
        if key.endswith(".b"):    # a の失敗の直後で、次の書込みより前
            probes.append(conn.in_transaction)
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
            probes.append("written")
        return real_load(conn, key)

    real_next = news_health.next_record

    def next_record(current, *args, **kwargs):
        if not probes:    # a の健康記録の直前。次の commit を落とす
            _FailingCommit.failures = 1
        return real_next(current, *args, **kwargs)

    def fetch(row, **_):
        return [article()]

    monkeypatch.setattr(news_health, "next_record", next_record)
    monkeypatch.setattr(news_health, "load_attempt", load_attempt)
    monkeypatch.setattr("agentic_fx.datafeed.news_collector.fetch_source", fetch)
    collector.collect()
    assert probes == [False, "written"]
    assert set(collector._health_overlay) == {"a"}
    assert news_health.read(other, "a").raw is None
    assert news_health.read(other, "b").record.last_outcome == "ok"


class _StuckTransaction(sqlite3.Connection):
    broken = False

    def commit(self):
        if type(self).broken:
            raise sqlite3.OperationalError("disk I/O error")
        super().commit()

    def rollback(self):
        if type(self).broken:
            raise sqlite3.OperationalError("disk I/O error")
        super().rollback()


def test_the_cycle_ends_when_the_rollback_fails(tmp_path, monkeypatch):
    _sources(tmp_path, "a", "b")
    _StuckTransaction.broken = False
    collector, opened = _collector(tmp_path, factory=_StuckTransaction)
    fetched = []

    def fetch(row, **_):
        fetched.append(row["name"])
        _StuckTransaction.broken = True
        return [article()]

    monkeypatch.setattr("agentic_fx.datafeed.news_collector.fetch_source", fetch)
    try:
        collector.collect()
    finally:
        _StuckTransaction.broken = False
    assert fetched == ["a"]
    assert _is_closed(opened[0])
    assert not [line for line in activity_lines(tmp_path) if "\tcollected\t" in line]


@pytest.mark.parametrize("raises", ["cancelled", "failure", "articles"])
def test_a_stop_during_a_fetch_writes_nothing_more(tmp_path, monkeypatch, raises):
    other = _sources(tmp_path, "a", "b")
    stop, entered = threading.Event(), threading.Event()
    rag = FakeRag()
    collector, _ = _collector(tmp_path, rag=rag, stop_event=stop)
    before = []

    def fetch(row, *, timeout_sec, cancelled):
        before.append(_dump(other))
        entered.set()
        assert stop.wait(WAIT) and cancelled()
        if raises == "cancelled":
            raise FetchCancelled()
        if raises == "failure":
            raise OSError("closed")
        return [article()]

    monkeypatch.setattr("agentic_fx.datafeed.news_collector.fetch_source", fetch)
    worker = threading.Thread(target=collector.collect)
    worker.start()
    assert entered.wait(WAIT)
    stop.set()
    worker.join(WAIT)
    assert not worker.is_alive()
    assert len(before) == 1 and _dump(other) == before[0]
    assert rag.added == [] and activity_lines(tmp_path) == []


def test_a_cancelled_fetch_is_not_a_source_failure(tmp_path, monkeypatch):
    other = _sources(tmp_path, "a")
    collector, _ = _collector(tmp_path)

    def fetch(row, **_):
        raise FetchCancelled()

    monkeypatch.setattr("agentic_fx.datafeed.news_collector.fetch_source", fetch)
    assert collector.collect() == 0
    assert news_health.read(other, "a").raw is None
    assert activity_lines(tmp_path) == []


def test_a_stop_between_batches_stores_no_more(tmp_path, monkeypatch):
    other = _sources(tmp_path, "a")
    stop, entered, release = threading.Event(), threading.Event(), threading.Event()

    class Rag(FakeRag):
        cleaned = False

        def add_news(self, rows, now):
            entered.set()
            assert release.wait(WAIT)
            return super().add_news(rows, now)

        def cleanup_news(self, now, hours=48):
            self.cleaned = True
            return 0

    rag = Rag()
    collector, _ = _collector(tmp_path, rag=rag, stop_event=stop)
    monkeypatch.setattr("agentic_fx.datafeed.news_collector.fetch_source",
                        lambda row, **_: [article(n) for n in range(40)])
    worker = threading.Thread(target=collector.collect)
    worker.start()
    assert entered.wait(WAIT)
    before = _dump(other)
    stop.set()
    release.set()
    worker.join(WAIT)
    assert not worker.is_alive()
    assert [len(b) for b in rag.added] == [16] and not rag.cleaned
    assert _dump(other) == before and activity_lines(tmp_path) == []


def test_a_stop_ends_the_wait_for_a_turn(tmp_path, monkeypatch):
    other = _sources(tmp_path, "a")
    admission = WriterAdmission()
    stop = threading.Event()
    collector, _ = _collector(tmp_path, stop_event=stop, write_scope=admission.deferred_write)
    fetched = []
    monkeypatch.setattr("agentic_fx.datafeed.news_collector.fetch_source",
                        lambda row, **_: fetched.append(row) or [])
    with admission.scheduler_write():
        worker = threading.Thread(target=collector.collect)
        worker.start()
        worker.join(0.2)
        assert worker.is_alive()
        stop.set()
        worker.join(WAIT)
    assert not worker.is_alive()
    assert fetched == [] and _dump(other) == [] and activity_lines(tmp_path) == []


def test_a_stop_before_the_cleanup_skips_it_and_the_record(tmp_path):
    _sources(tmp_path)
    stop = threading.Event()
    stop.set()
    cleaned = []

    class Rag(FakeRag):
        def cleanup_news(self, now, hours=48):
            cleaned.append(1)
            return 0

    collector, _ = _collector(tmp_path, rag=Rag(), stop_event=stop)
    collector.collect()
    assert cleaned == [] and activity_lines(tmp_path) == []


def test_reads_wait_for_a_busy_database_but_writes_do_not_hold_the_turn(tmp_path, monkeypatch):
    _sources(tmp_path, "a")
    seen = {}

    def timeout(conn):
        return conn.execute("PRAGMA busy_timeout").fetchone()[0]

    real_read, real_write = news_health.load_attempt, fetch_attempts.record_attempt
    monkeypatch.setattr(news_health, "load_attempt",
                        lambda conn, key: seen.update(read=timeout(conn)) or real_read(conn, key))
    monkeypatch.setattr(fetch_attempts, "record_attempt",
                        lambda conn, *a: seen.update(write=timeout(conn)) or real_write(conn, *a))
    monkeypatch.setattr("agentic_fx.datafeed.news_collector.fetch_source", lambda row, **_: [])
    collector, _ = _collector(tmp_path)
    collector.collect()
    assert seen["read"] >= 1000 and seen["write"] == 0
