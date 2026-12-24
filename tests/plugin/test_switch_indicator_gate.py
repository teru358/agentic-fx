"""人間回廊 (submit / bless / approve) の indicator gate。

submit は改善ループと同じ reject、bless は政策検査を warning にして構造的失敗と
exact の重複だけ reject、approve は配備の直前に exact と単調変換を再判定する。
fixture 実行は差し替え、分類・比較・cache は本物を通す。"""
from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from agentic_fx import improve_notice_codes as codes
from agentic_fx.backtest.metrics import REPLAY_RULES
from agentic_fx.config import load_settings
from agentic_fx.plugin import indicator_fixture_cache as cache
from agentic_fx.plugin import indicator_pipeline, switch
from agentic_fx.plugin.resolve import ApprovedInventory, InventoryBuildResult
from agentic_fx.store import approvals as approvals_store
from agentic_fx.store import db as db_store
from tests.history_support import ready_evidence
from tests.fixtures import indicator_gate_fakes as fakes

NOW = datetime(2026, 8, 20, 3, 0, tzinfo=timezone.utc)
_EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "settings.yaml.example"
_PLUGIN = "def compute(df, params):\n    return {'value': df['close'].pct_change()}\n"


def _fake_pytest_ok(plugin_dir, *, settings):
    from agentic_fx.plugin.gate_pytest import GateResult
    return GateResult(passed=True, returncode=0, stdout_tail="1 passed",
                      duration_sec=0.1)


def _write(dirpath: Path, *, params=None) -> None:
    dirpath.mkdir(parents=True)
    (dirpath / "plugin.py").write_text(_PLUGIN)
    (dirpath / "config.yaml").write_text(yaml.safe_dump(
        {"kind": "indicator", "outputs": ["value"], "max_bars": 200,
         "params": params or {}}, sort_keys=False))
    (dirpath / "test_plugin.py").write_text("def test_x():\n    pass\n")


@pytest.fixture
def env(tmp_path, monkeypatch):
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    (plugins_dir / ".locks").mkdir()
    conn = db_store.connect(tmp_path / "agentic.db")
    db_store.init_db(conn)
    settings = load_settings(_EXAMPLE)
    monkeypatch.setattr("agentic_fx.plugin.switch.run_gate_pytest", _fake_pytest_ok)

    class Env:
        pass

    e = Env()
    e.root, e.plugins, e.conn, e.settings = tmp_path, plugins_dir, conn, settings
    e.deployed = []

    def install(outputs_by_name, **kw):
        fake = fakes.FakeProbe(outputs_by_name, **kw).install(monkeypatch)
        inventory = InventoryBuildResult(
            inventory=ApprovedInventory(root=plugins_dir, metas=tuple(e.deployed)),
            phase1_metas=(), resolved={}, rejected_strategies=())
        monkeypatch.setattr(
            "agentic_fx.plugin.switch.tools_plugin_loader.approved_plugins",
            lambda *a, **k: inventory)
        return fake

    e.install = install

    def deploy(name, tag):
        e.deployed.append(fakes.meta_for(
            name, plugins_dir / name, content_hash=tag * 64))

    e.deploy = deploy

    def submit(name, *, settings=None, params=None):
        _write(plugins_dir / "_staging" / "1" / name, params=params)
        return switch.submit_candidate(
            conn, name=name, staging_dir=plugins_dir / "_staging" / "1",
            candidate_origin="staging", mission_id=1, backlog_id=None,
            settings=settings or e.settings, now=NOW)

    e.submit = submit

    def gate(name, *, floor_mode, settings=None, params=None):
        d = plugins_dir / "_human" / name
        _write(d, params=params)
        return switch._run_full_gate(
            conn, d, name=name, settings=settings or e.settings, now=NOW,
            floor_mode=floor_mode, plugins_root=plugins_dir)

    e.gate = gate
    yield e
    conn.close()


def _payload(conn, approval_id):
    row = conn.execute("SELECT payload_json FROM approval_requests WHERE id=?",
                       (approval_id,)).fetchone()
    return json.loads(row["payload_json"])


# --- submit: 改善ループと同じ reject --------------------------------------------

def test_submit_rejects_a_symbol_name_with_the_fixed_word(env):
    env.install({"usdjpy_x": fakes.ratio})
    with pytest.raises(ValueError, match="symbol_in_name"):
        env.submit("usdjpy_x")
    assert approvals_store.pending(env.conn, kind="plugin") == []


def test_submit_rejects_a_price_unit_param(env):
    env.install({"cand": fakes.ratio})
    with pytest.raises(ValueError, match="param_price_unit"):
        env.submit("cand", params={"pip_size": 0.01})


def test_submit_carries_an_exact_duplicate_as_a_warning_and_creates_the_request(env):
    env.deploy("rsi", "a")
    env.install({"cand": fakes.ratio, "rsi": fakes.ratio})
    payload = _payload(env.conn, env.submit("cand"))
    assert payload["gate_warnings"] == ["indicator_duplicate"]
    assert payload["similar_to"] == [
        {"name": "rsi", "column": "value", "kind": "duplicate"}]
    assert len(approvals_store.pending(env.conn, kind="plugin")) == 1


def test_submit_carries_the_monotone_duplicate_as_a_warning(env):
    env.deploy("rsi", "a")
    env.install({"cand": fakes.ratio, "rsi": fakes.affine_of_ratio})
    payload = _payload(env.conn, env.submit("cand"))
    assert payload["gate_warnings"] == ["indicator_monotone_duplicate"]
    assert payload["similar_to"] == [
        {"name": "rsi", "column": "value", "kind": "monotone"}]


def test_submit_payload_holds_the_probe_reference_for_the_approve_time_check(env):
    env.install({"cand": fakes.ratio})
    payload = _payload(env.conn, env.submit("cand"))
    assert payload["gate_warnings"] == [] and payload["similar_to"] == []
    assert payload["fixture_timeframe"] == "1h"
    key = cache.CacheKey(payload["content_hash"], payload["fixture_data_hash"], "1h")
    assert cache.read(env.root / "data", key) is not None


