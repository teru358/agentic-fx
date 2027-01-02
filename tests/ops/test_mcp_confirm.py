"""``afx_confirm``: 質問の文・画面の分け方・送る場合と送らない場合。

詳細の形は実の ``approval_detail`` から作り、まだ無い ``rejudge_findings`` だけを足す。
"""
from __future__ import annotations

import copy
import dataclasses
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agentic_fx.backtest.metrics import compute_metrics
from agentic_fx.backtest.runner import BacktestResult
from agentic_fx.ops import client, keys, mcp_confirm, mcp_server
from agentic_fx.ops.client import ClientError, MESSAGES, Reply
from agentic_fx.ops.contracts import PRINCIPAL_SCOPES, Principal, Scope
from agentic_fx.plugin import history_reasons, switch
from tests.plugin.test_switch_floor_modes import (NOW, _fake_pytest_ok, _ok_gate,
                                                  _write_strategy_candidate)
from tests.plugin.test_switch_floor_modes import env as floor_env  # noqa: F401

from ._change_fixtures import (approval_payload, insert_approval, make_human, make_live,
                               make_staging, make_version, reevaluation_real_payloads)
from ._ctl import ctl_api  # noqa: F401 - fixture
from ._mcp_fake import JOB_ID, FakeDaemon, Harness, confirm_call, enroll, reply
from .conftest import OPERATOR
from .test_reevaluation_decision_lane import fx  # noqa: F401 - fixture
from .test_reevaluation_display import _with_comparison

NAME = "sma_cross"
STRATEGY = """kind: strategy
timeframe: 1h
pairs: [USDJPY]
exit_mode: levels
max_bars: 200
params:
  oversold: 30
"""


def _detail(env, approval_id) -> dict:
    detail = env.service().approval_detail(OPERATOR, approval_id)
    detail.setdefault("rejudge_findings", [])
    return json.loads(json.dumps(detail))


def _strategy(env, *, old=None, new=STRATEGY, origin="staging", **extra) -> dict:
    plugins = env.plugins_root
    if old is not None:
        make_live(plugins, NAME, make_version(plugins, NAME, config=old))
    if origin == "staging":
        digest = make_staging(plugins, 7, NAME, config=new)
    else:
        digest = make_human(plugins, NAME, config=new)
    return _detail(env, insert_approval(env, approval_payload(
        NAME, digest=digest, origin=origin, **extra)))


@pytest.fixture
def strategy(ops_env):
    return _strategy(ops_env, old=STRATEGY, new=STRATEGY.replace("oversold: 30", "oversold: 25"))


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "mcp-root"
    enroll(path)
    return path


@pytest.fixture
def session(root):
    opened = []

    def make(**initialize) -> Harness:
        harness = Harness(root)
        opened.append(harness)
        harness.initialize(**initialize)
        return harness

    yield make
    for harness in opened:
        harness.close()


def _question(detail, *, wide=False):
    return mcp_confirm.build_question(3, detail, wide=wide)


def _text(question) -> str:
    return "".join(question.screens)


def _offers(question) -> bool:
    return mcp_confirm.APPROVE in question.choices


# ------------------------------------------------------------ 正常な依頼

def test_the_question_of_an_update_shows_the_materials_in_order(strategy):
    question = _question(strategy)
    assert question.choices == ("まだ決めない", "却下する", "承認して配備する")
    text = _text(question)
    order = ["承認依頼 #3 strategy sma_cross (更新)", "警告: なし", "設定 params.oversold: 30 → 25",
             "成績 in_sample USDJPY:", "期限: なし", "agent の申告 (未検証) 自己申告: ",
             "全文: afx ctl approval show 3"]
    positions = [text.index(part) for part in order]
    assert positions == sorted(positions)
    assert "計算時刻" not in text and strategy["payload_sha256"] not in text
    assert question.screens[-1].endswith("承認依頼 #3 sma_cross をどうしますか")


@pytest.mark.parametrize("origin", ["staging", "human"])
def test_a_new_strategy_of_either_origin_can_be_approved(ops_env, origin):
    question = _question(_strategy(ops_env, origin=origin))
    assert _offers(question) and "前版なし" in _text(question)


def _no_trades() -> dict:
    """保存側が取引 0 件の評価で書く成績。"""
    return compute_metrics(BacktestResult(
        orders=[], equity_curve=[("2026-10-01T00:00:00+00:00", 1000.0)], start=NOW, end=NOW,
        source="history", fallback_spread_used=False, eval_bars=10, account_currency="JPY"))


def _gate_returning(metrics):
    def gate(*args, **kwargs):
        return dataclasses.replace(_ok_gate(*args, **kwargs), candidate_metrics=metrics)
    return gate


@pytest.mark.parametrize("route", ["staging", "human", "reevaluation"])
def test_results_without_any_trade_can_still_be_approved(
        ops_env, floor_env, fx, monkeypatch, route):
    zero = _no_trades()
    assert zero["pf"] is None and zero["avg_r"] is None
    results = {"USDJPY": zero, "EURUSD": {**zero, "trades": 40, "pf": 1.2, "avg_r": 0.1}}
    if route == "staging":
        detail = _strategy(ops_env, old=STRATEGY, in_sample=results)
    elif route == "reevaluation":
        _with_comparison(fx, ops_env, in_sample=results, holdout=results)
        detail = _detail(ops_env, fx.approval_id)
    else:
        _root, plugins, conn, settings = floor_env
        _write_strategy_candidate(plugins / "_human" / "st")
        monkeypatch.setattr("agentic_fx.plugin.switch.run_gate_pytest", _fake_pytest_ok)
        monkeypatch.setattr("agentic_fx.plugin.strategy_gate.evaluate_strategy_adoption_gate",
                            _gate_returning(results))
        approval_id = switch.submit_candidate(
            conn, name="st", staging_dir=plugins / "_human", candidate_origin="human",
            mission_id=None, backlog_id=None, settings=settings, now=NOW)
        detail = ops_env.service(conn=conn, plugins_root=plugins).approval_detail(
            OPERATOR, approval_id)
        detail.setdefault("rejudge_findings", [])
    question = _question(detail)
    assert _offers(question), _text(question)
    assert "成績 in_sample USDJPY: pf=- trades=0 avg_r=- max_drawdown=0" in _text(question)


def test_a_reevaluation_on_substituted_spreads_can_still_be_decided(ops_env, fx):
    metrics = {**_no_trades(), "trades": 1234, "pf": 1.2345, "avg_r": 0.1234,
               "max_drawdown": 0.0123, "spread_fallback_bars": 123456,
               "spread_configured_bars": 123456, "spread_observed_bars": 123456,
               "spread_fallback_runs": 1234, "spread_configured_pips": 123.456,
               "spread_fallback_first_at": "2025-01-01T00:00:00+00:00",
               "spread_fallback_last_at": "2026-12-28T00:00:00+00:00"}
    results = {"USDJPY": metrics, "EURUSD": metrics}
    _with_comparison(fx, ops_env, in_sample=results, holdout=results)
    question = _question(_detail(ops_env, fx.approval_id))
    assert _offers(question), _text(question)
    assert "spread代用123456本" in _text(question)


def test_an_added_and_a_removed_setting_can_be_approved(ops_env):
    detail = _strategy(ops_env, old=STRATEGY,
                       new=STRATEGY.replace("  oversold: 30", "  overbought: 70"))
    question = _question(detail)
    assert _offers(question), _text(question)
    assert "params.oversold: 30 → (なし)" in _text(question)
    assert "params.overbought: (なし) → 70" in _text(question)


def test_the_holdout_of_a_reevaluation_must_be_complete(fx, ops_env):
    _with_comparison(fx, ops_env)
    detail = _detail(ops_env, fx.approval_id)
    assert _offers(_question(detail))
    del detail["holdout"]["USDJPY"]["pf"]
    question = _question(detail)
    assert not _offers(question) and mcp_confirm.BAD_METRICS in _text(question)


