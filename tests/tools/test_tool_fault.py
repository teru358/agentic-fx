"""改善ループの道具の失敗の応答は、原因が分かるものに `fault` を持つ。"""
from __future__ import annotations

import ast
import inspect
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentic_fx.config import ImproveToolBudgetSettings, ResearchSettings
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.tools import (
    improve_rpc_tools, improve_staging_tools, research_tools,
)
from agentic_fx.tools.improve_rpc_tools import build_improve_rpc_tooldefs
from agentic_fx.tools.improve_staging_tools import build_improve_staging_tooldefs
from agentic_fx.tools.mission_counters import MissionToolCounters
from agentic_fx.tools.mission_registry import build_mission_registry
from agentic_fx.tools.registry import (
    HARNESS_FAULT_NOTE, UNKNOWN_FAULT_NOTE, ToolDef, ToolRegistry,
    harness_fault,
)


def _call(registry, name, arguments):
    return json.loads(registry.execute(name, arguments, registry.names()))


def _staging(tmp_path, counters, budget):
    staging = tmp_path / "staging"
    source = tmp_path / "source"
    staging.mkdir(exist_ok=True)
    source.mkdir(exist_ok=True)
    return staging, build_improve_staging_tooldefs(
        staging_dir=staging, source_snapshot_dir=source,
        counters=counters, budget=budget)


def _registry(counters, defs):
    registry = _make_registry(counters)
    registry.register_all(defs)
    return registry


def _make_registry(counters):
    return ToolRegistry(on_execute=counters.record_call,
                        on_result=counters.record_tool_result)


def test_budget_refusals_still_stop_the_mission_across_a_self_test(tmp_path):
    """予算の拒否 9 回 → self-test → 同じ拒否 1 回で止まる。"""
    budget = ImproveToolBudgetSettings(max_writes=1, max_refusal_streak=10)
    counters = MissionToolCounters(budget=budget)
    staging, defs = _staging(tmp_path, counters, budget)
    registry = _registry(counters, defs)
    write = {"name": "cand", "rel": "test_plugin.py",
             "content": "def test_ok():\n    assert True\n"}
    assert _call(registry, "write_staging_file", write) == {"ok": True}
    for _ in range(9):
        assert _call(registry, "write_staging_file", write)["error"] == "budget exhausted"
    assert not counters.abort_pending
    assert _call(registry, "run_plugin_tests", {"name": "cand"})["passed"] is True
    assert not counters.abort_pending
    _call(registry, "write_staging_file", write)
    assert counters.abort_pending
    assert counters.abort_trigger == "tool_errors:write_staging_file"


_HARNESS_KEYS = {"fault", "fault_note", "occurred_at", "retryable", "next_action"}


class _Backend:
    """検索と取得の差し替え。network へ出ない。"""

    def __init__(self, status=200):
        self.status = status

    def text(self, query, *, max_results):
        return []

    def fetch(self, url, *, user_agent=None):
        return self.status, "body"


def _settings(budget=None, research=None):
    return SimpleNamespace(improve=SimpleNamespace(
        tool_budget=budget or ImproveToolBudgetSettings(),
        research=research or ResearchSettings()))


def _improve(tmp_path, monkeypatch, *, budget=None, research=None, status=200,
             backtest=None, analyze=None, counters=None):
    """本番と同じ組み立ての改善 registry。"""
    staging = tmp_path / "staging"
    source = tmp_path / "source"
    staging.mkdir(exist_ok=True)
    source.mkdir(exist_ok=True)
    monkeypatch.setattr(research_tools, "_default_search_backend",
                        lambda: _Backend(status))
    monkeypatch.setattr(research_tools, "_default_fetch_backend",
                        lambda: _Backend(status))
    settings = _settings(budget, research)
    counters = counters or MissionToolCounters(budget=settings.improve.tool_budget)
    registry = build_mission_registry(
        "improve", None, settings, None, None, activity=None,
        staging_dir=staging, source_snapshot_dir=source,
        ledger=ImproveRpcLedger(rpc_timeout_sec_by_kind={}),
        rpc_handlers={"run_backtest": backtest or (lambda a: {"started": True}),
                      "analyze_corr": analyze or (lambda a: {})},
        counters=counters)
    return registry, counters, staging


_EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "examples" / "plugins"


def _candidate(staging, name, example="sma_cross", config=None):
    target = staging / name
    target.mkdir(parents=True, exist_ok=True)
    for rel in ("plugin.py", "config.yaml", "test_plugin.py"):
        (target / rel).write_bytes((_EXAMPLES / example / rel).read_bytes())
    if config is not None:
        (target / "config.yaml").write_text(config, encoding="utf-8")
    return target


