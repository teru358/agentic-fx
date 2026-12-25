"""長い再生で worker を作り直すこと、作り直しをまたぐ扱い。

回数と合計の上限は内部の定数なので、test では小さく差し替える。
"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from agentic_fx.backtest.metrics import compute_metrics
from agentic_fx.backtest.runner import ReplayAbandoned, run_replay
from agentic_fx.plugin import loader, strategy_adapter
from agentic_fx.plugin.resolve import ResolvedIndicatorSet
from agentic_fx.plugin.sandbox import SandboxError
from agentic_fx.store import ohlcv as ohlcv_store
from tests.backtest.factories import DATASET_1M, H, SETTINGS, _conn, _row_at

from ._worker_isolation_support import needs_sandbox

_EMPTY = ResolvedIndicatorSet.empty(Path("/nonexistent/plugins"))
_HOLD = {"action": "hold", "rationale": "no-op", "direction": None,
         "entry_type": None, "limit_price": None, "stop_loss": None,
         "take_profit": None}


def _plugin(root: Path, source: str) -> loader.PluginMeta:
    d = root / "probe"
    d.mkdir(parents=True)
    (d / "plugin.py").write_text(source, encoding="utf-8")
    (d / "config.yaml").write_text(
        "kind: strategy\ntimeframe: 1h\npairs: [USDJPY]\nexit_mode: levels\n"
        "max_bars: 50\nparams: {}\n", encoding="utf-8")
    (d / "test_plugin.py").write_text("def test_ok():\n    pass\n")
    return loader._discover_one(d, "probe")


_HOLD_PLUGIN = ("def evaluate(df, indicators, signals, params):\n"
                "    return {'action': 'hold', 'rationale': 'flat'}\n")


def _seed(conn, hours: int) -> None:
    """上下に振れる 1 分足 (取引と決済が起きるように)。"""
    rows = []
    price = 100.0
    for i in range(hours * 60 + 1):
        price = 100.0 + ((i % 300) - 150 if (i // 300) % 2 else 150 - (i % 300)) * 0.004
        rows.append(_row_at(H + timedelta(minutes=i), o=price, h=price + 0.02,
                            l=price - 0.02, c=price))
    ohlcv_store.import_history_bars(conn, rows, source="dukascopy")


def _source(meta, conn, **kw):
    kw.setdefault("settings", SETTINGS)
    return strategy_adapter.build_intent_source(
        meta, conn=conn, pair="USDJPY", dataset=DATASET_1M, resolved=_EMPTY, **kw)


def _bar(i: int):
    from agentic_fx.core.contracts import Bar
    return Bar(symbol="USDJPY", interval="1h", ts=H + timedelta(hours=i),
               open=100.0, high=100.0, low=100.0, close=100.0, volume=1.0)


class _Fakes:
    """`PluginSession` の代わり。起動と close の順、掛けられた CPU 上限を残す。"""

    def __init__(self, monkeypatch, *, cpu=1.0, unreaped=(), fail_start=(),
                 cpu_none=()):
        self.log: list[str] = []
        self.caps: list[int] = []
        self.sessions: list = []
        outer = self

        class _Session:
            def __init__(self, meta, *, settings, resolved=None):
                self.no = len(outer.sessions) + 1
                outer.sessions.append(self)
                outer.caps.append(settings.sandbox_session_cpu_sec)
                self.pid = None
                self.worker_cpu_sec = None
                self.worker_returncode = None
                self.worker_signal = None
                self.sandbox_reason = None
                self.worker_unreaped = False

            def __enter__(self):
                outer.log.append(f"start{self.no}")
                if self.no in fail_start:
                    self.sandbox_reason = "worker_bootstrap_failed"
                    raise SandboxError("x", code="sandbox_unavailable",
                                       sandbox_reason="worker_bootstrap_failed")
                self.pid = 1000 + self.no
                return self

            def call(self, payload):
                return dict(_HOLD)

            def close(self):
                outer.log.append(f"close{self.no}")
                if self.pid is None:
                    return
                if self.no in unreaped:
                    self.worker_unreaped = True
                    return
                self.worker_cpu_sec = None if self.no in cpu_none else cpu
                self.worker_returncode = self.no
                self.worker_signal = 10 + self.no

        monkeypatch.setattr(strategy_adapter, "PluginSession", _Session)


@pytest.fixture
def small(monkeypatch):
    monkeypatch.setattr(strategy_adapter, "_CALLS_PER_WORKER", 3)


@pytest.fixture
def world(tmp_path):
    conn = _conn(tmp_path)
    _seed(conn, 24)
    return conn, _plugin(tmp_path / "plugins", _HOLD_PLUGIN)


def test_the_worker_is_replaced_every_n_calls(world, monkeypatch, small):
    conn, meta = world
    fakes = _Fakes(monkeypatch)
    src = _source(meta, conn)
    for i in range(7):
        src(_bar(i))
    assert fakes.log == ["start1", "close1", "start2", "close2", "start3"]
    assert src.cpu_sec is None  # 走っている間は確定しない
    src.close()
    src.close()
    assert fakes.log[-1] == "close3" and len(fakes.log) == 6
    assert (src.cpu_sec, src.workers, src.eval_count) == (3.0, 3, 7)
    # 終了状態は最後の worker のもの
    assert (src.worker_returncode, src.worker_signal, src.worker_pid) == (3, 13, 1003)


def test_the_call_count_that_ends_a_worker_is_two_thousand():
    assert strategy_adapter._CALLS_PER_WORKER == 2000
    assert strategy_adapter._REPLAY_CPU_LIMIT_SEC == 600


def test_an_injected_session_is_never_replaced(world, monkeypatch, small):
    conn, meta = world
    fakes = _Fakes(monkeypatch)

    class _Injected:
        calls = 0
        closed = False

        def call(self, payload):
            self.calls += 1
            return dict(_HOLD)

        def close(self):
            self.closed = True

    injected = _Injected()
    src = _source(meta, conn, session=injected)
    for i in range(7):
        src(_bar(i))
    src.close()
    assert (injected.calls, injected.closed, fakes.sessions) == (7, False, [])
    assert (src.cpu_sec, src.workers) == (None, 0)


def test_one_worker_without_a_cpu_reading_makes_the_total_unknown(
        world, monkeypatch, small):
    conn, meta = world
    _Fakes(monkeypatch, cpu_none={1})
    src = _source(meta, conn)
    for i in range(7):
        src(_bar(i))
    src.close()
    assert (src.cpu_sec, src.workers) == (None, 3)


def test_an_unreaped_worker_stops_the_replay_without_starting_another(
        world, monkeypatch, small):
    conn, meta = world
    fakes = _Fakes(monkeypatch, unreaped={1})
    src = _source(meta, conn)
    for i in range(3):
        src(_bar(i))
    with pytest.raises(SandboxError) as e:
        src(_bar(3))
    assert e.value.code == "crashed"
    assert fakes.log == ["start1", "close1"]
    src.close()
    assert src.cpu_sec is None


def test_should_stop_is_checked_between_closing_and_starting(
        world, monkeypatch, small):
    conn, meta = world
    fakes = _Fakes(monkeypatch)
    # close の後でだけ真になるので、起動の前の 1 点でしか止まれない
    src = _source(meta, conn, should_stop=lambda: "close1" in fakes.log)
    for i in range(3):
        src(_bar(i))
    with pytest.raises(ReplayAbandoned):
        src(_bar(3))
    assert fakes.log == ["start1", "close1"]
    src.close()
    assert (src.cpu_sec, src.workers) == (1.0, 1)


def test_the_total_cpu_limit_caps_the_last_worker_then_stops(
        world, monkeypatch, small):
    conn, meta = world
    monkeypatch.setattr(strategy_adapter, "_REPLAY_CPU_LIMIT_SEC", 100)
    fakes = _Fakes(monkeypatch, cpu=45.0)
    src = _source(meta, conn)
    for i in range(9):
        src(_bar(i))
    # 既定の 60 のまま 2 つ、残り 10 秒は 3 つめの OS の上限になる
    assert fakes.caps == [60, 55, 10]
    with pytest.raises(SandboxError) as e:
        src(_bar(9))
    assert e.value.code == "cpu_limit"
    assert len(fakes.sessions) == 3
    src.close()
    assert (src.cpu_sec, src.workers) == (135.0, 3)


def test_a_worker_without_a_cpu_reading_is_charged_its_whole_limit(
        world, monkeypatch, small):
    conn, meta = world
    monkeypatch.setattr(strategy_adapter, "_REPLAY_CPU_LIMIT_SEC", 100)
    fakes = _Fakes(monkeypatch, cpu=1.0, cpu_none={1})
    src = _source(meta, conn)
    for i in range(4):
        src(_bar(i))
    assert fakes.caps == [60, 40]
    src.close()


def test_a_failed_replacement_keeps_the_count_of_evaluations(
        world, monkeypatch, small):
    conn, meta = world
    _Fakes(monkeypatch, fail_start={2})
    src = _source(meta, conn)
    for i in range(3):
        src(_bar(i))
    with pytest.raises(SandboxError) as e:
        src(_bar(3))
    assert (e.value.code, src.eval_count) == ("sandbox_unavailable", 3)
    assert src.sandbox_reason == "worker_bootstrap_failed"
    src.close()
    # 起こせなかった worker は CPU の合計にも数にも入れない
    assert (src.cpu_sec, src.workers, src.worker_returncode) == (1.0, 1, 1)


@needs_sandbox
@pytest.mark.parametrize("how", ["rewritten", "removed"])
def test_a_candidate_changed_between_workers_is_reported_as_such(
        world, small, how):
    conn, meta = world
    src = _source(meta, conn)
    for i in range(3):
        src(_bar(i))
    if how == "rewritten":
        (meta.path / "plugin.py").write_text(_HOLD_PLUGIN + "X = 1\n")
    else:
        (meta.path / "plugin.py").unlink()
    with pytest.raises(SandboxError) as e:
        src(_bar(3))
    assert e.value.code == "candidate_changed"
    assert str(e.value) == "実行中に候補が変わった"
    src.close()
    assert src.workers == 1 and src.cpu_sec is not None


@needs_sandbox
def test_a_candidate_changed_before_the_first_worker_keeps_the_old_classification(
        world):
    conn, meta = world
    (meta.path / "plugin.py").write_text(_HOLD_PLUGIN + "X = 1\n")
    src = _source(meta, conn)
    with pytest.raises(SandboxError) as e:
        src(_bar(0))
    assert e.value.code == "backtest_failed"
    src.close()


# --- 実物の worker ------------------------------------------------------------

_TRADING_PLUGIN = """
def evaluate(df, indicators, signals, params):
    close = float(df["close"].iloc[-1])
    mean = float(df["close"].tail(3).mean())
    if close == mean:
        return {"action": "hold", "rationale": "flat"}
    side = 1.0 if close > mean else -1.0
    return {"action": "open", "rationale": "momentum",
            "direction": "long" if side > 0 else "short", "entry_type": "market",
            "stop_loss": close - side * 0.3, "take_profit": close + side * 0.6}
