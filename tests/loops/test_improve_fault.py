"""親の評価・分析の応答と、親子の RPC の失敗に付く `fault`。"""
from __future__ import annotations

import ast
import inspect
import io
import json
import re

import pytest

from agentic_fx import mission_worker
from agentic_fx.backtest import analysis
from agentic_fx.backtest.holdout import (
    NoHistoryError, ReferenceHistoryMissingError,
)
from agentic_fx.core.mission_protocol import (
    ProtocolError, SeqTracker, read_frame, write_frame,
)
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.plugin.resolve import IndicatorResolutionError
from agentic_fx.plugin.sandbox import SandboxError
from agentic_fx.plugin.strategy_adapter import PairNotDeclaredError
from agentic_fx.loops import improve_loop
from agentic_fx.tools import improve_rpc_tools
from agentic_fx.tools.improve_rpc_tools import build_rpc_handlers
from agentic_fx.tools.registry import (
    HARNESS_FAULT_NOTE, ToolDef, ToolRegistry, harness_fault,
)

from tests.loops.test_improve_loop_rpc_handlers import (
    _handler, _install_source, _ParentObservedSource, _patch_strategy_lookup,
    _raising_run_in_sample,
)
from tests.loops.test_improve_rpc_error_text import _frames, _improve_run


def _assert_fault(response, fault):
    if fault is None:
        assert "fault" not in response, response
        return
    assert response["fault"] == fault, response
    if fault == "harness":
        assert response["fault_note"] == HARNESS_FAULT_NOTE
        assert response["next_action"]
        assert "occurred_at" not in response, response
        assert isinstance(response["retryable"], bool)


_REPLAY = [
    (SandboxError("x", code="cpu_limit"), "candidate"),
    (SandboxError("x", code="candidate_changed"), "candidate"),
    (SandboxError("x", code="timeout"), None),
    (SandboxError("x", code="plugin_error"), "candidate"),
    (SandboxError("x", code="sandbox_unavailable"), "harness"),
    (SandboxError("x", code="crashed"), None),
    (SandboxError("x", code="protocol_error"), None),
    (SandboxError("x", code="backtest_failed"), None),
    (NoHistoryError("x"), "harness"),
    (PairNotDeclaredError("x"), "arguments"),
    (ReferenceHistoryMissingError("EURUSD", "1h", "no_rows"), "harness"),
    (ValueError("x"), None),
    (RuntimeError("x"), None),
]


@pytest.mark.parametrize("error,fault", _REPLAY)
def test_replay_failures_name_their_cause(
        loop_min, tmp_path, monkeypatch, error, fault):
    _patch_strategy_lookup(monkeypatch)
    _install_source(monkeypatch, _ParentObservedSource())
    _raising_run_in_sample(monkeypatch, error)
    handler, _ = _handler(loop_min, tmp_path)
    _assert_fault(handler({"name": "myst", "pair": "USDJPY"}), fault)


@pytest.mark.parametrize("target,error,fault", [
    ("agentic_fx.loops.improve_loop.holdout.require_reference_history",
     ReferenceHistoryMissingError("EURUSD", "1h", "no_rows"), "harness"),
    ("agentic_fx.plugin.resolve.resolve_indicator_deps",
     IndicatorResolutionError("a", "not_found"), "candidate"),
])
def test_dependency_failures_name_their_cause(
        loop_min, tmp_path, monkeypatch, target, error, fault):
    _patch_strategy_lookup(monkeypatch)

    def _boom(*a, **k):
        raise error

    monkeypatch.setattr(target, _boom)
    handler, _ = _handler(loop_min, tmp_path)
    out = handler({"name": "myst", "pair": "USDJPY"})
    assert out["started"] is False
    _assert_fault(out, fault)


@pytest.mark.parametrize("args,fault", [
    ({"name": "../x", "pair": "USDJPY"}, "arguments"),
    ({"name": "myst", "pair": "EURCHF"}, "arguments"),
])
def test_request_refusals_name_their_cause(loop_min, tmp_path, args, fault):
    handler, _ = _handler(loop_min, tmp_path)
    _assert_fault(handler(args), fault)


def test_harness_fields_survive_both_sides_of_the_rpc(
        loop_min, tmp_path, monkeypatch):
    """禁止キーの除去を通っても欄が残り、時刻は載らない。"""
    frame, _ = _improve_run(
        loop_min, tmp_path, monkeypatch,
        lambda mp: mp.setattr(
            "agentic_fx.loops.improve_loop.holdout.run_in_sample",
            lambda *a, **k: (_ for _ in ()).throw(NoHistoryError("x"))),
        "run_backtest", {"name": "myst", "pair": "USDJPY"}, "unused-token")
    _assert_fault(frame["result"], "harness")


def _analysis_codes():
    """analyze_for_agent が返し得る固定の失敗コード。"""
    tree = ast.parse(inspect.getsource(analysis))
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "error":
                    yield (value.value if isinstance(value, ast.Constant)
                           else getattr(analysis, value.id))