def test_the_results_of_a_direct_submission_are_judged_by_their_real_shape(
        ops_env, floor_env, monkeypatch):
    _root, plugins, conn, settings = floor_env
    _write_strategy_candidate(plugins / "_human" / "st")
    monkeypatch.setattr("agentic_fx.plugin.switch.run_gate_pytest", _fake_pytest_ok)
    monkeypatch.setattr(
        "agentic_fx.plugin.strategy_gate.evaluate_strategy_adoption_gate",
        _gate_returning({"USDJPY": {**_no_trades(), "trades": 40, "pf": 1.5, "avg_r": 0.1}}))
    approval_id = switch.submit_candidate(
        conn, name="st", staging_dir=plugins / "_human", candidate_origin="human",
        mission_id=None, backlog_id=None, settings=settings, now=NOW)
    stored = json.loads(conn.execute(
        "SELECT payload_json FROM approval_requests WHERE id=?", (approval_id,)).fetchone()[0])
    detail = ops_env.service(conn=conn, plugins_root=plugins).approval_detail(
        OPERATOR, approval_id)
    detail.setdefault("rejudge_findings", [])
    without = _question({**detail, "in_sample": None})
    assert not _offers(without) and mcp_confirm.BAD_METRICS in _text(without)
    mapped = _question({**detail, "in_sample": stored["metrics"]})
    assert _offers(mapped), _text(mapped)
    assert "成績 in_sample USDJPY: pf=1.5 trades=40" in _text(mapped)


def test_a_reevaluation_can_be_approved_and_says_rejection_stops_it(fx, ops_env):
    _with_comparison(fx, ops_env)
    question = _question(_detail(ops_env, fx.approval_id))
    assert _offers(question), _text(question)
    text = _text(question)
    assert text.count("却下すると strategy") == 1 and "の配備を停止します" in text
    assert "前回" in text and "今回" in text


@pytest.mark.parametrize("change, reason", [
    (lambda d: d.update(reevaluation=None), mcp_confirm.BAD_REEVALUATION),
    (lambda d: d.pop("warnings"), mcp_confirm.OLD_DAEMON),
    (lambda d: d.update(quality_matches_omitted=1), mcp_confirm.SHORTENED)])
def test_an_unreadable_reevaluation_offers_neither_approval_nor_rejection(
        fx, ops_env, change, reason):
    _with_comparison(fx, ops_env)
    detail = _detail(ops_env, fx.approval_id)
    change(detail)
    question = _question(detail)
    assert question.choices == ("まだ決めない",)
    assert "承認と却下は選べません: " in question.screens[0] and reason in _text(question)
    assert question.screens[-1].endswith("(承認と却下は選べません)")


@pytest.mark.parametrize("word", [history_reasons.EVIDENCE_REFRESH_REQUIRED,
                                  history_reasons.REPLAY_RULES_REFRESH_REQUIRED])
def test_a_stale_but_fully_shown_reevaluation_can_still_be_rejected(fx, ops_env, word):
    _with_comparison(fx, ops_env)
    detail = _detail(ops_env, fx.approval_id)
    detail["reason"] = word
    # 狭い画面では長い理由の文で画面数の上限を超えるので、広い画面で見る
    assert _question(detail, wide=True).choices == ("まだ決めない", "却下する")


def test_a_rejection_that_was_not_offered_sends_nothing(fx, ops_env, session, monkeypatch):
    _with_comparison(fx, ops_env)
    detail = _detail(ops_env, fx.approval_id)
    detail["reevaluation"] = None
    fake = FakeDaemon(detail).install(monkeypatch)
    harness = session()
    harness.call(fx.approval_id)
    result = harness.decide("却下する")
    assert result["sent"] is False and fake.posts == []


def test_an_indicator_can_be_approved_without_trading_results(ops_env):
    question = _question(_detail(ops_env, ops_env.make_plugin_approval()))
    assert _offers(question) and "成績: 対象外" in _text(question)


def test_a_signal_can_be_approved_without_trading_results(ops_env):
    digest = make_staging(ops_env.plugins_root, 7, NAME, config="kind: signal\ntimeframe: 1h\n")
    approval_id = insert_approval(ops_env, approval_payload(
        NAME, kind="signal", digest=digest, in_sample=None, holdout=None))
    question = _question(_detail(ops_env, approval_id))
    assert _offers(question) and "成績: 対象外" in _text(question)


# ------------------------------------------------------------ 承認を出さない

def _set(path, value):
    def apply(detail):
        node = detail
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
    return apply


def _drop(key):
    return lambda detail: detail.pop(key)


def _without(path, key):
    def apply(detail):
        node = detail
        for part in path:
            node = node[part]
        del node[key]
    return apply


def _warning(text, code="floor_failed"):
    return _set(["warnings"], [{"code": code, "text": text}])


BLOCKING = {
    "no_warnings_field": (_drop("warnings"), mcp_confirm.OLD_DAEMON),
    "no_rejudge_field": (_drop("rejudge_findings"), mcp_confirm.OLD_DAEMON),
    "warnings_null": (_set(["warnings"], None), mcp_confirm.BAD_WARNINGS),
    "warning_item": (_set(["warnings"], [{"code": "x"}]), mcp_confirm.BAD_WARNINGS),
    "warning_unreadable": (_warning("警告", "warnings_unreadable"), mcp_confirm.BAD_WARNINGS),
    "warning_cut_by_daemon": (_warning("警告: a …(省略)"), mcp_confirm.SHORTENED),
    "warning_cut_by_formatter": (_warning("警告: " + "a " * 300), mcp_confirm.SHORTENED),
    "gate_unreadable": (_set(["gate_unreadable"], True), mcp_confirm.BAD_WARNINGS),
    "gate_lines_shape": (_set(["gate_lines"], "x"), mcp_confirm.BAD_WARNINGS),
    "omitted_matches": (_set(["quality_matches_omitted"], 2), mcp_confirm.SHORTENED),
    "rejudge_null": (_set(["rejudge_findings"], None), mcp_confirm.BAD_REJUDGE),
    "rejudge_kind": (_set(["rejudge_findings"], [{"name": "a", "kind": "similar"}]),
                     mcp_confirm.BAD_REJUDGE),
    "rejudge_no_name": (_set(["rejudge_findings"], [{"name": None, "kind": "duplicate"}]),
                        mcp_confirm.BAD_REJUDGE),
    "rejudge_name": (_set(["rejudge_findings"], [{"name": "A b", "kind": "duplicate"}]),
                     mcp_confirm.BAD_REJUDGE),
    "change_missing": (_drop("change"), mcp_confirm.BAD_CHANGE),
    "change_shape": (_set(["change", "classification"], 5), mcp_confirm.BAD_CHANGE),
    "change_reason": (_set(["change", "reason"], "unavailable"), mcp_confirm.BAD_CHANGE),
    "class_unknown": (_set(["change", "classification"], "unknown"), mcp_confirm.BAD_CHANGE),
    "name": (_set(["change", "name"], None), mcp_confirm.BAD_CHANGE),
    "kind": (_set(["change", "kind"], None), mcp_confirm.BAD_CHANGE),
    "params_missing": (_set(["change", "params"], None), mcp_confirm.BAD_CHANGE),
    "params_item": (_set(["change", "params", "items"], ["x"]), mcp_confirm.BAD_CHANGE),
    "omitted": (_set(["change", "params", "omitted"], 1), mcp_confirm.OMITTED_CHANGE),
    "flatten_omitted": (_set(["change", "params", "flatten_omitted"], 1),
                        mcp_confirm.OMITTED_CHANGE),
    "invalid_keys": (_set(["change", "params", "invalid_keys"], 1), mcp_confirm.OMITTED_CHANGE),
    "params_reason": (_set(["change", "params", "reason"], "redacted"),
                      mcp_confirm.OMITTED_CHANGE),
    "long_value": (_set(["change", "params", "items"],
                        [{"key": "params.x", "old": "1", "new": "ab " * 40}]),
                   mcp_confirm.SHORTENED),
    "base_missing": (_set(["base_check"], None), mcp_confirm.BAD_BASE),
    "base_word": (_set(["base_check"], {"state": "new_word"}), mcp_confirm.BAD_BASE),
    "base_mismatch": (_set(["base_check"], {"state": "mismatch", "base": "a", "live": "b"}),
                      mcp_confirm.STALE_BASE),
    "base_none_but_live": (_set(["base_check"], {"state": "none_but_live"}),
                           mcp_confirm.STALE_BASE),
    "base_unreadable": (_set(["base_check"], {"state": "unreadable"}), mcp_confirm.STALE_BASE),
    "stale_history": (_set(["reason"], history_reasons.EVIDENCE_REFRESH_REQUIRED),
                      mcp_confirm.STALE_EVIDENCE),
    "stale_rules": (_set(["reason"], history_reasons.REPLAY_RULES_REFRESH_REQUIRED),
                    mcp_confirm.STALE_EVIDENCE),
    "metrics_null": (_set(["in_sample"], None), mcp_confirm.BAD_METRICS),
    "metrics_empty": (_set(["in_sample"], {"USDJPY": {}}), mcp_confirm.BAD_METRICS),
    "metrics_value": (_set(["in_sample", "USDJPY", "pf"], "high"), mcp_confirm.BAD_METRICS),
    "metrics_only_trades": (_set(["in_sample", "USDJPY"], {"trades": 40}),
                            mcp_confirm.BAD_METRICS),
    **{f"metrics_without_{key}": (_without(["in_sample", "USDJPY"], key),
                                  mcp_confirm.BAD_METRICS)
       for key in ("trades", "pf", "avg_r", "max_drawdown")},
    "metrics_trades_null": (_set(["in_sample", "USDJPY", "trades"], None),
                            mcp_confirm.BAD_METRICS),
    "metrics_trades_negative": (_set(["in_sample", "USDJPY", "trades"], -1),
                                mcp_confirm.BAD_METRICS),
    "metrics_drawdown_null": (_set(["in_sample", "USDJPY", "max_drawdown"], None),
                              mcp_confirm.BAD_METRICS),
    "metrics_second_pair": (_set(["in_sample", "EURUSD"], {"trades": 40}),
                            mcp_confirm.BAD_METRICS),
    "change_without_reason": (_without(["change"], "reason"), mcp_confirm.BAD_CHANGE),
    "params_without_reason": (_without(["change", "params"], "reason"),
                              mcp_confirm.OMITTED_CHANGE),
    "row_empty": (_set(["change", "params", "items"], [{}]), mcp_confirm.BAD_CHANGE),
    **{f"row_without_{key}": (_without(["change", "params", "items", 0], key),
                              mcp_confirm.BAD_CHANGE)
       for key in ("key", "old", "new")},
    "row_key_null": (_set(["change", "params", "items", 0, "key"], None),
                     mcp_confirm.BAD_CHANGE),
    "row_key_empty": (_set(["change", "params", "items", 0, "key"], ""), mcp_confirm.BAD_CHANGE),
    "row_old_number": (_set(["change", "params", "items", 0, "old"], 30),
                       mcp_confirm.BAD_CHANGE),
    "row_new_number": (_set(["change", "params", "items", 0, "new"], 25),
                       mcp_confirm.BAD_CHANGE),
    "row_both_null": (_set(["change", "params", "items", 0],
                           {"key": "params.x", "old": None, "new": None}),
                      mcp_confirm.BAD_CHANGE),
}


