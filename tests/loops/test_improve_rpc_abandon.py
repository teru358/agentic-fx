"""RPC の時間切れと mission の終わりで、親の再生も止まり何も残らない。"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest

from agentic_fx.backtest import holdout, runner as replay_runner
from agentic_fx.backtest.runner import ReplayAbandoned
from agentic_fx.core import rpc_call as rpc_mod
from agentic_fx.core.mission_protocol import write_frame
from agentic_fx.core.rpc_call import RpcCall, RpcSlot
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.plugin import strategy_adapter
from agentic_fx.tools.registry import harness_fault
from agentic_fx.runners import worker_runner as wr_mod
from agentic_fx.runners.worker_runner import WorkerRunner
from agentic_fx.tools.improve_rpc_tools import RpcOutcome

from tests.backtest.factories import WED, SETTINGS as BT_SETTINGS, _conn, DATASET_1M
from tests.backtest.test_runner import _seed_history
from tests.fixtures import indicator_wiring as fx
from tests.fixtures.wiring_envs import (
    activity_text, improve_env_with_activity, prepare_ctx,
)
from tests.runners.test_worker_runner import (
    NOW, SETTINGS, FixedClock, _mission, _rag, _root,
)

_WAIT = 60


# ---- 状態の移り方 ---------------------------------------------------

def test_a_call_moves_out_of_running_only_once():
    accepted, abandoned = RpcCall(), RpcCall()
    assert accepted.accept("r") is True
    assert accepted.abandon() is False and accepted.abandoned is False
    assert accepted.accept("other") is False and accepted.outcome == "r"
    assert abandoned.abandon() is True
    assert abandoned.accept("r") is False and abandoned.outcome is None
    assert abandoned.abandon() is False


def test_slot_holds_one_call_and_nothing_after_close():
    slot = RpcSlot()
    first = slot.begin()
    assert first is not None and slot.begin() is None
    first.abandon()
    assert slot.begin() is None  # 放棄しても thread が返すまで空かない
    slot.release(first)
    second = slot.begin()
    assert second is not None
    slot.close()
    assert second.abandoned
    slot.release(second)
    assert slot.begin() is None


def test_slot_waits_for_an_accepted_call_to_be_returned():
    slot = RpcSlot()
    first = slot.begin()
    first.accept("r")
    got = []
    thread = threading.Thread(target=lambda: got.append(slot.begin()))
    thread.start()
    thread.join(0.2)
    assert thread.is_alive()
    slot.release(first)
    thread.join(_WAIT)
    assert got[0] is not None


def test_wait_idle_warns_at_each_threshold_and_then_keeps_waiting():
    slot = RpcSlot()
    call = slot.begin()
    warned: list[float] = []

    def warn(sec):
        warned.append(sec)
        if len(warned) == 2:
            threading.Timer(0.05, slot.release, args=[call]).start()

    slot.wait_idle((0.02, 0.01, 0.02), warn)
    assert warned == [0.01, 0.02] and slot.current() is None


def test_files_are_removed_unless_kept():
    removed = []
    call = RpcCall()
    call.hold_file(lambda: removed.append("a"))
    call.hold_file(lambda: (_ for _ in ()).throw(OSError("x")))
    call.discard_files()
    call.discard_files()
    assert removed == ["a"]
    call.hold_file(lambda: removed.append("b"))
    call.keep_files()
    call.discard_files()
    assert removed == ["a"]


# ---- 再生を打ち切る位置 ---------------------------------------------

def _run_in_sample(hist, events, *, should_stop, record_fn=None):
    return holdout.run_in_sample(
        BT_SETTINGS, history_conn=hist, symbol="USDJPY", dataset=DATASET_1M,
        intent_source=lambda bar: events.append("eval"), eval_timeframe="1h",
        plugin_ref="p", content_hash="h", kind="strategy",
        now=WED + timedelta(days=120),
        record_fn=record_fn or (lambda kw: events.append("record")),
        **({} if should_stop is None else {"should_stop": should_stop}))


@pytest.fixture
def traced(tmp_path, monkeypatch):
    hist = _conn(tmp_path)
    _seed_history(hist)
    events: list[str] = []
    monkeypatch.setattr(holdout, "core_commit", lambda: "c")
    real_feed, real_metrics = replay_runner.BarFeed, holdout.compute_metrics

    def feed(*a, **k):
        events.append("history")
        return real_feed(*a, **k)

    def metrics(result):
        events.append("metrics")
        return real_metrics(result)

    monkeypatch.setattr(replay_runner, "BarFeed", feed)
    monkeypatch.setattr(holdout, "compute_metrics", metrics)
    return hist, events


def test_should_stop_is_read_around_every_stage(traced):
    hist, events = traced
    _run_in_sample(hist, events,
                   should_stop=lambda: events.append("?") and False)
    trace = [e for e in events if e != "eval"]
    assert trace[:3] == ["?", "history", "?"]
    assert trace[-4:] == ["?", "metrics", "?", "record"]
    ticks = trace[3:-4]
    assert ticks and set(ticks) == {"?"}
    # 1 分足 1 本ごと
    start = WED
    boundary = holdout.in_sample_until(
        WED + timedelta(days=120), BT_SETTINGS.backtest.holdout_months)
    first = start + timedelta(hours=2 if start.minute else 1)
    assert len(ticks) == int((boundary - first) / timedelta(minutes=1))


@pytest.mark.parametrize("stop_at,never", [
    (1, "history"), (3, "eval"), ("metrics", "metrics"), ("record", "record")])
def test_abandoned_replay_stops_before_the_next_stage(traced, stop_at, never):
    hist, events = traced
    reads = []
    total = []
    if isinstance(stop_at, str):
        _run_in_sample(hist, events, should_stop=lambda: total.append(1) and False)
        stop_at = len(total) - (1 if stop_at == "metrics" else 0)
        events.clear()

    def should_stop():
        reads.append(1)
        return len(reads) >= stop_at

    with pytest.raises(ReplayAbandoned):
        _run_in_sample(hist, events, should_stop=should_stop)
    assert never not in events and "record" not in events


# ---- 実際の plugin worker -------------------------------------------

_CONFIG = (
    "kind: strategy\ntimeframe: 1h\npairs: [USDJPY]\nexit_mode: levels\n"
    "max_bars: 50\nparams: {}\n")
_PLUGIN = ('def evaluate(df, indicators, signals, params):\n'
           '    return {"action": "hold", "rationale": "r"}\n')


def _fake_mission_child(monkeypatch, child_body, killed=None):
    """mission worker だけを pipe の子役に差し替える。plugin worker は本物。
    親が子を止めると `killed` が立つ (本物の子と同じく、そこで pipe を閉じる)。"""
    r, w = os.pipe()
    r2, w2 = os.pipe()
    failures: list[BaseException] = []

    def child():
        child_in = os.fdopen(r2, "rb")
        child_out = os.fdopen(w, "wb")
        try:
            json.loads(child_in.readline())
            write_frame(child_out, {"type": "ready", "seq": 1, "ok": True})
            json.loads(child_in.readline())  # go
            child_body(child_in, child_out)
        except BaseException as e:  # noqa: BLE001 — 親の thread へ持ち帰る
            failures.append(e)
        finally:
            child_out.close()

    class FakeProc:
        pid = os.getpid()
        stdin = os.fdopen(w2, "wb")
        stdout = os.fdopen(r, "rb")
        returncode = None

        def poll(self):
            return None

        def wait(self, timeout=None):
            return -9

    real_popen, real_killpg = subprocess.Popen, os.killpg

    def popen(args, *a, **k):
        if "agentic_fx.mission_worker" in args:
            return FakeProc()
        return real_popen(args, *a, **k)

    monkeypatch.setattr(wr_mod.subprocess, "Popen", popen)
    def killpg(pid, sig):
        if pid != os.getpid():
            real_killpg(pid, sig)
        elif killed is not None:
            killed.set()

    monkeypatch.setattr(wr_mod.os, "killpg", killpg)
    thread = threading.Thread(target=child, daemon=True)
    thread.start()
    return thread, failures


def _rpc(child_out, seq, rpc_id="1"):
    write_frame(child_out, {"type": "tool_rpc", "seq": seq, "rpc_id": rpc_id,
                            "name": "run_backtest",
                            "args": {"name": "probe", "pair": "USDJPY"}})


def _real_env(tmp_path, monkeypatch, *, rpc_timeout, hold=True):
    loop, conn, root, activity = improve_env_with_activity(tmp_path)
    fx.seed_history(conn)
    loop._settings = loop._settings.model_copy(update={
        "improve": loop._settings.improve.model_copy(
            update={"backtest_rpc_timeout_sec": rpc_timeout})})
    ctx = prepare_ctx(loop, now=fx.NOW)
    cand = ctx.staging_dir / "probe"
    cand.mkdir(parents=True)
    (cand / "plugin.py").write_text(_PLUGIN, encoding="utf-8")
    (cand / "config.yaml").write_text(_CONFIG, encoding="utf-8")
    (cand / "test_plugin.py").write_text("def test_x():\n    pass\n",
                                         encoding="utf-8")
    monkeypatch.setattr(
        "agentic_fx.core.improve_admission.choose_for_mission",
        lambda *a: SimpleNamespace(refusal=None, worker_options={}))
    runner = loop._build_worker_runner(ctx)

    # 本物の worker が 1 回評価した後で、放棄されるまで次の足へ進ませない
    live = threading.Event()
    seen: dict = {}
    real_call = strategy_adapter.PluginStrategyIntentSource.__call__

    def call(source, bar):
        out = real_call(source, bar)
        if "pid" not in seen and source._session is not None:
            seen["pid"] = source._session.pid
            seen["call"] = ctx.rpc_slot.current()
            live.set()
            assert seen["call"].wait(_WAIT)
        return out

    if hold:
        monkeypatch.setattr(
            strategy_adapter.PluginStrategyIntentSource, "__call__", call)
    tmp_root = tmp_path / "tmproot"
    tmp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_root))
    return SimpleNamespace(loop=loop, conn=conn, root=root, activity=activity,
                           ctx=ctx, runner=runner, live=live, seen=seen,
                           tmp_root=tmp_root)


def _start_clock_after_first_evaluation(env, monkeypatch, rpc_timeout):
    """時間切れの待ちだけを、worker が 1 回評価した後から数え始める。"""
    real_wait = RpcCall.wait

    def wait(call, timeout=None):
        if timeout == rpc_timeout:
            assert env.live.wait(_WAIT)
        return real_wait(call, timeout)

    monkeypatch.setattr(rpc_mod.RpcCall, "wait", wait)


def _assert_nothing_left(env):
    assert env.seen["call"].abandoned
    assert env.ctx.rpc_slot.current() is None
    assert env.ctx.ledger._reservations == 0  # 受理の予約は返っている
    with pytest.raises(ProcessLookupError):
        os.kill(env.seen["pid"], 0)
    env.ctx.ledger.freeze(drain_timeout_sec=0)
    assert env.ctx.ledger.entries() == []
    archive = env.root / "plugins" / "_archive"
    assert not archive.exists() or [p for p in archive.rglob("*")
                                    if p.is_file()] == []
    assert env.conn.execute(
        "SELECT COUNT(*) FROM backtest_runs").fetchone()[0] == 0
    assert list(env.tmp_root.iterdir()) == []
    (line,) = [l for l in activity_text(env.activity).splitlines()
               if "backtest_cpu" in l]
    assert "result=abandoned" in line


def test_rpc_timeout_stops_the_real_worker_and_leaves_nothing(
        tmp_path, monkeypatch):
    env = _real_env(tmp_path, monkeypatch, rpc_timeout=0.01)
    _start_clock_after_first_evaluation(env, monkeypatch, 0.01)
    responses = []

    def body(child_in, child_out):
        _rpc(child_out, 2)
        responses.append(json.loads(child_in.readline()))
        write_frame(child_out, {"type": "result", "seq": 3,
                                "status": "completed", "output": {}})

    thread, failures = _fake_mission_child(monkeypatch, body)
    result = env.runner.run(_mission())
    thread.join(_WAIT)

    assert failures == [] and result.status == "completed"
    assert env.live.is_set()
    assert responses[0]["ok"] is False
    assert responses[0]["error"] == "rag rpc timed out"
    _assert_nothing_left(env)


@pytest.mark.parametrize("ending", ["result", "eof", "stop", "deadline"])
def test_mission_end_stops_the_real_worker_before_returning(
        tmp_path, monkeypatch, ending):
    env = _real_env(tmp_path, monkeypatch, rpc_timeout=600.0)
    stop = threading.Event()
    env.runner._stop_event = stop
    killed = threading.Event()

    def body(child_in, child_out):
        _rpc(child_out, 2)
        _rpc(child_out, 3, "2")  # 列に残る RPC は始めない
        assert env.live.wait(_WAIT)
        if ending == "result":
            write_frame(child_out, {"type": "result", "seq": 4,
                                    "status": "completed", "output": {}})
        elif ending == "stop":
            stop.set()
            assert killed.wait(_WAIT)
        elif ending == "deadline":
            assert killed.wait(_WAIT)

    thread, failures = _fake_mission_child(monkeypatch, body, killed)
    mission = _mission()
    if ending == "deadline":
        # 期限は worker が 1 回評価した後から数え始める
        env.runner._settings = env.runner._settings.model_copy(update={
            "worker": env.runner._settings.worker.model_copy(
                update={"worker_grace_sec": 0.0,
                        "worker_terminate_grace_sec": 0.1})})
        mission.timeout_sec = 0.01
        real_wait = env.runner._wait_with_stop

        def wait_with_stop(q, **kwargs):
            if kwargs.get("prefer_queued"):  # 終端の待ち
                assert env.live.wait(_WAIT)
            return real_wait(q, **kwargs)

        monkeypatch.setattr(env.runner, "_wait_with_stop", wait_with_stop)
    started = []
    real_dispatch = env.runner._dispatch_rpc
    env.runner._dispatch_rpc = lambda n, a: (
        started.append(n), real_dispatch(n, a))[1]
    result = env.runner.run(mission)
    thread.join(_WAIT)

    assert failures == []
    assert result.status == {"result": "completed", "eof": "failed",
                             "stop": "timeout", "deadline": "timeout"}[ending]
    assert started == ["run_backtest"]
    _assert_nothing_left(env)


def test_an_exception_while_ending_the_mission_still_waits_for_the_rpc(
        tmp_path, monkeypatch):
    env = _real_env(tmp_path, monkeypatch, rpc_timeout=600.0)

    def body(child_in, child_out):
        _rpc(child_out, 2)
        assert env.live.wait(_WAIT)

    monkeypatch.setattr(env.runner, "_ensure_dead",
                        lambda proc, w: (_ for _ in ()).throw(OSError("kill")))
    thread, failures = _fake_mission_child(monkeypatch, body)
    with pytest.raises(OSError, match="kill"):
        env.runner.run(_mission())
    thread.join(_WAIT)
    assert env.ctx.rpc_slot.current() is None
    _assert_nothing_left(env)


# ---- 順の競合 -------------------------------------------------------

def _plain_runner(tmp_path, **kwargs):
    return WorkerRunner(
        root=_root(tmp_path / "wr"), settings=SETTINGS, clock=FixedClock(NOW),
        rag=_rag(tmp_path / "rag"), worker_profile="improve", **kwargs)


def test_next_rpc_is_refused_while_the_previous_thread_remains(
        tmp_path, monkeypatch):
    slot = RpcSlot()
    gate = threading.Event()
    begun, started, responses = [], [], []

    def handler(args):
        started.append(args["n"])
        assert gate.wait(_WAIT)
        return {"n": args["n"]}

    runner = _plain_runner(
        tmp_path, rpc_slot=slot, rpc_handlers={"run_backtest": handler},
        rpc_timeout_sec_by_kind={"run_backtest": 1.0},
        on_rpc_begin=lambda name: begun.append(name) or True)

    def body(child_in, child_out):
        for seq, n in ((2, 1), (3, 2)):
            write_frame(child_out, {"type": "tool_rpc", "seq": seq,
                                    "rpc_id": str(n), "name": "run_backtest",
                                    "args": {"n": n}})
            responses.append(json.loads(child_in.readline()))
        gate.set()
        slot.wait_idle((), lambda sec: None)
        write_frame(child_out, {"type": "tool_rpc", "seq": 4, "rpc_id": "3",
                                "name": "run_backtest", "args": {"n": 3}})
        responses.append(json.loads(child_in.readline()))
        write_frame(child_out, {"type": "result", "seq": 5,
                                "status": "completed", "output": {}})

    thread, failures = _fake_mission_child(monkeypatch, body)
    assert runner.run(_mission()).status == "completed"
    thread.join(_WAIT)
    assert failures == []
    assert responses[0]["error"] == "rag rpc timed out"
    assert responses[1]["ok"] is True and responses[1]["result"] == {
        "started": False, "error": "previous_rpc_still_running",
        **harness_fault(retryable=True, now=NOW,
                        next_action="少し後でもう一度だけ試してください")}
    assert responses[2]["result"] == {"n": 3}
    assert started == [1, 3] and len(begun) == 2


def test_run_returns_only_after_the_rpc_thread_ends_and_warns(
        tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agentic_fx.worker_runner")
    monkeypatch.setattr(wr_mod, "_RPC_IDLE_WARN_SEC", 0.01)
    slot = RpcSlot()
    entered, gate, returned = (threading.Event() for _ in range(3))

    def handler(args):
        entered.set()
        assert gate.wait(_WAIT)
        return {}

    runner = _plain_runner(
        tmp_path, rpc_slot=slot, rpc_handlers={"run_backtest": handler},
        rpc_timeout_sec_by_kind={"run_backtest": 0.3},
        on_rpc_released=lambda name: None)

    def body(child_in, child_out):
        write_frame(child_out, {"type": "tool_rpc", "seq": 2, "rpc_id": "1",
                                "name": "run_backtest", "args": {}})
        assert entered.wait(_WAIT)

    thread, failures = _fake_mission_child(monkeypatch, body)
    results = []

    def run():
        results.append(runner.run(_mission()))
        returned.set()

    threading.Thread(target=run, daemon=True).start()
    assert entered.wait(_WAIT)
    # 上限の秒数を過ぎても、thread が残る限り戻らない
    assert not returned.wait(1.0)
    gate.set()
    assert returned.wait(_WAIT)
    thread.join(_WAIT)
    assert failures == []
    warnings = [r.getMessage() for r in caplog.records
                if "rpc thread still running" in r.getMessage()]
    assert len(warnings) == 2, warnings


@pytest.mark.parametrize("recorded,kept", [(True, True), (None, True),
                                           (False, False), ("raise", False)])
def test_held_file_survives_only_when_the_ledger_records_it(
        tmp_path, monkeypatch, recorded, kept):
    slot = RpcSlot()
    removed, responses = [], []

    def handler(args):
        slot.current().hold_file(lambda: removed.append(1))
        return {"ok": 1}

    def accepted(name, args, outcome):
        assert removed == []  # 記録が終わるまでは消さずに持つ
        if recorded == "raise":
            raise OSError("ledger")
        return recorded

    runner = _plain_runner(
        tmp_path, rpc_slot=slot, rpc_handlers={"run_backtest": handler},
        on_rpc_accepted=accepted)

    def body(child_in, child_out):
        write_frame(child_out, {"type": "tool_rpc", "seq": 2, "rpc_id": "1",
                                "name": "run_backtest", "args": {}})
        responses.append(json.loads(child_in.readline()))
        write_frame(child_out, {"type": "result", "seq": 3,
                                "status": "completed", "output": {}})

    thread, failures = _fake_mission_child(monkeypatch, body)
    runner.run(_mission())
    thread.join(_WAIT)
    assert failures == [] and responses[0]["ok"] is True
    assert removed == ([] if kept else [1])


@pytest.mark.parametrize("end", ["abandoned", "raised"])
def test_held_file_is_removed_when_the_result_is_not_delivered(
        tmp_path, monkeypatch, end):
    slot = RpcSlot()
    removed = []
    gate = threading.Event()

    def handler(args):
        slot.current().hold_file(lambda: removed.append(1))
        if end == "raised":
            raise RuntimeError("x")
        assert gate.wait(_WAIT)
        return {}

    runner = _plain_runner(
        tmp_path, rpc_slot=slot, rpc_handlers={"run_backtest": handler},
        rpc_timeout_sec_by_kind={"run_backtest": 0.05 if end == "abandoned"
                                 else 30.0},
        on_rpc_accepted=lambda *a: pytest.fail("accepted"))

    def body(child_in, child_out):
        write_frame(child_out, {"type": "tool_rpc", "seq": 2, "rpc_id": "1",
                                "name": "run_backtest", "args": {}})
        json.loads(child_in.readline())
        gate.set()
        write_frame(child_out, {"type": "result", "seq": 3,
                                "status": "completed", "output": {}})

    thread, failures = _fake_mission_child(monkeypatch, body)
    runner.run(_mission())
    thread.join(_WAIT)
    assert failures == [] and removed == [1]


def test_waiter_that_loses_the_race_receives_the_result(
        tmp_path, monkeypatch):
    """時間切れの直後に受理が先に移っていたら、結果を普通に受け取る。"""
    real_wait = RpcCall.wait

    def late_wait(self, timeout=None):
        real_wait(self, _WAIT)
        return False  # 待つ側は時間切れと見たが、受理はもう済んでいる

    monkeypatch.setattr(rpc_mod.RpcCall, "wait", late_wait)
    responses, accepted = [], []
    runner = _plain_runner(
        tmp_path, rpc_slot=RpcSlot(),
        rpc_handlers={"run_backtest": lambda a: {"v": 1}},
        on_rpc_accepted=lambda *a: accepted.append(1))

    def body(child_in, child_out):
        write_frame(child_out, {"type": "tool_rpc", "seq": 2, "rpc_id": "1",
                                "name": "run_backtest", "args": {}})
        responses.append(json.loads(child_in.readline()))
        write_frame(child_out, {"type": "result", "seq": 3,
                                "status": "completed", "output": {}})

    thread, failures = _fake_mission_child(monkeypatch, body)
    runner.run(_mission())
    thread.join(_WAIT)
    assert failures == []
    assert responses[0]["result"] == {"v": 1} and accepted == [1]


def test_ledger_tells_whether_it_recorded():
    ledger = ImproveRpcLedger(rpc_timeout_sec_by_kind={})
    kwargs = dict(opaque_ref="a", kind="run_backtest", params={},
                  result_summary={}, trial_count=0)
    assert ledger.record(**kwargs) is True
    ledger.freeze()
    assert ledger.record(**kwargs) is False


# ---- 改善 mission の配線 --------------------------------------------

def test_improve_runner_reports_a_frozen_ledger_as_not_recorded(
        tmp_path, monkeypatch):
    env = _real_env(tmp_path, monkeypatch, rpc_timeout=600.0)
    outcome = RpcOutcome(public={}, private=None)
    args = {"name": "probe", "pair": "USDJPY"}
    assert env.runner._on_rpc_accepted("run_backtest", args, outcome) is True
    env.ctx.ledger.freeze()
    assert env.runner._on_rpc_accepted("run_backtest", args, outcome) is False


def test_the_archive_of_a_finished_backtest_belongs_to_the_call(
        tmp_path, monkeypatch):
    env = _real_env(tmp_path, monkeypatch, rpc_timeout=600.0, hold=False)
    call = env.ctx.rpc_slot.begin()
    result = env.ctx.rpc_handlers["run_backtest"](
        {"name": "probe", "pair": "USDJPY"})
    archive = env.root / "plugins" / "_archive"
    assert result["started"] is True and "error" not in result
    assert [p for p in archive.rglob("*") if p.is_file()]
    call.discard_files()
    assert [p for p in archive.rglob("*") if p.is_file()] == []


def test_abandoned_before_the_first_evaluation_writes_no_cpu_line(
        tmp_path, monkeypatch):
    env = _real_env(tmp_path, monkeypatch, rpc_timeout=600.0, hold=False)
    env.ctx.rpc_slot.begin().abandon()
    env.ctx.rpc_handlers["run_backtest"]({"name": "probe", "pair": "USDJPY"})
    assert "backtest_cpu" not in activity_text(env.activity)


@pytest.mark.parametrize("broken", [
    {"name": "run_backtest", "rpc_id": "1"},
    {"name": "run_backtest", "rpc_id": "1", "args": None},
    {"rpc_id": "1", "args": {}},
    {"name": "run_backtest", "args": {}}])
def test_a_malformed_request_ends_the_mission_without_taking_the_slot(
        tmp_path, monkeypatch, broken):
    slot, begun = RpcSlot(), []
    runner = _plain_runner(
        tmp_path, rpc_slot=slot, rpc_handlers={"run_backtest": lambda args: {}},
        on_rpc_begin=lambda name: begun.append(name) or True)

    def body(child_in, child_out):
        write_frame(child_out, {"type": "tool_rpc", "seq": 2, **broken})

    done = []
    _fake_mission_child(monkeypatch, body)
    waiter = threading.Thread(
        target=lambda: done.append(runner.run(_mission())), daemon=True)
    waiter.start()
    waiter.join(_WAIT)
    assert done and done[0].status == "failed"
    assert begun == [] and slot.current() is None


@pytest.mark.parametrize("abandon", [False, True])
def test_a_partly_written_archive_is_removed(tmp_path, monkeypatch, abandon):
    env = _real_env(tmp_path, monkeypatch, rpc_timeout=600.0, hold=False)
    call = env.ctx.rpc_slot.begin()

    def partial(path, **_kwargs):
        path.mkdir(parents=True)
        (path / "plugin.py").write_text("x", encoding="utf-8")
        (path / "plugin.py").chmod(0o400)
        path.chmod(0o500)
        if abandon:
            call.abandon()
        raise OSError("disk full")

    monkeypatch.setattr(env.loop, "_write_archive_tmp", partial)
    result = env.ctx.rpc_handlers["run_backtest"](
        {"name": "probe", "pair": "USDJPY"})
    assert "archive_tmp" not in result.save_kwargs
    archive = env.root / "plugins" / "_archive"
    assert [p for p in archive.rglob(".tmp-*")] == []
