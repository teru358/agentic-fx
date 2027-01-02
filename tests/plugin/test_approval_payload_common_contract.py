"""4 payload 系統 (approval.submit_plugin / switch.submit_candidate /
switch.bless_candidate / improve_loop._build_approval_payload) の共通契約
テスト (I2, codex 段階2/3 是正 1周目)。

裁定 (verified-s3-codex.md I2): 旧 `submit_plugin` は `eval_source` を
kind に依らず実値で載せ (indicator/signal にも「使ってもいない source」を
露出)、残り 3 系統 (`switch.submit_candidate`/`bless_candidate`/
`improve_loop._build_approval_payload`) は `eval_source` キー自体を
持たなかった。4 系統とも同じ規約 (strategy は dataset 値 + 写像後
eval_timeframe、indicator/signal は 3 キーとも null) を満たすことを、
同一 fixture (strategy timeframe="1d" / indicator) で回して比較する。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentic_fx.activity import ActivityLog
from agentic_fx.backtest.metrics import REPLAY_RULES
from agentic_fx.config import load_settings
from agentic_fx.core.contracts import FixedClock
from agentic_fx.loops import approval_facts
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.ops import change as change_module
from agentic_fx.ops import service as service_module
from agentic_fx.loops.improve_loop import ImproveLoop
from agentic_fx.ops import approval_warnings
from agentic_fx.plugin import approval, switch
from agentic_fx.plugin import switch as plugin_switch
from agentic_fx.plugin.gate_pytest import GateResult
from agentic_fx.plugin.loader import PluginMeta, content_hash as real_content_hash
from agentic_fx.plugin.strategy_gate import StrategyGateVerdict
from agentic_fx.store.db import connect, init_db
from tests.excess_support import DIRECTIONS, EXCESS
from tests.history_support import gate_evidence
from tests.plugin.reevaluation_world import STARTED, FakeGate, RealWorld
from tests.fixtures.wiring_envs import (
    SETTINGS_FIXTURE,
    install_gate_double as _install_gate_double,
    switch_env as _switch_env,
    write_dependency_free_strategy as _write_dependency_free_strategy,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EXAMPLE = _REPO_ROOT / "config" / "settings.yaml.example"

NOW = datetime(2026, 8, 20, 3, 0, tzinfo=timezone.utc)

# eval_source/base_interval を既定 (dukascopy/1m) から動かして「既定値へ
# 偶然一致する」変異を検出できるようにする。
SETTINGS = load_settings(_EXAMPLE).model_copy(update={
    "backtest": load_settings(_EXAMPLE).backtest.model_copy(
        update={"eval_source": "mt5", "base_interval": "5m"}),
    "datafeed": load_settings(_EXAMPLE).datafeed.model_copy(
        update={"primary": "twelvedata"})})

INDICATOR_PY = "def compute(df, params):\n    return {'v': 1.0}\n"
STRATEGY_PY = ("def evaluate(df, indicators, signals, params):\n"
              "    return {'action': 'hold', 'rationale': 'x'}\n")
TEST_PY_OK = "def test_x():\n    pass\n"

_CONTRACT_KEYS = {
    "eval_source", "base_interval", "eval_timeframe", "live_source"}
#: strategy だけが持つ鍵。無いと承認のときに旧規則とみなされて失効する。
_STRATEGY_RULES = {"replay_rules": REPLAY_RULES}


def _conn(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def _write_plugin(base: Path, name: str, *, kind: str) -> Path:
    d = base / name
    d.mkdir(parents=True)
    if kind == "indicator":
        (d / "plugin.py").write_text(INDICATOR_PY)
        (d / "config.yaml").write_text("kind: indicator\noutputs: [v]\n")
    else:
        (d / "plugin.py").write_text(STRATEGY_PY)
        (d / "config.yaml").write_text(
            "kind: strategy\ntimeframe: 1d\npairs: [USDJPY]\n"
            "exit_mode: levels\nmax_bars: 200\n")
    (d / "test_plugin.py").write_text(TEST_PY_OK)
    return d


def _meta(d: Path, *, kind: str, name: str) -> PluginMeta:
    if kind == "indicator":
        return PluginMeta(name=name, kind="indicator", path=d, params={},
                          timeframe=None, pairs=(), max_bars=200,
                          content_hash=real_content_hash(d))
    return PluginMeta(name=name, kind="strategy", path=d, params={},
                      timeframe="1d", pairs=("USDJPY",), max_bars=200,
                      content_hash=real_content_hash(d))


def _ok_pytest_runner(_path: Path) -> GateResult:
    return GateResult(passed=True, returncode=0,
                      stdout_tail="1 passed in 0.01s", duration_sec=0.01)


def _fake_pytest_ok(plugin_dir, *, settings):
    return GateResult(passed=True, returncode=0, stdout_tail="1 passed",
                      duration_sec=0.1)


def _fake_evaluable_gate(conn, meta, *, settings, now, record_fn=None,
                         floor_mode="enforce", **_unused_kwargs):
    return StrategyGateVerdict(
        history_guard=gate_evidence(settings, now),
        evaluable=True, baseline_variant="no_strategy",
        baseline_row={"plugin_ref": f"no_strategy:{meta.name}",
                     "variant": "no_strategy"},
        candidate_metrics={"USDJPY": {"trades": 40, "pf": 1.2}},
        excess=EXCESS, directions=DIRECTIONS)


def _fake_run_in_sample(settings_arg, **kwargs):
    return {"trades": 0, "pf": None, "win_rate": None, "avg_r": None,
            "max_drawdown": 0.0, "total_pnl": 0.0, "evaluable": False,
            "fallback_spread_used": False}


def _payload_from_submit_plugin(tmp_path, kind):
    d = _write_plugin(tmp_path / "a", f"{kind}_a", kind=kind)
    meta = _meta(d, kind=kind, name=f"{kind}_a")
    conn = _conn(tmp_path / "a")
    approval_id = approval.submit_plugin(
        conn, meta, settings=SETTINGS, now=NOW, pytest_runner=_ok_pytest_runner,
        run_in_sample_fn=_fake_run_in_sample)
    row = conn.execute("SELECT payload_json FROM approval_requests WHERE id=?",
                       (approval_id,)).fetchone()
    return json.loads(row["payload_json"])


def _payload_from_switch_submit(tmp_path, kind, monkeypatch):
    root = tmp_path / "b"
    plugins_dir = root / "plugins"
    (plugins_dir / ".locks").mkdir(parents=True)
    conn = _conn(root)
    staging = plugins_dir / "_staging" / "1"
    _write_plugin(staging, f"{kind}_b", kind=kind)
    monkeypatch.setattr("agentic_fx.plugin.switch.run_gate_pytest", _fake_pytest_ok)
    if kind == "strategy":
        monkeypatch.setattr(
            "agentic_fx.plugin.strategy_gate.evaluate_strategy_adoption_gate",
            _fake_evaluable_gate)
    approval_id = switch.submit_candidate(
        conn, name=f"{kind}_b", staging_dir=staging,
        candidate_origin="staging", mission_id=1, backlog_id=None,
        settings=SETTINGS, now=NOW)
    row = conn.execute("SELECT payload_json FROM approval_requests WHERE id=?",
                       (approval_id,)).fetchone()
    return json.loads(row["payload_json"])


def _payload_from_switch_bless(tmp_path, kind, monkeypatch):
    root = tmp_path / "c"
    plugins_dir = root / "plugins"
    (plugins_dir / ".locks").mkdir(parents=True)
    conn = _conn(root)
    human_dir = plugins_dir / "_human" / f"{kind}_c"
    _write_plugin(plugins_dir / "_human", f"{kind}_c", kind=kind)
    monkeypatch.setattr("agentic_fx.plugin.switch.run_gate_pytest", _fake_pytest_ok)
    if kind == "strategy":
        monkeypatch.setattr(
            "agentic_fx.plugin.strategy_gate.evaluate_strategy_adoption_gate",
            _fake_evaluable_gate)
    approval_id = switch.bless_candidate(
        conn, name=f"{kind}_c", human_dir=human_dir, settings=SETTINGS, now=NOW,
        decided_by="human_cli")
    row = conn.execute("SELECT payload_json FROM approval_requests WHERE id=?",
                       (approval_id,)).fetchone()
    return json.loads(row["payload_json"])


def _payload_from_reevaluation(tmp_path):
    world = RealWorld(tmp_path / "e", history=False)
    version = world.strategy(
        "a", STRATEGY_PY,
        config="kind: strategy\ntimeframe: 1d\npairs: [USDJPY]\n"
               "exit_mode: levels\nmax_bars: 200\n")
    world.bless_like(version, 1)
    result = switch.reevaluate_deployed(
        world.conn, name="sma", plugins_root=world.root, settings=SETTINGS,
        now=STARTED, gate_fn=FakeGate(excess=EXCESS, directions=DIRECTIONS))
    assert result.status == "created", result
    row = world.conn.execute("SELECT payload_json FROM approval_requests WHERE id=?",
                             (result.approval_id,)).fetchone()
    return json.loads(row["payload_json"])


class _FakeRag:
    """`ImproveLoop.__init__(rag=...)` を満たすだけの no-op。"""


def _payload_from_improve_loop(tmp_path, kind, *, resolved=None):
    root = tmp_path / "d"
    root.mkdir()
    conn = _conn(root)
    loop = ImproveLoop(
        root=root, settings=SETTINGS, clock=FixedClock(NOW),
        db_write_conn_factory=lambda: conn, db_readonly_conn_factory=lambda: conn,
        activity=ActivityLog(root / "activity.log"), rag=_FakeRag())
    ledger = ImproveRpcLedger(rpc_timeout_sec_by_kind={})
    ledger.freeze()

    class _Meta:
        timeframe = "1d"
        pairs = ("USDJPY",)

    gate_metrics = ({"meta": _Meta(), "excess": EXCESS, "directions": DIRECTIONS}
                    if kind == "strategy" else {})
    return loop._build_approval_payload(
        conn, name=f"{kind}_d", kind=kind, content_hash="h", artifact_hash="a",
        ctx_ledger=ledger, mission_id=1, backlog_id=2,
        candidate_origin="staging", candidate_path=f"plugins/_staging/1/{kind}_d",
        gate_metrics=gate_metrics, output={"selection_rationale": ""}, now=NOW,
        resolved=resolved, base={"kind": "none"})


@pytest.mark.parametrize("kind", ["strategy", "indicator"])
def test_four_payload_systems_share_eval_contract(tmp_path, monkeypatch, kind):
    # [profitability-floor] T1 Step 1-7 (2026-09-13、codex C1): legacy
    # `submit_plugin` は strategy candidate を fail closed で拒否する
    # ようになった (固定 holdout を含む共有ゲートを経由しない corridor
    # にフロアを一切課さない抜け道を塞ぐ、pin は
    # tests/plugin/test_approval.py::test_submit_plugin_rejects_strategy_
    # kind_f6_5) — kind="strategy" のときは 4 系統ではなく残り 3 系統
    # (switch.submit_candidate/switch.bless_candidate/improve_loop) だけ
    # を比較する。indicator は従来どおり 4 系統とも比較する。
    payloads = {
        "switch.submit_candidate": _payload_from_switch_submit(
            tmp_path, kind, monkeypatch),
        "switch.bless_candidate": _payload_from_switch_bless(
            tmp_path, kind, monkeypatch),
        "improve_loop._build_approval_payload": _payload_from_improve_loop(
            tmp_path, kind),
    }
    if kind != "strategy":
        payloads["submit_plugin"] = _payload_from_submit_plugin(tmp_path, kind)
    else:
        payloads["switch.reevaluate_deployed"] = _payload_from_reevaluation(tmp_path)

    if kind == "strategy":
        expected = {"eval_source": "mt5", "base_interval": "5m",
                    "eval_timeframe": "24h",  # "1d" → "24h" 写像後
                    "live_source": "twelvedata"}
    else:
        expected = {"eval_source": None, "base_interval": None,
                    "eval_timeframe": None, "live_source": "twelvedata"}

    for system, payload in payloads.items():
        # 完全キー集合: 4 キーとも必ず存在する (欠落キーは契約違反)。
        assert _CONTRACT_KEYS.issubset(payload.keys()), (
            f"{system}: {_CONTRACT_KEYS - payload.keys()} キーが欠落")
        actual = {k: payload[k] for k in _CONTRACT_KEYS}
        assert actual == expected, f"{system}: {actual} != {expected}"
        # どの経路の通常の payload も、警告の欄が読めない形にならない
        # 再評価の依頼は、詳細が足す比較の欄が無いと「読めない」になる
        view = {"reevaluation": {}} if system == "switch.reevaluate_deployed" else {}
        assert approval_warnings.build(payload, view) == [], system
        rules = {k: payload[k] for k in _STRATEGY_RULES if k in payload}
        assert rules == (_STRATEGY_RULES if kind == "strategy" else {}), system


@pytest.mark.parametrize("kind", ["strategy", "indicator"])
def test_three_payload_routes_each_write_a_well_formed_base(
        tmp_path, monkeypatch, kind):
    """受入15: 3 経路 (submit・bless・改善 mission) がどれも `base` を書く。"""
    from agentic_fx.plugin import base_identity
    payloads = {
        "submit": _payload_from_switch_submit(tmp_path, kind, monkeypatch),
        "bless": _payload_from_switch_bless(tmp_path, kind, monkeypatch),
        "improve": _payload_from_improve_loop(tmp_path, kind),
    }
    for system, payload in payloads.items():
        assert "base" in payload, system
        assert base_identity.is_valid_base(payload["base"]), system
    assert payloads["submit"]["base"] == {"kind": "none"}
    assert payloads["bless"]["base"] == {"kind": "unchecked", "by": "bless"}


# --- [indicator-consumption-wiring] T4b Step 4-5: indicator_deps (P3/P3') ---

def test_indicator_deps_is_present_and_identical_in_all_three_corridors(
        tmp_path, monkeypatch):
    """P3: submit / bless / `_build_approval_payload` の 3 経路が
    `indicator_deps` を**同形 (plain object) かつ同値**で載せる。"""
    from agentic_fx.plugin.resolve import ResolvedIndicatorSet
    from tests.fixtures import indicator_wiring as fx

    conn, plugins_root = _switch_env(tmp_path)
    _install_gate_double(monkeypatch)
    fx.write_indicator(plugins_root, "rsi")
    hashes = fx.deploy_approved(conn, plugins_root, ["rsi"], now=fx.NOW)
    fx.write_rsi_pullback(plugins_root / "_human", pins={"rsi": hashes["rsi"]})
    submit_id = plugin_switch.submit_candidate(
        conn, name="rsi_pullback", staging_dir=plugins_root / "_human",
        candidate_origin="human", mission_id=None, backlog_id=None,
        settings=SETTINGS_FIXTURE, now=fx.NOW)
    payload = json.loads(conn.execute(
        "SELECT payload_json FROM approval_requests WHERE id=?",
        (submit_id,)).fetchone()["payload_json"])
    expected = {"rsi": {"plugin": "rsi", "content_hash": hashes["rsi"],
                        "params": {"period": fx.RSI_PERIOD}}}
    assert payload["indicator_deps"] == expected
    json.dumps(payload)     # plain JSON であること

    # --- 経路 2: bless -----------------------------------------------
    bless_dir = fx.write_rsi_pullback(plugins_root / "_human2",
                                      pins={"rsi": hashes["rsi"]})
    bless_id = plugin_switch.bless_candidate(
        conn, name="rsi_pullback", human_dir=bless_dir,
        settings=SETTINGS_FIXTURE, now=fx.NOW, decided_by="human_cli")
    bless_payload = json.loads(conn.execute(
        "SELECT payload_json FROM approval_requests WHERE id=?",
        (bless_id,)).fetchone()["payload_json"])
    assert bless_payload["indicator_deps"] == expected
    json.dumps(bless_payload)

    # --- 経路 3: `ImproveLoop._build_approval_payload` (改善経路) --------
    from agentic_fx.plugin import loader as plugin_loader_mod
    from agentic_fx.plugin.resolve import resolve_indicator_deps
    from agentic_fx.tools import plugin_loader as tools_plugin_loader
    meta, _reason = plugin_loader_mod.discover_one_with_reason(
        plugins_root / "_human" / "rsi_pullback", "rsi_pullback")
    inventory = tools_plugin_loader.approved_plugins(
        conn, plugins_root, settings=SETTINGS_FIXTURE)
    resolved = resolve_indicator_deps(meta, inventory.inventory,
                                      settings=SETTINGS_FIXTURE,
                                      pin_mode="require")
    improve_payload = _payload_from_improve_loop(
        tmp_path, "strategy", resolved=resolved)
    assert improve_payload["indicator_deps"] == expected

    assert (payload["indicator_deps"] == bless_payload["indicator_deps"]
            == improve_payload["indicator_deps"])


def test_indicator_deps_is_empty_object_for_a_strategy_without_deps(
        tmp_path, monkeypatch):
    conn, plugins_root = _switch_env(tmp_path)
    _install_gate_double(monkeypatch)
    _write_dependency_free_strategy(plugins_root / "_human", "plain_strat")
    approval_id = plugin_switch.submit_candidate(
        conn, name="plain_strat", staging_dir=plugins_root / "_human",
        candidate_origin="human", mission_id=None, backlog_id=None,
        settings=SETTINGS_FIXTURE, now=NOW)
    payload = json.loads(conn.execute(
        "SELECT payload_json FROM approval_requests WHERE id=?",
        (approval_id,)).fetchone()["payload_json"])
    assert payload["indicator_deps"] == {}


def test_improve_payload_indicator_deps_is_empty_object_when_resolved_is_none(
        tmp_path):
    """1 周目 ローカル LLM (c17 qwen): 改善経路の `resolved is None` 側。

    `_build_approval_payload` の `resolved.pin_object() if resolved is not
    None else {}` の **else 側**を値で見るテストが無かったため、
    `else {}` → `else None` の変異が 44 passed で生存した。この変異下では
    依存なし strategy の改善経路 approval payload だけ
    `indicator_deps: null` になり、他 2 経路 (`submit_candidate` /
    `bless_candidate`) の `{}` と**形が食い違う** (P3' の同形性が崩れる)。
    """
    payload = _payload_from_improve_loop(tmp_path, "strategy", resolved=None)
    assert payload["indicator_deps"] == {}
    assert payload["indicator_deps"] is not None
    json.dumps(payload["indicator_deps"])      # plain JSON であること


def test_indicator_deps_is_empty_object_for_indicator_kind(tmp_path):
    """indicator 候補には依存が無いので `indicator_deps` は `{}`。
    gate double 不要 — kind=indicator は strategy backtest を回さない。

    1 周目 ローカル LLM (c17 muse Minor / qwen Minor、指揮者裁定 2026-09-18
    で改名を採用): 旧名は `..._is_absent_for_indicator_kind` で「キーが
    無い」を意味していたが、assert は `== {}` (キーは在って値が空)。契約は
    「3 経路とも常にキーを載せ、依存が無ければ空オブジェクト」なので
    assert の側が正であり、名前を assert に合わせた (挙動は変えていない)。"""
    conn, plugins_root = _switch_env(tmp_path)
    from tests.fixtures import indicator_wiring as fx
    fx.write_indicator(plugins_root / "_human", "rsi")
    approval_id = plugin_switch.submit_candidate(
        conn, name="rsi", staging_dir=plugins_root / "_human",
        candidate_origin="human", mission_id=None, backlog_id=None,
        settings=SETTINGS_FIXTURE, now=fx.NOW)
    payload = json.loads(conn.execute(
        "SELECT payload_json FROM approval_requests WHERE id=?",
        (approval_id,)).fetchone()["payload_json"])
    assert payload["indicator_deps"] == {}


def test_payload_indicator_deps_comes_from_the_gate_outcome_not_a_re_resolve(
        tmp_path, monkeypatch):
    """P3' (呼び出し回数): submit 1 回あたり resolver 呼び出しは 1 回だけ。
    call site である `approval.resolve_indicator_deps` を patch する。"""
    from agentic_fx.plugin import approval as approval_mod
    calls = []
    real = approval_mod.resolve_indicator_deps
    monkeypatch.setattr(
        approval_mod, "resolve_indicator_deps",
        lambda *a, **k: calls.append(k.get("pin_mode")) or real(*a, **k))
    conn, plugins_root = _switch_env(tmp_path)
    _install_gate_double(monkeypatch)
    from tests.fixtures import indicator_wiring as fx
    fx.write_indicator(plugins_root, "rsi")
    hashes = fx.deploy_approved(conn, plugins_root, ["rsi"], now=fx.NOW)
    fx.write_rsi_pullback(plugins_root / "_human", pins={"rsi": hashes["rsi"]})
    plugin_switch.submit_candidate(
        conn, name="rsi_pullback", staging_dir=plugins_root / "_human",
        candidate_origin="human", mission_id=None, backlog_id=None,
        settings=SETTINGS_FIXTURE, now=fx.NOW)
    assert calls == ["require"]     # 候補ごとに 1 回だけ


@pytest.mark.parametrize("kind", ["strategy", "indicator"])
def test_no_route_writes_the_approval_time_findings(tmp_path, monkeypatch, kind):
    """`rejudge_findings` は承認の直前にだけ足す欄。どの経路の依頼も「無し」と読める。"""
    payloads = [_payload_from_switch_submit(tmp_path, kind, monkeypatch),
                _payload_from_switch_bless(tmp_path, kind, monkeypatch),
                _payload_from_improve_loop(tmp_path, kind)]
    if kind != "strategy":
        payloads.append(_payload_from_submit_plugin(tmp_path, kind))
    for payload in payloads:
        assert "rejudge_findings" not in payload
        assert approval_facts.rejudge_findings(payload) == []


def test_every_route_shows_its_in_sample_result_in_the_detail(tmp_path, monkeypatch):
    """詳細の `in_sample` は、直接申請の `metrics` も含めて、どの経路の strategy でも読める。"""
    for payload in (_payload_from_switch_submit(tmp_path, "strategy", monkeypatch),
                    _payload_from_switch_bless(tmp_path, "strategy", monkeypatch)):
        shown = service_module._in_sample_of(payload)
        assert shown is not None
        assert shown == (payload["in_sample"] if "in_sample" in payload
                         else payload["metrics"])
        # 変更内容の要約も同じ読み方をする (直接申請の成績が空にならない)
        assert change_module._performance(shown)
    # 改善の経路は欄を必ず持つので、その値がそのまま出る
    improved = {**_payload_from_improve_loop(tmp_path, "strategy")}
    assert "in_sample" in improved
    assert service_module._in_sample_of(improved) == improved["in_sample"]


def test_every_strategy_route_records_the_same_excess(tmp_path, monkeypatch):
    """4 経路とも同じ関数で `excess` を作る。試した版の数は、行を書く前後に依らない。"""
    payloads = {
        "submit": _payload_from_switch_submit(tmp_path, "strategy", monkeypatch),
        "bless": _payload_from_switch_bless(tmp_path, "strategy", monkeypatch),
        "improve": _payload_from_improve_loop(tmp_path, "strategy"),
        "reevaluation": _payload_from_reevaluation(tmp_path),
    }
    for system, payload in payloads.items():
        excess = payload.get("excess")
        assert excess is not None, system
        json.dumps(excess, allow_nan=False)
        assert excess["rules"] == 1, system
        assert excess["value"] == EXCESS["value"], system
        assert excess["interval"] == EXCESS["interval"], system
        assert excess["spread_filled_share"] == EXCESS["spread_filled_share"], system
        assert excess["by_direction"] == EXCESS["by_direction"], system
        assert excess["declared"] == ["long", "short"], system
        assert excess["limits"]["min_direction_proposals"] == 10, system
        assert excess["tried_versions"] == {"USDJPY": 1}, system


@pytest.mark.parametrize("kind", ["indicator"])
def test_a_non_strategy_has_no_excess(tmp_path, monkeypatch, kind):
    for payload in (_payload_from_switch_submit(tmp_path, kind, monkeypatch),
                    _payload_from_switch_bless(tmp_path, kind, monkeypatch),
                    _payload_from_improve_loop(tmp_path, kind),
                    _payload_from_submit_plugin(tmp_path, kind)):
        assert "excess" not in payload
