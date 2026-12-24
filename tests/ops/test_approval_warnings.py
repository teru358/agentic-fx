"""承認詳細の `warnings`。payload は実際の bless の経路で作り、壊れた値は「読めない」になる。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentic_fx.commands import Commands

from agentic_fx.loops import approval_facts
from agentic_fx.ops import approval_warnings as warnings
from agentic_fx.ops import client
from agentic_fx.ops.contracts import Principal
from agentic_fx.plugin import switch
from tests.plugin.test_switch_floor_modes import (  # noqa: F401
    NOW, _fake_pytest_ok, _floor_fail_gate, _ok_gate, _write_strategy_candidate, env)

VIEW = {"candidate_origin": "reevaluation", "reevaluation": {"rules_differ": False}}


def _codes(found):
    return [item["code"] for item in found]


def _blessed(env, monkeypatch, gate):
    _root, plugins_dir, conn, settings = env
    _write_strategy_candidate(plugins_dir / "_human" / "st")
    monkeypatch.setattr("agentic_fx.plugin.switch.run_gate_pytest", _fake_pytest_ok)
    monkeypatch.setattr(
        "agentic_fx.plugin.strategy_gate.evaluate_strategy_adoption_gate", gate)
    approval_id = switch.bless_candidate(
        conn, name="st", human_dir=plugins_dir / "_human" / "st", settings=settings,
        now=NOW, decided_by="human_cli")
    row = conn.execute("SELECT payload_json FROM approval_requests WHERE id=?",
                       (approval_id,)).fetchone()
    return json.loads(row["payload_json"])


def test_a_real_bless_payload_below_the_floor_is_reported(env, monkeypatch):
    payload = _blessed(env, monkeypatch, _floor_fail_gate)
    assert warnings.build(payload, {}) == [{
        "code": "floor_failed",
        "text": "警告: 収益性の床を満たしていません: in_sample: USDJPY: pf=0.5"}]


def test_a_real_payload_above_the_floor_has_no_warning(env, monkeypatch):
    assert warnings.build(_blessed(env, monkeypatch, _ok_gate), {}) == []


def test_each_floor_key_alone_is_enough():
    assert _codes(warnings.build({"floor_warning": "unprofitable"}, {})) == ["floor_failed"]
    assert _codes(warnings.build({"floor_detail": "holdout: pf=0.842"}, {})) == ["floor_failed"]


@pytest.mark.parametrize("payload", [
    {"floor_warning": 1}, {"floor_warning": {}}, {"floor_detail": ["x"]},
    {"floor_warning": "unprofitable", "floor_detail": 0}])
def test_a_broken_floor_value_is_shown_as_unreadable(payload):
    found = warnings.build(payload, {})
    assert found[0] == {"code": "warnings_unreadable", "text": warnings.UNREADABLE_TEXT}


def test_the_floor_detail_is_cleaned_and_cut():
    text = warnings.build({"floor_detail": "a\x1b[31m\n\u202eb" + "x" * 1000}, {})[0]["text"]
    assert "\x1b" not in text and "\n" not in text and "\u202e" not in text
    assert len(text) < 400


def test_a_reevaluation_warns_about_the_rules_but_not_the_period():
    # 期間は日をまたいだ再評価なら必ず違うので、詳細の表示だけにする
    payload = {"candidate_origin": "reevaluation"}
    for period in (None, "same", "unknown", "differs"):
        view = {**VIEW, "reevaluation": {"rules_differ": False, "period": period}}
        assert warnings.build(payload, view) == []
        view["reevaluation"]["rules_differ"] = True
        assert _codes(warnings.build(payload, view)) == ["replay_rules_differ"]


@pytest.mark.parametrize("reevaluation", [{}, {"reevaluation": None}])
def test_a_reevaluation_without_a_view_is_unreadable(reevaluation):
    payload = {"candidate_origin": "reevaluation", "floor_warning": "unprofitable"}
    assert _codes(warnings.build(payload, reevaluation)) == ["warnings_unreadable",
                                                             "floor_failed"]


def test_an_ordinary_request_ignores_the_reevaluation_fields():
    assert warnings.build({"candidate_origin": "human"}, {}) == []


def test_the_detail_carries_the_list_and_ctl_prints_it_before_the_metrics(ops_env):
    payload = {"name": "st", "floor_warning": "unprofitable",
               "floor_detail": "holdout: pf=0.842",
               "in_sample": {"USDJPY": {"pf": 1.2, "trades": 40}}}
    detail = ops_env.service().approval_detail(
        Principal.OPERATOR, ops_env.raw_approval(payload=payload))
    assert _codes(detail["warnings"]) == ["floor_failed"]
    lines = client.format_approval_detail(detail).split("\n")
    assert lines[1] == detail["warnings"][0]["text"]
    assert next(i for i, line in enumerate(lines) if line.startswith("in_sample")) > 1


def test_the_detail_without_warnings_has_an_empty_list(ops_env):
    detail = ops_env.service().approval_detail(
        Principal.OPERATOR, ops_env.raw_approval(payload={"name": "st"}))
    assert detail["warnings"] == []


@pytest.mark.parametrize("view", ["x", {}, [None], [{"code": "floor_failed"}],
                                  [{"text": 3}]])
def test_ctl_never_hides_a_broken_list(view):
    assert warnings.UNREADABLE_TEXT in warnings.lines(view)


def test_a_failure_while_building_does_not_drop_the_detail(monkeypatch):
    monkeypatch.setattr(warnings, "display_text",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    assert _codes(warnings.build({"floor_detail": "x"}, {})) == ["warnings_unreadable"]


def test_the_unreadable_wording_in_afx_ops_matches_the_daemon_side():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "afx-ops" / "afx_ops" / "warning_text.py"
    spec = importlib.util.spec_from_file_location("afx_ops_warning_text", path)
    other = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(other)
    assert other.WARNINGS_UNREADABLE == warnings.UNREADABLE_TEXT
    assert other._UNREADABLE_CODE == warnings.UNREADABLE


def test_ctl_tells_a_missing_key_from_a_null_value():
    base = {"id": 7, "kind": "plugin", "status": "pending"}
    assert warnings.UNREADABLE_TEXT not in client.format_approval_detail(base)
    assert warnings.UNREADABLE_TEXT in client.format_approval_detail({**base, "warnings": None})


def test_the_indicator_warnings_use_the_closed_vocabulary():
    payload = {"gate_warnings": ["sparse_output", "scale_dependent"], "scale_columns": ["value"],
               "similar_to": [{"name": "sma", "kind": "similar", "column": "value"}]}
    found = warnings.build(payload, {})
    assert set(_codes(found)) == {"indicator_gate"} and len(found) == 3
    assert [item["text"] for item in found] == approval_facts.gate_lines(payload)


def test_an_unknown_indicator_word_is_unreadable_and_not_copied():
    found = warnings.build({"gate_warnings": ["rm -rf /"]}, {})
    assert _codes(found)[0] == "warnings_unreadable"
    assert not any("rm -rf" in item["text"] for item in found)


def test_an_indicator_without_findings_has_no_warning():
    assert warnings.build({"gate_warnings": [], "similar_to": [], "scale_columns": []}, {}) == []


def test_ctl_does_not_repeat_the_indicator_lines(ops_env):
    payload = {"name": "ind", "gate_warnings": ["sparse_output"]}
    detail = ops_env.service().approval_detail(
        Principal.OPERATOR, ops_env.raw_approval(payload=payload))
    text = client.format_approval_detail(detail)
    assert text.count(detail["warnings"][0]["text"]) == 1


def test_every_rejudge_pair_is_a_warning_ahead_of_the_others():
    pairs = [{"name": f"twin_{n}", "kind": "duplicate"} for n in range(6)]
    pairs += [{"name": "mono", "kind": "monotone"}, {"name": "lost", "kind": "unjudged"},
              {"name": None, "kind": "unjudged"}]
    found = warnings.build(
        {"rejudge_findings": pairs, "floor_warning": "x"}, {})
    assert [item["code"] for item in found] == ["rejudge_finding"] * 9 + ["floor_failed"]
    texts = [item["text"] for item in found[:9]]
    assert "`twin_5` と同等" in texts[5]
    assert "`mono` の単調変換" in texts[6]
    assert "`lost` とは比較できませんでした" in texts[7]
    assert "候補の出力を使えず" in texts[8]


@pytest.mark.parametrize("value", [
    "x", [1], [{"name": "a"}], [{"name": "a", "kind": "similar"}],
    [{"name": None, "kind": "duplicate"}], [{"name": "A b", "kind": "duplicate"}],
    [{"name": "ok", "kind": "duplicate", "extra": 1}]])
def test_unreadable_rejudge_pairs_are_not_shown_as_no_warning(value):
    payload = {"rejudge_findings": value}
    assert approval_facts.rejudge_findings(payload) is None
    assert [item["code"] for item in warnings.build(payload, {})] == [
        "warnings_unreadable"]


@pytest.mark.parametrize("payload,expected", [
    ({"kind": "strategy", "metrics": {"USDJPY": {"trades": 3}}}, {"USDJPY": {"trades": 3}}),
    ({"kind": "strategy", "in_sample": {}, "metrics": {"a": 1}}, {}),
    ({"kind": "signal", "metrics": {"a": 1}}, None),
    ({"kind": "indicator", "metrics": {}}, None)])
def test_detail_reads_the_metrics_of_a_directly_submitted_strategy(ops_env, payload, expected):
    approval_id = ops_env.raw_approval(payload={"name": "x", **payload})
    detail = ops_env.service().approval_detail(Principal.APPROVER, approval_id)
    assert detail["in_sample"] == expected
    assert detail["rejudge_findings"] == []


@pytest.mark.parametrize("stored,expected", [("broken", None), (
    [{"name": "twin", "kind": "monotone"}], [{"name": "twin", "kind": "monotone"}])])
def test_detail_carries_the_rejudge_pairs(ops_env, stored, expected):
    approval_id = ops_env.raw_approval(payload={"name": "x", "rejudge_findings": stored})
    assert ops_env.service().approval_detail(Principal.APPROVER, approval_id)["rejudge_findings"] == expected


def test_the_terminal_and_the_shell_show_every_one_of_many_pairs(ops_env):
    """カードは出し切れないと端末へ案内するので、端末の側は件数で切らない。"""
    names = [f"twin_{n:03d}" for n in range(120)]
    approval_id = ops_env.raw_approval(payload={
        "name": "x", "kind": "indicator",
        "rejudge_findings": [{"name": name, "kind": "duplicate"} for name in names]})
    service = ops_env.service()
    detail = service.approval_detail(Principal.APPROVER, approval_id)
    assert [w["code"] for w in detail["warnings"]].count("rejudge_finding") == len(names)
    shell = Commands(conn=ops_env.conn, state_store=None, broker=None, trade_loop=None,
                     activity=None, log_dir=Path("."), clock=None)._approval_detail(approval_id)
    for text in (client.format_approval_detail(detail), shell):
        assert [name for name in names if f"`{name}`" not in text] == []
