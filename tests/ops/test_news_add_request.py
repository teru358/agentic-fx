"""ニュース源の追加の依頼: 非同期の受付・取得の確認・件数・材料の伏せ方・決定。"""
from __future__ import annotations

import json
import logging
import threading

import pytest

from agentic_fx.ops import change_requests
from agentic_fx.ops.contracts import ErrorCode, OpsError, Principal
from agentic_fx.store import news_sources
from agentic_fx.store import supervise_requests as store

from . import _news_fake
from .conftest import wait_job
from .test_change_requests import BOT, SUP, _Env, env  # noqa: F401

CANARY = "canary-path-7731"
URL = f"HTTPS://News.Example.com:443/{CANARY}/feed_a?hl=ja&x=%20"
NORMALIZED = f"https://news.example.com/{CANARY}/feed_a?hl=ja&x=%20"


@pytest.fixture
def fetch(monkeypatch):
    fake = _news_fake.install(monkeypatch)
    yield fake
    fake.release.set()


def _body(url=URL, name="example", fetcher="feed", reason="利用者の依頼"):
    return {"kind": "news_source_add", "name": name, "url": url, "fetcher": fetcher,
            "reason": reason}


def _ask(env, **changes):
    return env.create(_body(**changes))


def _done(env, reply):
    assert "job_id" in reply, reply
    job = wait_job(env.service, reply["job_id"])
    assert job["state"] == "done", job
    return job["result"]


def _make(env, **changes):
    result = _done(env, _ask(env, **changes))
    assert result["created"] is True, result
    return result["request_id"]


def _tasks(env):
    return [dict(row) for row in env.conn.execute(
        "SELECT * FROM supervise_tasks WHERE bucket='news_check' ORDER BY id")]


def _checks(env):
    return env.service.request_list(SUP)["checks"]


def _sources(env):
    return news_sources.list_all(env.conn)


# ------------------------------------------------------------ 受付と確認

def test_a_checked_source_becomes_a_waiting_request_and_is_not_registered(env, fetch):
    request_id = _make(env)

    assert fetch.calls == [("feed", NORMALIZED, "example")]
    row = env.row(request_id)
    assert (row["state"], row["kind"], row["body"]) == ("waiting", "news_source_add", NORMALIZED)
    view = env.view(request_id)
    assert view["target"] == {"name": "example", "fetcher": "feed", "host": "news.example.com",
                              "final_host": "news.example.com"}
    assert (view["before"], view["after"]) == ({"exists": False}, {"enabled": True})
    assert view["checked"] == {"at": env.wall().isoformat(), "articles": 3, "with_body": 2,
                               "latest": "2026-10-04T23:00:00+00:00"}
    assert view["effects"] == ["starts_news_collection"] and view["warnings"] == []
    assert [(w["label"], w["text"]) for w in view["written"]] == [
        ("reason", "利用者の依頼"), ("url", NORMALIZED), ("headline_1", "見出し 1"),
        ("headline_2", "見出し 2"), ("headline_3", "見出し 3")]
    assert view["choices"] == ["approve", "reject"] and view["unreadable"] == []
    assert env.event_states(request_id) == ["waiting"]
    assert [(t["outcome"], t["request_id"]) for t in _tasks(env)] == [("created", request_id)]
    assert [(c["state"], c["request_id"]) for c in _checks(env)] == [("created", request_id)]
    assert _sources(env) == []


def test_the_fetch_holds_neither_the_lane_nor_the_database(env, fetch):
    fetch.hold = True
    reply = _ask(env)
    assert fetch.entered.wait(10)

    assert [c["state"] for c in _checks(env)] == ["checking"]
    env.service.add_backlog(Principal.APPROVER, env.key(), "別の足を試す")
    assert env.service.supervise_task(
        SUP, env.key(), {"action": "backlog_add", "text": "もう 1 件"})["applied"] is True
    fetch.release.set()
    assert _done(env, reply)["created"] is True


def test_only_one_check_runs_and_the_same_key_neither_fetches_nor_counts_twice(env, fetch):
    fetch.hold = True
    first = env.service.request_create(SUP, "same", _body())
    again = env.service.request_create(SUP, "same", _body())
    assert again["job_id"] == first["job_id"]
    other = _ask(env, url="https://other.example.com/f", name="other")
    assert (other["created"], other["reason"]) == (False, "busy")
    fetch.release.set()
    assert _done(env, first)["created"] is True

    later = env.service.request_create(SUP, "same", _body())
    assert later["job_id"] == first["job_id"] and later["result_code"] == "ok"
    assert len(fetch.calls) == 1 and len(_tasks(env)) == 1
    accepted = env.conn.execute(
        "SELECT job_id FROM ops_requests WHERE idempotency_key='same'").fetchone()
    assert accepted["job_id"] == first["job_id"]


