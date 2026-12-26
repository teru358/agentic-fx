"""ニュース源の追加を、実物の取得 (子 process) とつないで確かめる。外へは接続しない。"""
from __future__ import annotations

import http.server
import threading

import pytest

from agentic_fx.datafeed import guarded_fetch, news_fetch
from agentic_fx.store import news_sources

from .conftest import wait_job
from .test_change_requests import SUP, env  # noqa: F401

pytestmark = pytest.mark.real_fetch_child

FEED = """<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>ドル円の見通し</title><link>https://news.example.test/1</link>
<description>本文</description><pubDate>Fri, 02 Oct 2026 09:00:00 GMT</pubDate></item>
</channel></rss>""".encode()


@pytest.fixture
def site(monkeypatch):
    """loopback の配信元。子 process の名前解決と接続先だけを、ここへ向ける。"""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml")
            self.end_headers()
            self.wfile.write(FEED)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    redirect = f"""
import httpcore
from agentic_fx.datafeed import guarded_fetch
guarded_fetch._resolve_public = lambda host, port: ['8.8.8.8']
original = httpcore.SyncBackend.connect_tcp
httpcore.SyncBackend.connect_tcp = lambda self, host, port, **kw: original(
    self, '127.0.0.1', {server.server_port}, **kw)
"""
    before, run = guarded_fetch.CHILD_BOOTSTRAP.split("import runpy;")
    monkeypatch.setattr(guarded_fetch, "CHILD_BOOTSTRAP",
                        f"{before.strip()}\n{redirect}\nimport runpy;{run}")
    yield server
    server.shutdown()
    thread.join(10)
    server.server_close()


def _ask(env, url):
    reply = env.create({"kind": "news_source_add", "name": "example", "url": url,
                        "fetcher": "feed", "reason": "利用者の依頼"})
    job = wait_job(env.service, reply["job_id"], timeout=30)
    assert job["state"] == "done", job
    return job["result"]


def test_a_real_check_leads_to_a_registered_source_that_is_collected(env, site):
    result = _ask(env, "http://news.example.test/rss")
    assert result["created"] is True, result
    view = env.view(result["request_id"])
    assert (view["checked"]["articles"], view["checked"]["with_body"]) == (1, 1)
    assert view["checked"]["latest"] == "2026-10-02T09:00:00+00:00"
    assert {"label": "headline_1", "text": "ドル円の見通し"} in view["written"]
    assert news_sources.list_all(env.conn) == []

    env.decide(result["request_id"])

    row = news_sources.list_all(env.conn)[0]
    assert (row["added_by"], row["enabled"]) == ("request", 1)
    articles = news_fetch.fetch_source(row, timeout_sec=10)
    assert [a.title for a in articles] == ["ドル円の見通し"]


def test_a_real_check_refuses_an_internal_address(env):
    result = _ask(env, "http://127.0.0.1/rss")
    assert (result["created"], result["reason"]) == (False, "private_address")
    assert result["detail"] == "公開の宛先ではありません"
    assert env.service.request_list(SUP)["items"] == []