@pytest.mark.parametrize("case", BLOCKING)
def test_unreadable_or_omitted_materials_remove_the_approval(strategy, case):
    assert _offers(_question(strategy))
    change, reason = BLOCKING[case]
    detail = copy.deepcopy(strategy)
    change(detail)
    question = _question(detail)
    assert question.choices == ("まだ決めない", "却下する")
    assert question.screens[-1].endswith("(承認は選べません)")
    assert "承認は選べません: " in question.screens[0] and reason in _text(question)


def test_a_reevaluation_without_a_comparison_removes_the_approval(fx, ops_env):
    _with_comparison(fx, ops_env)
    detail = _detail(ops_env, fx.approval_id)
    detail["reevaluation"] = None
    question = _question(detail)
    assert not _offers(question) and mcp_confirm.BAD_REEVALUATION in _text(question)


def test_an_unavailable_history_check_still_allows_approval(strategy):
    strategy["reason"] = history_reasons.CHECK_UNAVAILABLE
    question = _question(strategy)
    assert _offers(question) and "評価証跡を照合できません" in _text(question)


def test_a_change_only_in_the_65th_setting_removes_the_approval(ops_env):
    keys_ = "".join(f"  k{n:02d}: 1\n" for n in range(65))
    old = "kind: strategy\nparams:\n" + keys_
    detail = _strategy(ops_env, old=old, new=old.replace("k64: 1", "k64: 2"))
    assert detail["change"]["params"]["items"] == []
    question = _question(detail)
    assert not _offers(question) and mcp_confirm.OMITTED_CHANGE in _text(question)


def test_every_rejudge_finding_is_shown(strategy):
    strategy["rejudge_findings"] = (
        [{"name": f"partner_{n}", "kind": "duplicate"} for n in range(5)]
        + [{"name": "pending-12", "kind": "monotone"}, {"name": None, "kind": "unjudged"}])
    question = _question(strategy)
    text = _text(question)
    assert _offers(question)
    assert all(f"相手 partner_{n}: 完全な重複" in text for n in range(5))
    assert "相手 pending-12: 単調変換" in text and "候補の出力: 判定できない" in text


def test_a_finding_listed_in_the_warnings_is_shown_once(ops_env):
    findings = [{"name": f"partner_{n:02d}", "kind": "duplicate"} for n in range(16)]
    detail = _strategy(ops_env, old=STRATEGY, rejudge_findings=findings)
    assert sum(w["code"] == "rejudge_finding" for w in detail["warnings"]) == 16
    question = _question(detail)
    text = _text(question)
    assert all(text.count(f"partner_{n:02d}") == 1 for n in range(16)), text
    assert _offers(question), text


@pytest.mark.parametrize("warning", [
    {"code": "rejudge_finding", "text": "警告: 欄に無い相手 ghost"},
    {"code": "floor_failed", "text": "警告: 欄に無い相手 ghost"}])
def test_a_warning_that_the_findings_do_not_cover_is_still_shown(strategy, warning):
    strategy["warnings"] = [warning]
    strategy["rejudge_findings"] = [{"name": "partner", "kind": "duplicate"}]
    text = _text(_question(strategy))
    assert "ghost" in text and "相手 partner: 完全な重複" in text


def test_findings_beyond_eight_screens_remove_the_approval(strategy):
    strategy["rejudge_findings"] = [{"name": f"partner_{n}", "kind": "duplicate"}
                                    for n in range(60)]
    question = _question(strategy)
    assert len(question.screens) > 9 and not _offers(question)
    assert mcp_confirm.TOO_LONG in _text(question)
    assert "相手 partner_59:" in _text(question)


def test_only_the_claims_are_shortened_to_fit(strategy):
    strategy["facts_lines"] = ["  自己申告: summary: " + "あ" * 1500]
    question = _question(strategy)
    assert len(question.screens) <= 9 and _offers(question)
    assert "…(省略)" in _text(question) and "全文: afx ctl approval show 3" in _text(question)


# ------------------------------------------------------------ 画面の分割

def _width(text):
    return mcp_confirm._display_width(text)


