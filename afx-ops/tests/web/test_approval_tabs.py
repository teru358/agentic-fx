"""承認詳細のタブ: 節の振り分け、query の検査、再読込、決める場所の案内。"""
from __future__ import annotations

import collections
import re

import pytest

from afx_ops.api_client import Reply
from afx_ops.web import render, tabs
from afx_ops.web.request import Request, handle_request
from tests.gate.test_reevaluation_display import VIEW as REEVAL_VIEW
from tests.web.test_approval_change import (
    Client, DETAIL, file_entry, make_change, make_change_data,
)

TABS = tabs.tab_names(tabs.APPROVAL_DETAIL)
REFRESH = '<meta http-equiv="refresh"'
DIGEST = "d" * 64
LONG = {"id": 7, "kind": "plugin", "status": "pending", "payload_sha256": DIGEST}


def get(client, tab=None, method="GET", query=None):
    query = dict(query or {})
    if tab is not None:
        query["tab"] = tab
    return handle_request(Request(method, "/approvals/7", query), client)


def text_of(client, tab=None) -> str:
    response = get(client, tab)
    assert response.status == 200
    return response.body.decode()


def h2s(page: str) -> list[str]:
    return re.findall(r"<h2>(.*?)</h2>", page)


def h3s(page: str) -> list[str]:
    return re.findall(r"<h3>(.*?)</h3>", page)


def full_detail(**over):
    detail = dict(DETAIL, change=make_change(), gate_lines=["警告: 類似あり"],
                  candidate_origin="reevaluation", reevaluation=REEVAL_VIEW, deploy_phase=None,
                  base_check={"state": "mismatch", "base": "a" * 12, "live": "b" * 12},
                  reason="history_check_unavailable",
                  baseline={"base_content_hash": "b" * 64, "comparison": {
                      "mode": "enforce", "verdict": "improved", "reason": "x",
                      "stages": {"holdout": {"USDJPY": {"candidate": {"pf": 1.3},
                                                        "deployed": {"pf": 1.1},
                                                        "verdict": "improved"}}}}})
    detail.update(over)
    return detail


# ---------------------------------------------------------------- 節の振り分け

def _sections_by_tab(client):
    return {tab: h2s(text_of(client, tab)) for tab in TABS}


def test_the_tab_table_lists_the_four_approval_tabs_with_the_default_first():
    assert TABS == ("overview", "result", "change", "claims")
    assert tabs.default_tab(tabs.APPROVAL_DETAIL) == "overview"
    assert [item.label for item in tabs.TABS[tabs.APPROVAL_DETAIL]] == ["概要", "成績", "変更", "申告"]


def test_every_section_goes_to_exactly_one_tab_in_the_order_of_the_table():
    client = Client(detail=full_detail(), change_data=make_change_data())
    found = _sections_by_tab(client)
    reevaluation = next(h for h in found["overview"] if h.startswith("再評価"))
    assert found == {
        "overview": ["概要", "候補の警告", reevaluation, "土台", "履歴証跡"],
        "result": ["成績", "配備中の版 (同条件で再評価)"],
        "change": ["params の差分", "変更 diff"],
        "claims": ["申告 (agent の申告・未検証)"],
    }
    counts = collections.Counter(h for heads in found.values() for h in heads)
    assert set(counts.values()) == {1}


def test_an_approval_without_a_change_puts_its_sections_in_the_same_tabs_and_says_none():
    client = Client(detail=full_detail(change=None))
    found = _sections_by_tab(client)
    assert found["overview"][:2] == ["概要", "変更内容"]
    assert "候補の警告" in found["overview"] and "土台" in found["overview"]
    assert found["result"] == ["配備中の版 (同条件で再評価)"]
    assert found["change"] == [] and found["claims"] == []
    for tab in ("change", "claims"):
        assert "<p>なし</p>" in text_of(client, tab)
    assert "変更内容を取得できません" in text_of(client, "overview")


def test_a_result_tab_without_a_baseline_comparison_says_none_but_still_has_its_table_of_metrics():
    client = Client(detail=dict(DETAIL, change=None))
    assert "<p>なし</p>" in text_of(client, "result")


def test_the_overview_dl_is_split_in_three_groups_and_keeps_the_dt_wording():
    detail = dict(DETAIL, change=make_change(), decided_by="alice",
                  decided_at="2026-10-19T02:00:00+00:00", asserted_actor="a", parent_facts={"n": 1})
    page = text_of(Client(detail=detail, change_data=make_change_data(change=make_change())))
    assert h3s(page) == ["承認", "対象", "内部値"]
    keys = re.findall(r"<dt>(.*?)</dt>", page)
    assert keys == ["id", "kind", "status", "decided_by", "decided_at",
                    "plugin", "kind", "分類", "候補", "比較対象", "計算時刻",
                    "payload_sha256", "parent_facts", "n", "asserted_actor"]