@pytest.mark.parametrize("result,word,detail", [
    (_news_fake.GuardedFetchError("private_address", "公開の宛先ではありません"),
     "private_address", "公開の宛先ではありません"),
    (_news_fake.GuardedFetchError("fetch_failed", "HTTP 404"), "fetch_failed", "HTTP 404"),
    (_news_fake.GuardedFetchError("odd", f"boom {URL}"), "fetch_failed", "取得できません"),
    (RuntimeError(f"cannot open {URL}"), "fetch_failed", "取得できません"),
    (_news_fake.CheckResult(0, 0, None, (), "news.example.com"), "no_articles", None),
])
def test_a_check_that_fails_creates_nothing_and_replays_the_same_answer(
        env, fetch, caplog, result, word, detail):
    fetch.result = result
    with caplog.at_level(logging.DEBUG):
        reply = env.service.request_create(SUP, "k", _body())
        answer = _done(env, reply)

    assert answer == {"created": False, "reason": word, "detail": detail, "request_id": None}
    assert env.service.request_list(SUP)["items"] == []
    assert [(t["outcome"], t["request_id"]) for t in _tasks(env)] == [(word, None)]
    assert [(c["state"], c["reason"]) for c in _checks(env)] == [("refused", word)]
    replay = env.service.request_create(SUP, "k", _body())
    assert replay["job_id"] == reply["job_id"] and len(fetch.calls) == 1
    assert CANARY not in caplog.text


@pytest.mark.parametrize("url", [
    f"https://example.com/{CANARY}?apikey=1", f"https://example.com/Zk9q/{CANARY}",
    f"https://user:pass@example.com/{CANARY}", f"https://example.com/{CANARY}#top",
])
def test_a_url_with_a_secret_is_refused_without_fetching_or_counting(env, fetch, url):
    reply = env.service.request_create(SUP, "k", _body(url=url))

    assert reply == {"created": False, "reason": "secret_url", "request": None}
    assert env.service.request_create(SUP, "k", _body(url=url)) == reply
    assert fetch.calls == [] and _tasks(env) == [] and env.service.request_list(SUP)["items"] == []
    stored = [dict(r) for r in env.conn.execute("SELECT * FROM ops_requests")]
    stored += [dict(r) for r in env.conn.execute("SELECT * FROM ops_idempotency")]
    assert CANARY not in json.dumps(stored, default=str)


@pytest.mark.parametrize("changes", [
    {"url": "ftp://example.com/a"}, {"url": "https://exa mple.com/a"},
    {"url": "https://example.com/" + "a" * 2048}, {"url": 3}, {"name": "Bad Name"},
    {"name": "sk-abcdefghijklmnopqrstuvwxyz"}, {"fetcher": "rss"},
    {"reason": "password=" + "hunter2hunter2"},
])
def test_bad_input_is_refused_before_acceptance(env, fetch, changes):
    with pytest.raises(OpsError) as error:
        _ask(env, **changes)
    assert error.value.code == ErrorCode.INVALID_ARGUMENT
    assert env.env.ops_rows() == [] and fetch.calls == []


def test_a_source_that_is_registered_or_waiting_is_not_checked_again(env, fetch):
    news_sources.add(env.conn, name="old", fetcher="feed", url=NORMALIZED, added_by="user",
                     now=env.wall())
    assert _ask(env)["reason"] == "already_exists"
    assert _ask(env, url="https://elsewhere.example.com/", name="old")["reason"] == (
        "already_exists")
    env.conn.execute("DELETE FROM news_sources")
    env.conn.commit()

    request_id = _make(env)
    again = _ask(env, name="another", url=NORMALIZED)
    assert (again["reason"], again["request"]["id"]) == ("already_waiting", request_id)
    assert again["request"]["target"] == {"name": "example", "fetcher": "feed"}
    assert len(fetch.calls) == 1