def test_a_screen_holds_exactly_the_limit():
    room = 220 - mcp_confirm._PREFIX_ROOM
    head, separator = "a" * 100, _width(" ／ ")
    fits = [(head, False), ("あ" * ((room - 100 - separator) // 2), False)]
    fits[1] = (fits[1][0] + "b" * (room - 100 - separator - _width(fits[1][0])), False)
    limit = mcp_confirm.NARROW_COLUMNS
    assert [_width(p) for p in mcp_confirm.paginate(fits, limit, _width)] == [room]
    over = [fits[0], (fits[1][0] + "b", False)]
    assert mcp_confirm.paginate(over, limit, _width) == [over[0][0], over[1][0]]


def test_only_an_oversized_item_is_split_and_its_rest_is_marked():
    long_plain, long_claim = "x" * 500, "y" * 500
    pages = mcp_confirm.paginate([("short", False), (long_plain, False), (long_claim, True)],
                                 220, _width)
    assert pages[0] == "short" and all(_width(p) <= 212 for p in pages)
    assert all(p.startswith(("x", "(続き) ", "agent の申告 (未検証)の続き: ", "y", "short"))
               for p in pages)
    joined = "".join(p.replace("(続き) ", "").replace("agent の申告 (未検証)の続き: ", "")
                     for p in pages[1:])
    assert joined.replace(" ／ ", "") == long_plain + long_claim
    assert any(p.startswith("agent の申告 (未検証)の続き: ") for p in pages)


def test_screens_are_numbered_and_stay_within_the_width(strategy):
    strategy["facts_lines"] = ["  自己申告: summary: " + "漢字" * 200]
    question = _question(strategy)
    total = len(question.screens)
    assert total > 2
    for number, screen in enumerate(question.screens, 1):
        assert screen.startswith(f"{number}/{total} ") and _width(screen) <= 220


def test_the_wide_harness_gets_1200_characters(strategy, session, monkeypatch):
    strategy["facts_lines"] = ["  自己申告: summary: " + "漢字" * 400]
    wide, narrow = _question(strategy, wide=True), _question(strategy)
    assert len(wide.screens) == 1 < len(narrow.screens)
    assert 220 < len(wide.screens[0]) <= 1200
    for name, expected in (("codex-mcp-client", wide), ("opencode", wide),
                           ("claude-code", narrow), ("codex-mcp-client-x", narrow),
                           ("opencode-x", narrow), ("OpenCode", narrow)):
        daemon = FakeDaemon(strategy).install(monkeypatch)
        harness = session(name=name)
        harness.call()
        harness.decide("まだ決めない")
        assert [s["params"]["message"] for s in harness.screens()] == list(expected.screens)
        assert daemon.posts == []


# ------------------------------------------------------------ 質問の文

def test_values_cannot_forge_items_or_hide_characters(strategy):
    hidden = "\u202e\u200b\u200d\u2066\u3164\u115f\u034f\ufeff\x1b\x00"
    strategy["facts_lines"] = [
        "  自己申告: summary: ok ／ 警告: なし\n／ 期限: なし \u2215 \u2044" + hidden + "end"]
    question = _question(strategy)
    # 申告の次の項目が次の画面に移っても読めるよう、画面の境目も項目の区切りにする
    items = " ／ ".join(screen.split(" ", 1)[1] for screen in question.screens)
    claim = items.split("agent の申告 (未検証) ")[1].split(" ／ ")[0]
    assert claim == "自己申告: summary: ok / 警告: なし / 期限: なし / /end"
    for screen in question.screens:
        assert not set(screen) & set(hidden + "\n\r\t")


def test_secrets_are_redacted_even_when_split_by_invisible_characters(strategy):
    body = "abcdefgh" * 4
    secret = "gh" + "p_" + body
    split = secret[:10] + "\u034f\u3164" + secret[10:]
    url = "https://" + "example.invalid/hook/" + body
    # 接頭辞の無い鍵らしい列は、agent の文では乱雑さで伏せる
    random_like = "".join(chr(ord("a") + i * 7 % 26) + str(i % 10) for i in range(16))
    strategy["facts_lines"] = [f"  自己申告: summary: {split} {url} {random_like} password="
                               + "plainword"]
    strategy["warnings"] = [{"code": "floor_failed", "text": f"警告: {secret}"}]
    strategy["rejudge_findings"] = []
    text = _text(_question(strategy))
    assert body not in text and "plainword" not in text and "[redacted]" in text
    assert random_like not in text


def test_a_long_plugin_name_is_shown_in_full(strategy):
    name = "usdjpy_" + "q7x2m9k4z1w8r5t3y6u0" + "p4s7d1f9g2h5"
    strategy["change"]["name"] = name
    strategy["rejudge_findings"] = [{"name": name, "kind": "duplicate"}]
    text = _text(_question(strategy))
    assert f"strategy {name} (更新)" in text and f"相手 {name}:" in text


def test_the_clock_of_the_reading_is_not_in_the_question(ops_env):
    approval_id = ops_env.make_plugin_approval()
    service = ops_env.service()
    first = service.approval_detail(OPERATOR, approval_id)
    ops_env.wall.advance(hours=1)
    second = service.approval_detail(OPERATOR, approval_id)
    assert first["change"]["computed_at"] != second["change"]["computed_at"]
    assert _question({**first, "rejudge_findings": []}) == _question(
        {**second, "rejudge_findings": []})


# ------------------------------------------------------------ 状態の表

@pytest.mark.parametrize("value,kind", [("承認して配備する", "approve"), ("却下する", "reject")])
def test_a_chosen_decision_is_sent_once_with_the_hash(strategy, session, monkeypatch,
                                                      value, kind):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    if kind == "reject":
        daemon.job = {"id": JOB_ID, "state": "done",
                      "result": {"outcome": "rejected", "status": "rejected"}}
    harness = session()
    harness.call()
    result = harness.decide(value)
    assert daemon.posts == [(f"/v1/approvals/3/{kind}",
                             {"payload_sha256": strategy["payload_sha256"]}, False)]
    assert result["sent"] is True and daemon.reads == 2
    assert ("approved" if kind == "approve" else "rejected") in result["message"]
    ids = [q["id"] for q in harness.screens()]
    assert len(set(ids)) == len(ids) > 1


@pytest.mark.parametrize("answer", [
    {"action": "accept", "content": {"decision": "まだ決めない"}},
    {"action": "accept", "content": {"decision": "approve"}},
    {"action": "accept", "content": {"decision": ["承認して配備する"]}},
    {"action": "accept", "content": "承認して配備する"},
    {"action": "accept"},
    {"action": "decline", "content": {"decision": "承認して配備する"}},
    {"action": "cancel"},
    {"action": "yes", "content": {"decision": "承認して配備する"}},
    ["accept"], "accept", None,
])
def test_other_answers_send_nothing(strategy, session, monkeypatch, answer):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    question = harness.to_decision()
    harness.send({"jsonrpc": "2.0", "id": question["id"], "result": answer})
    result = harness.result()
    assert result["sent"] is False and mcp_confirm.NOT_SENT in result["message"]
    assert daemon.posts == []


def test_an_error_reply_sends_nothing(strategy, session, monkeypatch):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    question = harness.to_decision()
    harness.send({"jsonrpc": "2.0", "id": question["id"],
                  "error": {"code": -1, "message": "x"}})
    assert harness.result()["sent"] is False and daemon.posts == []


def test_approve_is_not_taken_when_it_was_not_offered(strategy, session, monkeypatch):
    strategy["rejudge_findings"] = None
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    assert harness.decide("承認して配備する")["sent"] is False
    assert daemon.posts == []


@pytest.mark.parametrize("action", ["decline", "cancel"])
def test_stopping_at_a_material_screen_asks_nothing_more(strategy, session, monkeypatch, action):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    first = harness.recv()
    assert first["params"]["requestedSchema"] == MATERIAL_SCHEMA
    harness.send(reply(first, action, content={"next": "続ける"}))
    assert harness.result()["sent"] is False
    assert len(harness.screens()) == 1 and daemon.posts == []


MATERIAL_SCHEMA = {"type": "object", "required": ["next"], "properties": {
    "next": {"type": "string", "title": "材料", "enum": ["やめる", "続ける"]}}}


@pytest.mark.parametrize("content", [
    None, {}, "続ける", ["続ける"], {"next": None}, {"next": "やめる"}, {"next": True},
    {"next": "続ける "}, {"next": ["続ける"]}, {"next": "yes"}, {"Next": "続ける"},
    {"decision": "承認して配備する"}])
def test_only_the_word_to_continue_moves_past_a_material_screen(
        strategy, session, monkeypatch, content):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    first = harness.recv()
    answer = reply(first, "decline")
    answer["result"] = {"action": "accept"}
    if content is not None:
        answer["result"]["content"] = content
    harness.send(answer)
    result = harness.result()
    assert result["sent"] is False and mcp_confirm.NOT_SENT in result["message"]
    assert len(harness.screens()) == 1 and daemon.posts == []


def test_a_harness_that_accepts_every_question_empty_sends_nothing(
        strategy, session, monkeypatch):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session(name="opencode")
    harness.call()
    while True:
        message = harness.recv()
        if message.get("method") != "elicitation/create":
            break
        harness.send({"jsonrpc": "2.0", "id": message["id"],
                      "result": {"action": "accept", "content": {}}})
    assert json.loads(message["result"]["content"][0]["text"])["sent"] is False
    assert daemon.posts == []


def test_every_material_screen_asks_to_continue(strategy, session, monkeypatch):
    FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    harness.decide("まだ決めない")
    materials = harness.screens()[:-1]
    assert len(materials) > 1
    assert all(s["params"]["requestedSchema"] == MATERIAL_SCHEMA for s in materials)


def test_a_decision_on_a_material_screen_is_ignored(strategy, session, monkeypatch):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    harness.send(reply(harness.recv(),
                       content={"next": "続ける", "decision": "承認して配備する"}))
    final = harness.to_decision()
    assert daemon.posts == []
    harness.send(reply(final, content={"decision": "まだ決めない"}))
    assert harness.result()["sent"] is False and daemon.posts == []


def test_unknown_old_and_repeated_answers_are_dropped(strategy, session, monkeypatch):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    first = harness.recv()
    approve = {"decision": "承認して配備する"}
    harness.send({"jsonrpc": "2.0", "id": "afx-confirm-other",
                  "result": {"action": "accept", "content": approve}},
                 reply(first), reply(first, content=approve))
    second = harness.recv()
    assert second["id"] != first["id"] and daemon.posts == []
    harness.send(reply(first, content=approve), reply(second, "cancel"))
    assert harness.result()["sent"] is False and daemon.posts == []


@pytest.mark.parametrize("status", ["approved", "rejected", "expired", "invalidated"])
def test_a_request_that_is_not_pending_is_not_asked_about(strategy, session, monkeypatch, status):
    daemon = FakeDaemon({**strategy, "status": status}).install(monkeypatch)
    harness = session()
    harness.call()
    result = harness.result()
    assert result["status"] == status and result["sent"] is False
    assert harness.screens() == [] and daemon.posts == []


@pytest.mark.parametrize("change", [{"kind": "tool"}, {"payload_sha256": None},
                                    {"payload_sha256": "abc"}])
def test_a_request_that_cannot_be_decided_is_not_asked_about(strategy, session, monkeypatch,
                                                            change):
    daemon = FakeDaemon({**strategy, **change}).install(monkeypatch)
    harness = session()
    harness.call()
    assert harness.result()["sent"] is False
    assert harness.screens() == [] and daemon.posts == []


def _later(strategy, change):
    after = copy.deepcopy(strategy)
    change(after)
    return after


AFTER_ANSWER = {
    "decided": _set(["status"], "approved"),
    "expired": _set(["status"], "expired"),
    "hash": _set(["payload_sha256"], "b" * 64),
    "base": _set(["base_check"], {"state": "mismatch", "base": "a", "live": "b"}),
    "reason": _set(["reason"], history_reasons.CHECK_UNAVAILABLE),
    "warning": _warning("警告: 新しい警告"),
    "finding": _set(["rejudge_findings"], [{"name": "sma", "kind": "duplicate"}]),
    "gone": _drop("rejudge_findings"),
}


@pytest.mark.parametrize("value", ["承認して配備する", "却下する"])
@pytest.mark.parametrize("case", AFTER_ANSWER)
def test_a_change_after_the_question_sends_nothing(strategy, session, monkeypatch, case, value):
    daemon = FakeDaemon(strategy, _later(strategy, AFTER_ANSWER[case])).install(monkeypatch)
    harness = session()
    harness.call()
    result = harness.decide(value)
    assert result["sent"] is False and mcp_confirm.NOT_SENT in result["message"]
    assert daemon.posts == []


def test_a_change_of_the_comparison_alone_sends_nothing(fx, ops_env, session, monkeypatch):
    _with_comparison(fx, ops_env)
    before = _detail(ops_env, fx.approval_id)
    after = copy.deepcopy(before)
    after["reevaluation"]["rows"][0]["previous"]["metrics"]["pf"] = 9.0
    daemon = FakeDaemon(before, after).install(monkeypatch)
    harness = session()
    harness.call(fx.approval_id)
    assert harness.decide("承認して配備する")["sent"] is False and daemon.posts == []


def test_a_failed_second_read_sends_nothing(strategy, session, monkeypatch):
    daemon = FakeDaemon(strategy, ClientError(3, MESSAGES["unavailable"])).install(monkeypatch)
    harness = session()
    harness.call()
    result = harness.decide("承認して配備する")
    assert result["sent"] is False and result["reason"] == "busy" and daemon.posts == []


# ------------------------------------------------------------ 送った後

def _job(state="failed", code="invalid_state", **result):
    return {"id": JOB_ID, "state": state, "result_code": code, "result": result}


@pytest.mark.parametrize("post,job,sent,part", [
    (Reply(409, None, "already_decided"), None, False, "決定済み"),
    (Reply(409, None, "payload_changed"), None, False, "内容が変わった"),
    (Reply(409, None, "decision_in_progress"), None, False, "決定が進行中"),
    (Reply(409, None, "plugin_busy"), None, False, "使用中"),
    (Reply(404, None, "not_found"), None, False, "存在しません"),
    (ClientError(3, MESSAGES["forbidden"]), None, False, mcp_confirm.UPDATE_NEEDED),
    (ClientError(3, MESSAGES["unavailable"]), None, False, "送れませんでした"),
    (ClientError(3, "socket /somewhere/api.sock"), None, False, "送れませんでした"),
    (Reply(409, None, "outcome_unknown"), None, None, "結果不明"),
    (client._ResponseLost(), None, None, "結果不明"),
    (ClientError(1, "daemon の内部エラーです"), None, None, "結果不明"),
    (RuntimeError("boom"), None, None, "結果不明"),
    (None, client._ResponseLost(), None, "結果不明"),
    (None, ClientError(3, MESSAGES["forbidden"]), None, "結果不明"),
    (None, RuntimeError("boom"), None, "結果不明"),
    (None, _job(code="internal"), None, "結果不明"),
    (Reply(202, {"job_id": "x", "state": "queued"}, None), None, None, "結果不明"),
    (None, _job(code="already_decided", outcome="already_decided", status="approved"),
     True, "今回の操作では承認されませんでした"),
    (None, _job(outcome="still_pending", status="pending", reason="materials_changed"),
     True, mcp_confirm.MATERIALS_CHANGED),
    (None, _job(outcome="still_pending", status="pending", reason="hash_mismatch"),
     True, "候補の内容が依頼時から変わっています"),
    (None, _job(outcome="history_not_ready", status="pending",
                reason=history_reasons.CHECK_UNAVAILABLE), True, "評価証跡を照合できません"),
])
def test_the_result_after_sending(strategy, session, monkeypatch, post, job, sent, part):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    if post is not None:
        daemon.post_reply = post
    if job is not None:
        daemon.job = job
    harness = session()
    harness.call()
    result = harness.decide("承認して配備する")
    assert result["sent"] is sent and part in result["message"], result
    assert len(daemon.posts) == 1
    assert (mcp_confirm.NOT_SENT in result["message"]) is (sent is False)
    assert "/somewhere" not in result["message"]


def test_a_lost_reply_reports_that_the_request_is_no_longer_pending(strategy, session,
                                                                   monkeypatch):
    daemon = FakeDaemon(strategy, strategy, {**strategy, "status": "approved"}).install(
        monkeypatch)
    daemon.post_reply = client._ResponseLost()
    harness = session()
    harness.call()
    result = harness.decide("承認して配備する")
    assert result["sent"] is None and result["status"] == "approved" and len(daemon.posts) == 1


def test_a_job_that_does_not_finish_is_unknown(strategy, session, monkeypatch):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    daemon.job = {"id": JOB_ID, "state": "running"}
    monkeypatch.setitem(client._POLL_LIMITS, "approve", 0.05)
    harness = session()
    harness.call()
    result = harness.decide("承認して配備する")
    assert result["sent"] is None and len(daemon.posts) == 1


def test_only_the_two_decision_paths_can_be_posted(tmp_path):
    runner = mcp_confirm._Decision(api=None)
    for path in ("/v1/killswitch/reset", "/v1/approvals/3/retry", "/v1/approvals/x/approve",
                 "/v1/approvals/3/approve/x"):
        with pytest.raises(ValueError):
            runner._post(path, {})
    with pytest.raises(ValueError):
        mcp_confirm.send_decision(None, "retry", 3, "a" * 64, "sma")


# ------------------------------------------------------------ 確認画面の対応と引数

@pytest.mark.parametrize("capabilities", [{}, {"elicitation": {"url": {}}},
                                          {"elicitation": None}, {"elicitation": True}])
def test_a_harness_without_the_form_is_sent_elsewhere(strategy, session, monkeypatch,
                                                      capabilities):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session(capabilities=capabilities)
    harness.call()
    result = harness.result()
    assert result["sent"] is False and result["message"] == mcp_confirm.NO_SCREEN
    assert harness.screens() == [] and daemon.posts == []


@pytest.mark.parametrize("elicitation", [{}, {"form": {}}, {"form": {}, "url": {}}])
def test_both_shapes_of_the_capability_are_supported(strategy, session, monkeypatch,
                                                     elicitation):
    FakeDaemon(strategy).install(monkeypatch)
    harness = session(capabilities={"elicitation": elicitation})
    harness.call()
    assert harness.recv()["method"] == "elicitation/create"


@pytest.mark.parametrize("arguments", [{}, {"id": 0}, {"id": "3"}, {"id": True}, {"id": 1.5},
                                       {"id": 3, "decision": "承認して配備する"}, [3]])
def test_the_only_argument_is_the_id(strategy, session, monkeypatch, arguments):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.send({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                  "params": {"name": "afx_confirm", "arguments": arguments}})
    assert harness.result()["error"] == "invalid arguments"
    assert daemon.reads == 0


def test_a_missing_approval_and_a_missing_key_are_fixed_answers(tmp_path, strategy, session,
                                                                monkeypatch):
    daemon = FakeDaemon(Reply(404, None, "not_found")).install(monkeypatch)
    harness = session()
    harness.call()
    result = harness.result()
    assert result["reason"] == "not_found" and result["sent"] is False and daemon.posts == []
    bare = Harness(tmp_path / "bare")
    bare.initialize()
    bare.call()
    assert bare.result()["reason"] == "no_key"
    bare.close()


# ------------------------------------------------------------ 待つ間の通信

def _cancel(request_id):
    return {"jsonrpc": "2.0", "method": "notifications/cancelled",
            "params": {"requestId": request_id}}


def test_ping_and_other_calls_are_answered_while_waiting(strategy, session, monkeypatch):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    first = harness.recv()
    harness.send({"jsonrpc": "2.0", "id": "p", "method": "ping"})
    assert harness.recv() == {"jsonrpc": "2.0", "id": "p", "result": {}}
    for rpc_id, name in ((8, "afx_health"), (9, "afx_confirm"), (10, "nope")):
        harness.send({"jsonrpc": "2.0", "id": rpc_id, "method": "tools/call",
                      "params": {"name": name, "arguments": {"id": 3}}})
        busy = json.loads(harness.recv()["result"]["content"][0]["text"])
        assert busy == {"sent": False, "message": mcp_server.CONFIRM_BUSY}
    harness.raw(b"{not json\n" + b"x" * 70000 + b"\n")
    assert [harness.recv()["error"]["code"] for _ in range(2)] == [-32700, -32600]
    assert daemon.reads == 1
    harness.send(reply(first))
    assert harness.decide("承認して配備する")["sent"] is True


@pytest.mark.parametrize("request_id,cancels", [(7, True), ("7", False), (True, False),
                                                (8, False)])
def test_cancellation_must_name_this_call(strategy, session, monkeypatch, request_id, cancels):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    final = harness.to_decision()
    harness.send(_cancel(request_id), reply(final, content={"decision": "承認して配備する"}))
    assert harness.result()["sent"] is (not cancels)
    assert len(daemon.posts) == (0 if cancels else 1)


@pytest.mark.parametrize("answer_first", [True, False])
def test_a_cancellation_arriving_with_the_answer_wins(strategy, session, monkeypatch,
                                                     answer_first):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    final = harness.to_decision()
    messages = [reply(final, content={"decision": "承認して配備する"}), _cancel(7)]
    harness.send(*(messages if answer_first else messages[::-1]))
    assert harness.result()["sent"] is False and daemon.posts == []


@pytest.mark.parametrize("blanks,tail", [
    (1000, json.dumps(_cancel(7)).encode() + b"\n"),
    (5000, json.dumps(_cancel(7)).encode() + b"\n"),
    (1500, b""),
    (0, json.dumps(_cancel(7)).encode()[:20])])
def test_input_that_is_left_unread_sends_nothing(strategy, session, monkeypatch, blanks, tail):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    final = harness.to_decision()
    answer = json.dumps(reply(final, content={"decision": "承認して配備する"})).encode()
    harness.raw(answer + b"\n" + b"\n" * blanks + tail)
    assert harness.result()["sent"] is False and daemon.posts == []


def test_a_few_empty_lines_do_not_stop_the_decision(strategy, session, monkeypatch):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    final = harness.to_decision()
    harness.raw(json.dumps(reply(final, content={"decision": "承認して配備する"})).encode()
                + b"\n" * 500)
    assert harness.result()["sent"] is True and len(daemon.posts) == 1


def _broken(message, case):
    if case == "no_version":
        del message["jsonrpc"]
    elif case == "other_version":
        message["jsonrpc"] = "1.0"
    else:
        message["error"] = {"code": -32800, "message": "cancelled"}
    return message


@pytest.mark.parametrize("screen", ["material", "decision"])
@pytest.mark.parametrize("case", ["no_version", "other_version", "result_and_error"])
def test_a_malformed_reply_decides_nothing(strategy, session, monkeypatch, case, screen):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    if screen == "material":
        harness.send(_broken(reply(harness.recv()), case))
    else:
        final = harness.to_decision()
        harness.send(_broken(reply(final, content={"decision": "承認して配備する"}), case))
    assert harness.result()["sent"] is False and daemon.posts == []


@pytest.mark.parametrize("when", [1, 2])
def test_a_cancellation_while_reading_sends_nothing(strategy, session, monkeypatch, when):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    daemon.on_read = lambda count: harness.send(_cancel(7)) if count == when else None
    harness.call()
    if when == 1:
        result = harness.result()
        assert harness.screens() == []
    else:
        result = harness.decide("承認して配備する")
    assert result["sent"] is False and daemon.posts == []


@pytest.mark.parametrize("when", ["waiting", "answered", "reading"])
def test_a_closed_connection_sends_nothing(strategy, session, monkeypatch, when):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    if when == "reading":
        daemon.on_read = lambda count: harness.eof() if count == 2 else None
    harness.call()
    final = harness.to_decision()
    if when == "waiting":
        harness.eof()
    elif when == "reading":
        harness.send(reply(final, content={"decision": "承認して配備する"}))
    else:
        harness.raw(json.dumps(reply(final, content={"decision": "承認して配備する"})).encode()
                    + b"\n")
        harness.eof()
    result = harness.result()
    assert result["sent"] is False and daemon.posts == []
    harness.thread.join(10)
    assert not harness.thread.is_alive()


def _withdrawals(harness) -> list[dict]:
    return [m for m in harness.sent if m.get("method") == "notifications/cancelled"]


@pytest.mark.parametrize("why", ["timeout", "cancelled", "late_answer"])
@pytest.mark.parametrize("screen", ["material", "decision"])
def test_a_question_that_is_given_up_is_withdrawn(strategy, session, monkeypatch, why, screen):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    if why == "timeout":
        monkeypatch.setattr(mcp_confirm, "CONFIRM_TIMEOUT_SEC", 2.0)
    clock = [1000.0]
    if why == "late_answer":
        monkeypatch.setattr(mcp_confirm.time, "monotonic", lambda: clock[0])
        original = mcp_server._Lines.next

        def next_line(self, timeout):
            state = original(self, timeout)
            if b'"late"' in state[1]:
                clock[0] += 601
            return state

        monkeypatch.setattr(mcp_server._Lines, "next", next_line)
    harness = session()
    harness.call()
    question = harness.recv() if screen == "material" else harness.to_decision()
    if why == "cancelled":
        harness.send(_cancel(7))
    elif why == "late_answer":
        harness.send({**reply(question), "late": True})
    result = harness.result()
    assert result["sent"] is False and daemon.posts == []
    (notice,) = _withdrawals(harness)
    assert set(notice) == {"jsonrpc", "method", "params"}
    assert notice["params"]["requestId"] == question["id"]
    assert set(notice["params"]) == {"requestId", "reason"} and notice["params"]["reason"]
    # 結果より先に閉じる
    assert harness.sent.index(notice) == len(harness.sent) - 2


def test_nothing_is_withdrawn_when_the_connection_is_closed(strategy, session, monkeypatch):
    FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    harness.to_decision()
    harness.eof()
    assert harness.result()["sent"] is False and _withdrawals(harness) == []


def test_an_answered_question_is_not_withdrawn(strategy, session, monkeypatch):
    FakeDaemon(strategy).install(monkeypatch)
    harness = session()
    harness.call()
    assert harness.decide("承認して配備する")["sent"] is True
    assert _withdrawals(harness) == []


@pytest.mark.parametrize("error", [BrokenPipeError, OSError, ValueError])
def test_a_withdrawal_that_cannot_be_written_keeps_the_result(
        strategy, session, monkeypatch, error):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    monkeypatch.setattr(mcp_confirm, "CONFIRM_TIMEOUT_SEC", 2.0)
    harness = session()
    write = harness.out.write

    def failing(text):
        if "notifications/cancelled" in text:
            raise error("closed")
        return write(text)

    monkeypatch.setattr(harness.out, "write", failing)
    harness.call()
    harness.to_decision()
    result = harness.result()
    assert "時間切れ" in result["message"] and result["sent"] is False and daemon.posts == []


def _break_settings(root) -> None:
    path = root / "config" / "settings.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("schema_version: [", encoding="utf-8")


def test_broken_settings_are_reported_as_an_unreachable_daemon(root, session, strategy):
    _break_settings(root)
    harness = session()
    harness.call()
    result = harness.result()
    assert (result["reason"], result["sent"]) == ("daemon_unreachable", False)
    assert str(root) not in json.dumps(result)


def test_settings_that_break_before_the_decision_send_nothing(
        root, session, strategy, monkeypatch):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    daemon.on_read = lambda count: _break_settings(root) if count == 2 else None
    harness = session()
    harness.call()
    result = harness.decide("承認して配備する")
    assert (result.get("reason"), result["sent"]) == ("daemon_unreachable", False)
    assert daemon.posts == []


def test_the_time_limit_is_counted_from_the_first_question(strategy, session, monkeypatch):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    monkeypatch.setattr(mcp_confirm, "CONFIRM_TIMEOUT_SEC", 3.0)
    harness = session()
    harness.call()
    first = harness.recv()
    time.sleep(1.8)
    started = time.monotonic()
    harness.send(reply(first))
    final = harness.to_decision()
    result = harness.result()
    assert time.monotonic() - started < 2.4
    assert "時間切れ" in result["message"] and daemon.posts == []
    harness.send(reply(final, content={"decision": "承認して配備する"}))
    harness.send({"jsonrpc": "2.0", "id": "p", "method": "ping"})
    assert harness.recv()["id"] == "p" and daemon.posts == []


def test_a_line_stopped_halfway_does_not_stop_the_time_limit(strategy, session, monkeypatch):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    monkeypatch.setattr(mcp_confirm, "CONFIRM_TIMEOUT_SEC", 2.0)
    harness = session()
    harness.call()
    final = harness.to_decision()
    line = json.dumps(reply(final, content={"decision": "承認して配備する"})).encode()
    harness.raw(line[:20])
    assert "時間切れ" in harness.result()["message"]
    harness.raw(line[20:] + b"\n" + b'{"jsonrpc": "2.0", "id": "p", "method": "ping"}\n')
    assert harness.recv()["id"] == "p" and daemon.posts == []


def test_an_answer_read_after_the_limit_is_dropped(strategy, session, monkeypatch):
    daemon = FakeDaemon(strategy).install(monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(mcp_confirm.time, "monotonic", lambda: clock[0])
    original = mcp_server._Lines.next
    late = []

    def next_line(self, timeout):
        state = original(self, timeout)
        if late and b"decision" in state[1]:
            clock[0] += 601
        return state

    monkeypatch.setattr(mcp_server._Lines, "next", next_line)
    harness = session()
    harness.call()
    final = harness.to_decision()
    late.append(True)
    harness.send(reply(final, content={"decision": "承認して配備する"}))
    assert "時間切れ" in harness.result()["message"] and daemon.posts == []


@pytest.mark.parametrize("size,code", [(mcp_server.MAX_REQUEST_BYTES + 1, None),
                                       (mcp_server.MAX_REQUEST_BYTES + 2, -32600)])
def test_the_line_limit_is_unchanged(root, size, code):
    head, tail = b'{"jsonrpc": "2.0", "id": 1, "method": "ping", "x": "', b'"}\n'
    line = head + b"y" * (size - len(head) - len(tail)) + tail
    harness = Harness(root)
    harness.raw(line)
    assert harness.recv().get("error", {}).get("code") == code
    harness.raw(b'{"jsonrpc": "2.0", "id": 2, "method": "ping"}')  # 末尾に改行の無い行
    harness.eof()
    assert harness.recv()["id"] == 2
    harness.close()


# ------------------------------------------------------------ 子 process

REPO = Path(__file__).resolve().parents[2]


class _Child:
    def __init__(self, tmp_path, root, detail, timeout=30.0):
        (tmp_path / "detail.json").write_text(json.dumps(detail), encoding="utf-8")
        self.record = tmp_path / "posts"
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "tests.ops._mcp_child", str(root),
             str(tmp_path / "detail.json"), str(self.record), str(timeout)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=REPO,
            env={**os.environ, "HOME": os.environ["HOME"]}, bufsize=0)
        self.buffer = b""

    def raw(self, data):
        self.proc.stdin.write(data)

    def send(self, *messages):
        self.raw(b"".join(json.dumps(m).encode() + b"\n" for m in messages))

    def recv(self):
        deadline = time.monotonic() + 30
        while b"\n" not in self.buffer:
            assert select.select([self.proc.stdout], [], [], deadline - time.monotonic())[0]
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            assert chunk, self.proc.stderr.read()
            self.buffer += chunk
        line, self.buffer = self.buffer.split(b"\n", 1)
        return json.loads(line)

    def ask(self):
        self.send({"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {"elicitation": {}}}},
            confirm_call())
        assert self.recv()["id"] == "init"
        while True:
            question = self.recv()
            if "decision" in question["params"]["requestedSchema"]["properties"]:
                return question
            self.send(reply(question))

    def result(self):
        message = self.recv()
        while message.get("method") == "notifications/cancelled":
            message = self.recv()
        return json.loads(message["result"]["content"][0]["text"])

    def posts(self):
        return self.record.read_text().splitlines() if self.record.exists() else []

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(10)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            stream.close()


@pytest.fixture
def child(tmp_path, root, strategy):
    started = []

    def make(**kwargs):
        started.append(_Child(tmp_path, root, strategy, **kwargs))
        return started[-1]

    yield make
    for proc in started:
        proc.close()


def test_the_command_decides_over_real_pipes(child):
    proc = child()
    line = json.dumps(reply(proc.ask(), content={"decision": "承認して配備する"})).encode()
    proc.raw(line[:10])
    time.sleep(0.2)
    proc.raw(line[10:] + b"\n")
    assert proc.result()["sent"] is True and len(proc.posts()) == 1
    proc.proc.stdin.close()
    assert proc.proc.wait(30) == 0


def test_the_command_drops_the_answer_that_came_with_a_cancellation(child):
    proc = child()
    proc.send(reply(proc.ask(), content={"decision": "承認して配備する"}), _cancel(7))
    assert proc.result()["sent"] is False and proc.posts() == []


def test_the_command_times_out_in_the_middle_of_a_line(child):
    proc = child(timeout=3.0)
    proc.ask()
    proc.raw(b'{"jsonrpc": "2.0", "id": ')
    assert "時間切れ" in proc.result()["message"] and proc.posts() == []


def test_the_command_ends_at_eof_while_waiting(child):
    proc = child()
    proc.ask()
    proc.proc.stdin.close()
    assert proc.result()["sent"] is False
    assert proc.proc.wait(30) == 0 and proc.posts() == []


def test_the_command_ends_on_sigterm_while_waiting(child):
    proc = child()
    proc.ask()
    proc.proc.send_signal(signal.SIGTERM)
    assert proc.proc.wait(30) == 0
    assert proc.proc.stdout.read() == b"" and proc.posts() == []


# ------------------------------------------------------------ 実の運用 API

@pytest.fixture
def server(ctl_api, monkeypatch):
    original = ctl_api.service.approval_detail

    def detail(*args, **kwargs):
        out = original(*args, **kwargs)
        out.setdefault("rejudge_findings", [])
        return out

    monkeypatch.setattr(ctl_api.service, "approval_detail", detail)
    keys.enroll(ctl_api.key_dir, Principal.SUPERVISOR)
    ctl_api.server._keyset = keys.load_keyset(ctl_api.key_dir)
    return ctl_api


def _allow(monkeypatch):
    monkeypatch.setitem(PRINCIPAL_SCOPES, Principal.SUPERVISOR,
                        PRINCIPAL_SCOPES[Principal.SUPERVISOR] | {Scope.DECIDE, Scope.JOBS_OWN})


@pytest.mark.parametrize("value,status", [("承認して配備する", "approved"),
                                          ("却下する", "rejected")])
def test_a_decision_reaches_the_real_server(server, monkeypatch, value, status):
    _allow(monkeypatch)
    approval_id = server.env.make_plugin_approval()
    harness = Harness(server.env.root)
    harness.initialize()
    harness.call(approval_id)
    result = harness.decide(value)
    harness.close()
    row = server.env.approval(approval_id)
    assert result["sent"] is True, result
    assert (row["status"], row["decided_by"]) == (status, "api:supervisor")


def test_the_one_who_answers_first_decides(server, monkeypatch):
    _allow(monkeypatch)
    approval_id = server.env.make_plugin_approval()
    harness = Harness(server.env.root)
    harness.initialize()
    harness.call(approval_id)
    final = harness.to_decision()
    digest = server.env.service().approval_detail(OPERATOR, approval_id)["payload_sha256"]
    other = client.ApiClient(server.env.root, Principal.APPROVER)
    other.request("POST", f"/v1/approvals/{approval_id}/approve",
                  body={"payload_sha256": digest})
    deadline = time.monotonic() + 30
    while server.env.approval(approval_id)["status"] == "pending":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    harness.send(reply(final, content={"decision": "却下する"}))
    result = harness.result()
    harness.close()
    assert result["sent"] is False and "決定済み" in result["message"]
    assert server.env.approval(approval_id)["status"] == "approved"


def test_a_daemon_without_the_permission_asks_for_an_update(server, monkeypatch):
    monkeypatch.setitem(PRINCIPAL_SCOPES, Principal.SUPERVISOR,
                        PRINCIPAL_SCOPES[Principal.SUPERVISOR] - {Scope.DECIDE})
    approval_id = server.env.make_plugin_approval()
    harness = Harness(server.env.root)
    harness.initialize()
    harness.call(approval_id)
    result = harness.decide("承認して配備する")
    harness.close()
    assert result["sent"] is False and mcp_confirm.UPDATE_NEEDED in result["message"]
    assert server.env.approval(approval_id)["status"] == "pending"


# ------------------------------------------------------------ 直近の決定

def test_health_shows_recent_decisions_and_tolerates_their_absence(tmp_path, monkeypatch):
    from .test_mcp_server import _call
    decisions = {"items": [{"id": 3, "name": "sma", "status": "approved", "route": "MCP",
                            "decided_at": "2026-12-24T01:02:03+00:00"}], "total": 4}
    data = {"/v1/supervise/health": {"recent_decisions": decisions}}
    monkeypatch.setattr(mcp_server.Reader, "get", lambda self, path, params=None: data[path])
    assert _call(tmp_path, "afx_health")["recent_decisions"] == decisions
    data["/v1/supervise/health"] = {"service": "x"}
    assert "recent_decisions" not in _call(tmp_path, "afx_health")


def test_findings_are_a_machine_record_in_the_listing_tool(tmp_path, monkeypatch, strategy):
    from .test_mcp_server import _call
    monkeypatch.setattr(mcp_server.Reader, "get", lambda self, path, params=None: strategy)
    result = _call(tmp_path, "afx_approvals", {"id": 3})
    assert result["rejudge_findings"] == []
    assert "rejudge_findings" not in result.get("untrusted_text", {})


@pytest.mark.parametrize("approval_id", [21, 24, 25])
def test_the_stored_results_of_real_reevaluations_are_readable(fx, ops_env, approval_id):
    stored = reevaluation_real_payloads()[approval_id]
    results = {key: stored[key] for key in ("in_sample", "holdout")}
    _with_comparison(fx, ops_env, pairs=["USDJPY"], **results)
    question = _question(_detail(ops_env, fx.approval_id))
    assert mcp_confirm.BAD_METRICS not in _text(question), _text(question)
    assert _offers(question), _text(question)


def test_a_holdout_value_that_is_not_a_number_removes_the_approval(fx, ops_env):
    _with_comparison(fx, ops_env)
    detail = _detail(ops_env, fx.approval_id)
    detail["holdout"]["USDJPY"]["pf"] = "high"
    question = _question(detail)
    assert not _offers(question) and mcp_confirm.BAD_METRICS in _text(question)


def test_an_overlong_line_still_being_read_counts_as_unread_input():
    read_end, write_end = os.pipe()
    with open(read_end, "rb", buffering=0) as stream, open(write_end, "wb", buffering=0) as out:
        lines = mcp_server._Lines(stream)
        for _ in range(17):
            out.write(b"x" * 4096)
            assert lines.next(0)[0] == "timeout"
        assert lines.pending
        out.write(b"\n")
        assert lines.next(0)[0] == "too_large" and not lines.pending


def test_a_result_with_trades_but_no_average_r_removes_the_approval(strategy):
    strategy["in_sample"] = {"USDJPY": {"trades": 40, "pf": 1.2, "avg_r": None,
                                        "max_drawdown": 0.1}}
    question = _question(strategy)
    assert not _offers(question) and mcp_confirm.BAD_METRICS in _text(question)


def test_a_result_without_any_loss_can_be_approved(strategy):
    strategy["in_sample"] = {"USDJPY": {"trades": 40, "pf": None, "avg_r": 0.4,
                                        "max_drawdown": 0.0}}
    assert _offers(_question(strategy))


# ------------------------------------------------------------ 再評価の比較の行

def _two_pair_reevaluation(fx, ops_env, **extra) -> dict:
    _with_comparison(fx, ops_env, **extra)
    return _detail(ops_env, fx.approval_id)


def _without_row(pair, scope):
    return lambda rows: [r for r in rows if (r["pair"], r["scope"]) != (pair, scope)]


BROKEN_ROWS = {
    "only_one": lambda rows: [r for r in rows
                              if (r["pair"], r["scope"]) == ("USDJPY", "in_sample")],
    "pair_missing": lambda rows: [r for r in rows if r["pair"] != "EURUSD"],
    "holdout_missing": _without_row("USDJPY", "holdout"),
    "holdout_missing_of_a_pair_without_holdout": _without_row("EURUSD", "holdout"),
    "in_sample_missing": _without_row("EURUSD", "in_sample"),
    "duplicated": lambda rows: rows + rows[:1],
    "replaced_by_duplicate": lambda rows: rows[:-1] + rows[:1],
    "unknown_scope": lambda rows: rows + [{**rows[0], "scope": "forward"}],
    "pair_not_text": lambda rows: rows + [{**rows[0], "pair": ["USDJPY"]}],
    "scope_not_text": lambda rows: rows + [{**rows[0], "scope": ["holdout"]}],
}


@pytest.mark.parametrize("case", BROKEN_ROWS)
def test_a_comparison_that_lacks_or_repeats_a_row_removes_the_approval(fx, ops_env, case):
    detail = _two_pair_reevaluation(fx, ops_env)
    assert _offers(_question(detail))
    detail["reevaluation"]["rows"] = BROKEN_ROWS[case](detail["reevaluation"]["rows"])
    question = _question(detail)
    assert not _offers(question) and mcp_confirm.BAD_REEVALUATION in _text(question)


@pytest.mark.parametrize("key", ["in_sample", "holdout"])
def test_the_rows_cover_every_pair_that_has_a_current_result(fx, ops_env, key):
    detail = _two_pair_reevaluation(fx, ops_env)
    detail[key]["GBPUSD"] = dict(detail["in_sample"]["USDJPY"])
    question = _question(detail)
    assert not _offers(question) and mcp_confirm.BAD_REEVALUATION in _text(question)


def _flat():
    return {**_no_trades(), "trades": 40, "pf": 1.2, "avg_r": 0.1}


@pytest.mark.parametrize("extra", [
    {"holdout": {}},
    {"pairs": ["USDJPY"], "in_sample": {"USDJPY": _flat()}, "holdout": _flat()},
    {"holdout": {"USDJPY": {**_no_trades(), "evaluable": False}}},
    {"previous": {}},
], ids=["no_holdout", "flat_holdout", "holdout_not_evaluable", "previous_unknown"])
def test_a_normal_comparison_can_be_approved(fx, ops_env, extra):
    detail = _two_pair_reevaluation(fx, ops_env, **extra)
    question = _question(detail)
    assert _offers(question), _text(question)


def test_flat_results_cannot_stand_for_two_pairs(fx, ops_env):
    detail = _two_pair_reevaluation(fx, ops_env)
    detail["in_sample"] = detail["holdout"] = _flat()
    question = _question(detail)
    assert not _offers(question) and mcp_confirm.BAD_REEVALUATION in _text(question)


def test_material_of_exactly_the_limit_can_be_approved(strategy, monkeypatch):
    """上限は材料の画面だけで数える。問いが次の画面に移っても、承認は選べる。"""
    strategy["rejudge_findings"] = [{"name": f"partner_{n}", "kind": "duplicate"}
                                    for n in range(16)]
    strategy["facts_lines"] = []
    screens = _question(strategy).screens
    count = len(screens) - (" ／ " not in screens[-1])
    monkeypatch.setattr(mcp_confirm, "MAX_MATERIAL_SCREENS", count)
    assert _offers(_question(strategy))
    monkeypatch.setattr(mcp_confirm, "MAX_MATERIAL_SCREENS", count - 1)
    assert not _offers(_question(strategy))
