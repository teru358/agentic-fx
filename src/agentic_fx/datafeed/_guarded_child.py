"""子 process の入口。親が渡す起動の文が、この module の import より前に alarm を張る。"""
import json
import socket
import sys
import zlib
from dataclasses import asdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urldefrag, urljoin, urlsplit

import httpcore
import httpx

from agentic_fx._retry_after import retry_after_from
from agentic_fx.datafeed import fetchers
from agentic_fx.datafeed.guarded_fetch import (
    CONNECT_REASON, MAX_OUTPUT, REQUEST_MODES, TIMEOUT_REASON, GuardedFetchError, _resolve_public)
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
        dates = [d.astimezone(timezone.utc) for a in articles if (d := a.published or a.updated)]
        return {'articles': len(articles), 'with_body': sum(bool(a.body) for a in articles),
                'latest': max(dates).isoformat() if dates else None,
                'headlines': [a.title[:80] for a in articles[:3]],
                'final_host': urlsplit(final_url).hostname}
    rows = []
    for a in articles[:500]:
        row = _row(a)
        row['url'] = row['url'][:2048]
        row['title'] = row['title'][:500]
        row['body'] = row['body'][:20000]
        rows.append(row)
    return _fitting(rows)


def _row(article):
    row = asdict(article)
    for key in ('published', 'updated'):
        row[key] = row[key].isoformat() if row[key] else None
    return row


def _fitting(rows):
    """親が受け取れる量に収まる先頭の分。"""
    size = 0
    for count, row in enumerate(rows):
        size += len(_encode(row)) + 2
        if size > OUTPUT_LIMIT:
            if not count:
                # 0 件の成功として返すと、異常に見えない
                raise ValueError('size')
            return rows[:count]
    return rows


def _plain(request):
    """依頼で追加していない源と経済指標。取得の関数は呼ぶ時点の module の属性から引く。"""
    timeout_sec = request['timeout_sec']
    if request['mode'] == 'econ':
        # pandas を引くので、ニュースの子では読み込まない
        from agentic_fx.datafeed import econ_calendar
        fetched = econ_calendar.fetch_ff_calendar(timeout_sec=timeout_sec)
        return {'events': [{**event, 'ts': event['ts'].isoformat()} for event in fetched.events],
                'dropped': fetched.dropped}
    if request['mode'] != 'plain' or request['fetcher'] not in ('feed', 'web'):
        raise ValueError('mode')
    fetch = fetchers.fetch_feed if request['fetcher'] == 'feed' else fetchers.fetch_web
    return _fitting([_row(a) for a in fetch(request['url'], request['name'], timeout_sec=timeout_sec)])


def _retry_at(exc):
    """429・503 の Retry-After が日時なら、その epoch 秒。秒数の指定や読めない値は None。"""
    if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code not in (429, 503):
        return None
    raw = exc.response.headers.get('Retry-After', '').strip()
    try:
        float(raw)
        return None
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()


def handle(request):
    """依頼 1 件の結果。失敗は例外にせず、決まった語と待つ秒数にする。"""
    restricted = request['mode'] in REQUEST_MODES
    try:
        return main(request) if restricted else _plain(request)
    except GuardedFetchError as exc:
        return {'error': [exc.code, exc.reason, exc.retry_after]}
    except Exception as exc:
        now = datetime.now(timezone.utc)
        if restricted and isinstance(exc, httpcore.TimeoutException):
            return {'error': ['fetch_failed', TIMEOUT_REASON]}
        if restricted and isinstance(exc, (httpcore.NetworkError, socket.gaierror)):
            return {'error': ['fetch_failed', CONNECT_REASON]}
        failure = classify_failure(exc, now)
        wait = failure.retry_after.total_seconds() if failure.retry_after else None
        return {'error': ['fetch_failed', failure.reason, wait,
                          None if restricted else _retry_at(exc)]}


if __name__ == '__main__':
    sys.stdout.buffer.write(_encode(handle(json.load(sys.stdin))))
