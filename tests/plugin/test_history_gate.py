"""共有 gate の履歴検査: 位置・回数・既定拒否・証跡の運搬。

前半は本物の検査 (`history_health`) を通し、後半は共通 fixture の差し替え
(`history_guard_fake`) で呼出しの回数と引数を見る。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agentic_fx.backtest import history_evidence as ev
from agentic_fx.backtest import history_health as hh
from agentic_fx.backtest.dataset import HistoryDataset
from agentic_fx.config import load_settings
from agentic_fx.core.market_hours import is_market_open
from agentic_fx.plugin import approval, strategy_gate, switch
from agentic_fx.plugin.resolve import ResolvedIndicatorSet
from agentic_fx.plugin.strategy_gate import evaluate_strategy_adoption_gate
from tests.backtest.factories import _conn
from tests.plugin.test_strategy_gate import _meta, _metrics

UTC = timezone.utc
NOW = datetime(2026, 11, 10, 6, 2, 20, tzinfo=UTC)
W = timedelta(minutes=5)
EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "settings.yaml.example"
EMPTY = ResolvedIndicatorSet.empty(Path("/nonexistent/plugins"))


def _settings(**backtest):
    settings = load_settings(EXAMPLE)
    settings.backtest.eval_source = "mt5"
    settings.backtest.base_interval = "5m"
    settings.backtest.holdout_months = 1
    for key, value in backtest.items():
        setattr(settings.backtest, key, value)
    return settings


def _fill(conn, symbol="USDJPY", *, until=datetime(2026, 11, 10, 6, 0, tzinfo=UTC)):
    t, rows = datetime(2026, 10, 1, tzinfo=UTC), []
    while t < until:
        if is_market_open(t):
            rows.append((symbol, "5m", t.isoformat(), 148.0, 148.2, 147.9, 148.1, 1.0, "mt5"))
        t += W
    conn.executemany(
        "INSERT OR IGNORE INTO ohlcv_history (symbol, interval, bar_time, open, high, low, "
        "close, volume, source, spread) VALUES (?,?,?,?,?,?,?,?,?,NULL)", rows)
    conn.commit()


@pytest.fixture
def runs(monkeypatch):
    """In-sample と holdout の実行回数。本物の backtest は回さない。"""
    calls = {"in_sample": [], "holdout": []}
    monkeypatch.setattr(
        "agentic_fx.plugin.strategy_gate.holdout.run_in_sample",
        lambda *a, **kw: calls["in_sample"].append(kw["symbol"]) or _metrics(trades=40, pf=1.5))
    monkeypatch.setattr(
        "agentic_fx.plugin.strategy_gate.holdout.run_holdout_gate",
        lambda *a, **kw: calls["holdout"].append(kw["symbol"]) or _metrics(trades=40, pf=1.5))
    monkeypatch.setattr(
        "agentic_fx.plugin.strategy_gate.strategy_adapter.build_intent_source",
        lambda meta, **kw: MagicMock(close=lambda: None, cpu_sec=0.0))
    monkeypatch.setattr(
        "agentic_fx.plugin.strategy_gate.holdout.require_reference_history",
        lambda *a, **kw: None)
    return calls


def _gate(conn, settings, *, pairs=("USDJPY",), floor_mode="enforce", **kw):
    return evaluate_strategy_adoption_gate(
        conn, meta=_meta(pairs=pairs), name="myst", pairs=list(pairs), timeframe="1h",
        resolved=EMPTY, content_hash="h1", now=NOW, settings=settings,
        floor_mode=floor_mode, **kw)


# ---- 本物の検査 ---------------------------------------------------------------

@pytest.mark.real_history_guard
def test_a_healthy_history_passes_and_the_evidence_reaches_the_verdict(tmp_path, runs):
    conn = _conn(tmp_path)
    _fill(conn)
    verdict = _gate(conn, _settings(), no_bars_path=tmp_path / "none.yaml")
    assert verdict.evaluable and verdict.history_guard is not None
    assert runs["holdout"] == ["USDJPY"]
    check = ev.verify_evidence(verdict.history_guard, eval_source="mt5", base_interval="5m",
                               pairs=["USDJPY"], account_currency="JPY",
                               no_bars_path=tmp_path / "none.yaml")
    assert check.ok
    assert verdict.history_guard["checked_at"] == NOW.isoformat()


@pytest.mark.real_history_guard
@pytest.mark.parametrize("until,kind", [
    (datetime(2026, 10, 20, tzinfo=UTC), "history_stale"),
])
def test_a_stale_history_stops_before_any_holdout_and_files_nothing(tmp_path, runs, until, kind):
    conn = _conn(tmp_path)
    _fill(conn, until=until)
    rows = []
    verdict = _gate(conn, _settings(), no_bars_path=tmp_path / "none.yaml", record_fn=rows.append)
    assert verdict.evaluable is False and verdict.unevaluable_kind == kind
    assert verdict.observation_reason == kind
    assert verdict.holdout_metrics is None and verdict.history_guard is None
    assert runs["in_sample"] == ["USDJPY"] and runs["holdout"] == []
    assert conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0


@pytest.mark.real_history_guard
def test_one_unhealthy_pair_stops_the_candidate_even_if_the_other_is_fine(tmp_path, runs):
    conn = _conn(tmp_path)
    _fill(conn, "USDJPY")
    _fill(conn, "EURUSD", until=datetime(2026, 10, 20, tzinfo=UTC))
    verdict = _gate(conn, _settings(), pairs=("USDJPY", "EURUSD"),
                    no_bars_path=tmp_path / "none.yaml")
    assert verdict.unevaluable_kind == "history_stale"
    assert runs["holdout"] == []


@pytest.mark.real_history_guard
def test_a_hole_in_the_window_is_a_gap(tmp_path, runs):
    conn = _conn(tmp_path)
    _fill(conn)
    conn.execute("DELETE FROM ohlcv_history WHERE bar_time >= '2026-11-04T00:00:00+00:00' "
                 "AND bar_time < '2026-11-04T06:00:00+00:00'")
    conn.commit()
    verdict = _gate(conn, _settings(), no_bars_path=tmp_path / "none.yaml")
    assert verdict.unevaluable_kind == "history_gap" and runs["holdout"] == []


@pytest.mark.real_history_guard
def test_an_unreadable_no_bars_list_stops_the_gate_as_unavailable(tmp_path, runs):
    conn = _conn(tmp_path)
    _fill(conn)
    bad = tmp_path / "bad.yaml"
    bad.write_text("entries: [", encoding="utf-8")
    verdict = _gate(conn, _settings(), no_bars_path=bad)
    assert verdict.unevaluable_kind == "history_check_unavailable" and runs["holdout"] == []


@pytest.mark.real_history_guard
def test_a_same_name_update_carries_the_evidence_too(tmp_path, runs):
    from agentic_fx.store import approvals as approvals_store
    conn = _conn(tmp_path)
    _fill(conn)
    approvals_store.create(conn, kind="plugin", payload={
        "name": "myst", "kind": "strategy", "content_hash": "base"}, now=NOW, commit=False)
    conn.execute("UPDATE approval_requests SET status='approved'")
    conn.commit()
    verdict = _gate(conn, _settings(), no_bars_path=tmp_path / "none.yaml")
    assert verdict.baseline_variant == "baseline" and verdict.history_guard is not None


# ---- 差し替えた検査: 位置・回数・引数 -----------------------------------------------

def test_the_check_runs_once_with_the_gates_own_clock(
        tmp_path, runs, history_guard_fake):
    conn = _conn(tmp_path)
    verdict = _gate(conn, _settings(), pairs=("USDJPY", "EURUSD"),
                    no_bars_path=tmp_path / "x.yaml")
    assert verdict.evaluable and len(history_guard_fake.calls) == 1
    call = history_guard_fake.calls[0]
    assert call["pairs"] == ["USDJPY", "EURUSD"] and call["now"] == NOW
    assert call["holdout_months"] == 1 and call["grace"] == timedelta(seconds=30)
    # 検査が読むのは、写した一覧
    assert call["no_bars_path"].name == "no_bars.yaml" and call["no_bars_path"].parent != tmp_path
    assert runs["in_sample"] == ["USDJPY", "EURUSD"] and runs["holdout"] == ["USDJPY", "EURUSD"]


def test_the_check_runs_once_with_a_baseline_replay_too(tmp_path, runs, history_guard_fake):
    from agentic_fx.store import approvals as approvals_store
    conn = _conn(tmp_path)
    approvals_store.create(conn, kind="plugin", payload={
        "name": "myst", "kind": "strategy", "content_hash": "base"}, now=NOW, commit=False)
    conn.execute("UPDATE approval_requests SET status='approved'")
    conn.commit()
    _gate(conn, _settings())
    assert len(history_guard_fake.calls) == 1


def test_too_few_trades_return_before_any_history_failure_is_reported(
        tmp_path, monkeypatch, runs, history_guard_fake):
    monkeypatch.setattr("agentic_fx.plugin.strategy_gate.holdout.run_in_sample",
                        lambda *a, **kw: _metrics(trades=3, pf=1.5))
    history_guard_fake.verdict = hh.HISTORY_STALE
    verdict = _gate(_conn(tmp_path), _settings())
    assert verdict.unevaluable_kind == "insufficient_trades"
    assert len(history_guard_fake.calls) == 1 and runs["holdout"] == []


def test_an_enforced_floor_failure_returns_before_any_history_failure_is_reported(
        tmp_path, monkeypatch, runs, history_guard_fake):
    monkeypatch.setattr("agentic_fx.plugin.strategy_gate.holdout.run_in_sample",
                        lambda *a, **kw: _metrics(trades=40, pf=0.5))
    history_guard_fake.verdict = hh.HISTORY_STALE
    verdict = _gate(_conn(tmp_path), _settings())
    assert verdict.floor_reason and verdict.unevaluable_kind != "history_stale"
    assert verdict.evaluable is True and runs["holdout"] == []


def test_the_check_runs_before_the_first_in_sample_replay(
        tmp_path, monkeypatch, runs, history_guard_fake):
    order = []

    class Spy(list):
        def append(self, item):
            order.append("check")
            super().append(item)

    history_guard_fake.calls = Spy()
    monkeypatch.setattr(
        "agentic_fx.plugin.strategy_gate.holdout.run_in_sample",
        lambda *a, **kw: order.append("in_sample") or _metrics(trades=40, pf=1.5))
    _gate(_conn(tmp_path), _settings(), pairs=("USDJPY", "EURUSD"))
    assert order[:3] == ["check", "in_sample", "in_sample"]


def test_a_warned_floor_failure_still_goes_through_the_check_and_cannot_skip_it(
        tmp_path, monkeypatch, runs, history_guard_fake):
    monkeypatch.setattr("agentic_fx.plugin.strategy_gate.holdout.run_in_sample",
                        lambda *a, **kw: _metrics(trades=40, pf=0.5))
    verdict = _gate(_conn(tmp_path), _settings(), floor_mode="warn")
    assert verdict.evaluable and verdict.floor_reason and len(history_guard_fake.calls) == 1
    history_guard_fake.verdict = hh.HISTORY_GAP
    runs["holdout"].clear()
    stopped = _gate(_conn(tmp_path), _settings(), floor_mode="warn")
    assert stopped.evaluable is False and stopped.unevaluable_kind == "history_gap"
    assert runs["holdout"] == []


@pytest.mark.parametrize("verdict", [hh.HISTORY_STALE, hh.HISTORY_GAP, hh.HISTORY_UNAVAILABLE])
def test_each_history_verdict_maps_to_its_own_fixed_kind(tmp_path, runs, history_guard_fake,
                                                         verdict):
    history_guard_fake.verdict = verdict
    result = _gate(_conn(tmp_path), _settings())
    assert (result.evaluable, result.unevaluable_kind, result.observation_reason) == (
        False, verdict, verdict)
    assert result.baseline_variant == "no_strategy" and result.candidate_metrics is None


def test_a_check_that_raises_or_answers_unknown_stops_the_gate(tmp_path, runs,
                                                               history_guard_fake):
    history_guard_fake.error = RuntimeError("boom")
    assert _gate(_conn(tmp_path), _settings()).unevaluable_kind == "history_check_unavailable"
    history_guard_fake.error = None
    history_guard_fake.verdict = "something_new"
    assert _gate(_conn(tmp_path), _settings()).unevaluable_kind == "history_check_unavailable"
    assert runs["holdout"] == []


def test_the_explicit_injection_replaces_the_module_check(tmp_path, runs, history_guard_fake):
    seen = []

    def injected(conn, **kw):
        seen.append(kw)
        from tests.history_support import ready_health
        return ready_health(dataset=kw["dataset"], pairs=kw["pairs"], now=kw["now"],
                            holdout_months=kw["holdout_months"], verdict=hh.HISTORY_GAP)

    verdict = _gate(_conn(tmp_path), _settings(), history_health_fn=injected)
    assert verdict.unevaluable_kind == "history_gap" and len(seen) == 1
    assert history_guard_fake.calls == []


# ---- _run_full_gate の既定拒否と入口の運搬 --------------------------------------------

@pytest.mark.parametrize("kind,evaluable,mode,expected", [
    ("ok", True, "enforce", True), ("ok", True, "warn", True),
    ("floor", True, "warn", True), ("floor", True, "enforce", False),
    ("ok", False, "warn", False), ("floor", False, "warn", False),
    ("history_stale", False, "warn", False), ("history_gap", True, "warn", False),
    ("history_check_unavailable", False, "enforce", False),
    ("insufficient_trades", False, "warn", False),
    ("reference_history_missing", False, "warn", False),
    ("history_source_unconfigured", False, "warn", False),
    ("indicator_unresolved", False, "warn", False),
    ("a_kind_added_later", True, "warn", False), ("a_kind_added_later", True, "enforce", False),
])
def test_only_ok_and_a_warned_floor_may_continue(kind, evaluable, mode, expected):
    outcome = approval.GateOutcome(metrics={}, evaluable=evaluable, verdict_kind=kind)
    assert switch._gate_outcome_may_continue(outcome, floor_mode=mode) is expected


# ---- 評価時点と共有 lease ------------------------------------------------------------

LAG = timedelta(days=3)


@pytest.fixture
def seen_nows(monkeypatch, runs):
    """replay が受けた `now` (scope 別)。"""
    seen = {"in_sample": [], "holdout": []}
    monkeypatch.setattr(
        "agentic_fx.plugin.strategy_gate.holdout.run_in_sample",
        lambda *a, **kw: seen["in_sample"].append(kw["now"]) or _metrics(trades=40, pf=1.5))
    monkeypatch.setattr(
        "agentic_fx.plugin.strategy_gate.holdout.run_holdout_gate",
        lambda *a, **kw: seen["holdout"].append(kw["now"]) or _metrics(trades=40, pf=1.5))
    return seen


@pytest.mark.real_history_guard
def test_every_replay_and_the_evidence_use_the_evaluation_time_not_the_wall_clock(
        tmp_path, seen_nows):
    conn = _conn(tmp_path)
    end = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)
    _fill(conn, until=end)
    verdict = _gate(conn, _settings(), no_bars_path=tmp_path / "none.yaml")
    eval_now = end + timedelta(seconds=30)
    assert verdict.evaluable and verdict.eval_now == eval_now
    assert seen_nows["in_sample"] == [eval_now] and seen_nows["holdout"] == [eval_now]
    guard = verdict.history_guard
    assert guard["holdout_end"] == end.isoformat() and guard["checked_at"] == NOW.isoformat()


@pytest.mark.real_history_guard
def test_a_baseline_replay_uses_the_same_evaluation_time(tmp_path, seen_nows):
    from agentic_fx.store import approvals as approvals_store
    conn = _conn(tmp_path)
    end = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)
    _fill(conn, until=end)
    approvals_store.create(conn, kind="plugin", payload={
        "name": "myst", "kind": "strategy", "content_hash": "base"}, now=NOW, commit=False)
    conn.execute("UPDATE approval_requests SET status='approved'")
    conn.commit()
    verdict = _gate(conn, _settings(), no_bars_path=tmp_path / "none.yaml")
    assert verdict.baseline_variant == "baseline"
    assert set(seen_nows["in_sample"]) == {end + timedelta(seconds=30)}


def test_the_evaluation_time_reaches_every_kind_of_verdict(
        tmp_path, monkeypatch, runs, history_guard_fake):
    history_guard_fake.eval_lag = LAG
    expected = NOW - LAG
    ok = _gate(_conn(tmp_path), _settings())
    assert ok.evaluable and ok.eval_now == expected
    monkeypatch.setattr("agentic_fx.plugin.strategy_gate.holdout.run_in_sample",
                        lambda *a, **kw: _metrics(trades=3, pf=1.5))
    assert _gate(_conn(tmp_path), _settings()).eval_now == expected
    monkeypatch.setattr("agentic_fx.plugin.strategy_gate.holdout.run_in_sample",
                        lambda *a, **kw: _metrics(trades=40, pf=0.5))
    assert _gate(_conn(tmp_path), _settings()).eval_now == expected
    monkeypatch.setattr("agentic_fx.plugin.strategy_gate.holdout.run_in_sample",
                        lambda *a, **kw: _metrics(trades=40, pf=1.5))
    history_guard_fake.verdict = hh.HISTORY_GAP
    assert _gate(_conn(tmp_path), _settings()).eval_now == expected


@pytest.mark.parametrize("kind", ["ok", "floor", "insufficient_trades", "history_stale"])
def test_the_gate_outcome_carries_the_evaluation_time(tmp_path, monkeypatch, kind):
    from agentic_fx.plugin.strategy_gate import StrategyGateVerdict
    decided = NOW - LAG
    verdicts = {
        "ok": StrategyGateVerdict(evaluable=True, candidate_metrics={}, eval_now=decided),
        "floor": StrategyGateVerdict(evaluable=True, floor_reason="unprofitable",
                                     candidate_metrics={}, eval_now=decided),
        "insufficient_trades": StrategyGateVerdict(
            evaluable=False, observation_reason="insufficient_trades:1", eval_now=decided),
        "history_stale": StrategyGateVerdict(
            evaluable=False, observation_reason="history_stale",
            unevaluable_kind="history_stale", eval_now=decided)}
    monkeypatch.setattr(strategy_gate, "evaluate_strategy_adoption_gate",
                        lambda *a, **kw: verdicts[kind])
    from agentic_fx.plugin.resolve import ApprovedInventory, InventoryBuildResult
    inventory = InventoryBuildResult(
        inventory=ApprovedInventory(root=tmp_path, metas=()), phase1_metas=(), resolved={},
        rejected_strategies=())
    outcome = approval.run_kind_gate(_conn(tmp_path), _meta(), settings=_settings(), now=NOW,
                                     inventory=inventory)
    assert outcome.eval_now == decided


def _hold_exclusively(conn):
    from agentic_fx.store.history_lease import history_mutation_lease
    return history_mutation_lease(conn)


def test_the_gate_frees_the_lease_after_the_copy_so_writers_run_during_the_replays(
        tmp_path, monkeypatch, runs, history_guard_fake):
    from agentic_fx.store.history_lease import HistoryLeaseBusy
    conn = _conn(tmp_path)
    other = _conn(tmp_path)
    held = []

    def probe(label):
        try:
            with _hold_exclusively(other):
                held.append((label, False))
        except HistoryLeaseBusy:
            held.append((label, True))

    class Probe(list):
        def append(self, item):
            probe("check")
            super().append(item)

    history_guard_fake.calls = Probe()
    monkeypatch.setattr("agentic_fx.plugin.strategy_gate.holdout.run_in_sample",
                        lambda *a, **kw: probe("in_sample") or _metrics(trades=40, pf=1.5))
    monkeypatch.setattr("agentic_fx.plugin.strategy_gate.holdout.run_holdout_gate",
                        lambda *a, **kw: probe("holdout") or _metrics(trades=40, pf=1.5))
    verdict = _gate(conn, _settings())
    assert verdict.evaluable
    assert held == [("check", False), ("in_sample", False), ("holdout", False)]
    probe("after")
    assert held[-1] == ("after", False)


def test_a_writer_can_take_the_lease_during_a_baseline_replay(
        tmp_path, monkeypatch, runs, history_guard_fake):
    from agentic_fx.store import approvals as approvals_store
    from agentic_fx.store.history_lease import HistoryLeaseBusy
    conn, other = _conn(tmp_path), _conn(tmp_path)
    approvals_store.create(conn, kind="plugin", payload={
        "name": "myst", "kind": "strategy", "content_hash": "base"}, now=NOW, commit=False)
    conn.execute("UPDATE approval_requests SET status='approved'")
    conn.commit()
    flags = []

    def probe(*a, **kw):
        try:
            with _hold_exclusively(other):
                flags.append(False)
        except HistoryLeaseBusy:
            flags.append(True)
        return _metrics(trades=40, pf=1.5)

    monkeypatch.setattr("agentic_fx.plugin.strategy_gate.holdout.run_holdout_gate", probe)
    _gate(conn, _settings())
    assert flags and not any(flags)


def test_the_lease_is_released_when_a_replay_raises(
        tmp_path, monkeypatch, runs, history_guard_fake):
    conn, other = _conn(tmp_path), _conn(tmp_path)

    def boom(*a, **kw):
        raise RuntimeError("replay failed")

    monkeypatch.setattr("agentic_fx.plugin.strategy_gate.holdout.run_holdout_gate", boom)
    with pytest.raises(RuntimeError):
        _gate(conn, _settings())
    with _hold_exclusively(other):
        pass


def test_an_early_return_releases_the_lease(tmp_path, monkeypatch, runs, history_guard_fake):
    conn, other = _conn(tmp_path), _conn(tmp_path)
    monkeypatch.setattr("agentic_fx.plugin.strategy_gate.holdout.run_in_sample",
                        lambda *a, **kw: _metrics(trades=3, pf=1.5))
    assert _gate(conn, _settings()).unevaluable_kind == "insufficient_trades"
    with _hold_exclusively(other):
        pass


def test_a_writer_holding_the_lease_makes_the_gate_unavailable_without_any_replay(
        tmp_path, monkeypatch, runs, history_guard_fake):
    from agentic_fx.store import history_lease
    conn, other = _conn(tmp_path), _conn(tmp_path)
    real = history_lease.history_shared_lease
    monkeypatch.setattr(
        "agentic_fx.store.history_lease.history_shared_lease",
        lambda c: real(c, wait_sec=0.2))
    with _hold_exclusively(other):
        verdict = _gate(conn, _settings())
    assert verdict.evaluable is False
    assert verdict.unevaluable_kind == "history_check_unavailable"
    assert runs["in_sample"] == [] and runs["holdout"] == [] and history_guard_fake.calls == []


def test_two_gates_in_one_process_do_not_block_each_other(
        tmp_path, runs, history_guard_fake):
    from agentic_fx.store.history_lease import history_shared_lease
    conn = _conn(tmp_path)
    with history_shared_lease(_conn(tmp_path)):
        assert _gate(conn, _settings()).evaluable


def test_an_unconfigured_source_does_not_take_the_lease(tmp_path, runs, history_guard_fake):
    conn, other = _conn(tmp_path), _conn(tmp_path)
    settings = _settings()
    settings.backtest.eval_source = "none"
    with _hold_exclusively(other):
        verdict = _gate(conn, settings)
    assert verdict.unevaluable_kind == "history_source_unconfigured"


@pytest.mark.real_history_guard
def test_the_gate_and_the_status_agree_on_an_inner_hole_on_the_day_of_the_latest_bar(
        tmp_path, runs):
    from agentic_fx import status_history
    conn = _conn(tmp_path)
    friday_end = datetime(2026, 11, 6, 21, 0, tzinfo=UTC)
    saturday = datetime(2026, 11, 7, 8, 0, tzinfo=UTC)
    _fill(conn, until=friday_end)
    conn.execute("DELETE FROM ohlcv_history WHERE bar_time >= '2026-11-06T10:00:00+00:00' "
                 "AND bar_time < '2026-11-06T12:00:00+00:00'")
    conn.commit()
    settings = _settings()
    settings.pairs = ["USDJPY"]
    verdict = evaluate_strategy_adoption_gate(
        conn, meta=_meta(pairs=("USDJPY",)), name="myst", pairs=["USDJPY"], timeframe="1h",
        resolved=EMPTY, content_hash="h1", now=saturday, settings=settings,
        floor_mode="enforce", no_bars_path=tmp_path / "none.yaml")
    assert verdict.unevaluable_kind == "history_gap" and runs["holdout"] == []
    shown = status_history.collect(tmp_path, settings, conn, "UTC", saturday)
    assert shown.evaluation_history.state is status_history.State.GAP


# ---- 配備版の replay も評価時点で、共有 lease を持つ間に動く -------------------------

def _inventory_with_a_deployed_version(root, content_hash="base"):
    from agentic_fx.plugin.resolve import ApprovedInventory, InventoryBuildResult
    deployed = _meta(content_hash=content_hash)
    return InventoryBuildResult(
        inventory=ApprovedInventory(root=root, metas=(deployed,)), phase1_metas=(deployed,),
        resolved={}, rejected_strategies=())


@pytest.fixture
def traced_replays(tmp_path, monkeypatch, runs):
    """全 replay の (scope, content_hash, now, lease を他が持てないか)。"""
    from agentic_fx.store.history_lease import HistoryLeaseBusy, history_mutation_lease
    other = _conn(tmp_path)
    calls = []

    def trace(scope):
        def fn(*a, **kw):
            try:
                with history_mutation_lease(other):
                    held = False
            except HistoryLeaseBusy:
                held = True
            calls.append((scope, kw["content_hash"], kw["now"], held))
            return _metrics(trades=40, pf=1.5)
        return fn

    monkeypatch.setattr("agentic_fx.plugin.strategy_gate.holdout.run_in_sample",
                        trace("in_sample"))
    monkeypatch.setattr("agentic_fx.plugin.strategy_gate.holdout.run_holdout_gate",
                        trace("holdout"))
    return calls


@pytest.mark.real_history_guard
def test_the_deployed_version_is_replayed_at_the_evaluation_time(
        tmp_path, traced_replays):
    conn = _conn(tmp_path)
    end = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)
    _fill(conn, until=end)
    verdict = _gate(conn, _settings(), no_bars_path=tmp_path / "none.yaml",
                    inventory=_inventory_with_a_deployed_version(tmp_path),
                    compare_mode="enforce")
    assert verdict.evaluable and verdict.baseline_variant == "baseline"
    assert verdict.comparison is not None
    eval_now = end + timedelta(seconds=30)
    deployed = [c for c in traced_replays if c[1] == "base"]
    candidate = [c for c in traced_replays if c[1] == "h1"]
    assert sorted(c[0] for c in deployed) == ["holdout", "in_sample"]
    assert sorted(c[0] for c in candidate) == ["holdout", "in_sample"]
    assert {c[2] for c in traced_replays} == {eval_now}
    assert not any(c[3] for c in traced_replays)


def _add_revision(conn):
    conn.execute(
        "INSERT INTO history_revisions (kind, source, interval, symbol, bar_time, history_epoch, "
        "conflict_id, actor, created_at, reason_ref) VALUES ('replace_with_incoming','mt5','5m',"
        "'USDJPY','2026-11-03T13:45:00+00:00','none',1,'t','2026-11-14T00:00:00+00:00','r')")
    conn.commit()


def test_the_verdict_carries_the_epoch_read_while_the_shared_lease_is_held(
        tmp_path, monkeypatch, runs, history_guard_fake):
    from agentic_fx.core.history_epoch import history_epoch
    from agentic_fx.store import history_snapshot
    from agentic_fx.store.history_lease import HistoryLeaseBusy
    conn, other = _conn(tmp_path), _conn(tmp_path)
    _add_revision(conn)
    seen = []
    real = history_snapshot.history_epoch

    def probe(c):
        try:
            with _hold_exclusively(other):
                seen.append(False)
        except HistoryLeaseBusy:
            seen.append(True)
        return real(c)

    monkeypatch.setattr(history_snapshot, "history_epoch", probe)
    verdict = _gate(conn, _settings())
    assert seen == [True]
    assert verdict.history_epoch == history_epoch(conn) != "none"


def test_a_change_after_the_lease_is_released_does_not_alter_the_verdict_epoch(
        tmp_path, runs, history_guard_fake):
    from agentic_fx.core.history_epoch import history_epoch
    conn = _conn(tmp_path)
    verdict = _gate(conn, _settings())
    _add_revision(conn)
    assert verdict.history_epoch == "none" and history_epoch(conn) != "none"


def test_no_epoch_is_carried_when_the_lease_is_not_taken_or_not_obtained(
        tmp_path, monkeypatch, runs, history_guard_fake):
    from agentic_fx.store import history_lease
    conn, other = _conn(tmp_path), _conn(tmp_path)
    settings = _settings()
    settings.backtest.eval_source = "none"
    assert _gate(conn, settings).history_epoch is None
    real = history_lease.history_shared_lease
    monkeypatch.setattr(
        "agentic_fx.store.history_lease.history_shared_lease",
        lambda c: real(c, wait_sec=0.2))
    with _hold_exclusively(other):
        assert _gate(conn, _settings()).history_epoch is None


# ---- 固定した評価の終端と検査の区間 -------------------------------------------

LATE_NOW = datetime(2026, 11, 12, 18, 2, 20, tzinfo=UTC)


def _fill_with_hole(conn, symbol, *, until, hole):
    _fill(conn, symbol, until=until)
    conn.execute(
        "DELETE FROM ohlcv_history WHERE symbol=? AND bar_time>=? AND bar_time<?",
        (symbol, hole[0].isoformat(), hole[1].isoformat()))
    conn.commit()


@pytest.mark.real_history_guard
def test_the_check_covers_the_holdout_that_ends_at_the_fixed_boundary(tmp_path, runs):
    """別の設定銘柄が半日遅れると再生は半日前から始まる。その先頭の欠けで落ちる。"""
    from agentic_fx.backtest import eval_input

    conn = _conn(tmp_path)
    settings = _settings()
    settings.pairs = ["USDJPY", "EURUSD"]
    # 2026-10-12 は月曜。実時刻で決めた窓の始まり (18:00) より前、固定した終端の窓の中
    hole = (datetime(2026, 10, 12, 8, tzinfo=UTC), datetime(2026, 10, 12, 11, tzinfo=UTC))
    _fill_with_hole(conn, "USDJPY", until=LATE_NOW, hole=hole)
    _fill(conn, "EURUSD", until=LATE_NOW - timedelta(hours=12))
    with eval_input.capture(conn, eval_now=LATE_NOW, settings=settings,
                            no_bars_path=tmp_path / "none.yaml") as fixed:
        read = fixed.connect()
        verdict = evaluate_strategy_adoption_gate(
            conn, meta=_meta(pairs=("USDJPY",)), name="myst", pairs=["USDJPY"],
            timeframe="1h", resolved=EMPTY, content_hash="h1", now=LATE_NOW,
            settings=settings, floor_mode="enforce", history_conn=read,
            no_bars_path=tmp_path / "none.yaml")
        read.close()
    assert verdict.unevaluable_kind == "history_gap"
    assert runs["holdout"] == []


def test_without_a_late_series_the_fixed_boundary_changes_no_bar_of_the_window(tmp_path):
    conn = _conn(tmp_path)
    _fill(conn, "USDJPY", until=LATE_NOW)
    _fill(conn, "EURUSD", until=LATE_NOW)
    dataset = HistoryDataset("mt5", "5m")
    grace = timedelta(seconds=10)
    boundary = hh.evaluation_boundary(
        conn, dataset=dataset, pairs=["USDJPY", "EURUSD"], now=LATE_NOW, grace=grace)
    kw = dict(dataset=dataset, pairs=["USDJPY"], now=LATE_NOW, holdout_months=1, grace=grace)
    own = hh.check_history(conn, **kw)
    at = hh.check_history(conn, eval_at=boundary, **kw)
    assert (at.holdout_start, at.holdout_end, at.eval_now) == (
        own.holdout_start, own.holdout_end, own.eval_now)
    assert at.pairs == own.pairs