def test_the_waiting_limit_and_the_daily_limit(env, fetch):
    for number in range(5):
        _make(env, name=f"n{number}", url=f"https://n{number}.example.com/")
    full = _ask(env, name="n9", url="https://n9.example.com/")
    assert full["reason"] == "too_many_waiting" and len(fetch.calls) == 5

    for row in env.service.request_list(SUP)["items"]:
        env.service.request_withdraw(SUP, env.key(), row["id"])
    fetch.result = _news_fake.GuardedFetchError("fetch_failed", "タイムアウト")
    for number in range(5):
        _done(env, _ask(env, name=f"m{number}", url=f"https://m{number}.example.com/"))
    assert _ask(env)["reason"] == "daily_limit"
    assert len(fetch.calls) == 10 and len(_tasks(env)) == 10
    assert len(_checks(env)) == 3

    env.wall.advance(hours=24, seconds=1)
    _done(env, _ask(env))


def test_a_source_registered_during_the_fetch_is_not_requested(env, fetch):
    fetch.hold = True
    reply = _ask(env)
    assert fetch.entered.wait(10)
    news_sources.add(env.conn, name="example", fetcher="feed",
                     url="https://elsewhere.example.com/", added_by="user", now=env.wall())
    fetch.release.set()

    assert _done(env, reply)["reason"] == "already_exists"
    assert env.service.request_list(SUP)["items"] == []


@pytest.mark.parametrize("stop", ["accepting", "event"])
def test_a_stop_that_began_during_the_fetch_leaves_no_request(env, fetch, stop):
    service = env.env.service()
    fetch.hold = True
    reply = service.request_create(SUP, "k", _body())
    assert fetch.entered.wait(10)
    if stop == "accepting":
        service._accepting = False
    else:
        service.stop_event.set()
    fetch.release.set()

    assert wait_job(service, reply["job_id"])["state"] != "done"
    assert env.conn.execute("SELECT COUNT(*) FROM supervise_requests").fetchone()[0] == 0
    assert [c["state"] for c in _checks(env)] == ["interrupted"]


def test_a_check_whose_job_is_gone_reads_as_interrupted_or_keeps_its_number(env, fetch):
    request_id = _make(env)
    store.record_task(env.conn, "news_check", env.wall(), "gone")
    env.conn.commit()

    restarted = env.env.service()
    checks = restarted.request_list(SUP)["checks"]
    assert [(c["state"], c["request_id"]) for c in checks] == [
        ("interrupted", None), ("created", request_id)]


def test_a_thread_that_cannot_start_frees_the_slot(env, fetch, monkeypatch):
    def fail(_job):
        raise RuntimeError("no thread")

    monkeypatch.setattr(env.service, "_start_thread", fail)
    with pytest.raises(RuntimeError):
        _ask(env)
    monkeypatch.undo()
    _news_fake.install(monkeypatch)
    assert not env.service.jobs.has_active("request_create")
    assert [c["state"] for c in _checks(env)] == ["interrupted"]


# ------------------------------------------------------------ 見出し

def test_headlines_are_one_line_and_secrets_are_not_kept(env, fetch):
    long = "長い見出し" * 40
    fetch.result = _news_fake.CheckResult(
        3, 0, None, ("一行目\n二行目\x1b[31m", "詳しくは https://evil.example.com/a を見る", long),
        "news.example.com")
    view = env.view(_make(env))

    lines = [w["text"] for w in view["written"] if w["label"].startswith("headline_")]
    assert lines == ["一行目 二行目[31m", change_requests.UNSHOWABLE_HEADLINE, long[:80]]
    assert view["choices"] == ["approve", "reject"]
    assert "evil.example.com" not in json.dumps(
        [dict(r) for r in env.conn.execute("SELECT * FROM supervise_requests")])


@pytest.mark.parametrize("text", [
    "USD/JPY rises as BOJ holds rates", "日経平均、3万8000円台を回復", "U.S. jobs report beats forecasts",
    "Fed's Powell: rates 'restrictive' for now - Reuters",
])
def test_ordinary_headlines_are_shown(text):
    assert change_requests.headline(text) == text


# ------------------------------------------------------------ 鍵ごとの見せ方

