"""提出・bless・再評価の保存行に写しの id が付くことと、評価の後に履歴が直されたときは
承認の依頼を作らないこと。再生だけを差し替え、gate と保存は本物を通す。"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agentic_fx.backtest import holdout
from agentic_fx.core.history_epoch import HistoryRepairedError
from agentic_fx.plugin import strategy_adapter, switch
from tests.backtest.factories import SETTINGS, _conn
from tests.history_support import fill_history
from tests.plugin.reevaluation_world import CONFIG, RealWorld, strategy_py
from tests.plugin.test_history_payloads import _fake_pytest_ok, _write_plugin

NOW = datetime(2026, 11, 10, 12, 0, 20, tzinfo=timezone.utc)
CONFIGURED = SETTINGS.model_copy(update={
    "backtest": SETTINGS.backtest.model_copy(update={"eval_source": "dukascopy",
                                                     "base_interval": "5m",
                                                     "holdout_months": 1})})


def _repair(conn):
    conn.execute(
        "INSERT INTO history_revisions (kind, source, interval, symbol, bar_time, history_epoch, "
        "conflict_id, actor, created_at, reason_ref) VALUES ('replace_with_incoming',"
        "'dukascopy','5m','USDJPY','2026-11-03T13:45:00+00:00','none',1,'t',?,'r')",
        (NOW.isoformat(),))
    conn.commit()


@pytest.fixture
def replay(monkeypatch):
    """再生の結果だけを決める。`during` は評価の最中に 1 度だけ呼ぶ。"""
    state = SimpleNamespace(during=None)

    def run(*_a, **_kw):
        hook, state.during = state.during, None
        if hook is not None:
            hook()
        return SimpleNamespace(stale_skips=0)

    monkeypatch.setattr(holdout, "run_replay", run)
    monkeypatch.setattr(holdout, "compute_metrics", lambda _r: {
        "trades": 40, "pf": 1.5, "avg_r": 0.2, "max_drawdown": 0.0, "win_rate": 0.5,
        "total_pnl": 1.0, "evaluable": True})
    monkeypatch.setattr(holdout, "require_reference_history", lambda *a, **k: None)
    monkeypatch.setattr(strategy_adapter, "build_intent_source",
                        lambda meta, **_kw: SimpleNamespace(close=lambda: None, cpu_sec=0.0))
    monkeypatch.setattr("agentic_fx.plugin.switch.run_gate_pytest", _fake_pytest_ok)
    return state


def _call(tmp_path, path):
    """(conn, 依頼を作る呼び出し)。"""
    plugins = tmp_path / "plugins"
    (plugins / ".locks").mkdir(parents=True)
    conn = _conn(tmp_path)
    fill_history(conn, source="dukascopy", pairs=["USDJPY"], now=NOW)
    if path == "submit":
        staging = plugins / "_staging" / "1"
        _write_plugin(staging, "strat_b", kind="strategy")
        return conn, lambda: switch.submit_candidate(
            conn, name="strat_b", staging_dir=staging, candidate_origin="staging",
            mission_id=1, backlog_id=None, settings=CONFIGURED, now=NOW)
    _write_plugin(plugins / "_human", "strat_c", kind="strategy")
    return conn, lambda: switch.bless_candidate(
        conn, name="strat_c", human_dir=plugins / "_human" / "strat_c", settings=CONFIGURED,
        now=NOW, decided_by="human_cli")


def _runs(conn):
    return conn.execute("SELECT snapshot_id, inputs_json FROM backtest_runs").fetchall()


def _approvals(conn):
    return conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0]


@pytest.mark.parametrize("path", ["submit", "bless"])
def test_the_saved_rows_carry_the_snapshot(tmp_path, replay, path):
    conn, call = _call(tmp_path, path)
    call()
    rows = _runs(conn)
    assert rows and all(r["snapshot_id"] == 1 and r["inputs_json"] for r in rows)


@pytest.mark.parametrize("path", ["submit", "bless"])
def test_a_repair_during_the_evaluation_files_no_request(tmp_path, replay, path):
    conn, call = _call(tmp_path, path)
    replay.during = lambda: _repair(conn)
    with pytest.raises(HistoryRepairedError, match="評価し直"):
        call()
    assert _approvals(conn) == 0


def _reevaluate(tmp_path, during=None, replay=None):
    world = RealWorld(tmp_path, history=False)
    version = world.strategy("a", strategy_py(), config=CONFIG)
    world.bless_like(version, 1)
    fill_history(world.conn, source="dukascopy", pairs=["USDJPY"], now=NOW)
    if during is not None:
        replay.during = lambda: during(world.conn)
    result = switch.reevaluate_deployed(
        world.conn, name="sma", plugins_root=world.root, settings=world.settings, now=NOW)
    return world.conn, result


def test_the_reevaluation_rows_carry_the_snapshot(tmp_path, replay):
    conn, result = _reevaluate(tmp_path)
    assert result.status == "created"
    rows = _runs(conn)
    assert rows and all(r["snapshot_id"] == 1 and r["inputs_json"] for r in rows)


def test_a_repair_during_the_reevaluation_files_no_request(tmp_path, replay):
    conn, result = _reevaluate(tmp_path, during=_repair, replay=replay)
    assert result.status == "changed_during_evaluation"
    assert _approvals(conn) == 1          # 元の承認だけ


def test_a_reevaluation_judged_under_another_epoch_files_no_request(
        tmp_path, replay, monkeypatch):
    from dataclasses import replace

    from agentic_fx.plugin import strategy_gate

    real = strategy_gate.evaluate_strategy_adoption_gate
    monkeypatch.setattr(
        strategy_gate, "evaluate_strategy_adoption_gate",
        lambda conn, **kw: replace(real(conn, **kw), history_epoch="older"))
    conn, result = _reevaluate(tmp_path)
    assert result.status == "changed_during_evaluation"
    assert _approvals(conn) == 1


@pytest.mark.parametrize("path", ["submit", "bless", "reevaluate"])
def test_a_list_that_cannot_be_copied_files_no_request(tmp_path, replay, monkeypatch, path):
    from agentic_fx.backtest import history_evidence

    broken = tmp_path / "list.yaml"
    broken.mkdir()
    monkeypatch.setattr(history_evidence, "no_bars_path", lambda *_a: broken)
    if path == "reevaluate":
        conn, result = _reevaluate(tmp_path)
        assert result.status == "unevaluable"
        assert _approvals(conn) == 1
        return
    conn, call = _call(tmp_path, path)
    with pytest.raises(ValueError):
        call()
    assert _approvals(conn) == 0
