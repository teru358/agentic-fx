"""Bounded, isolated retrieval for sources added through a request."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import selectors
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime

from agentic_fx.datafeed.fetchers import Article

ADDED_BY_REQUEST = "request"
PRIVATE_REASON = "公開の宛先ではありません"
OTHER_REASON = "取得できません"
TIMEOUT_REASON = "タイムアウト"
CONNECT_REASON = "接続できません"
MAX_OUTPUT = 8 * 1024 * 1024
CHILD_BOOTSTRAP = ("import signal; signal.alarm(16); import resource; "
                   "resource.setrlimit(resource.RLIMIT_AS, (536870912, 536870912)); "
                   "import runpy; runpy.run_module('agentic_fx.datafeed._guarded_child', run_name='__main__')")


class GuardedFetchError(RuntimeError):
    """``retry_after`` は、相手が 429・503 で待つよう求めた秒数。"""

    def __init__(self, code: str, reason: str, retry_after: float | None = None):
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


def _run(fetcher, url, name, mode):
    start = time.monotonic()
    try:
        proc = subprocess.Popen(
            [sys.executable, '-I', '-c', CHILD_BOOTSTRAP],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={},
        )
    except OSError:
        raise GuardedFetchError('fetch_failed', OTHER_REASON) from None
    data = bytearray()
    try:
        request = json.dumps({'fetcher': fetcher, 'url': url, 'name': name, 'mode': mode}).encode()
        if len(request) > 16384:
            raise GuardedFetchError('fetch_failed', OTHER_REASON)
        os.set_blocking(proc.stdin.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdin, selectors.EVENT_WRITE)
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = 15 - (time.monotonic() - start)
                if remaining <= 0:
                    raise GuardedFetchError('fetch_failed', TIMEOUT_REASON)
                events = selector.select(remaining)
                if not events:
                    raise GuardedFetchError('fetch_failed', TIMEOUT_REASON)
                if any(key.fileobj is proc.stdin for key, _ in events):
                    sent = os.write(proc.stdin.fileno(), request)
                    request = request[sent:]
                    if not request:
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
        remaining = 15 - (time.monotonic() - start)
        if remaining <= 0:
            raise GuardedFetchError('fetch_failed', TIMEOUT_REASON)
        try:
            rc = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise GuardedFetchError('fetch_failed', TIMEOUT_REASON) from None
        if rc:
            raise GuardedFetchError('fetch_failed', OTHER_REASON)
        try:
            result = json.loads(data)
            if 'error' in result:
                raise GuardedFetchError(*result['error'])
            return result
        except (ValueError, KeyError, TypeError):
            raise GuardedFetchError('fetch_failed', OTHER_REASON) from None
    except (OSError, BrokenPipeError):
        raise GuardedFetchError('fetch_failed', OTHER_REASON) from None
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdout.close()
        if not proc.stdin.closed:
            proc.stdin.close()


def check_source(fetcher, url, name):
    r = _run(fetcher, url, name, 'check')
    return CheckResult(r['articles'], r['with_body'], r['latest'], tuple(r['headlines']), r['final_host'])


def fetch_articles(fetcher, url, name):
    rows = _run(fetcher, url, name, 'articles')
    return [Article(**{**row, 'published': datetime.fromisoformat(row['published']) if row['published'] else None}) for row in rows]
