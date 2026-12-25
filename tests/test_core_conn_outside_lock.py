"""scheduler の接続を core_lock の外で読まない (読むと、発注の書込みが待たずに失敗する)。"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import pytest

from agentic_fx.config import load_settings
from agentic_fx.core.contracts import FixedClock, InstrumentSpec, Quote
from agentic_fx.datafeed.health import DataUnhealthy
from agentic_fx.datafeed.outage import EMPTY_REPORT
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.service import build_app
from agentic_fx.store.db import connect
from tests.core_conn_guard import watch_core_conn
from tests.store.test_rag import FakeEmbedding
from tests.test_e2e_plugin_signal import NOW_TICK, _install_settings


@pytest.fixture
def app(tmp_path):
    _install_settings(tmp_path)
    built = build_app(
        tmp_path, settings=load_settings(Path(tmp_path) / "config" / "settings.yaml"),
        runner=FakeRunner([]), clock=FixedClock(NOW_TICK),
        quote_fn=lambda p: Quote(p, 148.49, 148.51, NOW_TICK, "test", observed_spread=None),
        spec_fn=lambda p: InstrumentSpec(p, 0.01, 0.01, 50.0, 0.01, 100_000, "USD", "JPY"),
        bars_fn=lambda p: None, embedding_fn=FakeEmbedding())
    built.outage.observe(built.clock.now(), EMPTY_REPORT)
    built.scheduler.app_state_health.observe()
    yield built
    built.close()


def _maintenance(app):
    app.scheduler.on_signal_maintenance(NOW_TICK)


def _healthcheck(app):
    try:
        app.trade_loop.provider.healthcheck("USDJPY", now=NOW_TICK)
    except DataUnhealthy:
        pass


@pytest.mark.parametrize("call", [_maintenance, _healthcheck])
def test_the_unlocked_path_leaves_the_scheduler_connection_alone(app, call):
    with watch_core_conn(app) as outside_lock:
        call(app)
    assert outside_lock == []


@pytest.mark.parametrize("call", [_maintenance, _healthcheck])
def test_a_write_still_waits_for_another_writer_when_the_unlocked_path_runs_in_between(
        app, tmp_path, call):
    """発注の `BEGIN` と最初の書込みの間に割り込んでも、書込みは待ってから成功する。"""
    other = connect(tmp_path / "data" / "agentic.db")
    with app.core_lock:
        app.conn_core.execute("BEGIN")
        thread = threading.Thread(target=call, args=(app,))
        thread.start()
        thread.join(30)
        assert not thread.is_alive()
        held = threading.Event()

        def write_elsewhere():
            other.execute("BEGIN IMMEDIATE")
            held.set()
            time.sleep(0.3)
            other.rollback()
        writer = threading.Thread(target=write_elsewhere)
        writer.start()
        assert held.wait(10)
        try:
            app.conn_core.execute("UPDATE datafeed_outage_state SET updated_at=updated_at")
        except sqlite3.OperationalError as exc:
            pytest.fail(f"待たずに失敗した: {exc}")
        finally:
            writer.join(10)
            app.conn_core.rollback()
            other.close()


def test_the_unlocked_gate_follows_the_data_state_and_the_state_file(app):
    """別の接続で読んでも、止める条件は lock の中の判定と同じ。"""
    scheduler = app.scheduler
    for state in ("ready", "stopped", "degraded"):
        with app.core_lock:
            app.conn_core.execute("UPDATE datafeed_outage_state SET state=?", (state,))
            app.conn_core.commit()
            assert scheduler.unlocked_state_fn() == scheduler.state_fn() == (
                "ready" if state == "ready" else "stopped")
    scheduler.app_state_health._value = "missing"
    with app.core_lock:
        assert scheduler.unlocked_state_fn() == scheduler.state_fn() != "ready"


def test_the_quote_prefetch_reads_the_pending_list_on_its_own_connection(app):
    with watch_core_conn(app) as outside_lock:
        app.fill_quotes.prefetch()
    assert outside_lock == []