def test_submit_environment_failure_is_a_fixed_word_and_creates_nothing(env):
    env.install({"cand": fakes.ratio}, env_error=True)
    with pytest.raises(ValueError, match="indicator_gate_unavailable"):
        env.submit("cand")
    assert approvals_store.pending(env.conn, kind="plugin") == []


# --- bless: 政策検査は warning、構造的失敗と exact は reject -----------------------

def test_bless_lane_turns_name_and_param_findings_into_warnings(env):
    env.install({"usdjpy_x": fakes.ratio})
    *_, outcome = env.gate("usdjpy_x", floor_mode="warn",
                           params={"pip_size": 0.01})
    assert outcome.gate_warnings == ("symbol_in_name", "param_price_unit")


def test_bless_lane_never_rejects_a_monotone_duplicate(env):
    env.deploy("rsi", "a")
    env.install({"cand": fakes.ratio, "rsi": fakes.affine_of_ratio})
    *_, outcome = env.gate("cand", floor_mode="warn")
    assert "indicator_monotone_duplicate" in outcome.gate_warnings


@pytest.mark.parametrize("kwargs,word", [
    ({"contract_failure": "exception"}, "fixture_run_failed"),
])
def test_bless_lane_rejects_structural_failures(env, kwargs, word):
    env.install({"cand": fakes.ratio}, **kwargs)
    with pytest.raises(ValueError, match=word):
        env.gate("cand", floor_mode="warn")


@pytest.mark.parametrize("fn,word", [
    (fakes.all_nan, "output_not_finite"), (fakes.constant, "output_constant")])
def test_bless_lane_rejects_unusable_outputs(env, fn, word):
    env.install({"cand": fn})
    with pytest.raises(ValueError, match=word):
        env.gate("cand", floor_mode="warn")


def test_bless_lane_carries_an_exact_duplicate_as_a_warning(env):
    env.deploy("rsi", "a")
    env.install({"cand": fakes.ratio, "rsi": fakes.ratio})
    *_, outcome = env.gate("cand", floor_mode="warn")
    assert outcome.gate_warnings == ("indicator_duplicate",)


def test_bless_lane_proceeds_with_duplicate_unavailable_when_only_a_deployed_cache_fails(
        env):
    env.deploy("rsi", "a")
    env.install({"cand": fakes.ratio, "rsi": fakes.ratio}, fail_names=frozenset({"rsi"}))
    *_, outcome = env.gate("cand", floor_mode="warn")
    assert "duplicate_unavailable" in outcome.gate_warnings


def _fail_cache_of(monkeypatch, content_hash):
    real = indicator_pipeline.cache.get_or_build

    def wrapper(data_dir, key, builder, **kw):
        if key.content_hash == content_hash:
            raise OSError("cache unavailable")
        return real(data_dir, key, builder, **kw)

    monkeypatch.setattr(indicator_pipeline.cache, "get_or_build", wrapper)


def test_submit_lane_warns_when_a_deployed_cache_cannot_be_built(
        env, monkeypatch):
    env.deploy("rsi", "a")
    env.install({"cand": fakes.ratio, "rsi": fakes.ratio})
    _fail_cache_of(monkeypatch, "a" * 64)
    *_, outcome = env.gate("cand", floor_mode="enforce")
    assert "duplicate_unavailable" in outcome.gate_warnings


def test_submit_lane_passes_with_a_warning_when_a_deployed_indicator_itself_fails(env):
    env.deploy("rsi", "a")
    env.install({"cand": fakes.ratio, "rsi": fakes.ratio}, fail_names=frozenset({"rsi"}))
    *_, outcome = env.gate("cand", floor_mode="enforce")
    assert "duplicate_unavailable" in outcome.gate_warnings
    assert outcome.indicator_report.unavailable == (("rsi", "probe_exception"),)


def test_submit_writes_the_dropped_partner_and_its_detail_to_the_activity(env):
    env.deploy("rsi", "a")
    env.install({"cand": fakes.ratio, "rsi": fakes.ratio}, fail_names=frozenset({"rsi"}))
    written = []

    class Spy:
        def write(self, category, event, text, *a, **k):
            written.append((event, text))

    d = env.plugins / "_human" / "cand"
    _write(d)
    switch._run_full_gate(
        env.conn, d, name="cand", settings=env.settings, now=NOW,
        floor_mode="enforce", plugins_root=env.plugins, activity=Spy())
    assert ("indicator_partner_unavailable",
            "name=cand partner=rsi detail=probe_exception") in written


