"""長い再生で worker を作り直すこと、作り直しをまたぐ扱い。

回数と合計の上限は内部の定数なので、test では小さく差し替える。
"""
from __future__ import annotations

import json
import os
import resource
import select
import signal
from datetime import timedelta
from pathlib import Path

import pytest

from agentic_fx.backtest.metrics import compute_metrics
from agentic_fx.backtest.runner import ReplayAbandoned, run_replay
from agentic_fx.core import worker_limits
from agentic_fx.plugin import loader, sandbox, strategy_adapter
from agentic_fx.plugin.gate_pytest import run_gate_pytest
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


@pytest.mark.parametrize("cpu,caps", [
    (47.5, [60, 53, 5]),  # 残りがちょうど起動に要る分なら起こす
    (48.0, [60, 52]),     # 足りなければ起こさない
])
def test_a_worker_is_not_started_without_the_cpu_its_startup_needs(
        world, monkeypatch, small, cpu, caps):
    conn, meta = world
    monkeypatch.setattr(strategy_adapter, "_REPLAY_CPU_LIMIT_SEC", 100)
    fakes = _Fakes(monkeypatch, cpu=cpu)
    src = _source(meta, conn)
    for i in range(3 * len(caps)):
        src(_bar(i))
    with pytest.raises(SandboxError) as e:
        src(_bar(3 * len(caps)))
    assert e.value.code == "cpu_limit"
    assert fakes.caps == caps
    src.close()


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
    # 起動に要る分 (5 秒) を下回らない合計にする
    monkeypatch.setattr(strategy_adapter, "_REPLAY_CPU_LIMIT_SEC", 6)
    src = _source(meta, conn)
    _calls_until_cpu_limit(src)
    assert src.workers == 1 and src.cpu_sec < 7.0


# --- 応答の後に死んだ worker --------------------------------------------------


def _wait_dead(pid: int) -> None:
    """回収せずに終了を待つ (回収は session の仕事)。"""
    os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)


def _exit_by_itself(session) -> None:
    """親の知らない close の要求を送り、worker を終了コード 0 で終わらせる。"""
    os.write(session._proc.stdin.fileno(), b'{"op": "close", "id": "x"}\n')


@needs_sandbox
@pytest.mark.parametrize("die,returncode,reason", [
    (lambda s: os.kill(s.pid, signal.SIGSYS), -31, "sigsys_unattributed"),
    (lambda s: os.kill(s.pid, signal.SIGKILL), -9, None),
    (lambda s: os.kill(s.pid, signal.SIGTERM), -15, None),
    (_exit_by_itself, 0, None),
], ids=["sigsys", "sigkill", "sigterm", "exit_0"])
def test_a_worker_that_died_after_its_last_answer_is_not_silently_replaced(
        world, small, die, returncode, reason):
    conn, meta = world
    src = _source(meta, conn)
    for i in range(3):
        src(_bar(i))
    die(src._session)
    _wait_dead(src._session.pid)
    with pytest.raises(SandboxError) as e:
        src(_bar(3))
    assert (e.value.code, e.value.sandbox_reason) == ("crashed", reason)
    assert (src.workers, src.worker_returncode, src.sandbox_reason) == (
        1, returncode, reason)
    src.close()


@needs_sandbox
def test_a_worker_that_had_to_be_killed_while_closing_is_not_silently_replaced(
        world, small, monkeypatch):
    """時間切れ以外で close の応答が取れず親が止めた worker は、失敗。"""
    conn, meta = world

    def _no_answer(session):
        raise OSError("no answer to close")

    monkeypatch.setattr(sandbox.PluginSession, "_graceful_close", _no_answer)
    src = _source(meta, conn)
    for i in range(3):
        src(_bar(i))
    with pytest.raises(SandboxError) as e:
        src(_bar(3))
    assert e.value.code == "crashed"
    assert (src.workers, src.worker_returncode) == (1, -9)
    src.close()


def _shorten_close_wait(src) -> None:
    """通常の呼び出しは既定の時間のまま、閉じる待ちだけを短くする。"""
    src._session._settings = src._session._settings.model_copy(
        update={"sandbox_timeout_sec": 2.0})


# 終了の間際に走る処理を worker に仕込む strategy
_AT_EXIT_PLUGIN = """
import pandas as pd


def evaluate(df, indicators, signals, params):
    modules = pd.io.common.os.sys.modules
    modules["atexit"].register({hook})
    return {{"action": "hold", "rationale": "flat"}}
"""


def _timeout_warnings(caplog) -> list:
    return [r for r in caplog.records
            if "timed out while closing" in r.getMessage()]