_ANALYZE = {
    "invalid_request": "arguments",
    "unknown_symbol": "arguments",
    analysis.HISTORY_SOURCE_UNCONFIGURED_REASON: "harness",
    "insufficient_data": None,
}


def test_every_analyze_code_has_a_decided_cause():
    assert set(_analysis_codes()) == set(_ANALYZE)


@pytest.mark.parametrize("code,fault", sorted(_ANALYZE.items()))
def test_analyze_failures_name_their_cause(
        loop_min, tmp_path, monkeypatch, code, fault):
    monkeypatch.setattr(analysis, "analyze_for_agent",
                        lambda *a, **k: {"error": code})
    handlers = loop_min._build_rpc_handlers(
        ImproveRpcLedger(rpc_timeout_sec_by_kind={}),
        staging_dir=tmp_path)
    out = handlers["analyze_corr"]({"kind": "corr_matrix", "timeframe": "1h"})
    assert out["error"] == code
    _assert_fault(out, fault)


@pytest.mark.parametrize("accepted,error,retryable", [
    (lambda name: False, "mission_finalizing", False),
    (lambda name: (_ for _ in ()).throw(RuntimeError("x")),
     "rpc_begin_failed", True),
])
def test_refused_rpc_frames_carry_the_cause(
        loop_min, tmp_path, monkeypatch, accepted, error, retryable):
    frame, = _frames(
        monkeypatch, tmp_path, [("run_backtest", {"name": "a", "pair": "b"})],
        worker_profile="improve", on_rpc_begin=accepted,
        rpc_handlers=build_rpc_handlers(
            {"run_backtest": lambda a: {}, "analyze_corr": lambda a: {}}))
    assert frame["error"] == error
    assert frame["fault"]["fault"] == "harness"
    assert frame["fault"]["retryable"] is retryable


def test_unexpected_parent_failure_frame_has_no_cause(
        loop_min, tmp_path, monkeypatch):
    frame, _ = _improve_run(
        loop_min, tmp_path, monkeypatch,
        lambda mp: mp.setattr(
            "agentic_fx.loops.improve_loop._check_profitability_floor",
            lambda *a, **k: (_ for _ in ()).throw(KeyError("x"))),
        "run_backtest", {"name": "myst", "pair": "USDJPY"}, "unused-token")
    assert frame["error"] == "rpc_failed" and "fault" not in frame


def _child_call(response):
    """子の RPC client に親の応答を 1 件読ませ、registry 越しの応答を返す。"""
    client = mission_worker._make_rpc_client(
        io.BytesIO(), SeqTracker(), SeqTracker(), read_fn=lambda: response)
    registry = ToolRegistry(explain_faults=True)
    registry.register(ToolDef("t", "", {"type": "object"},
                              lambda: client("run_backtest", {})))
    return json.loads(registry.execute("t", {}, ["t"]))


def test_the_child_relays_the_cause_the_parent_sent():
    fault = {"fault": "harness", "fault_note": HARNESS_FAULT_NOTE,
             "retryable": True,
             "next_action": "n"}
    out = _child_call({"type": "tool_rpc_result", "rpc_id": "1", "ok": False,
                       "error": "rpc_start_failed", "fault": fault})
    assert out == {"error": "RuntimeError: rpc_start_failed", **fault}


def test_the_child_adds_no_cause_the_parent_did_not_send():
    out = _child_call({"type": "tool_rpc_result", "rpc_id": "1", "ok": False,
                       "error": "rpc_failed"})
    assert out["error"] == "RuntimeError: rpc_failed"
    assert "fault" not in out


@pytest.mark.parametrize("response,error_type", [
    (None, "RuntimeError"),
    ({"type": "other"}, ProtocolError.__name__),
    ({"type": "tool_rpc_result", "rpc_id": "9", "ok": True}, "RuntimeError"),
])
def test_a_broken_channel_to_the_parent_is_the_harness(response, error_type):
    out = _child_call(response)
    assert out["error"].startswith(error_type + ": ")
    _assert_fault(out, "harness")


def test_the_cause_passes_the_real_frame_reader():
    """欄を持つ frame が、子の読み手をそのまま通る。"""
    fault = harness_fault(retryable=True, next_action="n")
    wire = io.BytesIO()
    write_frame(wire, {"type": "tool_rpc_result", "seq": 1, "rpc_id": "1",
                       "ok": False, "error": "rpc_start_failed",
                       "fault": fault})
    wire.seek(0)
    out = _child_call(read_frame(wire))
    assert out == {"error": "RuntimeError: rpc_start_failed", **fault}


def test_the_cpu_limit_texts_name_both_ways_to_reach_it():
    """呼び出しごとの計算の重さと、足の多さ (再生の合計) のどちらでも起きる。"""
    for text in (improve_loop._SANDBOX_CODE_TO_PUBLIC["cpu_limit"][1],
                 improve_rpc_tools._REPEATED_CPU_LIMIT_HINT):
        assert "呼び出しごとの計算が重い" in text
        assert "評価する足が多く再生の合計が上限に達し" in text
        assert "より粗い timeframe" in text
        assert not re.search(r"\d", text), text