def test_the_inventory_is_built_once_for_an_indicator_gate(env, monkeypatch):
    env.install({"cand": fakes.ratio})
    calls = []
    real = switch.tools_plugin_loader.approved_plugins

    def counting(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(switch.tools_plugin_loader, "approved_plugins", counting)
    env.gate("cand", floor_mode="enforce")
    assert len(calls) == 1


def test_bless_lane_fails_retryably_when_the_candidate_itself_cannot_run(env):
    env.install({"cand": fakes.ratio}, env_error=True)
    with pytest.raises(ValueError, match="indicator_gate_unavailable"):
        env.gate("cand", floor_mode="warn")


# --- 3 入口の payload は同じ形 ------------------------------------------------------

def test_the_payload_fields_have_one_shape_for_every_entry_point(env):
    env.install({"cand": fakes.absolute_threshold})
    *_, outcome = env.gate("cand", floor_mode="warn")
    assert set(indicator_pipeline.payload_fields(outcome.indicator_report)) == {
        "gate_warnings", "similar_to", "scale_columns", "fixture_data_hash",
        "fixture_timeframe"}
    assert switch._indicator_payload_fields(outcome)["gate_warnings"] == [
        "scale_dependent"]
    assert switch._indicator_payload_fields(outcome)["scale_columns"] == ["value"]


def test_payload_warnings_are_closed_vocabulary_deduplicated_and_complete():
    report = indicator_pipeline.IndicatorReport(
        warnings=("scale_dependent",) * 3 + ("made_up", "indicator_similar")
        + tuple(f"w{i}" for i in range(20)))
    fields = indicator_pipeline.payload_fields(report)
    assert fields["gate_warnings"] == ["scale_dependent", "indicator_similar"]
    from agentic_fx import improve_notice_codes as codes
    every = tuple(sorted(codes.INDICATOR_PAYLOAD_WARNING_CODES))
    assert len(every) == indicator_pipeline.MAX_WARNINGS
    kept = indicator_pipeline.payload_fields(
        indicator_pipeline.IndicatorReport(warnings=every))["gate_warnings"]
    assert kept == list(every)
    wide = indicator_pipeline.IndicatorReport(similar_to=tuple(
        {"name": f"n{i}", "column": "v", "kind": "similar"} for i in range(5)))
    assert len(indicator_pipeline.payload_fields(wide)["similar_to"]) == 3


# --- approve: 配備の直前の再判定 (J6) -------------------------------------------------

def _submit_then_deploy_a_twin(env):
    env.install({"cand": fakes.ratio, "twin": fakes.ratio})
    settings = env.settings
    approval_id = env.submit("cand", settings=settings)
    # 提出後に、同じ式の別名が配備された
    env.deploy("twin", "b")
    env.install({"cand": fakes.ratio, "twin": fakes.ratio})
    return approval_id, settings


def _raw_payload(conn, approval_id):
    return conn.execute("SELECT payload_json FROM approval_requests WHERE id=?",
                        (approval_id,)).fetchone()["payload_json"]


def _approve_shown(env, approval_id, settings=None):
    """今の内容の hash を付けて承認する (見せ直した後の承認と同じ形)。"""
    return switch.approve_candidate(
        env.conn, approval_id, decided_by="alice", now=NOW,
        plugins_root=env.plugins, settings=settings or env.settings,
        expected_payload_sha256=switch.payload_sha256(_raw_payload(env.conn, approval_id)))


def _assert_stopped(env, outcome, approval_id):
    assert (outcome.outcome, outcome.status, outcome.reason) == (
        "still_pending", "pending", "materials_changed")
    assert _row_status(env, approval_id) == "pending"
    assert not (env.plugins / "cand").exists()


@pytest.mark.parametrize("twin,kind", [(fakes.ratio, "duplicate"),
                                       (fakes.affine_of_ratio, "monotone")])
def test_a_twin_deployed_after_submission_stops_once_then_deploys(env, twin, kind):
    env.install({"cand": fakes.ratio, "twin": twin})
    approval_id = env.submit("cand")
    env.deploy("twin", "b")
    env.install({"cand": fakes.ratio, "twin": twin})
    first = _approve_shown(env, approval_id)
    _assert_stopped(env, first, approval_id)
    payload = _payload(env.conn, approval_id)
    assert payload["rejudge_findings"] == [{"name": "twin", "kind": kind}]
    assert "duplicate_at_approve" in payload["gate_warnings"]
    shown = _raw_payload(env.conn, approval_id)
    assert _approve_shown(env, approval_id).outcome == "deployed"
    assert _raw_payload(env.conn, approval_id) == shown
    assert (env.plugins / "cand").is_symlink()


def test_approve_warn_updates_the_warning_instead_of_refusing(env):
    approval_id, settings = _submit_then_deploy_a_twin(env)
    payload = _payload(env.conn, approval_id)
    updated = switch._rejudge_indicator_at_approval(
        env.conn, approval_id, payload, settings=settings, plugins_root=env.plugins)
    assert "duplicate_at_approve" in updated["gate_warnings"]
    assert "indicator_output_overlap" not in updated["gate_warnings"]
    assert updated["similar_to"][0] == {
        "name": "twin", "column": "value", "kind": "duplicate"}
    assert _payload(env.conn, approval_id) == updated


def test_approve_does_not_rejudge_a_payload_without_probe_output(env):
    approval_id, settings = _submit_then_deploy_a_twin(env)
    payload = _payload(env.conn, approval_id)
    for key in ("fixture_data_hash", "fixture_timeframe"):
        payload.pop(key)
    assert switch._rejudge_indicator_at_approval(
        env.conn, approval_id, payload, settings=settings,
        plugins_root=env.plugins) == payload


def test_a_missing_probe_output_is_recorded_as_one_fixed_pair(env):
    approval_id, settings = _submit_then_deploy_a_twin(env)
    payload = _payload(env.conn, approval_id)
    payload["content_hash"] = "0" * 64
    updated = switch._rejudge_indicator_at_approval(
        env.conn, approval_id, payload, settings=settings, plugins_root=env.plugins)
    assert updated["rejudge_findings"] == [{"name": None, "kind": "unjudged"}]
    assert updated["gate_warnings"] == payload["gate_warnings"]
    assert updated["similar_to"] == payload["similar_to"]
    # 同じ組は二度と数えない
    before = env.conn.total_changes
    assert switch._rejudge_indicator_at_approval(
        env.conn, approval_id, updated, settings=settings,
        plugins_root=env.plugins) is updated
    assert env.conn.total_changes == before


def test_approve_rejudge_ignores_the_candidates_own_deployed_version(env):
    env.install({"cand": fakes.ratio})
    approval_id = env.submit("cand", settings=env.settings)
    env.deploy("cand", "c")
    env.install({"cand": fakes.ratio})
    payload = _payload(env.conn, approval_id)
    assert switch._rejudge_indicator_at_approval(
        env.conn, approval_id, payload,
        settings=env.settings,
        plugins_root=env.plugins) == payload


# --- 人間回廊の段の順序 (改善ループの gate と同じ) --------------------------------------

def _trace_stages(monkeypatch):
    events: list[str] = []

    def wrap(owner, attr, tag):
        real = getattr(owner, attr)

        def traced(*a, **k):
            events.append(tag)
            return real(*a, **k)

        monkeypatch.setattr(owner, attr, traced)

    wrap(switch, "check_candidate_snapshot", "snapshot")
    wrap(switch, "check_source", "source")
    wrap(switch.loader, "_discover_one", "loader")
    wrap(switch.approval, "outputs_required_violation", "outputs")
    wrap(switch.approval, "assert_max_bars_within_limit", "max_bars")
    wrap(switch.indicator_pipeline, "check_static", "static")
    wrap(switch, "run_gate_pytest", "pytest")
    return events


@pytest.mark.parametrize("floor_mode", ["enforce", "warn"])
def test_the_human_corridor_runs_cheap_checks_first(env, monkeypatch, floor_mode):
    env.install({"cand": fakes.ratio})
    events = _trace_stages(monkeypatch)
    env.gate("cand", floor_mode=floor_mode)
    assert events == ["snapshot", "source", "source", "loader", "outputs",
                      "max_bars", "static", "pytest"]


def _write_raw(dirpath: Path, *, plugin_py=_PLUGIN, config=None) -> None:
    dirpath.mkdir(parents=True)
    (dirpath / "plugin.py").write_text(plugin_py)
    (dirpath / "config.yaml").write_text(yaml.safe_dump(
        config or {"kind": "indicator", "outputs": ["value"], "max_bars": 200,
                   "params": {}}, sort_keys=False))
    (dirpath / "test_plugin.py").write_text("def test_x():\n    pass\n")


def _gate_raw(env, name, **kw):
    d = env.plugins / "_human" / name
    _write_raw(d, **kw)
    return switch._run_full_gate(
        env.conn, d, name=name, settings=env.settings, now=NOW,
        floor_mode="warn", plugins_root=env.plugins)


def test_a_rejected_source_stops_before_the_name_check_and_any_run(env, monkeypatch):
    env.install({"usdjpy_x": fakes.ratio})
    events = _trace_stages(monkeypatch)
    with pytest.raises(ValueError) as raised:
        _gate_raw(env, "usdjpy_x", plugin_py="import os\n" + _PLUGIN)
    assert "symbol_in_name" not in str(raised.value)
    assert "static" not in events and "pytest" not in events and "loader" not in events


def test_a_candidate_the_loader_rejects_is_not_statically_checked(env, monkeypatch):
    env.install({"usdjpy_x": fakes.ratio})
    events = _trace_stages(monkeypatch)
    with pytest.raises(ValueError, match="failed discovery"):
        _gate_raw(env, "usdjpy_x", config={"kind": "bogus_kind"})
    assert events[-1] == "loader"


def test_a_missing_outputs_declaration_stops_before_the_name_check(env, monkeypatch):
    env.install({"usdjpy_x": fakes.ratio})
    events = _trace_stages(monkeypatch)
    with pytest.raises(ValueError, match="^outputs_required$"):
        _gate_raw(env, "usdjpy_x", config={"kind": "indicator", "max_bars": 200})
    assert "static" not in events and "pytest" not in events


def test_an_oversized_max_bars_stops_before_the_name_check_and_pytest(env, monkeypatch):
    env.install({"usdjpy_x": fakes.ratio})
    events = _trace_stages(monkeypatch)
    limit = env.settings.plugin.max_bars_limit
    with pytest.raises(ValueError, match="max_bars_limit"):
        _gate_raw(env, "usdjpy_x", config={
            "kind": "indicator", "outputs": ["value"], "max_bars": limit + 1})
    assert "static" not in events and "pytest" not in events


# --- pending を比較相手にする (自分自身の再提出を除く) --------------------------------------

def _submit_in(env, name, mission, *, params=None):
    _write(env.plugins / "_staging" / str(mission) / name, params=params)
    return switch.submit_candidate(
        env.conn, name=name, staging_dir=env.plugins / "_staging" / str(mission),
        candidate_origin="staging", mission_id=mission, backlog_id=None,
        settings=env.settings, now=NOW)


def test_a_pending_of_the_same_name_and_other_content_is_a_comparison_partner(env):
    env.install({"cand": fakes.ratio})
    first = _submit_in(env, "cand", 1)
    second = _submit_in(env, "cand", 2, params={"window": 5})
    payload = _payload(env.conn, second)
    assert payload["gate_warnings"] == ["indicator_duplicate"]
    assert payload["similar_to"] == [
        {"name": f"pending-{first}", "column": "value", "kind": "duplicate"}]
    assert [r["id"] for r in approvals_store.pending(env.conn, kind="plugin")] == [
        first, second]


def test_resubmitting_the_identical_candidate_is_not_compared_with_itself(env):
    env.install({"cand": fakes.ratio})
    first = _submit_in(env, "cand", 1)
    second = _submit_in(env, "cand", 2)
    assert second != first
    assert _payload(env.conn, second)["similar_to"] == []


def test_a_similar_pending_is_named_by_approval_id_in_the_payload(env):
    env.install({"cand": fakes.affine_of_ratio, "other": fakes.ratio})
    first = _submit_in(env, "other", 1)
    second = _submit_in(env, "cand", 2, params={"window": 5})
    assert _payload(env.conn, second)["similar_to"] == [
        {"name": f"pending-{first}", "column": "value", "kind": "monotone"}]


def test_the_fixture_stage_gets_mode_deployed_indicators_and_pending(env, monkeypatch):
    env.deploy("rsi", "a")
    env.metas = env.deployed
    env.deployed.append(fakes.meta_for(
        "strat", env.plugins / "strat", content_hash="9" * 64, kind="strategy"))
    env.install({"cand": fakes.ratio, "cand2": fakes.ratio, "rsi": fakes.noise})
    seen = []
    real = indicator_pipeline.run_fixture_stage

    def spy(meta, **kw):
        seen.append(kw)
        return real(meta, **kw)

    monkeypatch.setattr(indicator_pipeline, "run_fixture_stage", spy)
    env.gate("cand", floor_mode="enforce")
    env.gate("cand2", floor_mode="warn")
    submit, bless = seen
    assert "lane" not in submit and "lane" not in bless
    assert (submit["mode"], bless["mode"]) == ("warn", "warn")
    assert [m.name for m in submit["deployed_metas"]] == ["rsi"]
    assert submit["pending"] == []
    assert submit["static_warnings"] == ()


def test_a_bless_static_warning_reaches_the_outcome_and_the_stage(env, monkeypatch):
    env.install({"usdjpy_x": fakes.ratio})
    seen = []
    real = indicator_pipeline.run_fixture_stage

    def spy(meta, **kw):
        seen.append(kw["static_warnings"])
        return real(meta, **kw)

    monkeypatch.setattr(indicator_pipeline, "run_fixture_stage", spy)
    *_, outcome = env.gate("usdjpy_x", floor_mode="warn")
    assert seen == [("symbol_in_name",)]
    assert outcome.gate_warnings == ("symbol_in_name",)


def test_the_outcome_carries_the_similar_rows_and_report(env):
    env.deploy("rsi", "a")
    env.install({"cand": fakes.ratio, "rsi": fakes.affine_of_ratio})
    *_, outcome = env.gate("cand", floor_mode="warn")
    assert outcome.similar_to == ({"name": "rsi", "column": "value", "kind": "monotone"},)
    assert outcome.indicator_report.similar_to == outcome.similar_to
    assert outcome.gate_warnings == ("indicator_monotone_duplicate",)


def test_a_deployed_strategy_is_not_a_comparison_partner(env):
    env.deployed.append(fakes.meta_for(
        "strat", env.plugins / "strat", content_hash="9" * 64, kind="strategy"))
    env.install({"cand": fakes.ratio})
    *_, outcome = env.gate("cand", floor_mode="enforce")
    assert outcome.similar_to == ()


# --- approve の再判定の配線 -------------------------------------------------------------

class _Reached(Exception):
    pass


def _reach_after_the_rejudge(env, monkeypatch, *, journal=None):
    """approve を、再判定の判断の直後 (候補ディレクトリの二度目の解決) で止める。"""
    calls = {"rejudge": [], "resolve": 0}

    def fake_rejudge(conn, approval_id, payload, **kw):
        calls["rejudge"].append(approval_id)
        return payload

    real_resolve = switch.resolve_candidate_dir

    def counting_resolve(*a, **k):
        calls["resolve"] += 1
        if calls["resolve"] >= 2:
            raise _Reached
        return real_resolve(*a, **k)

    monkeypatch.setattr(switch, "_rejudge_indicator_at_approval", fake_rejudge)
    monkeypatch.setattr(switch, "resolve_candidate_dir", counting_resolve)
    if journal is not None:
        monkeypatch.setattr(switch.journal_store, "get_open_by_name",
                            lambda conn, name: journal)
    return calls


def _approve(env, approval_id):
    return switch.approve_candidate(
        env.conn, approval_id, decided_by="alice", now=NOW,
        plugins_root=env.plugins, settings=env.settings)


def test_approve_rejudges_an_indicator_before_anything_is_deployed(env, monkeypatch):
    env.install({"cand": fakes.ratio})
    approval_id = env.submit("cand")
    calls = _reach_after_the_rejudge(env, monkeypatch)
    with pytest.raises(_Reached):
        _approve(env, approval_id)
    assert calls["rejudge"] == [approval_id]


@pytest.mark.parametrize("target,judged", [("x", False), ("elsewhere", True)])
def test_a_journal_that_needs_no_switch_is_judged_only_if_the_target_is_not_live(
        env, monkeypatch, target, judged):
    """切替の要らない記録は段を `switched` にしなくても、向き先が合えば配備済み。"""
    env.install({"cand": fakes.ratio})
    approval_id = env.submit("cand")
    env.plugins.mkdir(exist_ok=True)
    (env.plugins / "cand").symlink_to(target)
    calls = _reach_after_the_rejudge(env, monkeypatch, journal={
        "approval_id": approval_id, "op_id": 7, "phase": "recorded", "name": "cand",
        "switch_required": 0, "old_kind": "absent", "old_target": None, "new_target": "x"})
    with pytest.raises(Exception):
        _approve(env, approval_id)
    assert calls["rejudge"] == ([approval_id] if judged else [])


_STAGES = ("preparing", "versioned", "recorded", "switching", "switched", "foreign")


class _Crash(Exception):
    pass


def _crash_at(env, monkeypatch, approval_id, stage):
    """承認を指定の段で落とし、自分の未完の記録を残す。"""
    real_advance, real_switch = switch.advance_switch_journal, switch.switch_live

    def boom(*a, **k):
        raise _Crash

    with monkeypatch.context() as m:
        if stage == "preparing":
            m.setattr(switch.version_store, "create_version_dir", boom)
        elif stage == "versioned":
            m.setattr(switch.history_git, "record_version", boom)
        elif stage == "recorded":
            def advance(conn, op_id, *, phase, **kw):
                if phase == "switched":
                    raise _Crash
                return real_advance(conn, op_id, phase=phase, **kw)
            m.setattr(switch, "advance_switch_journal", advance)
        elif stage == "switching":
            m.setattr(switch, "switch_live", boom)
        else:
            def switch_then_crash(*a, **k):
                real_switch(*a, **k)
                raise _Crash
            m.setattr(switch, "switch_live", switch_then_crash)
        with pytest.raises(_Crash):
            _approve(env, approval_id)
    if stage == "foreign":
        live = env.plugins / "cand"
        live.unlink()
        live.symlink_to(".versions/cand/elsewhere")


def _journal_phases(env):
    return [r["phase"] for r in env.conn.execute(
        "SELECT phase FROM plugin_switch_journal ORDER BY op_id")]


@pytest.mark.parametrize("stage", _STAGES)
def test_resuming_an_unfinished_journal_judges_only_before_the_switch(
        env, monkeypatch, stage):
    env.install({"cand": fakes.ratio, "twin": fakes.ratio})
    approval_id = env.submit("cand")
    _crash_at(env, monkeypatch, approval_id, stage)
    env.deploy("twin", "b")
    env.install({"cand": fakes.ratio, "twin": fakes.ratio})
    stored = _raw_payload(env.conn, approval_id)
    outcome = _approve_shown(env, approval_id)
    if stage == "switched":
        assert outcome.outcome == "deployed"
        assert _raw_payload(env.conn, approval_id) == stored
    elif stage == "foreign":
        assert outcome.outcome == "foreign_waiting"
        assert _raw_payload(env.conn, approval_id) == stored
        assert _journal_phases(env) == ["switched"]
    else:
        _assert_stopped(env, outcome, approval_id)
        assert _journal_phases(env) == ["reverted"]
        assert outcome.rolled_back_op_id == outcome.op_id is not None
        assert _approve_shown(env, approval_id).outcome == "deployed"


def test_the_journal_closed_by_a_new_finding_is_committed_inside_the_lock(env, monkeypatch):
    env.install({"cand": fakes.ratio, "twin": fakes.ratio})
    approval_id = env.submit("cand")
    _crash_at(env, monkeypatch, approval_id, "recorded")
    env.deploy("twin", "b")
    env.install({"cand": fakes.ratio, "twin": fakes.ratio})
    path = env.conn.execute("PRAGMA database_list").fetchone()["file"]
    real_locks, seen = switch._plugin_locks, []

    @contextlib.contextmanager
    def spy(*args, **kwargs):
        with real_locks(*args, **kwargs):
            try:
                yield
            finally:
                # lock を放す前に、別の接続から読む
                other = sqlite3.connect(path)
                try:
                    seen.append([r[0] for r in other.execute(
                        "SELECT phase FROM plugin_switch_journal")])
                finally:
                    other.close()

    monkeypatch.setattr(switch, "_plugin_locks", spy)
    _assert_stopped(env, _approve_shown(env, approval_id), approval_id)
    assert seen == [["reverted"]]


def test_another_approvals_unfinished_journal_still_blocks_without_judging(
        env, monkeypatch):
    env.install({"cand": fakes.ratio})
    approval_id = env.submit("cand")
    calls = _reach_after_the_rejudge(env, monkeypatch, journal={
        "approval_id": approval_id + 1, "op_id": 7, "phase": "recorded", "name": "cand",
        "switch_required": 1, "old_kind": "absent", "old_target": None, "new_target": "x"})
    with pytest.raises(switch.UnresolvedJournalError):
        _approve(env, approval_id)
    assert calls["rejudge"] == []


def test_approve_does_not_rejudge_a_payload_that_is_not_an_indicator(env, monkeypatch):
    env.install({"cand": fakes.ratio})
    approval_id = env.submit("cand")
    payload = _payload(env.conn, approval_id)
    payload["kind"] = "strategy"
    payload["history_guard"] = ready_evidence()
    payload["replay_rules"] = REPLAY_RULES
    env.conn.execute("UPDATE approval_requests SET payload_json=? WHERE id=?",
                     (json.dumps(payload), approval_id))
    env.conn.commit()
    calls = _reach_after_the_rejudge(env, monkeypatch)
    with pytest.raises(_Reached):
        _approve(env, approval_id)
    assert calls["rejudge"] == []


def _row_status(env, approval_id):
    return env.conn.execute("SELECT status FROM approval_requests WHERE id=?",
                            (approval_id,)).fetchone()["status"]


def test_approve_warns_when_a_deployed_cache_cannot_be_built(
        env, monkeypatch):
    env.install({"cand": fakes.ratio, "twin": fakes.ratio})
    settings = env.settings
    approval_id = env.submit("cand", settings=settings)
    env.deploy("twin", "b")
    env.install({"cand": fakes.ratio, "twin": fakes.ratio})
    _fail_cache_of(monkeypatch, "b" * 64)
    updated = switch._rejudge_indicator_at_approval(
        env.conn, approval_id, _payload(env.conn, approval_id),
        settings=settings, plugins_root=env.plugins)
    assert "duplicate_unavailable" in updated["gate_warnings"]
    assert _row_status(env, approval_id) == "pending"


def test_approve_warns_on_a_cache_lock_timeout_in_warn_mode(env, monkeypatch):
    approval_id, settings = _submit_then_deploy_a_twin(env)
    real = cache.get_or_build

    def wrapper(data_dir, key, builder, **kw):
        if key.content_hash == "b" * 64:
            raise cache.IndicatorCacheLockTimeout("held")
        return real(data_dir, key, builder, **kw)

    monkeypatch.setattr(indicator_pipeline.cache, "get_or_build", wrapper)
    updated = switch._rejudge_indicator_at_approval(
        env.conn, approval_id, _payload(env.conn, approval_id),
        settings=settings, plugins_root=env.plugins)
    assert "duplicate_unavailable" in updated["gate_warnings"]
    assert _row_status(env, approval_id) == "pending"


def test_approve_warn_merges_the_new_findings_into_the_existing_payload(env):
    env.install({"cand": fakes.absolute_threshold, "twin": fakes.absolute_threshold})
    settings = env.settings
    approval_id = env.submit("cand", settings=settings)
    payload = _payload(env.conn, approval_id)
    assert payload["gate_warnings"] == ["scale_dependent"]
    payload["similar_to"] = [{"name": "older", "column": "v", "kind": "similar"}]
    env.conn.execute("UPDATE approval_requests SET payload_json=? WHERE id=?",
                     (json.dumps(payload), approval_id))
    env.conn.commit()
    env.deploy("twin", "b")
    env.install({"cand": fakes.absolute_threshold, "twin": fakes.absolute_threshold})
    updated = switch._rejudge_indicator_at_approval(
        env.conn, approval_id, payload, settings=settings, plugins_root=env.plugins)
    assert updated["gate_warnings"] == ["duplicate_at_approve", "scale_dependent"]
    assert updated["similar_to"] == [
        {"name": "twin", "column": "value", "kind": "duplicate"},
        {"name": "older", "column": "v", "kind": "similar"}]
    assert _payload(env.conn, approval_id) == updated


def test_approve_keeps_every_stored_warning_and_adds_duplicate_at_approve(env):
    env.install({"cand": fakes.absolute_threshold, "twin": fakes.absolute_threshold})
    settings = env.settings
    approval_id = env.submit("cand", settings=settings)
    payload = _payload(env.conn, approval_id)
    others = sorted(set(codes.INDICATOR_PAYLOAD_WARNING_CODES)
                    - {"duplicate_at_approve", "scale_dependent"})
    payload["gate_warnings"] = others + ["scale_dependent"]
    payload["scale_columns"] = ["value"]
    env.conn.execute("UPDATE approval_requests SET payload_json=? WHERE id=?",
                     (json.dumps(payload), approval_id))
    env.conn.commit()
    env.deploy("twin", "b")
    env.install({"cand": fakes.absolute_threshold, "twin": fakes.absolute_threshold})
    updated = switch._rejudge_indicator_at_approval(
        env.conn, approval_id, payload, settings=settings, plugins_root=env.plugins)
    assert updated["gate_warnings"][0] == "duplicate_at_approve"
    assert set(updated["gate_warnings"]) == set(codes.INDICATOR_PAYLOAD_WARNING_CODES)
    assert len(updated["gate_warnings"]) == codes.INDICATOR_MAX_WARNINGS
    assert _payload(env.conn, approval_id) == updated


def test_approve_warn_does_not_write_when_nothing_changed(env):
    env.install({"cand": fakes.ratio})
    approval_id = env.submit("cand")
    payload = _payload(env.conn, approval_id)
    before = env.conn.total_changes
    out = switch._rejudge_indicator_at_approval(
        env.conn, approval_id, payload, settings=env.settings,
        plugins_root=env.plugins)
    assert out is payload and env.conn.total_changes == before


def test_the_rewritten_payload_only_lands_on_a_pending_row(env):
    approval_id, settings = _submit_then_deploy_a_twin(env)
    payload = _payload(env.conn, approval_id)
    env.conn.execute("UPDATE approval_requests SET status='rejected' WHERE id=?",
                     (approval_id,))
    env.conn.commit()
    switch._rejudge_indicator_at_approval(
        env.conn, approval_id, payload, settings=settings, plugins_root=env.plugins)
    assert _payload(env.conn, approval_id) == payload


def test_a_known_pair_from_the_submission_does_not_stop(env):
    env.deploy("twin", "b")
    env.install({"cand": fakes.ratio, "twin": fakes.ratio})
    approval_id = env.submit("cand")
    assert _payload(env.conn, approval_id)["similar_to"][0]["kind"] == "duplicate"
    assert _approve_shown(env, approval_id).outcome == "deployed"
    assert "rejudge_findings" not in _payload(env.conn, approval_id)


def test_every_partner_is_recorded_beyond_the_three_that_are_listed(env):
    names = ["twin_a", "twin_b", "twin_c", "twin_d", "twin_e"]
    outputs = {"cand": fakes.ratio, **{name: fakes.ratio for name in names}}
    env.install(outputs)
    approval_id = env.submit("cand")
    for index, name in enumerate(names):
        env.deploy(name, "bcdef"[index])
    env.install(outputs)
    _assert_stopped(env, _approve_shown(env, approval_id), approval_id)
    payload = _payload(env.conn, approval_id)
    assert sorted(row["name"] for row in payload["rejudge_findings"]) == names
    assert len(payload["similar_to"]) == 3
    assert _approve_shown(env, approval_id).outcome == "deployed"


def test_a_similar_partner_that_becomes_a_duplicate_stops(env):
    env.deploy("twin", "b")
    env.install({"cand": fakes.ratio, "twin": fakes.ratio})
    approval_id = env.submit("cand")
    payload = _payload(env.conn, approval_id)
    payload["similar_to"] = [{"name": "twin", "column": "value", "kind": "similar"}]
    env.conn.execute("UPDATE approval_requests SET payload_json=? WHERE id=?",
                     (json.dumps(payload), approval_id))
    env.conn.commit()
    _assert_stopped(env, _approve_shown(env, approval_id), approval_id)


def test_a_change_of_the_unjudged_partner_stops_again_and_keeps_the_old_pairs(env):
    env.install({"cand": fakes.ratio, "one": fakes.sparse, "two": fakes.sparse})
    approval_id = env.submit("cand")
    env.deploy("one", "b")
    env.install({"cand": fakes.ratio, "one": fakes.sparse}, fail_names=frozenset({"one"}))
    _assert_stopped(env, _approve_shown(env, approval_id), approval_id)
    env.deployed.clear()
    env.deploy("two", "c")
    env.install({"cand": fakes.ratio, "two": fakes.sparse}, fail_names=frozenset({"two"}))
    _assert_stopped(env, _approve_shown(env, approval_id), approval_id)
    assert _payload(env.conn, approval_id)["rejudge_findings"] == [
        {"name": "one", "kind": "unjudged"}, {"name": "two", "kind": "unjudged"}]
    assert _approve_shown(env, approval_id).outcome == "deployed"


def test_an_unjudged_partner_that_turns_out_to_be_a_duplicate_stops(env):
    env.install({"cand": fakes.ratio, "twin": fakes.ratio})
    approval_id = env.submit("cand")
    env.deploy("twin", "b")
    env.install({"cand": fakes.ratio, "twin": fakes.ratio}, fail_names=frozenset({"twin"}))
    _assert_stopped(env, _approve_shown(env, approval_id), approval_id)
    env.install({"cand": fakes.ratio, "twin": fakes.ratio})
    _assert_stopped(env, _approve_shown(env, approval_id), approval_id)
    assert _payload(env.conn, approval_id)["rejudge_findings"] == [
        {"name": "twin", "kind": "unjudged"}, {"name": "twin", "kind": "duplicate"}]
    assert _approve_shown(env, approval_id).outcome == "deployed"


def test_the_retry_entrance_stops_the_same_way(env):
    approval_id, settings = _submit_then_deploy_a_twin(env)
    outcome = switch.retry_approval(
        env.conn, approval_id, decided_by="alice", now=NOW, plugins_root=env.plugins,
        settings=settings)
    _assert_stopped(env, outcome, approval_id)


# --- approve 再判定: 世代違い・由来・書込みの確認 ---------------------------------------

def test_a_payload_of_another_fixture_generation_is_an_unjudged_candidate(
        env, monkeypatch):
    approval_id, settings = _submit_then_deploy_a_twin(env)
    payload = _payload(env.conn, approval_id)
    old_key = indicator_pipeline.cache.CacheKey(
        payload["content_hash"], payload["fixture_data_hash"],
        payload["fixture_timeframe"])
    entry = indicator_pipeline.cache.read(env.root / "data", old_key)
    assert entry is not None
    indicator_pipeline.cache.get_or_build(
        env.root / "data", indicator_pipeline.cache.CacheKey(
            payload["content_hash"], "f" * 64, payload["fixture_timeframe"]),
        lambda: entry)
    payload["fixture_data_hash"] = "f" * 64
    built = []
    real = indicator_pipeline.cache.get_or_build

    def spy(*a, **k):
        built.append(a)
        return real(*a, **k)

    monkeypatch.setattr(indicator_pipeline.cache, "get_or_build", spy)
    updated = switch._rejudge_indicator_at_approval(
        env.conn, approval_id, payload, settings=settings, plugins_root=env.plugins)
    assert updated["rejudge_findings"] == [{"name": None, "kind": "unjudged"}]
    assert built == []


def test_approve_of_a_blessed_candidate_warns_and_never_refuses(env):
    approval_id, settings = _submit_then_deploy_a_twin(env)
    payload = _payload(env.conn, approval_id)
    payload["gate_lane"] = "bless"
    updated = switch._rejudge_indicator_at_approval(
        env.conn, approval_id, payload, settings=settings, plugins_root=env.plugins)
    assert "duplicate_at_approve" in updated["gate_warnings"]
    assert updated["similar_to"][0]["name"] == "twin"


def test_rejudge_of_a_submitted_candidate_only_warns(env):
    approval_id, settings = _submit_then_deploy_a_twin(env)
    payload = _payload(env.conn, approval_id)
    updated = switch._rejudge_indicator_at_approval(
        env.conn, approval_id, payload, settings=settings,
        plugins_root=env.plugins)
    assert "duplicate_at_approve" in updated["gate_warnings"]
    assert _row_status(env, approval_id) == "pending"


def test_bless_stamps_its_lane_into_the_indicator_payload(env):
    plain = env.plugins / "cand"
    _write(plain)
    env.install({"cand": fakes.ratio})
    human = env.plugins / "_human" / "cand"
    _write(human)
    approval_id = switch.bless_candidate(
        env.conn, name="cand", human_dir=human, settings=env.settings,
        now=NOW, decided_by="alice")
    assert _payload(env.conn, approval_id)["gate_lane"] == "bless"


def test_a_submitted_payload_has_no_bless_lane(env):
    env.install({"cand": fakes.ratio})
    assert "gate_lane" not in _payload(env.conn, env.submit("cand"))


def test_a_rewrite_that_matches_no_pending_row_returns_the_stored_payload(env):
    approval_id, settings = _submit_then_deploy_a_twin(env)
    payload = _payload(env.conn, approval_id)
    env.conn.execute("UPDATE approval_requests SET status='rejected' WHERE id=?",
                     (approval_id,))
    env.conn.commit()
    assert switch._rejudge_indicator_at_approval(
        env.conn, approval_id, payload, settings=settings,
        plugins_root=env.plugins) == payload


def test_approve_goes_on_when_a_deployed_indicator_itself_fails(env):
    env.install({"cand": fakes.ratio, "twin": fakes.ratio})
    settings = env.settings
    approval_id = env.submit("cand", settings=settings)
    env.deploy("twin", "b")
    env.install({"cand": fakes.ratio, "twin": fakes.ratio},
                fail_names=frozenset({"twin"}))
    updated = switch._rejudge_indicator_at_approval(
        env.conn, approval_id, _payload(env.conn, approval_id),
        settings=settings, plugins_root=env.plugins)
    assert "duplicate_unavailable" in updated["gate_warnings"]
    assert _payload(env.conn, approval_id) == updated


@pytest.mark.parametrize("deployed_meanwhile", [False, True])
def test_bless_of_an_indicator_rechecks_every_deployment_after_the_wait(env, deployed_meanwhile):
    """指標は配備済みの全部と比べるので、依存でない plugin の配備でも古くなる。"""
    env.install({"cand": fakes.ratio})
    human = env.plugins / "_human" / "cand"
    _write(human)

    def confirm(warnings):
        if deployed_meanwhile:
            env.conn.execute(
                "INSERT INTO plugin_deploy_ops(op_kind,name,from_kind,to_kind,from_target,"
                "subject_content_hash,subject_artifact_hash,revoke,force,phase,"
                "notify_attempted,actor,created_at,updated_at) VALUES ('disable_symlink',"
                "'other','symlink','absent','x','h','a',0,0,'done',0,'human_cli',?,?)",
                (NOW.isoformat(), NOW.isoformat()))
            env.conn.commit()
        return True

    def bless():
        return switch.bless_candidate(
            env.conn, name="cand", human_dir=human, settings=env.settings, now=NOW,
            decided_by="alice", confirm=confirm)

    if deployed_meanwhile:
        with pytest.raises(ValueError, match="candidate_changed"):
            bless()
        assert env.conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0
    else:
        assert _payload(env.conn, bless())["kind"] == "indicator"
