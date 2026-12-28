"""producer が戦略と通貨ごとに持つ、最後の判定と判定できない理由。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.plugin.sandbox import SandboxError
from agentic_fx.plugin.signal_producer import SignalProducer
from tests.plugin.test_signal_producer import (
    H, SETTINGS, SOURCE, _conn, _FakeSandbox, _meta, _resolved_by_identity, _seed_flat)
from tests.plugin import test_signal_producer_reference as ref

NOW = H + timedelta(hours=1, seconds=40)


def _run(producer, conn, meta, now, sandbox=None, **kwargs):
    return producer.evaluate_due_plugins(
        conn, plugins=[meta], now=now, source=SOURCE,
        sandbox_run=sandbox or _FakeSandbox(), settings=SETTINGS,
        resolved_by_identity=_resolved_by_identity(meta), **kwargs)


def _status(producer, meta, pair="USDJPY"):
    return producer.evaluation_status(meta.name, meta.content_hash, pair)


@pytest.mark.parametrize("kind", ["signal", "strategy"])
def test_a_judgement_without_a_signal_is_recorded_and_advances(tmp_path, kind):
    conn = _conn(tmp_path)
    _seed_flat(conn, H - timedelta(hours=3), 5 * 60)
    meta = _meta(kind=kind)
    producer = SignalProducer()
    assert _status(producer, meta) is None
    assert _run(producer, conn, meta, NOW) == 0
    first = _status(producer, meta)
    assert (first.last_evaluated_at, first.last_bar_time, first.reason) == (NOW, H, None)
    later = NOW + timedelta(hours=1)
    assert _run(producer, conn, meta, later) == 0
    second = _status(producer, meta)
    assert (second.last_evaluated_at, second.last_bar_time) == (later, H + timedelta(hours=1))


def test_insufficient_bars_keeps_counts_and_is_cleared_by_a_judgement(tmp_path):
    conn = _conn(tmp_path)
    _seed_flat(conn, H - timedelta(hours=2), 3 * 60)
    meta = _meta(max_bars=4)
    producer = SignalProducer()
    _run(producer, conn, meta, NOW)
    blocked = _status(producer, meta)
    assert (blocked.reason, blocked.required_bars, blocked.available_bars,
            blocked.last_evaluated_at) == ("insufficient_bars", 4, 3, None)
    _seed_flat(conn, H + timedelta(hours=1), 60)
    later = NOW + timedelta(hours=1)
    _run(producer, conn, meta, later)
    done = _status(producer, meta)
    assert (done.reason, done.required_bars, done.available_bars,
            done.last_evaluated_at) == (None, None, None, later)


def test_a_missing_bar_is_reported_and_keeps_the_last_judgement(tmp_path):
    conn = _conn(tmp_path)
    _seed_flat(conn, H - timedelta(hours=2), 3 * 60)
    meta = _meta()
    producer = SignalProducer()
    _run(producer, conn, meta, NOW)
    _run(producer, conn, meta, NOW + timedelta(hours=1))
    status = _status(producer, meta)
    assert (status.reason, status.last_evaluated_at, status.last_bar_time) == (
        "bars_missing_or_stale", NOW, H)


def test_a_bar_still_inside_the_grace_is_not_reported_as_missing(tmp_path):
    conn = _conn(tmp_path)
    _seed_flat(conn, H - timedelta(hours=2), 3 * 60)
    meta = _meta()
    producer = SignalProducer()
    _run(producer, conn, meta, NOW)
    assert SETTINGS.datafeed.closed_bar_grace_sec > 0
    _run(producer, conn, meta, H + timedelta(hours=2))
    assert _status(producer, meta).reason is None


def test_closed_market_buckets_seen_after_the_open_are_not_reported(tmp_path):
    conn = _conn(tmp_path)
    friday = datetime(2026, 9, 25, 19, 0, tzinfo=timezone.utc)
    _seed_flat(conn, friday - timedelta(hours=2), 3 * 60)
    meta = _meta()
    producer = SignalProducer()
    _run(producer, conn, meta, friday + timedelta(hours=1, seconds=40))
    judged = _status(producer, meta)
    assert judged.last_bar_time == friday
    _run(producer, conn, meta, datetime(2026, 9, 27, 21, 0, 40, tzinfo=timezone.utc))
    assert _status(producer, meta) == judged


def test_abandoned_buckets_record_nothing(tmp_path):
    conn = _conn(tmp_path)
    _seed_flat(conn, H - timedelta(hours=2), 3 * 60)
    meta = _meta()
    producer = SignalProducer()
    _run(producer, conn, meta, NOW)
    before = _status(producer, meta)
    producer._cursor[(meta.name, meta.content_hash, "USDJPY")] = H - timedelta(hours=9)
    producer._evaluate_one(
        conn, meta, "USDJPY", now=H + timedelta(hours=1, minutes=30), source=SOURCE,
        call=lambda *_: {"signals": []}, settings=SETTINGS.model_copy(
            update={"plugin": SETTINGS.plugin.model_copy(
                update={"signal_freshness_bars": 1})}))
    assert producer._cursor[(meta.name, meta.content_hash, "USDJPY")] == H
    assert _status(producer, meta) == before


def test_a_worker_failure_is_reported_with_its_fixed_class(tmp_path):
    conn = _conn(tmp_path)
    _seed_flat(conn, H - timedelta(hours=2), 3 * 60)
    meta = _meta()
    producer = SignalProducer()

    def boom(*_args, **_kwargs):
        raise SandboxError("secret text", code="timeout")

    _run(producer, conn, meta, NOW, sandbox=boom)
    status = _status(producer, meta)
    assert (status.reason, status.detail) == ("worker_failed", "timeout")
    _run(producer, conn, meta, NOW)
    assert _status(producer, meta).reason is None


@pytest.mark.parametrize("exc_name,arg,expected", [
    ("_SourceNotLive", "strategy_not_live", ("not_deployed_version", "strategy_not_live")),
    ("_SourceLockTimeout", None, ("plugin_lock_busy", None)),
])
def test_source_skips_are_reported(tmp_path, monkeypatch, exc_name, arg, expected):
    from agentic_fx.plugin import signal_producer as module
    conn = _conn(tmp_path)
    meta = _meta()
    producer = SignalProducer()
    exc = getattr(module, exc_name)

    def skip(*_args, **_kwargs):
        raise exc() if arg is None else exc(arg)

    monkeypatch.setattr(producer, "_evaluate_bucket", skip)
    _run(producer, conn, meta, NOW)
    status = _status(producer, meta)
    assert (status.reason, status.detail) == expected


def test_each_pair_has_its_own_status(tmp_path):
    conn = _conn(tmp_path)
    _seed_flat(conn, H - timedelta(hours=2), 3 * 60)
    meta = _meta(pairs=("USDJPY", "EURUSD", "ZZZAAA"))
    settings = SETTINGS.model_copy(update={"pairs": ["USDJPY", "EURUSD"]})
    producer = SignalProducer()
    producer.evaluate_due_plugins(
        conn, plugins=[meta], now=NOW, source=SOURCE, sandbox_run=_FakeSandbox(),
        settings=settings, resolved_by_identity=_resolved_by_identity(meta))
    assert _status(producer, meta).reason is None
    assert _status(producer, meta).last_evaluated_at == NOW
    assert _status(producer, meta, "EURUSD").reason == "bars_missing_or_stale"
    assert _status(producer, meta, "ZZZAAA").reason == "pair_not_configured"


def test_an_unusable_reference_is_reported_and_cleared(tmp_path):
    conn, meta, resolved = ref._fixture(tmp_path, jp_end=ref.T0 - timedelta(hours=20))
    producer = SignalProducer()
    ref._run(conn, producer, [meta], resolved, ref.NOW, ref._Sandbox())
    status = _status(producer, meta)
    assert (status.reason, status.detail) == ("reference_unavailable", "age_exceeded")
    ref._seed(conn, "JP225", "1h", ref.T0 - timedelta(hours=20),
              ref.T0 + timedelta(hours=4), price=7.0)
    ref._run(conn, producer, [meta], resolved, ref.NOW, ref._Sandbox())
    assert _status(producer, meta).reason is None


def test_a_failing_status_record_does_not_stop_the_judgement(tmp_path, monkeypatch):
    from agentic_fx.plugin import signal_producer as module
    conn = _conn(tmp_path)
    _seed_flat(conn, H - timedelta(hours=2), 3 * 60)
    meta = _meta()
    producer = SignalProducer()

    def broken(*_args, **_kwargs):
        raise RuntimeError("broken")

    monkeypatch.setattr(module, "replace", broken)
    sandbox = _FakeSandbox()
    sandbox.queue("sig", {"signals": [
        {"direction": "long", "strength": 0.8, "rationale": "go"}]})
    assert _run(producer, conn, meta, NOW, sandbox=sandbox) == 1
    assert producer._cursor
