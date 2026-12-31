"""使い捨ての子 process で取得し、時間を過ぎたら親が止める。"""
from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import selectors
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from agentic_fx.datafeed.fetchers import Article

ADDED_BY_REQUEST = "request"
PRIVATE_REASON = "公開の宛先ではありません"
OTHER_REASON = "取得できません"
TIMEOUT_REASON = "タイムアウト"
CONNECT_REASON = "接続できません"
MAX_OUTPUT = 8 * 1024 * 1024
# 依頼で追加した源の総時間
REQUEST_TIMEOUT_SEC = 15
REQUEST_MODES = ('check', 'articles')
# 依頼で追加していない源と経済指標の子にだけ渡す環境変数
PASSED_ENV = ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
              'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy',
              'SSL_CERT_FILE', 'SSL_CERT_DIR')
_POLL_SEC = 0.1
# OpenBLAS は core の数だけ thread の領域を予約し、メモリの上限に当たって process ごと落ちる
CHILD_BOOTSTRAP = ("import signal; signal.alarm(16); import resource; "
                   "resource.setrlimit(resource.RLIMIT_AS, (536870912, 536870912)); "
                   "import os; os.environ['OPENBLAS_NUM_THREADS'] = '1'; "
                   "import runpy; runpy.run_module('agentic_fx.datafeed._guarded_child', run_name='__main__')")


class FetchCancelled(Exception):
    """停止の指示で取得をやめた。失敗としては数えない。"""


def _never():
    return False


class GuardedFetchError(RuntimeError):
    """``retry_after`` は、相手が 429・503 で待つよう求めた秒数。

    相手が日時で指定したときは、``retry_at`` (epoch 秒) も持つ。
    """

    def __init__(self, code: str, reason: str, retry_after: float | None = None,
                 retry_at: float | None = None):
        valid = (code == 'private_address' and reason == PRIVATE_REASON) or (
            code == 'fetch_failed' and (reason in (OTHER_REASON, TIMEOUT_REASON, CONNECT_REASON)
                                        or re.fullmatch(r'HTTP [1-5][0-9][0-9]', reason)))
        if not valid:
            code, reason = 'fetch_failed', OTHER_REASON
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.retry_after = retry_after if isinstance(retry_after, (int, float)) \
            and 0 < retry_after < 10 ** 8 else None
        self.retry_at = retry_at if isinstance(retry_at, (int, float)) \
            and abs(retry_at) < 10 ** 11 else None


@dataclass(frozen=True)
class CheckResult:
    articles: int
    with_body: int
    latest: str | None
    headlines: tuple[str, ...]
    final_host: str


def _public(addr):
    return (addr.version == 4 and addr.is_global and not addr.is_multicast
            and not addr.is_reserved and not addr.is_unspecified)


def _resolve_public(host, port):
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and not _public(literal):
        raise GuardedFetchError('private_address', PRIVATE_REASON)
    addresses = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    ips = list(dict.fromkeys(item[4][0] for item in addresses))
    if not ips or any(not _public(ipaddress.ip_address(ip)) for ip in ips):
        raise GuardedFetchError('private_address', PRIVATE_REASON)
    return ips


