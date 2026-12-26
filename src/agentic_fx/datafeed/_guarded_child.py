"""Child entry point; the parent installs the alarm before importing this module."""
import json
import socket
import sys
import zlib
from dataclasses import asdict
from datetime import datetime, timezone
from urllib.parse import urldefrag, urljoin, urlsplit

import httpcore
import httpx

from agentic_fx._retry_after import retry_after_from
from agentic_fx.datafeed import fetchers
from agentic_fx.datafeed.guarded_fetch import (
    CONNECT_REASON, MAX_OUTPUT, TIMEOUT_REASON, GuardedFetchError, _resolve_public)
from agentic_fx.datafeed.news_probe import classify_failure
from agentic_fx.datafeed.news_url import validate_url
from agentic_fx.datafeed.user_agent import user_agent

LIMIT = 5 * 1024 * 1024
# 親が受け取る量 (MAX_OUTPUT) より小さくする。超える分の記事は落とす
OUTPUT_LIMIT = MAX_OUTPUT - 64 * 1024


class PinnedBackend(httpcore.SyncBackend):
    def __init__(self, ips):
        self.ips = ips

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        """確かめた住所だけを順に試す。"""
        for last, ip in enumerate(self.ips, 1 - len(self.ips)):
            try:
                return super().connect_tcp(ip, port, timeout=timeout, local_address=local_address,
                                           socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                if last == 0:
                    raise


def _location(raw_headers):
    value = next(v for k, v in raw_headers if k.lower() == b'location')
    try:
        return value.decode('utf-8')
    except UnicodeDecodeError:
        return value.decode('latin1')


def _encode(result):
    # 壊れた文字 (対になっていない surrogate) は置き換える
    return json.dumps(result, ensure_ascii=False).encode('utf-8', 'replace')


def _retry_after(status, headers):
    error = httpx.HTTPStatusError('', request=httpx.Request('GET', 'http://invalid/'),
                                  response=httpx.Response(status, headers=headers))
    wait = retry_after_from(error, datetime.now(timezone.utc))
    return None if wait is None else wait.total_seconds()


def _download(url):
    for redirect in range(6):
        # 長さは受付と同じく書かれた形で見る。接続には ASCII の形が要る
        # (日本語の query や path、国際化された host 名)
        validate_url(url)
        url = str(httpx.URL(url))
        p = urlsplit(url)
        if p.scheme not in ('http', 'https') or not p.hostname or '@' in p.netloc:
            raise ValueError('url')
        port = p.port or (443 if p.scheme == 'https' else 80)
        if port not in (80, 443):
            raise ValueError('port')
        ips = _resolve_public(p.hostname, port)
        with httpcore.ConnectionPool(network_backend=PinnedBackend(ips)) as pool:
            with pool.stream('GET', url, headers={'User-Agent': user_agent(), 'Accept-Encoding': 'gzip, deflate'},
                             extensions={'timeout': {'connect': 10, 'read': 10, 'write': 10, 'pool': 10}}) as response:
                headers = {k.decode('latin1').lower(): v.decode('latin1') for k, v in response.headers}
                if response.status in (301, 302, 303, 307, 308):
                    if redirect == 5 or 'location' not in headers:
                        raise ValueError('redirect')
                    target = urldefrag(urljoin(url, _location(response.headers))).url
                    if p.scheme == 'https' and urlsplit(target).scheme != 'https':
                        raise ValueError('downgrade')
                    url = target
                    continue
                if not 200 <= response.status < 300:
                    raise GuardedFetchError(
                        'fetch_failed', f'HTTP {response.status}',
                        _retry_after(response.status, headers))
                encoding = headers.get('content-encoding', '').lower().strip()
                if encoding not in ('', 'identity', 'gzip', 'deflate'):
                    raise ValueError('encoding')
                decoder = zlib.decompressobj(31) if encoding == 'gzip' else None
                prefix = b''
                content = bytearray()
                for chunk in response.iter_stream():
                    if encoding == 'deflate' and decoder is None:
                        prefix += chunk
                        if len(prefix) < 2:
                            continue
                        header = int.from_bytes(prefix[:2], 'big')
                        wrapped = (prefix[0] & 15 == 8 and prefix[0] >> 4 <= 7 and header % 31 == 0)
                        decoder = zlib.decompressobj(zlib.MAX_WBITS if wrapped else -zlib.MAX_WBITS)
                        chunk, prefix = prefix, b''
                    if decoder:
                        chunk = decoder.decompress(chunk, LIMIT + 1 - len(content))
                        if decoder.unconsumed_tail:
                            raise ValueError('size')
                    content.extend(chunk)
                    if len(content) > LIMIT:
                        raise ValueError('size')
                if encoding == 'deflate' and decoder is None:
                    raise ValueError('compression')
                if decoder:
                    content.extend(decoder.flush(LIMIT + 1 - len(content)))
                    if len(content) > LIMIT or not decoder.eof or decoder.unused_data:
                        raise ValueError('compression')
                # 展開は済んでいる。残すと、読み取りの側がもう一度展開しようとする
                for name in ('content-encoding', 'content-length', 'transfer-encoding'):
                    headers.pop(name, None)
                return bytes(content), headers, url
    raise ValueError('redirect')


def main(request):
    content, headers, final_url = _download(request['url'])
    name = request['name']
    if request['fetcher'] == 'feed':
        articles = fetchers.parse_feed(content, headers, name)
    elif request['fetcher'] == 'web':
        text = httpx.Response(200, headers=headers, content=content).text
        articles = fetchers.parse_web(text, request['url'], name)
    else:
        raise ValueError('fetcher')
    if request['mode'] == 'check':
        dates = [a.published.astimezone(timezone.utc) for a in articles if a.published]
        return {'articles': len(articles), 'with_body': sum(bool(a.body) for a in articles),
                'latest': max(dates).isoformat() if dates else None,
                'headlines': [a.title[:80] for a in articles[:3]],
                'final_host': urlsplit(final_url).hostname}
    rows, size = [], 0
    for a in articles[:500]:
        row = asdict(a)
        row['url'] = row['url'][:2048]
        row['title'] = row['title'][:500]
        row['body'] = row['body'][:20000]
        row['published'] = a.published.isoformat() if a.published else None
        size += len(_encode(row)) + 2
        if size > OUTPUT_LIMIT:
            break
        rows.append(row)
    return rows


if __name__ == '__main__':
    try:
        result = main(json.load(sys.stdin))
    except GuardedFetchError as exc:
        result = {'error': [exc.code, exc.reason, exc.retry_after]}
    except Exception as exc:
        if isinstance(exc, httpcore.TimeoutException):
            reason = TIMEOUT_REASON
        elif isinstance(exc, (httpcore.NetworkError, socket.gaierror)):
            reason = CONNECT_REASON
        else:
            reason = classify_failure(exc, datetime.now(timezone.utc)).reason
        result = {'error': ['fetch_failed', reason]}
    sys.stdout.buffer.write(_encode(result))