"""


def _replay(conn, meta, *, hours: int, decisions: list):
    src = _source(meta, conn,
                  decision_sink=lambda ts, r: decisions.append((ts, r)))
    try:
        result = run_replay(
            SETTINGS, symbol="USDJPY", dataset=DATASET_1M, start=H,
            end=H + timedelta(hours=hours), intent_source=src,
            eval_timeframe="1h", history_conn=conn)
    finally:
        src.close()
    blob = json.dumps(
        {"orders": result.orders, "equity": result.equity_curve,
         "snapshots": result.snapshots, "metrics": compute_metrics(result),
         "decisions": decisions},
        sort_keys=True, default=str)
    return blob.encode(), src, result


@needs_sandbox
def test_replacing_workers_does_not_change_a_stateless_strategy_by_one_byte(
        tmp_path, monkeypatch):
    conn = _conn(tmp_path)
    _seed(conn, 24)
    meta = _plugin(tmp_path / "plugins", _TRADING_PLUGIN)

    monkeypatch.setattr(strategy_adapter, "_CALLS_PER_WORKER", 10**9)
    one, one_src, one_result = _replay(conn, meta, hours=24, decisions=[])
    monkeypatch.setattr(strategy_adapter, "_CALLS_PER_WORKER", 4)
    many, many_src, _ = _replay(conn, meta, hours=24, decisions=[])

    assert any(o["closed_at"] for o in one_result.orders), "決済の無い再生では照合にならない"
    assert one_src.workers == 1 and many_src.workers >= 4
    assert many == one
    assert many_src.cpu_sec > one_src.cpu_sec


_HEAVY_PLUGIN = """
def evaluate(df, indicators, signals, params):
    n = 0
    for i in range(6_000_000):
        n += i & 1
    return {"action": "hold", "rationale": "flat"}