def _execute(request, *, timeout, cancelled):
    """子 process を 1 つ起こして依頼を渡し、返った JSON を読む。子を起こすのはここだけ。"""
    if cancelled():
        raise FetchCancelled()
    start = time.monotonic()

    def remaining():
        if cancelled():
            raise FetchCancelled()
        left = timeout - (time.monotonic() - start)
        if left <= 0:
            raise GuardedFetchError('fetch_failed', TIMEOUT_REASON)
        return left

    restricted = request['mode'] in REQUEST_MODES
    # 子の alarm は親が落ちたときの備え。親の期限より後にする
    bootstrap = CHILD_BOOTSTRAP.replace('signal.alarm(16)', f'signal.alarm({math.ceil(timeout) + 1})', 1)
    payload = json.dumps(request).encode()
    if restricted and len(payload) > 16384:
        raise GuardedFetchError('fetch_failed', OTHER_REASON)
    try:
        proc = subprocess.Popen(
            [sys.executable, '-I', '-c', bootstrap],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={} if restricted else {k: os.environ[k] for k in PASSED_ENV if k in os.environ},
        )
    except OSError:
        raise GuardedFetchError('fetch_failed', OTHER_REASON) from None
    data = bytearray()
    try:
        os.set_blocking(proc.stdin.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdin, selectors.EVENT_WRITE)
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                events = selector.select(min(remaining(), _POLL_SEC))
                if any(key.fileobj is proc.stdin for key, _ in events):
                    sent = os.write(proc.stdin.fileno(), payload)
                    payload = payload[sent:]
                    if not payload:
                        selector.unregister(proc.stdin)
                        proc.stdin.close()
                if not any(key.fileobj is proc.stdout for key, _ in events):
                    continue
                chunk = os.read(proc.stdout.fileno(), min(65536, MAX_OUTPUT + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > MAX_OUTPUT:
                    raise GuardedFetchError('fetch_failed', OTHER_REASON)
        while True:
            try:
                rc = proc.wait(timeout=min(remaining(), _POLL_SEC))
                break
            except subprocess.TimeoutExpired:
                pass
        if rc:
            # 停止の signal は子にも届く。子が先に終わっても失敗に数えない
            if cancelled():
                raise FetchCancelled()
            raise GuardedFetchError('fetch_failed', OTHER_REASON)
        try:
            return json.loads(data)
        except ValueError:
            raise GuardedFetchError('fetch_failed', OTHER_REASON) from None
    except OSError:
        raise GuardedFetchError('fetch_failed', OTHER_REASON) from None
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdout.close()
        if not proc.stdin.closed:
            proc.stdin.close()


def _run(request, *, timeout, cancelled):
    result = _execute(request, timeout=timeout, cancelled=cancelled)
    try:
        if 'error' in result:
            raise GuardedFetchError(*result['error'])
    except (KeyError, TypeError):
        raise GuardedFetchError('fetch_failed', OTHER_REASON) from None
    return result


def _request(fetcher, url, name, mode, cancelled):
    return _run({'fetcher': fetcher, 'url': url, 'name': name, 'mode': mode},
                timeout=REQUEST_TIMEOUT_SEC, cancelled=cancelled)


def _articles(rows):
    return [Article(**{**row, **{key: datetime.fromisoformat(row[key]) if row.get(key) else None
                                 for key in ('published', 'updated')}}) for row in rows]


def check_source(fetcher, url, name):
    r = _request(fetcher, url, name, 'check', _never)
    return CheckResult(r['articles'], r['with_body'], r['latest'], tuple(r['headlines']), r['final_host'])


def fetch_articles(fetcher, url, name, *, cancelled: Callable[[], bool] = _never):
    """依頼で追加した源。公開の宛先だけに接続する。"""
    return _articles(_request(fetcher, url, name, 'articles', cancelled))


def fetch_plain_articles(fetcher, url, name, *, timeout_sec, cancelled: Callable[[], bool] = _never):
    """依頼で追加していない源。子の中で `fetchers` の取得関数をそのまま呼ぶ。"""
    return _articles(_run(
        {'fetcher': fetcher, 'url': url, 'name': name, 'mode': 'plain', 'timeout_sec': timeout_sec},
        timeout=timeout_sec * 2, cancelled=cancelled))


def fetch_calendar_rows(*, timeout_sec, cancelled: Callable[[], bool] = _never):
    """経済指標。`{'events': [...], 'dropped': n}` (ts は ISO の文字列)。"""
    return _run({'mode': 'econ', 'timeout_sec': timeout_sec},
                timeout=timeout_sec * 2, cancelled=cancelled)