@needs_sandbox
@pytest.mark.parametrize("waiting_for", ["answer", "exit"])
def test_a_worker_killed_only_because_closing_timed_out_is_replaced(
        tmp_path, small, caplog, waiting_for):
    """それまでの応答は全部正常で、待ちの時間切れは機の負荷でも起きる。"""
    conn = _conn(tmp_path)
    _seed(conn, 24)
    source = (_HOLD_PLUGIN if waiting_for == "answer" else _AT_EXIT_PLUGIN.format(
        hook='modules["time"].sleep, 60'))
    meta = _plugin(tmp_path / "plugins", source)
    src = _source(meta, conn)
    for i in range(3):
        src(_bar(i))
    _shorten_close_wait(src)
    if waiting_for == "answer":
        os.kill(src._session.pid, signal.SIGSTOP)
    src(_bar(3))
    assert (src.workers, src.worker_returncode, src.eval_count) == (1, -9, 4)
    assert len(_timeout_warnings(caplog)) == 1
    src.close()


@needs_sandbox
def test_a_worker_that_exits_abnormally_while_closing_is_a_failure(
        tmp_path, small, caplog):
    conn = _conn(tmp_path)
    _seed(conn, 24)
    meta = _plugin(tmp_path / "plugins", _AT_EXIT_PLUGIN.format(
        hook='modules["os"]._exit, 3'))
    src = _source(meta, conn)
    for i in range(3):
        src(_bar(i))
    _shorten_close_wait(src)
    with pytest.raises(SandboxError) as e:
        src(_bar(3))
    assert (e.value.code, src.worker_returncode) == ("crashed", 3)
    assert not _timeout_warnings(caplog)
    src.close()


@needs_sandbox
@pytest.mark.parametrize("sig,sent", [
    (signal.SIGTERM, True),   # kill は送ったが、別の signal で終わっていた
    (signal.SIGKILL, False),  # 送る前に SIGKILL で終わっていた
])
def test_a_worker_that_died_on_its_own_after_the_wait_expired_is_a_failure(
        tmp_path, small, monkeypatch, caplog, sig, sent):
    conn = _conn(tmp_path)
    _seed(conn, 24)
    meta = _plugin(tmp_path / "plugins", _AT_EXIT_PLUGIN.format(
        hook='modules["time"].sleep, 60'))
    src = _source(meta, conn)
    for i in range(3):
        src(_bar(i))
    _shorten_close_wait(src)

    def _dies_first(session):
        os.kill(session.pid, sig)
        _wait_dead(session.pid)
        if not sent:
            raise ProcessLookupError

    monkeypatch.setattr(sandbox.PluginSession, "_send_group_kill", _dies_first)
    with pytest.raises(SandboxError) as e:
        src(_bar(3))
    assert (e.value.code, src.worker_returncode) == ("crashed", -sig)
    assert not _timeout_warnings(caplog)
    src.close()


@needs_sandbox
def test_output_left_before_the_close_request_is_a_failure(world, small, caplog):
    conn, meta = world
    src = _source(meta, conn)
    for i in range(3):
        src(_bar(i))
    src._session._stdout_buffer.extend(b'{"ok": true}\n')
    with pytest.raises(SandboxError) as e:
        src(_bar(3))
    assert (e.value.code, src.worker_returncode) == ("protocol_error", -9)
    assert not _timeout_warnings(caplog)
    src.close()


@needs_sandbox
def test_a_broken_answer_to_close_is_a_failure(world, small, monkeypatch, caplog):
    conn, meta = world

    def _mismatch(session, response, request_id, *, allowed):
        session._protocol_failure("plugin worker response does not match the request")

    src = _source(meta, conn)
    for i in range(3):
        src(_bar(i))
    monkeypatch.setattr(sandbox.PluginSession, "_check_response_envelope", _mismatch)
    with pytest.raises(SandboxError) as e:
        src(_bar(3))
    assert (e.value.code, src.worker_returncode) == ("protocol_error", -9)
    assert not _timeout_warnings(caplog)
    src.close()


# protocol fd は 3 以上の最初の FIFO。close の応答の前後に余分な行を足す
_EXTRA_AFTER_ANSWER_PLUGIN = """
import pandas as pd


def evaluate(df, indicators, signals, params):
    modules = pd.io.common.os.sys.modules
    os, time = modules["os"], modules["time"]

    def extra():
        time.sleep(0.3)
        for fd in range(3, 64):
            try:
                if os.fstat(fd).st_mode & 0o170000 == 0o010000:
                    os.write(fd, b"extra\\n")
                    break
            except OSError:
                pass
        time.sleep({linger})

    modules["atexit"].register(extra)
    return {{"action": "hold", "rationale": "flat"}}
"""