"""


@needs_sandbox
def test_cpu_that_one_worker_cannot_carry_completes_with_replacement(
        tmp_path, monkeypatch):
    conn = _conn(tmp_path)
    _seed(conn, 30)
    meta = _plugin(tmp_path / "plugins", _HEAVY_PLUGIN)
    settings = SETTINGS.model_copy(update={"plugin": SETTINGS.plugin.model_copy(
        update={"sandbox_session_cpu_sec": 2})})

    # 何回で死ぬかは機の速さで変わるので、まず 1 つの worker が死ぬまで呼んで数える
    monkeypatch.setattr(strategy_adapter, "_CALLS_PER_WORKER", 10**9)
    calls = _calls_until_cpu_limit(_source(meta, conn, settings=settings))

    # 1 つの worker が持てた回数の 4 分の 1 ごとに作り直せば、同じ回数を超えて完走する
    per_worker = max((calls - 1) // 4, 1)
    monkeypatch.setattr(strategy_adapter, "_CALLS_PER_WORKER", per_worker)
    src = _source(meta, conn, settings=settings)
    try:
        for i in range(calls + 1):
            src(_bar(i % 24))
    finally:
        src.close()
    assert src.eval_count == calls + 1
    assert src.workers == -(-(calls + 1) // per_worker) and src.workers > 1
    assert src.cpu_sec > 2.0


def _calls_until_cpu_limit(src) -> int:
    with pytest.raises(SandboxError) as e:
        for i in range(2000):
            src(_bar(i % 24))
    assert e.value.code == "cpu_limit"
    src.close()
    return src.eval_count


@needs_sandbox
def test_the_total_limit_stops_a_real_worker_at_the_remaining_cpu(
        tmp_path, monkeypatch):
    """合計の残りが OS の上限になり、その死は `cpu_limit` に分類される。"""
    conn = _conn(tmp_path)
    _seed(conn, 30)
    meta = _plugin(tmp_path / "plugins", _HEAVY_PLUGIN)
    monkeypatch.setattr(strategy_adapter, "_REPLAY_CPU_LIMIT_SEC", 2)
    src = _source(meta, conn)
    _calls_until_cpu_limit(src)
    assert src.workers == 1 and src.cpu_sec < 3.0
