"""印の無い test では取得の子 process を起こさない。"""
from __future__ import annotations

import pytest

from agentic_fx.datafeed import fetchers, guarded_fetch, news_fetch

ROW = {"fetcher": "feed", "url": "https://example.test/", "name": "x", "added_by": "cli"}


@pytest.fixture(autouse=True)
def no_child(monkeypatch):
    def refuse(*_args, **_kwargs):
        pytest.fail("a child process was started")

    monkeypatch.setattr(guarded_fetch.subprocess, "Popen", refuse)


def test_the_replaced_retrieval_function_is_used(monkeypatch):
    article = fetchers.Article("https://example.test/1", "t", "b", None, "x")
    monkeypatch.setattr(fetchers, "fetch_feed", lambda *args, **kwargs: [article])
    assert news_fetch.fetch_source(ROW, timeout_sec=1) == [article]


def test_a_failure_has_the_same_shape_as_from_a_child(monkeypatch):
    def fail(*_args, **_kwargs):
        raise ValueError("https://secret.example.test/")

    monkeypatch.setattr(fetchers, "fetch_feed", fail)
    with pytest.raises(guarded_fetch.GuardedFetchError) as exc:
        news_fetch.fetch_source(ROW, timeout_sec=1)
    assert str(exc.value) == guarded_fetch.OTHER_REASON
