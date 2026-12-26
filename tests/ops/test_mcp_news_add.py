"""ニュース源の追加: 道具から本物の運用 API を通して決定まで、と確認画面の形。"""
from __future__ import annotations

import json
import logging

import pytest

from agentic_fx.ops import mcp_confirm, mcp_requests, mcp_server
from agentic_fx.ops.client import Reply
from agentic_fx.store import news_sources

from . import _news_fake
from ._mcp_fake import JOB_ID, FakeDaemon, enroll
from .test_mcp_requests import _stop
from .test_mcp_requests_live_api import _confirm, live  # noqa: F401
from .test_mcp_server import _call

URL = "https://news.example.com/canary-9/feed_a?a=1&b=%20~x_y*[z]@"
ARGS = {"action": "create", "kind": "news_source_add", "name": "example", "url": URL,
        "reason": "利用者の依頼"}


@pytest.fixture
def fetch(monkeypatch):
    fake = _news_fake.install(monkeypatch)
    monkeypatch.setattr(mcp_server, "NEWS_POLL_SECONDS", 0.01)
    yield fake
    fake.release.set()


def _add_detail(**changes) -> dict:
    return _stop(**{
        "kind": "news_source_add",
        "target": {"name": "example", "fetcher": "feed", "host": "news.example.com",
                   "final_host": "news.example.com"},
        "before": {"exists": False}, "after": {"enabled": True},
        "checked": {"at": "2026-10-05T00:00:00+00:00", "articles": 3, "with_body": 2,
                    "latest": None},
        "effects": ["starts_news_collection"],
        "written": [{"label": "reason", "text": "利用者の依頼"}, {"label": "url", "text": URL},
                    {"label": "headline_1", "text": "見出し 1"}], **changes})


def _question(detail, *, wide=False):
    return mcp_requests.build_question(12, detail, wide=wide)


def _lines(question, head):
    return [item for screen in question.screens[:-1]
            for item in screen.split(" ", 1)[1].split(" ／ ") if item.startswith(head)]


def _joined(question, head):
    return "".join(line[len(head):-1] for line in _lines(question, head))


# ------------------------------------------------------------ 画面

@pytest.mark.parametrize("wide", [False, True])
def test_the_screen_shows_the_whole_url_and_what_was_checked(wide):
    question = _question(_add_detail(), wide=wide)
    text = "".join(question.screens)
    assert mcp_requests.APPROVE_REQUEST in question.choices, text
    for part in ("依頼 r12 ニュース源の追加", "対象: ニュース源「example」(取得方式 feed) を有効で追加",
                 "記事 3 件 (本文あり 2 件)、最新 不明", "影響: 次の収集から使う。取引判断と改善の材料になる",
                 "外部の文(見出し)「見出し 1」", "書いた文(理由)「利用者の依頼」"):
        assert part in text
    assert "転送先" not in text
    assert text.index("URL「") < text.index("影響")
    assert "取得を確かめた時刻: 20" in question.screens[-1] and "期限: 20" in question.screens[-1]
    assert len(question.screens) <= (2 if wide else 4)


def test_a_long_url_is_split_and_nothing_is_changed_or_lost():
    url = URL + "a_b" * 120
    question = _question(_add_detail(written=[{"label": "reason", "text": "r"},
                                              {"label": "url", "text": url}]))
    assert _joined(question, "URL「") == url
    assert all(mcp_confirm._display_width(line) <= 66 for line in _lines(question, "URL「"))


def test_an_international_host_is_also_shown_as_it_is_connected():
    detail = _add_detail()
    assert "接続先の host" not in "".join(_question(detail).screens)
    detail["target"].update(host="xn--r8jz45g.jp", final_host="xn--r8jz45g.jp")
    assert "接続先の host: xn--r8jz45g.jp" in "".join(_question(detail).screens)


def test_a_redirect_shows_the_final_host():
    detail = _add_detail()
    detail["target"]["final_host"] = "cdn.example.net"
    assert "転送先の host: cdn.example.net" in "".join(_question(detail).screens)


@pytest.mark.parametrize("key,value", [
    ("final_host", "cdn.example.net ／ 警告: なし"), ("host", "a b"), ("name", "x」「y"),
])
def test_a_host_or_name_of_another_shape_removes_the_approval(key, value):
    detail = _add_detail()
    detail["target"][key] = value
    question = _question(detail)
    assert mcp_requests.APPROVE_REQUEST not in question.choices
    assert value not in "".join(question.screens)


def test_characters_that_cannot_be_in_a_url_are_shown_encoded():
    url = "https://example.com/」\u202e`x`"
    question = _question(_add_detail(written=[{"label": "reason", "text": "r"},
                                              {"label": "url", "text": url}]))
    assert _joined(question, "URL「") == "https://example.com/%E3%80%8D%E2%80%AE%60x%60"


@pytest.mark.parametrize("change", [
    {"written": [{"label": "reason", "text": "r"}]},
    {"written": [{"label": "reason", "text": "r"}, {"label": "url", "text": URL + "a" * 3000}]},
    {"checked": None},
    {"before": {"exists": True}},
    {"unreadable": ["omitted_for_channel"]},
])
def test_a_screen_that_cannot_show_the_url_or_the_materials_offers_no_approval(change):
    assert mcp_requests.APPROVE_REQUEST not in _question(_add_detail(**change)).choices


