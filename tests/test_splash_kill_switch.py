"""起動 splash の kill switch 行: paper (記録のみ) は語、LATCH は現行 (LATCHED / ok と reconcile 行)。"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentic_fx import service as service_mod
from agentic_fx.ops.kill_switch_marker_view import MARKER_PENDING_NOTICE
from agentic_fx.config import load_settings
from agentic_fx.core.contracts import FixedClock
from agentic_fx.core.paper_broker import PaperBroker
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.state import StateStore

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
SETTINGS = load_settings(Path(__file__).resolve().parents[1] / "config" / "settings.yaml.example")


class _LatchBroker(PaperBroker):
    """PaperBroker の subclass。dd_policy_for は厳密な型で見るので LATCH になる。"""


def _app(tmp_path, monkeypatch, *, record_only, latched=False, marker=False):
    monkeypatch.setattr(service_mod, "_splash_setup_section", lambda app: "")
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    state = StateStore(tmp_path / "s.json")
    if latched:
        state.update(kill_switch_latched=True)
    if marker:
        state._write_marker(state.load().kill_switch_generation)
    broker = PaperBroker(conn, SETTINGS, FixedClock(NOW))
    commands = SimpleNamespace(broker=broker, record_only=record_only)
    return SimpleNamespace(state=state, commands=commands, conn_shell=conn, settings=SETTINGS)


def test_a_record_only_splash_shows_the_word_even_with_a_leftover_latch_and_marker(
        tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch, record_only=True, latched=True, marker=True)
    splash = service_mod.build_splash(app)
    assert "kill switch: 記録のみ (paper)\n" in splash
    assert "LATCHED" not in splash and "reconcile" not in splash


@pytest.mark.parametrize("latched,word", [(False, "ok"), (True, "LATCHED")])
def test_a_latch_splash_keeps_its_word(tmp_path, monkeypatch, latched, word):
    app = _app(tmp_path, monkeypatch, record_only=False, latched=latched)
    splash = service_mod.build_splash(app)
    assert f"kill switch: {word}\n" in splash
    assert "reconcile" not in splash


def test_a_latch_splash_shows_the_marker_notice_only_with_a_marker(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch, record_only=False, latched=True, marker=True)
    splash = service_mod.build_splash(app)
    assert "kill switch: LATCHED\n" in splash
    assert MARKER_PENDING_NOTICE in splash
    assert "reconcile" not in splash
