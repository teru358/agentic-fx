import ipaddress
import socket

import pytest

from agentic_fx.datafeed import guarded_fetch, news_url


@pytest.mark.parametrize('url,expected', [
    ('https://example.com/?api_key=abc', True),
    ('https://example.com/?token=abc', True),
    ('https://example.com/aB9xY7zQ3mN8pR2tW4vK', True),
    ('https://example.com/?accessToken=abc', True),
    ('https://example.com/?q=aB9xY7zQ3mN8pR2tW4vK', True),
    ('https://example.com/?sig=abc', True),
    ('https://example.com/feed?k=AbCdEfGh1+IjKlMnOp2+QrSt3', True),
    ('https://example.com/feed?abcdef1234567890abcdef12', True),
    ('https://example.com/bot123456:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw/rss', True),
    ('https://example.com/feed;token=abc', True),
    ('https://example.com/feed;token%3Dabc', True),
    ('https://example.com/feed%3Btoken%3Dabc', True),
    ('https://example.com/feed?k=g7k8m2/p6v4z9/r3c1h5/t8x2n6=', True),
    ('https://example.com/feed?most_recent_articles=1', False),
    ('https://example.com/feed?max_publication_date=2026-12-26', False),
    ('https://news.example.com/rss/search?q=USD+JPY+Outlook+2026+News&hl=ja', False),
    ('https://news.example.com/rss/search?q=\u30c9\u30eb\u5186&hl=ja&gl=JP&ceid=JP:ja', False),
    ('https://example.com/Markets/2026/12/Asia/Tokyo-Open', False),
    ('https://example.com/?authcode=abc', True),
    ('https://example.com/?tokenid=abc', True),
    ('https://example.com/?authorization_code=abc', True),
    ('https://example.com/?q=aB9x/Y7zQ3mN/8pR2tW4v/KcD5eF==', True),
    ('https://example.com/?q=aB9xY7zQ3mN8pR2tW4vKcD5+eF', True),
    ('https://example.com/?authority=boj&authors=x', False),
    ('https://example.com/?q=dollar+yen+outlook+2026+december', False),
    ('https://example.com/?path=/markets/2026/12/fx', False),
    ('https://user:pw@example.com/', True),
    ('https://example.com/?keyword=fx&author=a&design=b', False),
    ('https://example.com/war-breaks-out-in-europe-2026', False),
    ('https://example.com/?format=rss', False),
    ('https://example.com/?hl=ja&gl=JP', False),
    ('https://example.com/rss/news/cat5.xml', False),
    ('https://example.com/2026/12/26/long-readable-english-slug', False),
])
def test_secret_url(url, expected):
    assert news_url.looks_secret(url) is expected


def test_all_resolved_addresses_must_be_public(monkeypatch):
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 80)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 80)),
    ])
    with pytest.raises(guarded_fetch.GuardedFetchError) as exc:
        guarded_fetch._resolve_public('example.com', 80)
    assert exc.value.code == 'private_address'


@pytest.mark.parametrize('addr', ['224.0.0.1', '240.0.0.1', '127.0.0.1', '::1'])
def test_reject_non_public(addr):
    assert not guarded_fetch._public(ipaddress.ip_address(addr))


@pytest.mark.real_fetch_child
def test_child_rejects_loopback_and_classifies():
    from datetime import datetime, timezone
    from agentic_fx.datafeed.news_probe import classify_failure
    with pytest.raises(guarded_fetch.GuardedFetchError) as exc:
        guarded_fetch.check_source('feed', 'http://127.0.0.1/', 'test')
    assert exc.value.code == 'private_address'
    assert classify_failure(exc.value, datetime.now(timezone.utc)).reason == '公開の宛先ではありません'