def _assert_fault(response, fault):
    assert "error" in response or response.get("passed") is False, response
    if fault is None:
        assert "fault" not in response, response
        assert response["fault_note"] == UNKNOWN_FAULT_NOTE, response
        return
    assert response["fault"] == fault, response
    if fault == "harness":
        assert _HARNESS_KEYS <= set(response), response
        assert response["fault_note"] == HARNESS_FAULT_NOTE
        assert isinstance(response["retryable"], bool)
        assert datetime.fromisoformat(response["occurred_at"]).tzinfo
    else:
        assert "fault_note" not in response, response


_CASES = [
    # (呼び方, 引数, fault)。fault が None の行は原因を知る所が無い
    ("read_staging_file", {"name": "nope", "rel": "plugin.py"}, "arguments"),
    ("read_staging_file", {"name": "cand", "rel": "bad.py"}, "arguments"),
    ("write_staging_file", {"name": "../x", "rel": "plugin.py", "content": ""},
     "arguments"),
    ("read_plugin_source", {"name": "nope"}, "arguments"),
    ("read_example_plugin", {"name": "nope"}, "arguments"),
    ("run_plugin_tests", {"name": "nope"}, "arguments"),
    ("run_plugin_tests", {}, "arguments"),
    ("list_staging", {"extra": 1}, "arguments"),
    ("lock_staging_deps", {"name": "nope"}, "arguments"),
    ("lock_staging_deps", {"name": "broken"}, "candidate"),
    ("lock_staging_deps", {"name": "indicator"}, "arguments"),
    ("lock_staging_deps", {"name": "needs_dep"}, "candidate"),
    ("run_backtest", {"name": "../x", "pair": "USDJPY"}, "arguments"),
    ("run_backtest", {"name": "nope", "pair": "USDJPY"}, "arguments"),
    ("run_backtest", {"name": "broken", "pair": "USDJPY"}, "candidate"),
    ("run_backtest", {"name": "indicator", "pair": "USDJPY"}, "arguments"),
    ("web_search", {"query": "q"}, "arguments"),
    ("no_such_tool", {}, "arguments"),
    (123, {}, "arguments"),
]


@pytest.mark.parametrize("name,arguments,fault", _CASES)
def test_every_failure_response_names_its_cause(
        tmp_path, monkeypatch, name, arguments, fault):
    registry, _, staging = _improve(tmp_path, monkeypatch)
    _candidate(staging, "cand")
    _candidate(staging, "broken", config="kind: nonsense\n")
    _candidate(staging, "indicator", example="rsi_indicator")
    _candidate(staging, "needs_dep", example="rsi_pullback")

    _assert_fault(_call(registry, name, arguments), fault)


def test_invalid_arguments_carry_the_required_arguments_and_types(
        tmp_path, monkeypatch):
    registry, _, _ = _improve(tmp_path, monkeypatch)
    out = _call(registry, "run_backtest", {"name": "a"})
    assert out["error"] == "invalid arguments: 'pair' is a required property"
    assert out["expected_arguments"] == {"name": "string", "pair": "string"}
    nested = _call(registry, "analyze_corr", {})["expected_arguments"]
    assert nested["request"].startswith("object: {")
    assert "lag" not in nested  # 必須でない名前は載せない


def test_missing_names_offer_up_to_ten_usable_names(tmp_path, monkeypatch):
    registry, _, staging = _improve(tmp_path, monkeypatch)
    for i in range(12):
        _candidate(staging, f"c{i:02d}")
        (tmp_path / "source" / f"d{i:02d}").mkdir()
        (tmp_path / "source" / "_examples" / f"e{i:02d}").mkdir(parents=True)
    ten = [f"c{i:02d}" for i in range(10)]
    for tool, args in (("read_staging_file", {"name": "nope", "rel": "plugin.py"}),
                       ("run_plugin_tests", {"name": "nope"}),
                       ("lock_staging_deps", {"name": "nope"}),
                       ("run_backtest", {"name": "nope", "pair": "USDJPY"})):
        assert _call(registry, tool, args)["available"] == ten, tool
    for tool in ("run_plugin_tests", "lock_staging_deps"):
        args = {"name": "nope"}
        assert "list_staging" in _call(registry, tool, args)["hint"]
    assert _call(registry, "read_plugin_source", {"name": "nope"})["available"] == [
        f"d{i:02d}" for i in range(10)]
    assert _call(registry, "read_example_plugin", {"name": "nope"})["available"] == [
        f"e{i:02d}" for i in range(10)]
    assert len(_call(registry, "nope_tool", {})["available"]) == 10