def test_the_list_and_the_records_never_hold_the_url_or_the_host(env, fetch, caplog):
    with caplog.at_level(logging.DEBUG):
        reply = env.service.request_create(SUP, "k", _body())
        request_id = _done(env, reply)["request_id"]
        job = env.service.get_job(SUP, reply["job_id"])
        listed = env.service.request_list(SUP)
        env.decide(request_id)
    replay = env.service.request_create(SUP, "k", _body())

    tables = {}
    for table in ("ops_requests", "ops_idempotency", "ops_events", "supervise_tasks"):
        tables[table] = [dict(r) for r in env.conn.execute(f"SELECT * FROM {table}")]
    activity = env.env.activity_path.read_text()
    text = json.dumps([tables, job, listed, replay], default=str) + activity + caplog.text
    assert CANARY not in text and "news.example.com" not in text.lower()
    assert "news_source_added" in activity and "example (feed)" in activity


@pytest.mark.parametrize("principal", [BOT, Principal.OPS_WEB])
def test_the_bot_and_the_web_get_the_host_but_not_the_url_or_headlines(env, fetch, principal):
    request_id = _make(env)
    full = env.view(request_id)
    masked = env.service.request_get(principal, request_id)

    assert masked["target"]["host"] == "news.example.com"
    assert masked["written"] == [{"label": "reason", "text": "利用者の依頼"}]
    assert masked["unreadable"] == ["omitted_for_channel"]
    assert masked["choices"] == ["reject"]
    assert masked["digest"] == full["digest"]
    assert CANARY not in json.dumps(masked) and "見出し" not in json.dumps(masked, ensure_ascii=False)


@pytest.mark.parametrize("changed", [False, True])
def test_the_bot_cannot_approve_and_the_request_keeps_waiting(env, fetch, changed):
    request_id = _make(env)
    digest = env.view(request_id)["digest"]
    if changed:
        news_sources.add(env.conn, name="example", fetcher="feed", url=NORMALIZED,
                         added_by="user", now=env.wall())

    with pytest.raises(OpsError) as error:
        env.decide(request_id, "approve", digest, principal=BOT)

    assert error.value.code == ErrorCode.FORBIDDEN
    assert env.row(request_id)["state"] == "waiting"


def test_the_bot_can_reject(env, fetch):
    request_id = _make(env)
    job = env.decide(request_id, "reject", principal=BOT)
    assert job["state"] == "done"
    assert (env.row(request_id)["state"], env.row(request_id)["decided_via"]) == (
        "rejected", "discord")
    assert _sources(env) == []


# ------------------------------------------------------------ 決定

def test_approval_registers_an_enabled_source_added_by_request(env, fetch):
    request_id = _make(env, fetcher="web")
    job = env.decide(request_id)

    assert job["result"] == {"outcome": "applied", "status": "done"}
    [source] = _sources(env)
    assert (source["name"], source["fetcher"], source["url"], source["enabled"],
            source["added_by"]) == ("example", "web", NORMALIZED, 1, "request")
    assert len(fetch.calls) == 1


@pytest.mark.parametrize("name,url", [("example", "https://elsewhere.example.com/"),
                                      ("another", URL)])
def test_a_source_registered_while_waiting_invalidates_the_request(env, fetch, name, url):
    request_id = _make(env)
    news_sources.add(env.conn, name=name, fetcher="feed", url=url, added_by="user",
                     now=env.wall())

    env.decide(request_id)

    assert (env.row(request_id)["state"], env.row(request_id)["outcome"]) == (
        "invalidated", "target_changed")
    assert len(_sources(env)) == 1


def test_the_digest_covers_the_url(env, fetch):
    request_id = _make(env)
    before = env.view(request_id)["digest"]
    env.conn.execute("UPDATE supervise_requests SET body=? WHERE id=?",
                     ("https://swapped.example.com/", request_id))
    env.conn.commit()

    job = env.decide(request_id, "approve", before)

    assert job["result_code"] == "payload_changed" and _sources(env) == []


def test_two_answers_register_the_source_once(env, fetch):
    request_id = _make(env)
    digest = env.view(request_id)["digest"]
    other = env.env.service(conn=env.env.connect())
    start = threading.Barrier(2)
    outcomes = []

    def answer(service):
        start.wait()
        try:
            job = service.request_decide(SUP, request_id, "approve", digest)
            outcomes.append(wait_job(service, job["job_id"], timeout=30)["state"])
        except OpsError as exc:
            outcomes.append(exc.code.value)

    threads = [threading.Thread(target=answer, args=(s,)) for s in (env.service, other)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert len(_sources(env)) == 1 and env.row(request_id)["state"] == "done", outcomes
