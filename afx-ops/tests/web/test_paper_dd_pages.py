"""paper の DD 記録専用の表示 (Status・Performance・図の印)。旧 daemon の応答では従来の表示に戻る。"""
from __future__ import annotations

import copy
import re

import pytest

from afx_ops.web import marks, perf_pages, render, svg
from tests.web.test_performance_page import current, mark, page, payload

KS_LIVE = {"latched": False, "generation": 0, "latched_at": None, "reconcile_required": False}
KS_RECORD = {**KS_LIVE, "record_only": True}
BLOCK = {"record_only": True,
         "account_record": {"state": "ok", "since": None, "failures": 0, "last_reason": None},
         "trips": {"count": 2, "rate_sum": 20.0, "last_id": 5,
                   "tripped_at": "2026-11-18T01:00:00+00:00", "last_rate": 10.0},
         "manual_rebases": {"count": 1, "rate_sum": 10.0},
         "cumulative": {"rate_sum": 30.0, "limit_pct": 30.0, "warning": False}}


def status_html(**over):
    data = {"kill_switch": KS_RECORD, "equity": 1.0, "balance": 1.0, "paper_dd": BLOCK}
    data.update(over)
    return render.render_status(data).decode()


def text(html: str) -> str:
    return re.sub(r"<[^>]*>", " ", html)


# --- 分類 ------------------------------------------------------------------------------------

def test_record_only_is_a_normal_kill_switch_state_and_live_keeps_the_old_word():
    assert marks.classify_kill_switch(KS_RECORD) == ("ok", "記録のみ")
    assert marks.classify_kill_switch(KS_LIVE) == ("ok", "解除")
    # 記録のみでは、残ったラッチ・解除途中の印を停止として出さない (診断は別に出す)
    assert marks.classify_kill_switch({**KS_RECORD, "latched": True}) == ("ok", "記録のみ")
    assert marks.classify_kill_switch({**KS_RECORD, "reconcile_required": True}) == (
        "ok", "記録のみ")
    assert marks.classify_kill_switch({**KS_RECORD, "latched": None})[0] == "unknown"
    assert marks.classify_kill_switch({**KS_LIVE, "latched": True}) == ("danger", "作動中")
    assert marks.classify_kill_switch({**KS_RECORD, "record_only": "yes"}) == ("ok", "解除")


@pytest.mark.parametrize("state, expected", [
    ("ok", ("ok", "正常")), ("unverified", ("warn", "確認待ち")), ("failed", ("danger", "故障")),
    ("?", ("unknown", "不明")), (None, ("unknown", "不明"))])
def test_the_account_record_states(state, expected):
    assert marks.classify_account_record({"account_record": {"state": state}}) == expected
    assert marks.classify_account_record(None) == ("unknown", "不明")


def test_the_cumulative_cut_verdict_is_a_warning_only_when_flagged_and_unknown_when_unreadable():
    ok = {"cumulative": {"warning": False}}
    assert marks.classify_cut_warning(ok)[0] == "ok"
    assert marks.classify_cut_warning({"cumulative": {"warning": True}})[0] == "warn"
    assert marks.classify_cut_warning({"cumulative": {"warning": 1}})[0] == "unknown"
    assert marks.classify_cut_warning({"cuts_unavailable": True, **ok})[0] == "unknown"
    assert marks.classify_cut_warning(None)[0] == "unknown"


# --- Status ----------------------------------------------------------------------------------

def test_status_shows_the_record_only_cards_and_the_new_fields():
    html = status_html()
    body = text(html)
    assert "記録のみ" in body and "口座記録 (DD 記録を含む)" in body and "正常" in body
    assert "累積 cut" in body and "警告なし" in body
    for key in ("paper_dd", "record_only", "trip_count", "last_trip_id", "manual_rebase_count",
                "rate_sum", "limit_pct"):
        assert f"<dt>{key}</dt>" in html or f"<dt>{key}" in html, key


