"""Single retrieval entry point for registered news sources."""
from __future__ import annotations

from typing import Callable

from agentic_fx.datafeed import guarded_fetch
from agentic_fx.datafeed.news_url import NewsInputError


def fetch_source(row, *, timeout_sec, cancelled: Callable[[], bool] | None = None):
    """源 1 件を子 process で取る。失敗は `GuardedFetchError`、停止は `FetchCancelled`。"""
    fetcher = row['fetcher']
    if fetcher not in ('feed', 'web'):
        raise NewsInputError('取得方式が正しくありません')
    stop = {} if cancelled is None else {'cancelled': cancelled}
    if row['added_by'] == guarded_fetch.ADDED_BY_REQUEST:
        return guarded_fetch.fetch_articles(fetcher, row['url'], row['name'], **stop)
    return guarded_fetch.fetch_plain_articles(
        fetcher, row['url'], row['name'], timeout_sec=timeout_sec, **stop)
