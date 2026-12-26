"""取得の子 process を実際に起こし、手元の偽の配信元へつなぐ。外へは接続しない。"""
from __future__ import annotations

import gzip
import http.server
import json
import socket
import subprocess
import threading
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.datafeed import econ_calendar, econ_fetch, fetchers, guarded_fetch, news_fetch
from agentic_fx.datafeed.news_probe import classify_failure
from tests import inline_fetch

pytestmark = pytest.mark.real_fetch_child

NOW = datetime(2026, 10, 2, 9, 0, tzinfo=timezone.utc)


def _rss(count=1, body="本文", encoding="utf-8"):
    items = "".join(
        f"<item><title>ドル円の見通し {n}</title><link>https://news.example.test/{n}</link>"
        f"<description>{body}</description>"
        "<pubDate>Fri, 02 Oct 2026 09:00:00 GMT</pubDate></item>" for n in range(count))
    return (f'<?xml version="1.0" encoding="{encoding}"?><rss version="2.0"><channel>'
            f"<title>t</title>{items}</channel></rss>").encode(encoding)


PAGE = ('<html><head><title>為替</title></head><body><article><p>'
        + "ドル円は底堅い値動きが続いた。" * 60 + "</p></article></body></html>")
CALENDAR = json.dumps([
    {"title": "CPI", "country": "USD", "date": "2026-10-02T08:30:00-04:00", "impact": "High",
     "forecast": "3.1%", "previous": ""},
    {"title": "broken", "country": "USD", "date": "2026-10-02", "impact": "High"},
]).encode()


def _reply(status=200, body=b"", **headers):
    def respond(handler, _stop):
        handler.send_response(status)
        for name, value in headers.items():
            handler.send_header(name.replace("_", "-"), value)
        handler.end_headers()
        handler.wfile.write(body)
    return respond


def _drip_body(handler, stop):
    handler.send_response(200)
    handler.end_headers()
    while not stop.wait(0.2):
        handler.wfile.write(b"x")


def _drip_headers(handler, stop):
    handler.wfile.write(b"HTTP/1.0 200 OK\r\n")
    number = 0
    while not stop.wait(0.2):
        handler.wfile.write(f"X-Slow-{number}: 1\r\n".encode())
        number += 1


def _redirect_forever(handler, stop):
    stop.wait(0.3)
    handler.send_response(302)
    handler.send_header("Location", handler.path + "x")
    handler.end_headers()


def _endless_gzip(handler, stop):
    handler.send_response(200)
    handler.send_header("Content-Encoding", "gzip")
    handler.end_headers()
    packer = zlib.compressobj(wbits=31)
    while not stop.wait(0.1):
        handler.wfile.write(packer.compress(b"x" * 100_000) + packer.flush(zlib.Z_SYNC_FLUSH))


def _silent(_handler, stop):
    stop.wait(30)


@contextmanager
def _serving(respond):
    stop = threading.Event()
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            try:
                respond(self, stop)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.seen = seen
    server.url = f"http://127.0.0.1:{server.server_port}/rss"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    try:
        yield server
    finally:
        stop.set()
        server.shutdown()
        thread.join(10)
        server.server_close()


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for name in guarded_fetch.PASSED_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def children(monkeypatch):
    """起こした子 process。test の後に、1 つも残っていないことを確かめる。"""
    started = []
    original = subprocess.Popen

    class Recording(original):
        def __init__(self, args, **kwargs):
            super().__init__(args, **kwargs)
            self.started_with = args
            started.append(self)

    monkeypatch.setattr(guarded_fetch.subprocess, "Popen", Recording)
    yield started
    assert [p for p in started if p.returncode is None] == []


def _prelude(monkeypatch, code):
    before, run = guarded_fetch.CHILD_BOOTSTRAP.split("import runpy;")
    monkeypatch.setattr(guarded_fetch, "CHILD_BOOTSTRAP",
                        f"{before.strip()}\n{code}\nimport runpy;{run}")


def _calendar_at(monkeypatch, url):
    _prelude(monkeypatch, "from agentic_fx.datafeed import econ_calendar\n"
                          f"econ_calendar._URL = {url!r}")
    monkeypatch.setattr(econ_calendar, "_URL", url)


def _row(url, fetcher="feed", added_by="cli"):
    return {"fetcher": fetcher, "url": url, "name": "x", "added_by": added_by}


def _outcome(call):
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 - 分類だけを比べる
        got = classify_failure(exc, datetime.now(timezone.utc))
        return (got.reason, got.kind, got.retry_after)