def test_status_marks_a_failed_account_record_and_a_cumulative_warning():
    block = copy.deepcopy(BLOCK)
    block["account_record"] = {"state": "failed", "since": "2026-11-18T01:00:00+00:00",
                               "failures": 3, "last_reason": None}
    block["cumulative"]["warning"] = True
    html = status_html(paper_dd=block)
    assert 'st danger">✕ 故障' in html and 'st warn">△ 警告 (閾値の3倍を超過)' in html


def test_an_old_daemon_without_the_new_fields_keeps_the_old_verdict():
    html = render.render_status({"kill_switch": KS_LIVE, "equity": 1.0, "balance": 1.0}).decode()
    assert "paper_dd" not in html and "口座記録" not in html
    assert "解除" in text(html) or "kill switch" in text(html)


def test_an_unknown_new_field_is_still_dropped_by_the_allowlist():
    html = status_html(unexpected_field={"x": 1})
    assert "unexpected_field" not in html


def test_unreadable_cuts_show_unknown_not_normal():
    block = {"record_only": True, "account_record": BLOCK["account_record"],
             "cuts_unavailable": True}
    html = status_html(paper_dd=block)
    assert "累積 cut" in text(html) and 'st">? 不明' in html


# --- Performance: 今の状態 -----------------------------------------------------------------

def record_current(**over):
    base = {"kill_switch": KS_RECORD, "record_only": True,
            "account_record": BLOCK["account_record"], "dd_pct": 30.0}
    base.update(over)
    return current(**base)


def test_performance_uses_the_next_trip_words_and_a_record_only_kill_switch_card():
    body = text(page(payload(current=record_current())))
    assert "次の作動の水準" in body and "次の作動まで" in body and "記録のみ" in body
    assert "止めていない" in body  # DD 30% でも、止める理由なし
    assert "余裕" not in body.split("今の状態", 1)[1].split("数字で読む")[0].replace(
        "余裕が", "")


def test_performance_for_live_keeps_the_old_labels():
    body = text(page(payload()))
    assert "作動の水準" in body and "余裕" in body and "次の作動" not in body


def test_none_is_not_claimed_when_the_account_record_is_not_ok():
    cur = record_current(account_record={"state": "failed"})
    body = text(page(payload(current=cur)))
    assert "止めていない" not in body


def test_an_account_record_hold_is_shown_as_a_stop():
    cur = record_current(account_record={"state": "failed"}, fill_hold="account_record")
    body = text(page(payload(current=cur)))
    assert "口座記録の故障 (DD 記録を含む) で停止" in body


def test_none_is_not_claimed_for_a_record_only_response_that_contradicts_itself():
    cur = record_current(snapshot_freshness="stale")
    assert "止めていない" not in text(page(payload(current=cur)))


# --- Performance: 最大 DD・累積・印 ------------------------------------------------------------

def test_the_two_maximum_drawdowns_carry_different_labels():
    stats = dict(payload()["stats"], equity_dd_max=35.0,
                 equity_dd_max_at="2026-11-12T00:00:00+00:00")
    body = text(page(payload(stats=stats)))
    assert "最大 DD (equity の実高値から): 35.0%" in body
    assert "最大 DD (記録上の HWM 基準" in body and "12.3%" in body


def test_an_old_daemon_keeps_the_single_maximum_drawdown_label():
    body = text(page(payload()))
    assert "最大 DD: 12.3%" in body


def test_the_cuts_section_lists_each_ledger_and_not_the_replay_latch_count():
    data = payload(cuts={"trips": BLOCK["trips"], "manual_rebases": BLOCK["manual_rebases"],
                         "cumulative": {**BLOCK["cumulative"], "warning": True}})
    body = text(page(data))
    assert "HWM の cut の累積" in body and "paper の作動 (自動、記録のみ)" in body
    assert "手動の HWM 付け直し" in body and "警告 (閾値の3倍を超過)" in body
    assert "kill_switch_latches" in body  # 比較しない旨の注記だけ
    assert "HWM の cut の累積" not in text(page(payload()))