def test_source_routes_by_origin(monkeypatch):
    from agentic_fx.datafeed import news_fetch, fetchers
    calls = []
    monkeypatch.setattr(guarded_fetch, 'fetch_articles', lambda *args: calls.append(('guarded', args)) or [])
    monkeypatch.setattr(fetchers, 'fetch_feed', lambda *args, **kw: calls.append(('normal', args, kw)) or [])
    row = {'fetcher': 'feed', 'url': 'https://example.com', 'name': 'x', 'added_by': 'request'}
    news_fetch.fetch_source(row, timeout_sec=2)
    row['added_by'] = 'cli'
    news_fetch.fetch_source(row, timeout_sec=2)
    assert [c[0] for c in calls] == ['guarded', 'normal']


def test_retrieval_call_sites_are_fixed():
    import ast
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / 'src' / 'agentic_fx'
    found = []
    for path in root.rglob('*.py'):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                if (node.attr in {'fetch_feed', 'fetch_web'} or
                    (node.attr == 'probe' and isinstance(node.value, ast.Name)
                     and node.value.id == 'news_probe')):
                    found.append((str(path.relative_to(root)), node.attr))
            elif isinstance(node, ast.ImportFrom) and node.module == 'agentic_fx.datafeed.fetchers':
                found.extend((str(path.relative_to(root)), alias.name) for alias in node.names
                             if alias.name in {'fetch_feed', 'fetch_web'})
    assert sorted(found) == [
        ('datafeed/_guarded_child.py', 'fetch_feed'), ('datafeed/_guarded_child.py', 'fetch_web'),
        ('datafeed/news_probe.py', 'fetch_feed'), ('datafeed/news_probe.py', 'fetch_web'),
        ('news_cli.py', 'probe'), ('setup/wizard.py', 'probe')]


@pytest.mark.real_fetch_child
def test_parent_limits_output_and_clears_environment(monkeypatch):
    import subprocess
    import sys
    original = subprocess.Popen
    monkeypatch.setenv('SECRET_FOR_TEST', 'hidden')
    children = []
    def launch(args, **kwargs):
        proc = original([sys.executable, '-I', '-c',
                         "import os,sys; sys.stdin.read(); sys.stdout.write('x' * (9*1024*1024) if 'SECRET_FOR_TEST' not in os.environ else '{}')"], **kwargs)
        children.append(proc)
        return proc
    monkeypatch.setattr(guarded_fetch.subprocess, 'Popen', launch)
    with pytest.raises(guarded_fetch.GuardedFetchError) as exc:
        guarded_fetch.check_source('feed', 'https://example.com/', 'test')
    assert exc.value.reason == guarded_fetch.OTHER_REASON
    assert children[0].poll() is not None


@pytest.mark.real_fetch_child
def test_parent_kills_stalled_child(monkeypatch):
    import subprocess
    import sys
    import time
    original = subprocess.Popen
    children = []
    def launch(args, **kwargs):
        proc = original([sys.executable, '-I', '-c', 'import time; time.sleep(60)'], **kwargs)
        children.append(proc)
        return proc
    monkeypatch.setattr(guarded_fetch.subprocess, 'Popen', launch)
    start = time.monotonic()
    with pytest.raises(guarded_fetch.GuardedFetchError) as exc:
        guarded_fetch.check_source('feed', 'https://example.com/', 'test')
    assert exc.value.reason == guarded_fetch.TIMEOUT_REASON
    assert time.monotonic() - start < 16
    assert children[0].poll() is not None


def test_download_loopback_with_pinned_address(monkeypatch):
    import http.server
    import threading
    from agentic_fx.datafeed import _guarded_child as child
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'hello')
        def log_message(self, *args):
            pass
    try:
        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
    except PermissionError:
        pytest.skip('sandbox does not allow loopback sockets')
    thread = threading.Thread(target=server.handle_request)
    original = child.PinnedBackend.connect_tcp
    monkeypatch.setattr(child, '_resolve_public', lambda host, port: ['8.8.8.8'])
    def connect(self, host, port, **kwargs):
        self.ips = ['127.0.0.1']
        return original(self, host, server.server_port, **kwargs)
    monkeypatch.setattr(child.PinnedBackend, 'connect_tcp', connect)
    thread.start()
    try:
        assert child._download('http://example.test/')[0] == b'hello'
    finally:
        thread.join(timeout=12)
        server.server_close()