def test_an_approval_without_a_change_has_two_groups_with_the_metrics_at_the_end_of_the_internal_values():
    detail = dict(DETAIL, change=None, decided_by="alice", parent_facts={"n": 1},
                  in_sample={"trades": 40}, holdout={"trades": 20})
    page = text_of(Client(detail=detail))
    assert h3s(page) == ["承認", "内部値"]
    assert re.findall(r"<dt>(.*?)</dt>", page) == [
        "id", "kind", "status", "decided_by", "payload_sha256", "parent_facts", "n", "in_sample", "trades",
        "holdout", "trades"]
    assert "<h2>変更内容</h2>" in page


def test_the_group_table_has_the_same_keys_as_the_allowlists():
    keys = [key for _title, group in render.APPROVAL_GROUPS for key in group]
    assert len(keys) == len(set(keys))
    assert set(keys) == render.DETAIL_FIELDS
    assert set(keys) - {"in_sample", "holdout"} == render.OVERVIEW_FIELDS
    assert keys[-2:] == ["in_sample", "holdout"]


def test_the_virtual_page_sections_match_the_tab_table():
    built = render.compose_approval_page(dict(DETAIL), make_change(), make_change_data())
    assert set(built.sections) == set(TABS)


def test_a_group_with_no_value_prints_no_heading():
    detail = {"id": 7, "payload_sha256": DIGEST}
    page = text_of(Client(detail=dict(detail, change=make_change())))
    assert "承認" in h3s(page) and "内部値" in h3s(page)
    empty = render._approval_groups({}, "UTC")
    assert empty == ""


# ---------------------------------------------------------------- 帯

def test_the_bar_marks_the_current_tab_and_links_use_the_fixed_table():
    client = Client(change_data=make_change_data())
    for tab in TABS:
        page = text_of(client, tab)
        bar = re.search(r'<nav class="tabs">(.*?)</nav>', page).group(1)
        assert re.findall(r'<a href="([^"]*)"( aria-current="page")?>([^<]*)', bar) == [
            (f"/approvals/7?tab={name}", ' aria-current="page"' if name == tab else "", label)
            for name, label in zip(TABS, ("概要", "成績", "変更", "申告"))]
        assert '<a href="/plugins" aria-current="page">Plugins</a>' in page


# ---------------------------------------------------------------- query

@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("query", [
    {"tab": "deps"}, {"tab": ""}, {"tab": "OVERVIEW"}, {"tab": "overview", "x": "1"},
    {"x": "1"}, {"limit": "5"}, {"sort": "name"}, {"category": "NEWS"}])
def test_a_value_or_key_outside_the_table_is_400_and_the_daemon_is_not_called(method, query):
    client = Client(change_data=make_change_data())
    response = handle_request(Request(method, "/approvals/7", query), client)
    assert response.status == 400 and client.calls == []
    assert b"deps" not in response.body and b"OVERVIEW" not in response.body


def test_a_missing_tab_and_the_default_tab_return_the_same_body():
    client = Client(change_data=make_change_data())
    assert get(client).body == get(client, "overview").body


@pytest.mark.parametrize("tab", TABS)
def test_head_returns_the_same_status_and_length_with_an_empty_body(tab):
    client = Client(change_data=make_change_data())
    full, head = get(client, tab), get(client, tab, "HEAD")
    assert head.status == full.status == 200 and head.body == b""
    assert head.headers["Content-Length"] == str(len(full.body))


@pytest.mark.parametrize("tab", TABS)
def test_every_tab_reads_the_detail_and_the_change_once_each(tab):
    client = Client(change_data=make_change_data())
    get(client, tab)
    assert client.calls == [("approval", 7), ("change", 7)]


# ---------------------------------------------------------------- 再読込 (読む画面)

@pytest.mark.parametrize("tab,refresh", [("overview", True), ("result", True),
                                         ("change", False), ("claims", False)])
def test_the_refresh_of_a_read_only_page_follows_the_table(tab, refresh):
    assert (REFRESH in text_of(Client(change_data=make_change_data()), tab)) is refresh


@pytest.mark.parametrize("tab", ["change", "claims"])
def test_the_change_and_claims_tabs_have_no_refresh_even_when_clipped_or_without_a_change(tab):
    assert REFRESH not in text_of(Client(detail=dict(DETAIL, change=None)), tab)


# ---------------------------------------------------------------- 決める場所の案内

def test_a_pending_plugin_says_where_to_decide_on_the_overview_only():
    client = Client(detail=dict(LONG, change=make_change()), change_data=make_change_data())
    for tab in TABS:
        page = text_of(client, tab)
        assert (render.DECIDE_WHERE_TEXT in page) is (tab == "overview"), tab
        assert "<form" not in page and "<button" not in page and "<h2>決定</h2>" not in page, tab