@pytest.mark.parametrize("tool,args", [
    ("write_staging_file", {"name": "a", "rel": "plugin.py", "content": "x"}),
    ("run_plugin_tests", {"name": "cand"}),
    ("run_backtest", {"name": "cand", "pair": "USDJPY"}),
    ("web_search", {"query": "q", "max_results": 1}),
    ("fetch_article", {"url": "http://a.invalid/x"}),
])
def test_budget_refusals_count_as_refused_and_not_as_errors(
        tmp_path, monkeypatch, tool, args):
    budget = ImproveToolBudgetSettings(
        max_writes=1, max_self_test_runs=1, max_backtests_per_candidate=1,
        self_test_warn_after=1, max_self_tests_before_backtest=1,
        max_refusal_streak=3)
    research = ResearchSettings(max_searches=1, max_fetches=1,
                                min_interval_sec=1e-9)
    registry, counters, staging = _improve(
        tmp_path, monkeypatch, budget=budget, research=research)
    _candidate(staging, "cand")
    assert "error" not in _call(registry, tool, args)  # 予算の 1 回分

    for n in (1, 2):
        out = _call(registry, tool, args)
        _assert_fault(out, "budget")
        assert (counters.refusals, counters.errors) == (n, 0), out
    assert not counters.abort_pending
    _call(registry, tool, args)
    assert counters.abort_pending
    assert counters.errors == 0
    # 検索・取得の拒否は、打ち切りの理由を増やさない
    if tool in ("web_search", "fetch_article"):
        assert counters.terminal_refusal_streak == 0
        assert counters.abort_trigger == f"tool_errors:{tool}"


def test_backtest_required_first_is_a_budget_refusal(tmp_path, monkeypatch):
    registry, counters, staging = _improve(tmp_path, monkeypatch)
    _candidate(staging, "cand")
    monkeypatch.setattr(
        improve_staging_tools.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    assert _call(registry, "run_plugin_tests", {"name": "cand"})["passed"] is True
    out = _call(registry, "run_plugin_tests", {"name": "cand"})
    assert out["error"] == "run_backtest_required_first"
    _assert_fault(out, "budget")
    assert (counters.refusals, counters.errors) == (1, 0)


def _raise(exc):
    def _boom(*a, **k):
        raise exc
    return _boom


@pytest.mark.parametrize("outcome,fault", [
    (1, "candidate"), (2, "candidate"), (5, "candidate"),
    (3, None), (4, None), (-9, None),
    (subprocess.TimeoutExpired("pytest", 120), "candidate"),
    (OSError("fork failed"), "harness"),
])
def test_self_test_failure_has_a_fault_and_no_error(
        tmp_path, monkeypatch, outcome, fault):
    registry, counters, staging = _improve(tmp_path, monkeypatch)
    _candidate(staging, "cand")
    if isinstance(outcome, Exception):
        run = _raise(outcome)
    else:
        run = lambda *a, **k: SimpleNamespace(
            returncode=outcome, stdout="FAILED t.py::t - x", stderr="")
    monkeypatch.setattr(improve_staging_tools.subprocess, "run", run)

    out = _call(registry, "run_plugin_tests", {"name": "cand"})

    assert out["passed"] is False and "error" not in out
    _assert_fault(out, fault)
    assert counters.errors == 0 and not counters.recoverable_refusal_streak


@pytest.mark.parametrize("body,fault", [
    ("def test_a():\n    assert False\n", "candidate"),
    ("import not_a_module\n", "candidate"),
    ("x = 1\n", "candidate"),
])
def test_real_pytest_failures_are_the_candidates(
        tmp_path, monkeypatch, body, fault):
    registry, _, staging = _improve(tmp_path, monkeypatch)
    target = _candidate(staging, "cand", example="rsi_indicator")
    (target / "test_plugin.py").write_text(body, encoding="utf-8")
    out = _call(registry, "run_plugin_tests", {"name": "cand"})
    assert out["passed"] is False, out
    _assert_fault(out, fault)


def test_exceptions_are_labelled_only_when_the_thrower_knows(
        tmp_path, monkeypatch):
    plain = RuntimeError("rag rpc timed out")
    registry, counters, staging = _improve(
        tmp_path, monkeypatch, backtest=_raise(plain))
    _candidate(staging, "cand")
    args = {"name": "cand", "pair": "USDJPY"}
    out = _call(registry, "run_backtest", args)
    assert out["error"] == "RuntimeError: rag rpc timed out"
    _assert_fault(out, None)
    plain.tool_fault = harness_fault(retryable=True, next_action="n")
    out = _call(registry, "run_backtest", args)
    assert out["error"] == "RuntimeError: rag rpc timed out"
    _assert_fault(out, "harness")
    assert counters.backtest_calls["cand"] == 2  # 予約は戻さない
    assert counters.errors == 2
    assert ("run_backtest", "tool_error:exception") in (
        counters.recoverable_refusal_streak)


@pytest.mark.parametrize("func,parameters,fault", [
    (lambda: object.__new__(SimpleNamespace) and {1: {2}}, {"type": "object"},
     None),
    (lambda: {"k": float, (1,): 1}, {"type": "object"}, "harness"),
    (lambda: {}, {"type": "nonsense"}, "harness"),
])
def test_registry_level_failures(func, parameters, fault):
    registry = ToolRegistry(explain_faults=True)
    registry.register(ToolDef("t", "", parameters, func))
    out = json.loads(registry.execute("t", {}, ["t"]))
    if "error" in out:
        _assert_fault(out, fault)
    else:
        assert fault is None


def test_bad_json_arguments_from_the_local_model_are_labelled(
        tmp_path, monkeypatch):
    registry, _, _ = _improve(tmp_path, monkeypatch)
    out = json.loads(registry.arguments_failure(
        "run_backtest", "tool arguments are not valid JSON: x"))
    _assert_fault(out, "arguments")
    plain = ToolRegistry()
    assert json.loads(plain.arguments_failure("t", "e")) == {"error": "e"}


def test_trade_registry_responses_are_unchanged():
    registry = ToolRegistry()
    registry.register(ToolDef("soft", "", {"type": "object"},
                              lambda: {"error": "x"}))
    assert registry.execute("soft", {}, ["soft"]) == '{"error": "x"}'
    assert registry.execute("nope", {}, ["soft"]) == '{"error": "tool \'nope\' not allowed"}'


@pytest.mark.parametrize("status,args", [
    (404, {"url": "http://a.invalid/x"}),
    (429, {"url": "http://a.invalid/x"}),
])
def test_remote_site_failures_have_no_known_cause(
        tmp_path, monkeypatch, status, args):
    registry, _, _ = _improve(tmp_path, monkeypatch, status=status,
                              research=ResearchSettings(min_interval_sec=1e-9))
    _assert_fault(_call(registry, "fetch_article", args), None)
    if status == 429:
        out = _call(registry, "fetch_article", args)
        assert out["error"] == "host aborted (429/503)"
        _assert_fault(out, None)


# --- 発生箇所の全数 ---------------------------------------------------------

# `fault` を持たない失敗の応答と、付けない理由
_UNLABELLED = {
    "fetch failed: {status}": "相手のサイトの応答。候補・呼び方・afx のどれとも決まらない",
    "host aborted (429/503)": "相手のサイトの拒否",
    "loader_rejected_after_lock: {relock_reason}": "書いた直後の再読込の失敗。競合か書換えの欠陥か分からない",
    "lock_hash_mismatch: {new_hash} != {relocked.content_hash}": "同上",
    "loader_rejected: candidate files are not readable": "候補の file か disk か分からない",
    "loader_rejected: content changed during backtest": "子の検査の後で親が読めない・違う。原因は分からない",
    "loader_rejected": "親だけが候補を読めない。子の検査は通っているので原因は分からない",
    "backtest_failed": "想定外の例外。候補でも afx でも起きる",
    "analyze_failed": "想定外の例外",
}


def _error_text(node: ast.expr) -> str:
    if isinstance(node, ast.Constant):
        return str(node.value)
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value if isinstance(part, ast.Constant)
            else "{" + ast.unparse(part.value) + "}" for part in node.values)
    return ast.unparse(node)