def _three_ways(monkeypatch, row, timeout_sec=10):
    """実の子、同じ process の代わり、取得関数の直接の呼び出し。"""
    child = _outcome(lambda: news_fetch.fetch_source(row, timeout_sec=timeout_sec))
    with monkeypatch.context() as patch:
        patch.setattr(guarded_fetch, "_execute", inline_fetch.execute)
        inline = _outcome(lambda: news_fetch.fetch_source(row, timeout_sec=timeout_sec))
    fetch = fetchers.fetch_feed if row["fetcher"] == "feed" else fetchers.fetch_web
    direct = _outcome(lambda: fetch(row["url"], row["name"], timeout_sec=timeout_sec))
    assert child == inline == direct
    return child


@pytest.mark.parametrize("fetcher,respond", [
    ("feed", _reply(body=_rss(), Content_Type="application/rss+xml")),
    ("feed", _reply(body=gzip.compress(_rss()), Content_Encoding="gzip",
                    Content_Type="application/rss+xml")),
    ("feed", _reply(body=_rss(encoding="shift_jis"),
                    Content_Type="application/rss+xml; charset=shift_jis")),
    ("web", _reply(body=PAGE.encode("euc-jp"), Content_Type="text/html; charset=euc-jp")),
    ("web", _reply(body=gzip.compress(PAGE.encode()), Content_Encoding="gzip",
                   Content_Type="text/html; charset=utf-8")),
])
def test_articles_are_the_same_as_a_direct_retrieval(monkeypatch, children, fetcher, respond):
    with _serving(respond) as server:
        articles = _three_ways(monkeypatch, _row(server.url, fetcher))
    assert len(articles) == 1 and articles[0].body


@pytest.mark.parametrize("respond,expected", [
    (_reply(429, Retry_After="5400"), ("HTTP 429", "refusal", timedelta(seconds=5400))),
    (_reply(503), ("HTTP 503", "failure", None)),
    (_reply(503, Retry_After="90"), ("HTTP 503", "refusal", timedelta(seconds=90))),
    (_reply(404), ("HTTP 404", "failure", None)),
    (_reply(body=b"not gzip", Content_Encoding="gzip"), ("取得できません", "failure", None)),
    (_reply(body=b"<html>no feed", Content_Type="text/html"), ("取得できません", "failure", None)),
])
def test_failures_are_classified_as_a_direct_retrieval(monkeypatch, children, respond, expected):
    with _serving(respond) as server:
        assert _three_ways(monkeypatch, _row(server.url)) == expected


@pytest.mark.parametrize("respond,kind,wait", [
    (_reply(429, Retry_After="Fri, 02 Oct 2026 10:00:00 GMT"), "refusal", timedelta(hours=1)),
    (_reply(503, Retry_After="Fri, 02 Oct 2026 08:00:00 GMT"), "failure", None),
    (_reply(503, Retry_After="Mon, 05 Oct 2026 09:00:00 GMT"), "refusal", timedelta(days=1)),
])
def test_a_retry_date_is_counted_from_the_time_of_the_caller(children, respond, kind, wait):
    with _serving(respond) as server:
        with pytest.raises(guarded_fetch.GuardedFetchError) as exc:
            news_fetch.fetch_source(_row(server.url), timeout_sec=10)
    got = classify_failure(exc.value, NOW)
    assert (got.kind, got.retry_after) == (kind, wait)


def test_a_silent_server_is_a_timeout(monkeypatch, children):
    with _serving(_silent) as server:
        assert _three_ways(monkeypatch, _row(server.url), timeout_sec=1.5) == (
            "タイムアウト", "failure", None)


def test_a_refused_connection(monkeypatch, children):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/rss"
    assert _three_ways(monkeypatch, _row(url)) == ("接続できません", "failure", None)


@pytest.mark.parametrize("respond", [_drip_body, _drip_headers, _redirect_forever, _endless_gzip])
def test_the_total_time_is_bounded(children, respond):
    with _serving(respond) as server:
        start = time.monotonic()
        with pytest.raises(guarded_fetch.GuardedFetchError) as exc:
            news_fetch.fetch_source(_row(server.url), timeout_sec=1.5)
        elapsed = time.monotonic() - start
    assert exc.value.reason == guarded_fetch.TIMEOUT_REASON
    assert 3 <= elapsed < 4
    (child,) = children
    assert child.poll() is not None
    # 親が落ちたときの備えは、親の期限より後
    assert "signal.alarm(4)" in child.started_with[-1]


@pytest.mark.parametrize("start_fetch", [
    lambda url, cancelled: news_fetch.fetch_source(_row(url), timeout_sec=30, cancelled=cancelled),
    lambda _url, cancelled: econ_fetch.fetch_calendar(timeout_sec=30, cancelled=cancelled),
])
def test_stop_ends_the_child_within_a_second(monkeypatch, children, start_fetch):
    stop = threading.Event()
    stopped_at = []
    with _serving(_silent) as server:
        _calendar_at(monkeypatch, server.url)

        def stop_after_the_request_arrived():
            deadline = time.monotonic() + 10
            while not server.seen and time.monotonic() < deadline:
                time.sleep(0.02)
            stopped_at.append(time.monotonic())
            stop.set()

        thread = threading.Thread(target=stop_after_the_request_arrived)
        thread.start()
        with pytest.raises(econ_fetch.FetchCancelled):
            start_fetch(server.url, stop.is_set)
        ended = time.monotonic()
        thread.join(10)
    assert server.seen and ended - stopped_at[0] < 1
    assert children[0].poll() is not None