def test_a_paper_dd_mark_has_a_word_a_symbol_and_a_known_time_source():
    data = payload(marks=[mark("paper_dd", time_source="trip_ledger", generation=None)])
    body = text(page(data))
    assert "◆ 作動 (記録のみ)" in body and "作動の台帳" in body
    assert "不明" not in body.split("印")[-1].split("注記")[0] or "? 不明" not in body


def test_the_paper_dd_mark_is_drawn_in_the_figure_with_its_own_class_and_legend():
    assert svg.MARK_STYLE["paper_dd"] == ("◆", "作動 (記録のみ)", "rb")
    assert perf_pages.MARK_KINDS["paper_dd"] == ("◆", "作動 (記録のみ)")
    assert ".rb{" in render.STYLE and "text.rb{" in render.STYLE
    for kind in svg.MARK_STYLE:
        assert kind in perf_pages.MARK_KINDS
    markers = [{"kind": "paper_dd", "plot_at": "2026-11-18T01:02:03+00:00"}]
    found = svg._marks(markers, "UTC")
    assert [m.kind for m in found] == ["paper_dd"]
    assert "◆ 作動 (記録のみ)" in svg._legend([], ["paper_dd"])


# --- 残ったラッチ・直近作動の率・確認待ちの語 ---------------------------------------------

def test_a_leftover_latch_under_record_only_is_a_diagnostic_card_not_a_stop():
    ks = {**KS_RECORD, "latched": True, "generation": 3, "reconcile_required": True}
    html = status_html(kill_switch=ks)
    body = text(html)
    assert "kill switch の診断" in body and "旧ラッチの残り" in body and "取引には効いていません" in body
    assert "作動中" not in body and "解除の途中 (再起動で確定)" not in body
    assert "kill switch の診断" not in status_html()


def test_the_latest_trip_rate_reaches_the_status_page():
    block = copy.deepcopy(BLOCK)
    block["trips"]["last_rate"] = 12.5
    html = status_html(paper_dd=block)
    assert "<dt>last_trip_rate" in html and "12.5" in text(html)


def test_a_startup_wait_is_not_shown_as_a_fault():
    unverified = record_current(account_record={"state": "unverified"},
                                fill_hold="account_unverified")
    body = text(page(payload(current=unverified)))
    assert "起動後の口座確認待ちで停止" in body
    assert "口座記録の故障 (DD 記録を含む)" not in body
    failed = record_current(account_record={"state": "failed"}, fill_hold="account_record")
    assert "口座記録の故障 (DD 記録を含む) で停止" in text(page(payload(current=failed)))
    assert marks.classify_word(marks.FILL_HOLD, "account_unverified")[0] == "warn"


def test_the_cut_warning_words_differ_for_an_untrusted_ledger_and_a_threshold_excess():
    over = {"cumulative": {"warning": True, "invalid_rows": 0}}
    bad = {"cumulative": {"warning": True, "invalid_rows": 2}}
    assert marks.classify_cut_warning(over) == ("warn", "警告 (閾値の3倍を超過)")
    verdict = marks.classify_cut_warning(bad)
    assert verdict[0] == "warn" and "信用できない" in verdict[1] and "3倍" not in verdict[1]
    block = copy.deepcopy(BLOCK)
    block["cumulative"].update(warning=True, invalid_rows=2)
    html = status_html(paper_dd=block)
    assert "集計を信用できない" in html and "閾値の3倍を超過" not in html
    assert "<dt>invalid_rows" in html


def test_status_shows_the_failure_cause_of_the_account_record():
    block = copy.deepcopy(BLOCK)
    block["account_record"] = {"state": "failed", "since": "2026-11-18T01:00:00+00:00",
                               "failures": 0, "last_reason": "transaction_residual",
                               "cause": "residual"}
    html = status_html(paper_dd=block)
    assert "<dt>cause</dt>" in html
    assert "残ったことがある" in html and "止まっていた可能性" in html and "残っている" not in html