def _failure_literals():
    from agentic_fx.loops.improve_loop import ImproveLoop
    trees = [ast.parse(inspect.getsource(module)) for module in (
        research_tools, improve_staging_tools, improve_rpc_tools)]
    trees.append(ast.parse("class _C:\n" + inspect.getsource(
        ImproveLoop._build_rpc_handlers)))
    for tree in trees:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            keys = [k.value for k in node.keys if isinstance(k, ast.Constant)]
            if "error" not in keys and "passed" not in keys:
                continue
            explained = "fault" in keys or None in node.keys  # None は ** 展開
            text = next((_error_text(v) for k, v in zip(node.keys, node.values)
                         if isinstance(k, ast.Constant) and k.value == "error"),
                        "passed")
            yield text, explained


def test_every_failure_literal_is_labelled_or_has_a_reason():
    found = list(_failure_literals())
    assert len(found) > 30
    unlabelled = {text for text, explained in found if not explained}
    assert unlabelled == set(_UNLABELLED)


@pytest.mark.parametrize("tool,args", [
    ("lock_staging_deps", {"name": "cand"}),
    ("run_backtest", {"name": "cand", "pair": "USDJPY"}),
])
def test_unreadable_candidate_has_no_known_cause(
        tmp_path, monkeypatch, tool, args):
    """読めなかっただけの拒否は、候補のせいか環境のせいか分からない。"""
    from agentic_fx.plugin import loader
    registry, _, staging = _improve(tmp_path, monkeypatch)
    _candidate(staging, "cand")
    monkeypatch.setattr(loader, "discover_one_with_reason",
                        lambda *a: (None, f"{loader.IO_ERROR_REASON} (denied)"))
    _assert_fault(_call(registry, tool, args), None)
