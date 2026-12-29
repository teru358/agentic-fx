"""親の内部の例外文は、agent に届く frame のどこにも現れない。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from types import SimpleNamespace

import pytest

from agentic_fx.backtest.dataset import ConversionHistoryMissingError, HistoryDataset
from agentic_fx.backtest.holdout import NoHistoryError
from agentic_fx.backtest.runner import UnsupportedPairError
from agentic_fx.core.mission_protocol import write_frame
from agentic_fx.core.rpc_call import RpcSlot
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.loops.verify_backend import _reject_rpc
from agentic_fx.plugin.sandbox import SandboxError
from agentic_fx.plugin.strategy_adapter import PairNotDeclaredError
from agentic_fx.runners import worker_runner as wr_mod
from agentic_fx.runners.worker_runner import WorkerRunner
from agentic_fx.store.db import connect_readonly
from agentic_fx.tools.improve_rpc_tools import build_rpc_handlers

from tests.loops.test_improve_loop_rpc_handlers import (
    _patch_run_in_sample, _patch_strategy_lookup,
)
from tests.runners.test_worker_runner import (
    NOW, SETTINGS, FixedClock, _mission, _rag, _root,
)


def _canary():
    token = uuid.uuid4().hex
    return token, (f"/srv/{token}/data.db http://host.invalid:1/q?apikey={token}")


def _frames(monkeypatch, tmp_path, calls, **runner_kwargs):
    """子の役の thread が `calls` を順に送り、親が返した frame を集める。"""
    r, w = os.pipe()
    r2, w2 = os.pipe()
    responses: list[dict] = []

    def child():
        child_in = os.fdopen(r2, "rb")
        child_out = os.fdopen(w, "wb")
        json.loads(child_in.readline())
        write_frame(child_out, {"type": "ready", "seq": 1, "ok": True})
        if runner_kwargs.get("worker_profile") == "improve":
            json.loads(child_in.readline())  # go
        seq = 2
        for i, (name, args) in enumerate(calls):
            write_frame(child_out, {"type": "tool_rpc", "seq": seq,
                                    "rpc_id": str(i), "name": name, "args": args})
            responses.append(json.loads(child_in.readline()))
            seq += 1
        write_frame(child_out, {"type": "result", "seq": seq,
                                "status": "completed", "output": {}})
        child_out.close()

    thread = threading.Thread(target=child, daemon=True)

    class FakeProc:
        pid = os.getpid()
        stdin = os.fdopen(w2, "wb")
        stdout = os.fdopen(r, "rb")
        returncode = None

        def poll(self):
            return None

        def wait(self, timeout=None):
            return -9

    monkeypatch.setattr(wr_mod.subprocess, "Popen", lambda *a, **k: FakeProc())
    monkeypatch.setattr(wr_mod.os, "killpg", lambda pid, sig: None)
    runner = WorkerRunner(
        root=_root(tmp_path / "wr"), settings=SETTINGS, clock=FixedClock(NOW),
        rag=runner_kwargs.pop("rag", None) or _rag(tmp_path / "rag"),
        **runner_kwargs)
    thread.start()
    result = runner.run(_mission())
    thread.join(timeout=10)
    assert result.status == "completed", result.reason
    assert len(responses) == len(calls)
    return responses


def _strings(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)
    elif isinstance(value, str):
        yield value


def _assert_clean(frame, token):
    leaked = [s for s in _strings(frame) if token in s]
    assert leaked == []


def _raiser(error):
    def _raise(*a, **k):
        raise error
    return _raise


_ERRORS = {
    "runtime": RuntimeError,
    "value": ValueError,
    "os": OSError,
    "key": KeyError,
    "type": TypeError,
    "sqlite": sqlite3.OperationalError,
}

_LOOP = "agentic_fx.loops.improve_loop."
_STAGES = {
    "discover": "agentic_fx.plugin.loader._discover_one",
    "read_candidate": "agentic_fx.core.plugin_files.read_file_bounded",
    "resolve": "agentic_fx.plugin.resolve.resolve_indicator_deps",
    "reference_check": _LOOP + "holdout.require_reference_history",
    "build_source": "agentic_fx.plugin.strategy_adapter.build_intent_source",
    "replay": _LOOP + "holdout.run_in_sample",
    "floor": _LOOP + "_check_profitability_floor",
    "conn": "db_factory",
}


def _improve_run(loop_min, tmp_path, monkeypatch, patch, name, args,
                 token):
    staging = tmp_path / "staging" / "7"
    (staging / "myst").mkdir(parents=True)
    _patch_strategy_lookup(monkeypatch)
    _patch_run_in_sample(monkeypatch)
    ledger = ImproveRpcLedger(rpc_timeout_sec_by_kind={})
    handlers = loop_min._build_rpc_handlers(ledger, staging_dir=staging)
    patch(monkeypatch)
    failures = []
    frame, = _frames(
        monkeypatch, tmp_path, [(name, args)], worker_profile="improve",
        rpc_handlers=build_rpc_handlers(handlers),
        on_rpc_failed=lambda n, e: failures.append((n, e)))
    _assert_clean(frame, token)
    return frame, failures


@pytest.mark.parametrize("kind", sorted(_ERRORS))
@pytest.mark.parametrize("stage", sorted(_STAGES))
def test_run_backtest_failures_never_carry_the_exception_text(
        loop_min, tmp_path, monkeypatch, stage, kind):
    token, text = _canary()
    error = _ERRORS[kind](text)

    def patch(mp):
        if _STAGES[stage] == "db_factory":
            mp.setattr(loop_min, "_db_readonly_conn_factory", _raiser(error))
        else:
            mp.setattr(_STAGES[stage], _raiser(error))

    frame, _ = _improve_run(
        loop_min, tmp_path, monkeypatch, patch, "run_backtest",
        {"name": "myst", "pair": "USDJPY"}, token)
    assert frame.get("error") or frame["result"].get("error") or (
        stage == "read_candidate"), frame


@pytest.mark.parametrize("error_type", [
    NoHistoryError, PairNotDeclaredError, UnsupportedPairError, SandboxError])
def test_run_backtest_public_failures_are_composed_without_the_exception(
        loop_min, tmp_path, monkeypatch, error_type):
    token, text = _canary()
    frame, failures = _improve_run(
        loop_min, tmp_path, monkeypatch,
        lambda mp: mp.setattr(_STAGES["replay"], _raiser(error_type(text))),
        "run_backtest", {"name": "myst", "pair": "USDJPY"}, token)
    assert failures == []
    expected = {NoHistoryError: "no_history_for_symbol",
                PairNotDeclaredError: "pair_not_declared_by_plugin",
                UnsupportedPairError: "pair_not_replayable"}
    if error_type in expected:
        assert frame["result"]["error"] == expected[error_type]
        assert "USDJPY" in frame["result"]["message"]


def test_missing_conversion_history_names_the_conversion_symbol(
        loop_min, tmp_path, monkeypatch):
    frame, _ = _improve_run(
        loop_min, tmp_path, monkeypatch,
        lambda mp: mp.setattr(_STAGES["replay"], _raiser(
            ConversionHistoryMissingError("CONVSYM", HistoryDataset("mt5", "5m")))),
        "run_backtest", {"name": "myst", "pair": "USDJPY"}, "unused-token")
    result = frame["result"]
    assert result["error"] == "no_history_for_symbol"
    assert "CONVSYM" in result["message"] and result["retryable"] is False


def test_a_pair_the_replay_cannot_convert_returns_the_budget_and_is_not_retried(
        loop_min, tmp_path, monkeypatch):
    frame, _ = _improve_run(
        loop_min, tmp_path, monkeypatch,
        lambda mp: mp.setattr(_STAGES["replay"], _raiser(UnsupportedPairError("x"))),
        "run_backtest", {"name": "myst", "pair": "USDJPY"}, "unused-token")
    result = frame["result"]
    assert result["started"] is False and result["retryable"] is False


def test_no_history_and_undeclared_pair_messages_keep_their_content(
        loop_min, tmp_path, monkeypatch):
    frame, _ = _improve_run(
        loop_min, tmp_path, monkeypatch,
        lambda mp: mp.setattr(
            _STAGES["replay"], _raiser(PairNotDeclaredError("x"))),
        "run_backtest", {"name": "myst", "pair": "USDJPY"}, "unused-token")
    assert frame["result"]["message"] == (
        "pair 'USDJPY' is not in plugin 'myst''s declared pairs ('USDJPY',)")


def test_unreadable_candidate_has_no_reason_and_returns_the_budget(
        loop_min, tmp_path, monkeypatch):
    token, text = _canary()
    staging = tmp_path / "staging" / "7"
    (staging / "myst").mkdir(parents=True)
    handlers = loop_min._build_rpc_handlers(
        ImproveRpcLedger(rpc_timeout_sec_by_kind={}), staging_dir=staging)
    monkeypatch.setattr(
        "agentic_fx.plugin.loader.discover_one_with_reason",
        lambda *a: (None, f"io error ({text})"))
    frame, = _frames(
        monkeypatch, tmp_path,
        [("run_backtest", {"name": "myst", "pair": "USDJPY"})],
        worker_profile="improve",
        rpc_handlers=build_rpc_handlers(handlers, staging))
    _assert_clean(frame, token)
    assert frame["result"]["error"] == "loader_rejected"
    assert frame["result"]["started"] is False


def test_non_strategy_candidate_keeps_the_public_hint(
        loop_min, tmp_path, monkeypatch):
    staging = tmp_path / "staging" / "7"
    (staging / "myst").mkdir(parents=True)
    handlers = loop_min._build_rpc_handlers(
        ImproveRpcLedger(rpc_timeout_sec_by_kind={}), staging_dir=staging)
    monkeypatch.setattr("agentic_fx.plugin.loader._discover_one",
                        lambda *a: SimpleNamespace(kind="indicator"))
    frame, = _frames(
        monkeypatch, tmp_path,
        [("run_backtest", {"name": "myst", "pair": "USDJPY"})],
        worker_profile="improve", rpc_handlers=build_rpc_handlers(handlers))
    assert frame["ok"] is False
    assert frame["error"].startswith(
        "run_backtest requires a strategy candidate: 'myst'. ")


@pytest.mark.parametrize("kind", sorted(_ERRORS))
@pytest.mark.parametrize("stage", ["conn", "analyze"])
def test_analyze_corr_failures_never_carry_the_exception_text(
        loop_min, tmp_path, monkeypatch, stage, kind):
    token, text = _canary()
    error = _ERRORS[kind](text)

    def patch(mp):
        if stage == "conn":
            mp.setattr(loop_min, "_db_readonly_conn_factory", _raiser(error))
        else:
            mp.setattr("agentic_fx.backtest.analysis.analyze_for_agent",
                       _raiser(error))

    # analyze_for_agent は handler の組み立て時に束縛されるので先に差し替える
    staging = tmp_path / "staging" / "7"
    staging.mkdir(parents=True)
    if stage == "analyze":
        patch(monkeypatch)
    handlers = loop_min._build_rpc_handlers(
        ImproveRpcLedger(rpc_timeout_sec_by_kind={}), staging_dir=staging)
    if stage == "conn":
        patch(monkeypatch)
    frame, = _frames(
        # 形の不正な要求は履歴を読む前に返るので、有効な要求で失敗させる
        monkeypatch, tmp_path,
        [("analyze_corr", {"request": {"kind": "corr_matrix", "timeframe": "1h"}})],
        worker_profile="improve", rpc_handlers=build_rpc_handlers(handlers))
    _assert_clean(frame, token)
    assert frame["result"] == {"error": "analyze_failed"}


@pytest.mark.parametrize("kind", sorted(_ERRORS))
@pytest.mark.parametrize("method", ["add_news", "search_news", "add_memory",
                                    "search_memory", "count_news"])
def test_rag_failures_are_a_fixed_word(tmp_path, monkeypatch, method, kind):
    token, text = _canary()
    rag = SimpleNamespace(**{method: _raiser(_ERRORS[kind](text))})
    frame, = _frames(monkeypatch, tmp_path, [(method, {})], rag=rag)
    _assert_clean(frame, token)
    assert frame["error"] == "rpc_failed"


def test_unknown_rpc_name_is_a_fixed_word(tmp_path, monkeypatch):
    token, _ = _canary()
    frame, = _frames(monkeypatch, tmp_path, [(token, {})], rpc_handlers={})
    _assert_clean(frame, token)
    assert frame["error"] == "rpc_failed"


@pytest.mark.parametrize("method", ["run_backtest", "analyze_corr"])
def test_verify_backend_refusal_keeps_its_message(tmp_path, monkeypatch, method):
    frame, = _frames(monkeypatch, tmp_path, [(method, {})],
                     rpc_handlers={method: _reject_rpc(method)})
    assert frame["ok"] is False
    assert method in frame["error"] and "許可されません" in frame["error"]


def test_a_failing_failure_record_does_not_lose_the_response(
        tmp_path, monkeypatch):
    frames = _frames(
        monkeypatch, tmp_path, [("run_backtest", {}), ("run_backtest", {})],
        rpc_handlers={"run_backtest": _raiser(RuntimeError("x"))},
        on_rpc_failed=_raiser(OSError("activity")))
    assert [f["error"] for f in frames] == ["rpc_failed", "rpc_failed"]


def test_improve_runner_records_the_failure_with_masking(
        loop_min, tmp_path, monkeypatch):
    token, text = _canary()
    staging = tmp_path / "staging" / "7"
    staging.mkdir(parents=True)
    ctx = SimpleNamespace(
        mission_id=7, ledger=ImproveRpcLedger(rpc_timeout_sec_by_kind={}),
        rpc_handlers={"run_backtest": _raiser(RuntimeError(text)),
                      "analyze_corr": _raiser(RuntimeError(text))},
        staging_dir=staging, rpc_slot=RpcSlot(), selection=None)
    monkeypatch.setattr(
        "agentic_fx.core.improve_admission.choose_for_mission",
        lambda *a: SimpleNamespace(refusal=None, worker_options={}))
    runner = loop_min._build_worker_runner(ctx)
    runner._report_rpc_failure("run_backtest", RuntimeError(text))
    line = (tmp_path / "activity.log").read_text()
    assert "rpc_failed" in line and "mission=7 name=run_backtest" in line
    assert "RuntimeError" in line
    # 接続先と鍵は伏せ字を通る (path は伏せ字の対象ではない)
    assert "<url>" in line
    assert "apikey" not in line and "host.invalid" not in line


def test_a_plain_value_error_is_not_read_as_an_undeclared_pair(
        loop_min, tmp_path, monkeypatch):
    frame, _ = _improve_run(
        loop_min, tmp_path, monkeypatch,
        lambda mp: mp.setattr(_STAGES["replay"], _raiser(ValueError(
            "pair 'X' is not in plugin 'y's declared pairs"))),
        "run_backtest", {"name": "myst", "pair": "USDJPY"}, "unused-token")
    assert frame["result"]["error"] == "backtest_failed"


def test_candidate_rejected_at_the_second_look_is_not_started(
        loop_min, tmp_path, monkeypatch):
    staging = tmp_path / "staging" / "7"
    (staging / "myst").mkdir(parents=True)
    monkeypatch.setattr("agentic_fx.plugin.loader._discover_one", lambda *a: None)
    result = loop_min._build_rpc_handlers(
        ImproveRpcLedger(rpc_timeout_sec_by_kind={}), staging_dir=staging)[
            "run_backtest"]({"name": "myst", "pair": "USDJPY"})
    assert result == {"started": False,
                      "error": "loader_rejected: content changed during backtest"}