def test_a_request_source_stops_too(monkeypatch, children):
    _prelude(monkeypatch, "import time; time.sleep(30)")
    start = time.monotonic()
    with pytest.raises(guarded_fetch.FetchCancelled):
        news_fetch.fetch_source(_row("https://example.test/", added_by="request"), timeout_sec=30,
                                cancelled=lambda: time.monotonic() - start > 0.3)
    assert time.monotonic() - start < 1.3


def test_nothing_starts_after_stop(children):
    with pytest.raises(guarded_fetch.FetchCancelled):
        econ_fetch.fetch_calendar(timeout_sec=30, cancelled=lambda: True)
    assert children == []


def test_the_calendar_round_trips(monkeypatch, children):
    with _serving(_reply(body=CALENDAR, Content_Type="application/json")) as server:
        _calendar_at(monkeypatch, server.url)
        got = econ_fetch.fetch_calendar(timeout_sec=10)
        direct = econ_calendar.fetch_ff_calendar(timeout_sec=10)
    assert got == direct
    assert (got.dropped, got.events[0]["ts"]) == (1, datetime(2026, 10, 2, 12, 30, tzinfo=timezone.utc))
    assert got.events[0]["ts"].utcoffset() == timedelta(0)


def test_the_calendar_keeps_the_requested_wait(monkeypatch, children):
    with _serving(_reply(429, Retry_After="3600")) as server:
        _calendar_at(monkeypatch, server.url)
        with pytest.raises(guarded_fetch.GuardedFetchError) as exc:
            econ_fetch.fetch_calendar(timeout_sec=10)
    assert (exc.value.reason, exc.value.retry_after) == ("HTTP 429", 3600)
    assert server.url not in str(exc.value)


@pytest.mark.parametrize("added_by", ["cli", "request"])
def test_only_listed_variables_reach_the_child(monkeypatch, tmp_path, children, added_by):
    out = tmp_path / "env.json"
    _prelude(monkeypatch, "import json, sys\n"
                          f"open({str(out)!r}, 'w').write(json.dumps(sorted(os.environ)))\n"
                          "sys.exit(1)")
    for name in (*guarded_fetch.PASSED_ENV, "ANTHROPIC_API_KEY", "AFX_SECRET", "HOME", "PYTHONPATH"):
        monkeypatch.setenv(name, "/nonexistent")
    with pytest.raises(guarded_fetch.GuardedFetchError):
        news_fetch.fetch_source(_row("https://example.test/", added_by=added_by), timeout_sec=10)
    # 子が自分で足すもの
    got = set(json.loads(out.read_text())) - {"OPENBLAS_NUM_THREADS", "LC_CTYPE"}
    assert got == (set(guarded_fetch.PASSED_ENV) if added_by == "cli" else set())


def test_the_proxy_is_used(monkeypatch, children):
    with _serving(_reply(body=_rss())) as proxy:
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy.server_port}")
        articles = news_fetch.fetch_source(_row("http://feed.example.invalid/rss"), timeout_sec=10)
    assert len(articles) == 1 and proxy.seen == ["http://feed.example.invalid/rss"]


def test_many_long_articles_are_not_cut(monkeypatch, children):
    with _serving(_reply(body=_rss(600, "word " * 500) )) as server:
        articles = _three_ways(monkeypatch, _row(server.url))
    assert len(articles) == 600
    with _serving(_reply(body=_rss(2, "word " * 6000))) as server:
        articles = _three_ways(monkeypatch, _row(server.url))
    assert [len(a.body) for a in articles] == [29999, 29999]


def test_output_over_the_limit_drops_the_tail(children):
    with _serving(_reply(body=_rss(400, "word " * 6000))) as server:
        articles = news_fetch.fetch_source(_row(server.url), timeout_sec=15)
    assert 250 < len(articles) < 300
    assert [a.url.rsplit("/", 1)[1] for a in articles] == [str(n) for n in range(len(articles))]


def test_a_single_article_over_the_limit_is_a_failure(monkeypatch):
    from agentic_fx.datafeed import _guarded_child

    monkeypatch.setattr(_guarded_child, "OUTPUT_LIMIT", 100)
    monkeypatch.setattr(fetchers, "fetch_web", lambda url, name, *, timeout_sec: [
        fetchers.Article(source=name, url=url, title="t", body="x" * 200, published=None)])
    result = _guarded_child.handle({"mode": "plain", "fetcher": "web", "url": "https://ex.com/",
                                    "name": "s", "timeout_sec": 1})
    assert result["error"][0] == "fetch_failed"
