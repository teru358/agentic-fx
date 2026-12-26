"""取得の module の差し替え。約束した形だけを持つ。"""
from __future__ import annotations

import sys
import threading
import types
from dataclasses import dataclass

from agentic_fx import datafeed
from agentic_fx.datafeed import news_url


@dataclass(frozen=True)
class CheckResult:
    articles: int
    with_body: int
    latest: str | None
    headlines: tuple[str, ...]
    final_host: str


class GuardedFetchError(RuntimeError):
    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code, self.reason = code, reason


class FakeFetch:
    """``result`` は返す結果か、送出する例外。``hold`` を立てると ``release`` まで戻らない。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.result: object = CheckResult(
            3, 2, "2026-10-04T23:00:00+00:00", ("見出し 1", "見出し 2", "見出し 3"),
            "news.example.com")
        self.entered = threading.Event()
        self.release = threading.Event()
        self.hold = False

    def check_source(self, fetcher: str, url: str, name: str):
        self.calls.append((fetcher, url, name))
        self.entered.set()
        if self.hold:
            assert self.release.wait(20)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def install(monkeypatch) -> FakeFetch:
    fake = FakeFetch()
    module = types.ModuleType("agentic_fx.datafeed.guarded_fetch")
    module.ADDED_BY_REQUEST = "request"
    module.GuardedFetchError = GuardedFetchError
    module.CheckResult = CheckResult
    module.check_source = fake.check_source
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(datafeed, "guarded_fetch", module, raising=False)
    monkeypatch.setattr(news_url, "looks_secret",
                        lambda url: "apikey=" in url or "Zk9q" in url, raising=False)
    return fake
