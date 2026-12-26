"""Single retrieval entry point for registered news sources."""
from agentic_fx.datafeed import fetchers, guarded_fetch
from agentic_fx.datafeed.news_url import NewsInputError


def fetch_source(row, *, timeout_sec):
    fetcher = row['fetcher']
    if fetcher not in ('feed', 'web'):
        raise NewsInputError('取得方式が正しくありません')
    if row['added_by'] == guarded_fetch.ADDED_BY_REQUEST:
        return guarded_fetch.fetch_articles(fetcher, row['url'], row['name'])
    fn = fetchers.fetch_feed if fetcher == 'feed' else fetchers.fetch_web
    return fn(row['url'], row['name'], timeout_sec=timeout_sec)