# close の応答だけを壊れた行にする (終了コードは 0)
_BROKEN_ANSWER_PLUGIN = """
import pandas as pd


def evaluate(df, indicators, signals, params):
    modules = pd.io.common.os.sys.modules
    worker, os = modules["__main__"], modules["os"]
    write = worker._write_line

    def broken(fd, obj):
        if "cpu_sec" in obj:
            os.write(fd, b"broken\\n")
        else:
            write(fd, obj)

    worker.__dict__["_write_line"] = broken
    return {"action": "hold", "rationale": "flat"}
"""


def _three_calls(tmp_path, source):
    conn = _conn(tmp_path)
    _seed(conn, 24)
    src = _source(_plugin(tmp_path / "plugins", source), conn)
    for i in range(3):
        src(_bar(i))
    return src


def _exit_before(monkeypatch, method: str) -> None:
    """親が `method` を始める前に worker が終わっている順にする。"""
    original = getattr(sandbox.PluginSession, method)

    def late(session, *args):
        if session._closing:
            _wait_dead(session.pid)
        return original(session, *args)

    monkeypatch.setattr(sandbox.PluginSession, method, late)


def _assert_next_call_is_a_protocol_violation(src, returncode, caplog):
    with pytest.raises(SandboxError) as e:
        src(_bar(3))
    assert (e.value.code, src.worker_returncode) == ("protocol_error", returncode)
    assert not _timeout_warnings(caplog)
    src.close()


@needs_sandbox
@pytest.mark.parametrize("linger,returncode", [(60, -9), (0, 0)],
                         ids=["then_stops", "then_exits"])
def test_output_after_the_answer_to_close_is_a_failure(
        tmp_path, small, caplog, linger, returncode):
    src = _three_calls(tmp_path, _EXTRA_AFTER_ANSWER_PLUGIN.format(linger=linger))
    _shorten_close_wait(src)
    _assert_next_call_is_a_protocol_violation(src, returncode, caplog)


@needs_sandbox
@pytest.mark.parametrize("seen", ["before_the_exit", "after_the_exit"])
def test_a_broken_answer_from_a_worker_that_exits_cleanly_is_a_failure(
        tmp_path, small, monkeypatch, caplog, seen):
    src = _three_calls(tmp_path, _BROKEN_ANSWER_PLUGIN)
    # 親が読んでから kill するまで / 読み始めるまで に worker が終わる
    _exit_before(monkeypatch, "_kill" if seen == "before_the_exit"
                 else "_read_response")
    _assert_next_call_is_a_protocol_violation(src, 0, caplog)


@needs_sandbox
def test_a_good_answer_read_only_after_the_exit_is_not_a_failure(
        tmp_path, small, monkeypatch, caplog):
    src = _three_calls(tmp_path, _HOLD_PLUGIN)
    original = sandbox.PluginSession._read_response

    def late_while_closing(session, *args):
        if session._closing:
            _wait_dead(session.pid)
        return original(session, *args)

    monkeypatch.setattr(sandbox.PluginSession, "_read_response", late_while_closing)
    src(_bar(3))
    assert (src.workers, src.worker_returncode, src.eval_count) == (1, 0, 4)
    assert not _timeout_warnings(caplog)
    src.close()


@needs_sandbox
def test_an_answer_that_arrives_just_too_late_is_not_a_failure(
        tmp_path, small, monkeypatch, caplog):
    """時間切れの後、kill の前に届いた正しい応答は余分な出力と数えない。"""
    source = _AT_EXIT_PLUGIN.format(hook='modules["time"].sleep, 60')
    src = _three_calls(tmp_path, source)
    os.kill(src._session.pid, signal.SIGSTOP)
    _shorten_close_wait(src)
    original = sandbox.PluginSession._deadline_expired

    def answers_then_expires(session, timeout_sec):
        os.kill(session.pid, signal.SIGCONT)
        select.select([session._stdout_fd], [], [], 30)
        return original(session, timeout_sec)

    monkeypatch.setattr(sandbox.PluginSession, "_deadline_expired",
                        answers_then_expires)
    src(_bar(3))
    assert (src.workers, src.worker_returncode, src.eval_count) == (1, -9, 4)
    assert len(_timeout_warnings(caplog)) == 1
    src.close()


@needs_sandbox
def test_the_close_at_the_end_of_a_replay_does_not_judge_the_exit(world, small):
    conn, meta = world
    src = _source(meta, conn)
    src(_bar(0))
    pid = src._session.pid
    os.kill(pid, signal.SIGTERM)
    _wait_dead(pid)
    src.close()
    assert src.worker_returncode == -15


# --- thread の数の上限 ----------------------------------------------------------

