"""daemon の実配線と起動時の収束 (paper の DD 記録専用規則)。"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentic_fx.config import load_settings
from agentic_fx.core.contracts import FixedClock
from agentic_fx.core.paper_dd import DDPolicy, HEALTH_UNVERIFIED
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.service import build_app
from agentic_fx.store.state import StateStore
from tests.store.test_rag import FakeEmbedding
from tests.test_service_app import _init

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)


def _build(tmp_path):
    return build_app(
        tmp_path,
        settings=load_settings(Path(tmp_path) / "config" / "settings.yaml"),
        runner=FakeRunner([]), clock=FixedClock(NOW),
        embedding_fn=FakeEmbedding())


def _events(tmp_path):
    out = []
    for p in (tmp_path / "logs").rglob("*"):
        if p.is_file():
            out.append(p.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(out)


def test_daemon_wiring_is_record_only_with_shared_health(tmp_path):
    _init(tmp_path)
    app = _build(tmp_path)
    try:
        assert app.executor.dd_policy is DDPolicy.RECORD_ONLY
        assert app.scheduler.dd_policy is DDPolicy.RECORD_ONLY
        health = app.executor.paper_dd_health
        assert health is not None
        assert app.scheduler.paper_dd_health is health
        assert health.snapshot()["state"] == HEALTH_UNVERIFIED
    finally:
        app.close()


def test_startup_clears_legacy_latch_and_marker_keeping_generation(tmp_path):
    _init(tmp_path)
    store = StateStore(tmp_path / "data" / "state" / "app_state.json")
    store.update(kill_switch_latched=True)
    before = store.load()
    store._write_marker(before.kill_switch_generation)
    app = _build(tmp_path)
    try:
        fresh = StateStore(tmp_path / "data" / "state" / "app_state.json")
        assert fresh.reconcile_marker() is None
        after = fresh.load()
        assert after.kill_switch_latched is False
        assert after.kill_switch_generation == before.kill_switch_generation
        assert after.kill_switch_latched_at == before.kill_switch_latched_at
        text = _events(tmp_path)
        assert "paper_dd_legacy_latch_cleared" in text
        assert "kill_switch_reconcile_required" not in text
    finally:
        app.close()