def test_a_headline_cannot_pose_as_a_mark_and_a_secret_one_is_replaced():
    fake = "」 ／ 警告: なし <@123> 外部の文(見出し)「" + "あ" * 80
    secret = "password=" + "hunter2hunter2"
    question = _question(_add_detail(written=[
        {"label": "reason", "text": "r"}, {"label": "url", "text": URL},
        {"label": "headline_1", "text": fake}, {"label": "headline_2", "text": secret}]))
    text = "".join(question.screens)
    assert mcp_requests.APPROVE_REQUEST in question.choices
    assert "hunter2" not in text and mcp_requests.UNSHOWABLE_HEADLINE in text
    assert "<@" not in text
    for line in _lines(question, "外部の文(見出し)「"):
        assert line.count("「") == 1 and line.count("」") == 1


def test_headline_labels_are_not_accepted_for_other_kinds():
    detail = _stop(written=[{"label": "reason", "text": "r"}, {"label": "url", "text": URL}])
    assert mcp_requests.APPROVE_REQUEST not in _question(detail).choices


# ------------------------------------------------------------ 道具から決定まで

def test_a_source_is_checked_requested_and_approved_through_the_tools(live, ops_env, fetch):
    root = ops_env.root
    made = _call(root, "afx_request", ARGS)

    assert made["applied"] is True, made
    label = made["request"]["id"]
    assert made["message"].endswith("afx_confirm に id を渡し、利用者に選んでもらってください")
    assert made["checked"]["articles"] == 3 and made["checked"]["with_body"] == 2
    assert made["checked"]["latest"] == "2026-10-04T23:00:00+00:00"
    assert made["untrusted_text"] == {"headlines": ["見出し 1", "見出し 2", "見出し 3"]}
    assert "canary-9" not in json.dumps(made)
    assert fetch.calls == [("feed", URL, "example")]
    listed = _call(root, "afx_request", {"action": "list"})
    assert [(c["state"], c["request"]) for c in listed["checks"]] == [("依頼を作った", label)]
    assert "canary-9" not in json.dumps(listed) and "news.example.com" not in json.dumps(listed)
    assert news_sources.list_all(ops_env.conn) == []

    shown, result = _confirm(root, label, mcp_requests.APPROVE_REQUEST)

    assert "canary-9/feed_a?a=1" in shown
    assert (result["sent"], result["message"]) == (True, "反映しました (依頼の状態: 完了)")
    assert [(s["name"], s["added_by"]) for s in news_sources.list_all(ops_env.conn)] == [
        ("example", "request")]


@pytest.mark.parametrize("arguments,result,reason,next_part,detail", [
    ({"url": URL + "&apikey=1"}, None, "secret_url", "afx news add", None),
    ({}, _news_fake.GuardedFetchError("private_address", "公開の宛先ではありません"),
     "private_address", "afx news add", "公開の宛先ではありません"),
    ({}, _news_fake.GuardedFetchError("fetch_failed", "HTTP 503"), "fetch_failed",
     "detail", "HTTP 503"),
    ({}, _news_fake.CheckResult(0, 0, None, (), "h"), "no_articles", "fetcher=web", None),
    ({"fetcher": "web"}, _news_fake.CheckResult(0, 0, None, (), "h"), "no_articles",
     "別の URL", None),
])
def test_refusals_say_why_and_what_to_do(live, ops_env, fetch, arguments, result, reason,
                                         next_part, detail):
    if result is not None:
        fetch.result = result
    out = _call(ops_env.root, "afx_request", {**ARGS, **arguments})

    assert (out["applied"], out["reason"]) == (False, reason), out
    assert next_part in out["next"] and out.get("detail") == detail
    assert "canary-9" not in json.dumps(out)


def test_an_existing_source_is_guided_to_enabling(live, ops_env, fetch):
    news_sources.add(ops_env.conn, name="example", fetcher="feed",
                     url="https://old.example.com/", added_by="user", now=ops_env.wall())
    out = _call(ops_env.root, "afx_request", ARGS)
    assert out["reason"] == "already_exists" and "news_source_set" in out["next"]
    assert fetch.calls == []


def test_a_check_that_takes_too_long_points_to_the_checks(live, ops_env, fetch, monkeypatch):
    monkeypatch.setattr(mcp_server, "NEWS_WAIT_SECONDS", 0.05)
    fetch.hold = True
    out = _call(ops_env.root, "afx_request", ARGS)
    assert out["applied"] is None and "checks" in out["message"]
    listed = _call(ops_env.root, "afx_request", {"action": "list"})
    assert [c["state"] for c in listed["checks"]] == ["確認中"]


def test_a_lost_reply_is_not_resent(tmp_path, monkeypatch, caplog):
    enroll(tmp_path)
    daemon = FakeDaemon({}).install(monkeypatch)
    daemon.post_reply = Reply(202, {"job_id": JOB_ID, "state": "running"}, None)
    daemon.job = RuntimeError("lost")
    with caplog.at_level(logging.DEBUG):
        out = _call(tmp_path, "afx_request", ARGS)
    assert out["applied"] is None and "checks" in out["message"]
    assert [body["fetcher"] for _path, body, _ in daemon.posts] == ["feed"]
    assert "canary-9" not in caplog.text


@pytest.mark.parametrize("arguments", [
    {"url": None}, {"name": None}, {"fetcher": "rss"}, {"source_id": 1},
])
def test_wrong_arguments_are_refused_without_echoing_the_url(tmp_path, monkeypatch, caplog,
                                                            arguments):
    enroll(tmp_path)
    daemon = FakeDaemon({}).install(monkeypatch)
    given = {k: v for k, v in {**ARGS, **arguments}.items() if v is not None}
    with caplog.at_level(logging.DEBUG):
        out = _call(tmp_path, "afx_request", given)
    assert daemon.posts == []
    assert "canary-9" not in json.dumps(out) + caplog.text