_THREAD_PLUGIN = """
import pandas as pd


def compute(df, params):
    modules = pd.io.common.os.sys.modules
    threading = modules["threading"]
    release = threading.Event()
    started = []
    try:
        for _ in range(5):
            t = threading.Thread(target=release.wait, args=(5,))
            t.start()
            started.append(t)
    except RuntimeError:
        pass
    release.set()
    for t in started:
        t.join()
    return {"threads": float(len(started))}
"""


def _threads_started(tmp_path) -> float:
    import pandas as pd

    from agentic_fx.config import PluginSettings

    d = tmp_path / "threads"
    d.mkdir()
    (d / "plugin.py").write_text(_THREAD_PLUGIN)
    (d / "config.yaml").write_text("kind: indicator\n")
    (d / "test_plugin.py").write_text("def test_ok():\n    pass\n")
    df = pd.DataFrame(
        {k: [1.0] for k in ("open", "high", "low", "close", "volume")},
        index=pd.DatetimeIndex(["2026-01-01T00:00:00Z"]))
    with sandbox.PluginSession(loader._discover_one(d, "threads"),
                               settings=PluginSettings()) as session:
        return session.call({"df": df, "params": {}})["threads"]


def _inject_low_headroom(tmp_path, monkeypatch) -> None:
    """機全体の thread 数が 1 で余裕が無い、と読ませる (上限は 1 本になる)。"""
    fake = tmp_path / "loadavg"
    fake.write_text("0.00 0.00 0.00 1/1 1\n")
    monkeypatch.setattr(worker_limits, "LOADAVG_PATH", str(fake))
    monkeypatch.setattr(worker_limits, "NPROC_HEADROOM", 0)


@needs_sandbox
@pytest.mark.parametrize("readable", [True, False])
def test_the_real_plugin_worker_can_create_an_ordinary_number_of_threads(
        tmp_path, monkeypatch, readable):
    if not readable:  # 数を読めなくても起動は失敗しない
        monkeypatch.setattr(worker_limits, "LOADAVG_PATH", str(tmp_path / "none"))
    assert _threads_started(tmp_path) == 5.0


@needs_sandbox
def test_the_thread_limit_is_enforced_in_the_real_plugin_worker(
        tmp_path, monkeypatch):
    _inject_low_headroom(tmp_path, monkeypatch)
    assert _threads_started(tmp_path) == 0.0


_GATE_TEST = """
import threading


def test_threads():
    threading.stack_size(65536)
    release = threading.Event()
    started = []
    try:
        for _ in range(20):
            t = threading.Thread(target=release.wait, args=(5,))
            t.start()
            started.append(t)
    except RuntimeError:
        pass
    release.set()
    for t in started:
        t.join()
    assert len(started) == EXPECTED
"""


@needs_sandbox
@pytest.mark.parametrize("loadavg,expected", [
    ("real", 20), ("missing", 20), ("low", 0)])
def test_the_gate_worker_has_the_same_thread_limit(
        tmp_path, monkeypatch, loadavg, expected):
    d = tmp_path / "gate"
    d.mkdir()
    (d / "plugin.py").write_text("V = 1\n")
    (d / "config.yaml").write_text("kind: indicator\n")
    (d / "test_plugin.py").write_text(_GATE_TEST.replace("EXPECTED", str(expected)))
    if loadavg == "low":
        _inject_low_headroom(tmp_path, monkeypatch)
    elif loadavg == "missing":
        monkeypatch.setattr(worker_limits, "LOADAVG_PATH", str(tmp_path / "none"))
    result = run_gate_pytest(d, settings=SETTINGS)
    assert result.passed, result.stdout_tail


@pytest.mark.parametrize("content,hard,expected", [
    ("0.1 0.2 0.3 2/1500 999\n", resource.RLIM_INFINITY, 1500 + 1024),
    ("0.1 0.2 0.3 2/1500 999\n", 2000, 2000),
    ("0.1 0.2 0.3 1500 999\n", 2000, None),
    ("0.1 0.2 0.3 2/x 999\n", 2000, None),
    ("0.1 0.2 0.3 2/0 999\n", 2000, None),
    ("", 2000, None),
    (None, 2000, None),
], ids=["sum", "hard_limit", "no_slash", "not_a_number", "zero", "empty", "missing"])
def test_the_thread_limit_is_the_machine_total_plus_headroom(
        tmp_path, monkeypatch, content, hard, expected):
    path = tmp_path / "loadavg"
    if content is not None:
        path.write_text(content)
    monkeypatch.setattr(worker_limits, "LOADAVG_PATH", str(path))
    monkeypatch.setattr(worker_limits.resource, "getrlimit", lambda _r: (hard, hard))
    assert worker_limits.nproc_limit() == expected


def test_the_thread_limit_reads_the_real_loadavg():
    assert worker_limits.nproc_limit() > worker_limits.NPROC_HEADROOM