def test_a_feed_body_is_never_opened_as_a_file(tmp_path):
    from agentic_fx.datafeed import fetchers
    local = tmp_path / 'local.xml'
    local.write_text('<rss version="2.0"><channel><item><title>local</title>'
                     '<link>https://e.test/1</link></item></channel></rss>')
    try:
        articles = fetchers.parse_feed(str(local).encode(), {}, 'x')
    except fetchers.FeedFetchError:
        articles = []
    assert articles == []


def _reply(monkeypatch, status, headers, body=b''):
    """_download が 1 回だけ受ける応答を決める。"""
    from contextlib import contextmanager
    from types import SimpleNamespace
    from agentic_fx.datafeed import _guarded_child as child

    class Pool:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        @contextmanager
        def stream(self, *_args, **_kwargs):
            yield SimpleNamespace(status=status, headers=headers, iter_stream=lambda: [body])

    monkeypatch.setattr(child, '_resolve_public', lambda host, port: ['8.8.8.8'])
    monkeypatch.setattr(child.httpcore, 'ConnectionPool', Pool)
    return child


def test_a_url_with_japanese_is_sent_in_ascii(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from agentic_fx.datafeed import _guarded_child as child
    sent, resolved = [], []
    replies = [SimpleNamespace(status=301, iter_stream=lambda: [], headers=[
                   (b'Location', '/\u6b21?q=\u5186#latest'.encode())]),
               SimpleNamespace(status=200, headers=[], iter_stream=lambda: [b'ok'])]

    class Pool:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        @contextmanager
        def stream(self, _method, url, **_kwargs):
            url.encode('ascii')
            sent.append(url)
            yield replies.pop(0)

    monkeypatch.setattr(child, '_resolve_public',
                        lambda host, port: resolved.append(host) or ['8.8.8.8'])
    monkeypatch.setattr(child.httpcore, 'ConnectionPool', Pool)
    assert child._download('https://\u4f8b\u3048.jp/rss?q=\u30c9\u30eb&x=%20')[0] == b'ok'
    assert resolved == ['xn--r8jz45g.jp'] * 2
    assert sent == ['https://xn--r8jz45g.jp/rss?q=%E3%83%89%E3%83%AB&x=%20',
                    'https://xn--r8jz45g.jp/%E6%AC%A1?q=%E5%86%86']


def test_a_long_japanese_url_that_was_accepted_is_fetched(monkeypatch):
    child = _reply(monkeypatch, 200, [], b'ok')
    assert child._download('https://e.test/rss?q=' + '\u5186' * 600)[0] == b'ok'
    with pytest.raises(ValueError):
        child._download('https://e.test/rss?q=' + 'a' * 2048)


def test_the_next_checked_address_is_tried(monkeypatch):
    from agentic_fx.datafeed import _guarded_child as child
    tried = []

    def connect(self, host, port, **_kwargs):
        tried.append(host)
        if host == '8.8.8.8':
            raise child.httpcore.ConnectError()
        return 'stream'

    monkeypatch.setattr(child.httpcore.SyncBackend, 'connect_tcp', connect)
    backend = child.PinnedBackend(['8.8.8.8', '9.9.9.9'])
    assert backend.connect_tcp('example.test', 443) == 'stream'
    assert tried == ['8.8.8.8', '9.9.9.9']
    with pytest.raises(child.httpcore.ConnectError):
        child.PinnedBackend(['8.8.8.8']).connect_tcp('example.test', 443)


def test_large_japanese_articles_fit_in_what_the_parent_accepts(monkeypatch):
    from agentic_fx.datafeed import _guarded_child as child
    from agentic_fx.datafeed.fetchers import Article
    articles = [Article('https://e.test/1', '\u5186', '\u5186' * 20000, None, 'x')
                for _ in range(300)]
    monkeypatch.setattr(child, '_download', lambda url: (b'', {}, url))
    monkeypatch.setattr(child.fetchers, 'parse_feed', lambda *args: articles)
    rows = child.main({'url': 'https://e.test/', 'fetcher': 'feed', 'name': 'x',
                       'mode': 'articles'})
    assert 100 < len(rows) < 300
    assert len(child._encode(rows)) <= guarded_fetch.MAX_OUTPUT
    assert child._encode({'t': '\ud800'}) == b'{"t": "?"}'


@pytest.mark.real_fetch_child
def test_an_unknown_host_reads_as_a_connection_failure(monkeypatch):
    prelude = ("import socket\n"
               "def fail(*a, **k): raise socket.gaierror(-2, 'x')\n"
               "socket.getaddrinfo = fail\n")
    before, run = guarded_fetch.CHILD_BOOTSTRAP.split('import runpy;')
    monkeypatch.setattr(guarded_fetch, 'CHILD_BOOTSTRAP',
                        f'{before.strip()}\n{prelude}import runpy;{run}')
    with pytest.raises(guarded_fetch.GuardedFetchError) as exc:
        guarded_fetch.check_source('feed', 'https://typo.example.test/', 'x')
    assert exc.value.reason == guarded_fetch.CONNECT_REASON


def test_a_compressed_page_is_read_once(monkeypatch):
    import gzip
    page = '<html><body><article><p>' + 'market news today. ' * 60 + '</p></article></body></html>'
    child = _reply(monkeypatch, 200, [(b'Content-Encoding', b'gzip'),
                                      (b'Content-Type', b'text/html; charset=utf-8')],
                   gzip.compress(page.encode()))
    result = child.main({'url': 'http://public.test/', 'fetcher': 'web', 'name': 'x',
                         'mode': 'check'})
    assert (result['articles'], result['with_body']) == (1, 1)


@pytest.mark.parametrize('status,headers,kind,wait', [
    (429, [(b'Retry-After', b'5400')], 'refusal', 5400),
    (503, [], 'failure', None), (304, [], 'failure', None)])
def test_a_refusal_keeps_the_requested_wait(monkeypatch, status, headers, kind, wait):
    from datetime import datetime, timezone
    from agentic_fx.datafeed.news_probe import classify_failure
    child = _reply(monkeypatch, status, headers)
    with pytest.raises(guarded_fetch.GuardedFetchError) as exc:
        child._download('http://public.test/')
    got = classify_failure(exc.value, datetime.now(timezone.utc))
    assert (got.reason, got.kind) == (f'HTTP {status}', kind)
    assert (got.retry_after and got.retry_after.total_seconds()) == wait


def test_tls_names_the_original_host_on_the_pinned_address(monkeypatch):
    import socket as sockets
    import threading
    from agentic_fx.datafeed import _guarded_child as child
    server = sockets.create_server(('127.0.0.1', 0))
    seen = []

    def accept():
        connection, _ = server.accept()
        with connection:
            seen.append(connection.recv(4096))

    thread = threading.Thread(target=accept)
    thread.start()
    original = child.httpcore.SyncBackend.connect_tcp
    pinned = []

    def connect(self, host, port, **kwargs):
        pinned.append((host, port))
        return original(self, '127.0.0.1', server.getsockname()[1], **kwargs)

    monkeypatch.setattr(child.httpcore.SyncBackend, 'connect_tcp', connect)
    monkeypatch.setattr(child, '_resolve_public', lambda host, port: ['8.8.8.8'])
    try:
        with pytest.raises(child.httpcore.ConnectError):
            child._download('https://named.example.test/')
    finally:
        thread.join(timeout=12)
        server.close()
    assert pinned == [('8.8.8.8', 443)]
    assert b'named.example.test' in seen[0]


def test_redirect_validation_and_bounded_decompression(monkeypatch):
    import gzip
    from contextlib import contextmanager
    from agentic_fx.datafeed import _guarded_child as child
    seen = []
    replies = []
    class Response:
        def __init__(self, status, headers, body=b''):
            self.status, self.headers, self.body = status, headers, body
        def iter_stream(self):
            yield self.body
    class Pool:
        def __init__(self, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        @contextmanager
        def stream(self, method, url, **kwargs):
            yield replies.pop(0)
    def resolve(host, port):
        seen.append((host, port))
        if host == 'private.test':
            raise guarded_fetch.GuardedFetchError('private_address', guarded_fetch.PRIVATE_REASON)
        return ['8.8.8.8']
    monkeypatch.setattr(child, '_resolve_public', resolve)
    monkeypatch.setattr(child.httpcore, 'ConnectionPool', Pool)
    replies.append(Response(302, [(b'location', b'http://private.test/')]))
    with pytest.raises(guarded_fetch.GuardedFetchError):
        child._download('http://public.test/')
    assert seen == [('public.test', 80), ('private.test', 80)]
    replies.append(Response(302, [(b'location', b'http://public.test/')]))
    with pytest.raises(ValueError):
        child._download('https://public.test/')
    import zlib
    raw = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    replies.append(Response(200, [(b'content-encoding', b'deflate')], raw.compress(b'hello') + raw.flush()))
    assert child._download('http://public.test/')[0] == b'hello'
    replies.append(Response(200, [(b'content-encoding', b'gzip')], gzip.compress(b'x' * (child.LIMIT + 1))))
    with pytest.raises(ValueError):
        child._download('http://public.test/')
    replies.extend(Response(302, [(b'location', b'/next')]) for _ in range(6))
    with pytest.raises(ValueError):
        child._download('http://public.test/')
    assert not replies


def test_child_alarm_when_parent_disappears():
    import signal
    import subprocess
    import sys
    proc = subprocess.Popen([sys.executable, '-I', '-c', guarded_fetch.CHILD_BOOTSTRAP],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, env={})
    try:
        assert proc.wait(timeout=18) == -signal.SIGALRM
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdin.close()


def test_cli_and_collector_request_sources_use_guard(monkeypatch):
    from agentic_fx.datafeed import news_fetch
    row = {'fetcher': 'web', 'url': 'https://example.com/', 'name': 'x', 'added_by': 'request'}
    calls = []
    monkeypatch.setattr(guarded_fetch, 'fetch_articles', lambda *args: calls.append(args) or [])
    assert news_fetch.fetch_source(row, timeout_sec=30) == []
    assert calls == [('web', 'https://example.com/', 'x')]


def test_child_article_and_check_limits(monkeypatch):
    from datetime import datetime, timezone
    from agentic_fx.datafeed import _guarded_child as child
    from agentic_fx.datafeed.fetchers import Article
    articles = [Article('https://example.test/' + 'u' * 3000, 't' * 600, 'b' * 21000,
                        datetime(2026, 1, 1, tzinfo=timezone.utc), 'x')] * 3
    articles += [Article('https://example.test/1', 't', 'b', None, 'x')] * 498
    monkeypatch.setattr(child, '_download', lambda url: (b'', {}, 'https://final.test/'))
    monkeypatch.setattr(child.fetchers, 'parse_feed', lambda *args: articles)
    req = {'url': 'https://example.test/', 'fetcher': 'feed', 'name': 'x', 'mode': 'check'}
    result = child.main(req)
    assert result['articles'] == 501 and result['with_body'] == 501
    assert result['latest'] == '2026-01-01T00:00:00+00:00'
    assert result['headlines'] == ['t' * 80] * 3 and result['final_host'] == 'final.test'
    req['mode'] = 'articles'
    result = child.main(req)
    assert len(result) == 500
    assert (len(result[0]['url']), len(result[0]['title']), len(result[0]['body'])) == (2048, 500, 20000)