def test_the_guidance_is_also_shown_for_an_approval_without_a_change():
    assert render.DECIDE_WHERE_TEXT == "決めるのは Discord か、ハーネスの確認画面か、端末"
    assert render.DECIDE_WHERE_TEXT in text_of(Client(detail=dict(LONG), change_data=None))


@pytest.mark.parametrize("detail", [dict(LONG, status="approved"), dict(LONG, status="rejected"),
                                    dict(LONG, kind="disable")],
                         ids=["approved", "rejected", "not-plugin"])
def test_nothing_to_decide_shows_no_guidance(detail):
    assert render.DECIDE_WHERE_TEXT not in text_of(Client(detail=detail))


# ---------------------------------------------------------------- 状態の印とカード

def _overview_cards(page: str) -> str:
    return re.search(r'<section><h2>概要</h2>(<div class="kpi">.*?</div></div>)', page, re.S).group(1)


@pytest.mark.parametrize(("status", "text"), [
    ("approved", "○ 承認済み"), ("pending", "△ 承認待ち"), ("rejected", "– 却下"),
    ("expired", "– 期限切れ"), ("invalidated", "– 無効化")])
def test_the_overview_leads_with_the_status_card(status, text):
    detail = full_detail(status=status)
    row = _overview_cards(text_of(Client(detail=detail, change_data=make_change_data(
        change=make_change()))))
    assert "<strong>status</strong>" in row and text in row
    assert "<strong>plugin</strong>" in row and "<strong>分類</strong>" in row


@pytest.mark.parametrize("bad", ["paused", None, 1, [], True, "PENDING"])
def test_an_unrecognised_approval_status_is_an_unknown_mark(bad):
    row = _overview_cards(text_of(Client(detail=full_detail(status=bad))))
    assert '<span class="st">? 不明</span>' in row and "○" not in row


def test_no_performance_verdict_card_is_shown_on_the_overview():
    page = text_of(Client(detail=full_detail(), change_data=make_change_data(change=make_change())))
    assert "成績" not in _overview_cards(page) and "verdict" not in _overview_cards(page)
    assert _overview_cards(page).count("<div><strong>") <= 3


def test_the_other_tabs_have_no_cards():
    for tab in ("change", "claims", "result"):
        assert 'class="kpi"' not in text_of(Client(detail=full_detail()), tab)


def test_a_clipped_virtual_page_clips_every_tab_and_keeps_the_refresh_of_the_table(monkeypatch):
    monkeypatch.setattr(render, "OTHER_BUDGET_BYTES", 10 ** 6)
    monkeypatch.setattr(render, "DIFF_BUDGET_BYTES", 10 ** 6)
    monkeypatch.setattr(render, "FILE_QUOTA_BYTES", 10 ** 6)
    data = make_change_data(files=[file_entry("plugin.py", ["+" + "a" * 70] * 1000)])
    assert render.compose_approval_page(dict(DETAIL), data["change"], data).clipped
    client = Client(change_data=data)
    for tab in TABS:
        page = text_of(client, tab)
        assert "Output clipped" in page and "<h3>plugin.py</h3>" not in page, tab
        assert (REFRESH in page) is (tab in ("overview", "result")), tab


def test_the_omission_note_comes_before_the_remaining_cautions(monkeypatch):
    big = "<section><h2>大</h2>" + "g" * 20000 + "</section>"
    small = "<section><h2>残った注意</h2><p>x</p></section>"
    monkeypatch.setattr(render, "_EXTRA_BUILDERS", (("overview", lambda data: big),
                                                    ("overview", lambda data: small)))
    page = text_of(Client(change_data=make_change_data()), "overview")
    assert "g" * 100 not in page
    assert page.index(render.EXTRA_OMITTED_SECTION) < page.index("残った注意")


@pytest.mark.parametrize("detail", [dict(LONG, status="approved"), dict(LONG, kind="disable"),
                                    {"id": 7, "kind": "plugin", "status": "pending"}])
def test_other_approval_pages_keep_the_refresh(detail):
    assert REFRESH in text_of(Client(detail=detail, change_data=make_change_data()), "overview")


@pytest.mark.parametrize("findings", [[], None, [{"name": "other_plugin", "kind": "duplicate"},
                                                {"name": None, "kind": "unjudged"}]])
def test_a_detail_with_rejudge_findings_is_still_served_on_every_tab(findings):
    # daemon が詳細に足す欄を、画面は知らなくても壊れない
    client = Client(detail=full_detail(rejudge_findings=findings), change_data=make_change_data())
    for tab in TABS:
        assert "rejudge_findings" not in text_of(client, tab)
