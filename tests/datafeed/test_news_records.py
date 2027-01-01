"""取り込んだ記事の記録と、古い記事の除外。

RAG の初回時刻と掃除が関わるので、本物の `Rag` (固定の埋め込み) を使う。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import warnings
from contextlib import contextmanager
from datetime import timedelta, timezone

import pytest

from agentic_fx.activity import ActivityLog
from agentic_fx.core.writer_admission import WriteDeferred
from agentic_fx.datafeed import _guarded_child, fetchers, guarded_fetch
from agentic_fx.datafeed.fetchers import Article
from agentic_fx.datafeed.news_collector import STORE_BATCH, NewsCollector
from agentic_fx.ops import news_freshness_notices
from agentic_fx.store import news_health, news_records
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.rag import Rag
from tests.datafeed.news_support import (
    T0, MutableClock, activity_details, activity_lines, add_source,
    rss, rss_item)
from tests.store.test_rag import FakeEmbedding

FETCH = "agentic_fx.datafeed.news_collector.fetch_source"
SMALL = timedelta(seconds=1)
KEEP = timedelta(hours=48)


def art(n=1, *, title="headline", body="summary", published=None, updated=None,
        url=None, rag_id=None, source="src") -> Article:
    return Article(url=url or f"https://example.invalid/a{n}", title=title, body=body,
                   published=published, updated=updated, source_name=source, rag_id=rag_id)


class Env:
    def __init__(self, tmp_path, *, fetcher="feed", rag=None, **kwargs):
        self.tmp = tmp_path
        self.path = tmp_path / "t.db"
        self.conn = connect(self.path)
        init_db(self.conn)
        self.clock = MutableClock()
        self.rag = rag if rag is not None else Rag(
            tmp_path / "rag", embedding_function=FakeEmbedding())
        add_source(self.conn, "src", fetcher=fetcher)
        self.collector = NewsCollector(
            lambda: connect(self.path), self.rag, ActivityLog(tmp_path / "a.log"),
            self.clock, timeout_sec=10, record_freshness=news_freshness_notices.record, **kwargs)
        self.feed: list[Article] = []

    def cycle(self, monkeypatch, *articles) -> int:
        if articles:
            self.feed = list(articles)
        monkeypatch.setattr(FETCH, lambda row, **_: list(self.feed))
        return self.collector.collect()

    def rows(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM news_records ORDER BY id")]

    def stored_urls(self) -> set[str]:
        return {m["url"] for m in self.rag._news.get(include=["metadatas"])["metadatas"]}

    def added_at(self, rag_id: str) -> str:
        return self.rag._news.get(ids=[rag_id], include=["metadatas"])["metadatas"][0]["added_at"]


# ---- 1, 2: 行の作り方 -----------------------------------------------------

def test_a_new_article_is_recorded_once_and_first_seen_is_kept(tmp_path, monkeypatch):
    env = Env(tmp_path)
    published = T0 - timedelta(hours=1)
    env.cycle(monkeypatch, art(published=published), art(published=published))
    first = env.rows()
    assert len(first) == 1
    env.cycle(monkeypatch)
    env.clock.advance(timedelta(minutes=30))
    env.cycle(monkeypatch)
    assert env.rows() == first
    row = first[0]
    assert row["source_name"] == "src"
    assert (row["title"], row["summary"]) == ("headline", "summary")
    assert row["published_at"] == published.isoformat()
    assert row["known_since"] == row["first_seen_at"] == T0.isoformat()


def test_published_at_is_stored_in_utc_and_is_null_for_updated_only(tmp_path, monkeypatch):
    env = Env(tmp_path)
    jst = timezone(timedelta(hours=9))
    env.cycle(monkeypatch, art(1, published=(T0 - SMALL).astimezone(jst)),
              art(2, updated=T0 - SMALL))
    assert [r["published_at"] for r in env.rows()] == [(T0 - SMALL).isoformat(), None]


def test_a_changed_headline_adds_a_row_and_a_changed_summary_does_not(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.cycle(monkeypatch, art(title="one"))
    env.clock.advance(timedelta(minutes=30))
    env.cycle(monkeypatch, art(title="one", body="another summary"))
    assert [r["summary"] for r in env.rows()] == ["summary"]
    env.cycle(monkeypatch, art(title="two"))
    rows = env.rows()
    assert [r["title"] for r in rows] == ["one", "two"]
    assert rows[1]["article_key"] == rows[0]["article_key"]
    # 記事を知った時刻は RAG の初回、見出しを記録した時刻はこの周期
    assert rows[1]["known_since"] == T0.isoformat()
    assert rows[1]["first_seen_at"] == (T0 + timedelta(minutes=30)).isoformat()


# ---- 3: URL を残さない ----------------------------------------------------

SECRET = "SECRETKEY"


@pytest.mark.parametrize("text", [
    f"see https://u:{SECRET}@example.invalid/p?k={SECRET} now",
    f'<a href="https://example.invalid/?k={SECRET}" title="x>y {SECRET}">link</a>',
    f"(http://example.invalid/{SECRET}) [https://example.invalid/{SECRET}]",
    f"HTTPS://EXAMPLE.INVALID/{SECRET} Http://example.invalid/{SECRET}",
    "x" * 280 + f" https://example.invalid/{SECRET}",
    f"https://exam<b>ple</b>.invalid/?k={SECRET}",
    f"<!-- https://example.invalid/{SECRET} --><script>var u='{SECRET}'</script>ok",
    f"&#104;ttps://example.invalid/{SECRET}",
    f"&lt;a href=&quot;https://example.invalid/{SECRET}&quot;&gt;",
])
def test_no_url_or_rag_id_is_stored(tmp_path, monkeypatch, text):
    env = Env(tmp_path, fetcher="web")
    env.cycle(monkeypatch, art(title=text, body=text, rag_id=f"web:{SECRET}",
                               url=f"https://example.invalid/{SECRET}"))
    (row,) = env.rows()
    dumped = "\n".join(str(v) for v in row.values()).lower()
    assert SECRET.lower() not in dumped
    assert "://" not in dumped


@pytest.mark.parametrize("raw,plain", [
    ("<p>one</p><p>two</p>", "one two"),
    ("US<b>D</b>  rises\n\t<br>today", "USD rises today"),
    ("see https://example.invalid/a) after", "see [URL] after"),
    ("（https://example.invalid/a）の件", "（[URL]"),
    ("1.05 < 1.06 and 2 <= 3 > 1", "1.05 < 1.06 and 2 <= 3 > 1"),
    ("USD/JPY and/or 4.5/10 U.S./Iran e.g. this?", "USD/JPY and/or 4.5/10 U.S./Iran e.g. this?"),
    ("go to example.invalid/x now", "go to [URL] now"),
    ('<p title="a>b">kept</p> x', "kept x"),
    ("&amp;lt;b&amp;gt;news&amp;lt;/b&amp;gt; today", "news today"),
    ('quote "https://example.invalid/a" end', 'quote "[URL]" end'),
    ("USD/JPY < 150 &amp; falling", "USD/JPY < 150 & falling"),
])
def test_text_is_plain(raw, plain):
    assert news_records.plain_text(raw) == plain


_LEAKS = [
    f"https://[2001:db8::1]/p?key={SECRET}",
    f"https://example.invalid/a)b?key={SECRET}",
    f"https://example.invalid/a]b?key={SECRET}",
    f"https://example.invalid/a'b?key={SECRET}",
    f"https://example.invalid/a&#41;b?key={SECRET}",
    f"https://example.invalid/a&#39;b?key={SECRET}",
    f"https://example.invalid/a&apos;b?key={SECRET}",
    f"https://example.invalid/a&amp;#41;b?key={SECRET}",
    f"ftp://example.invalid/{SECRET}",
    f"&lt;a href=&quot;https://example.invalid/&quot; data-token=&quot;{SECRET}&quot;&gt;news&lt;/a&gt;",
    f"&amp;lt;a data-token=&amp;quot;{SECRET}&amp;quot;&amp;gt;news",
    f'< a href="https://example.invalid/" data-token="{SECRET}">news',
    f'news <a data-token="{SECRET}"',
    f'news <a data-token="x>{SECRET}',
    f"&amp;#104;ttps://example.invalid/?k={SECRET}",
    f"&amp;amp;amp;amp;amp;amp;lt;a data-token={SECRET}&gt;",
    f"https://example.invalid/【速報】?key={SECRET}",
    f"//example.invalid/（1）?key={SECRET}",
    f"example.invalid/「a」?key={SECRET}",
    f'<a title="&quot;&gt;{SECRET}">news</a>',
    f"<a title='&#39;&gt;{SECRET}'>news</a>",
    f"&lt;a title=&quot;&amp;quot;&amp;gt;{SECRET}&quot;&gt;news",
    f"//example.invalid/p?key={SECRET}",
    f"//192.0.2.1/p?key={SECRET}",
    f"//[2001:db8::1]/p?key={SECRET}",
    f"//localhost/{SECRET}",
    f"example.invalid/p?key={SECRET}",
    f"example.invalid?key={SECRET}",
    f"sub.example.invalid:8080/{SECRET}",
    f"user:{SECRET}@example.invalid/p",
    f"詳しくはexample.invalid/{SECRET}",
]


@pytest.mark.parametrize("text", _LEAKS)
def test_the_secret_is_left_in_neither_title_nor_summary(text):
    record = news_records.make_record(
        rag_id="id", source_name="src", title=text, body=text, published=None,
        known_since=T0.isoformat(), now=T0)
    assert SECRET not in record.title
    assert SECRET not in record.summary


def test_an_entity_deeper_than_the_limit_is_removed():
    text = "&" + "amp;" * 7 + "lt;b"
    assert "&" not in news_records.plain_text(text)


def test_a_long_run_without_separators_is_handled_quickly():
    for text in ("a" * 200_000, "a." * 100_000, "<" * 100_000, "a@" * 100_000):
        news_records.plain_text(text)


def test_an_exception_text_with_a_url_reaches_neither_log_nor_activity(
        tmp_path, monkeypatch, caplog):
    env = Env(tmp_path)

    def boom(*a, **k):
        raise RuntimeError(f"https://example.invalid/{SECRET}")

    monkeypatch.setattr("agentic_fx.store.news_records.insert", boom)
    env.cycle(monkeypatch, art())
    assert activity_details(tmp_path, "news_record_failed") == ["src: RuntimeError"]
    assert SECRET not in "\n".join(activity_lines(tmp_path)) + caplog.text


# ---- 4: 切り方 ------------------------------------------------------------

def test_title_and_summary_are_cut_at_300(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.cycle(monkeypatch, art(title="t" * 301, body="<p>" + "b" * 400 + "</p>"),
              art(2, body=""))
    first, empty = env.rows()
    assert first["title"] == "t" * 300 and first["summary"] == "b" * 300
    assert empty["summary"] == ""


# ---- 5, 6: 記録の失敗と順番 -----------------------------------------------

def test_a_record_failure_changes_neither_count_nor_health(tmp_path, monkeypatch):
    env = Env(tmp_path)

    def boom(*a, **k):
        raise sqlite3.DatabaseError("broken")

    monkeypatch.setattr("agentic_fx.store.news_records.insert", boom)
    assert env.cycle(monkeypatch, art()) == 1
    assert env.rag.count_news() == 1
    record = news_health.read(env.conn, "src").record
    assert (record.last_outcome, record.consecutive_failures) == ("ok", 0)
    assert activity_details(tmp_path, "news_store_failed") == []
    assert activity_details(tmp_path, "collected") == ["1 articles (0 cleaned, 0 old)"]


def test_an_unreadable_rag_time_is_a_record_failure_not_a_store_failure(tmp_path, monkeypatch):
    env = Env(tmp_path)

    def boom(ids):
        raise RuntimeError("busy")

    monkeypatch.setattr(env.rag, "news_added_at", boom)
    assert env.cycle(monkeypatch, art()) == 1
    assert env.rows() == []
    assert activity_details(tmp_path, "news_record_failed") == ["src: RuntimeError"]
    assert activity_details(tmp_path, "news_store_failed") == []


def _numbered(count):
    return [art(n, title=f"t{n}") for n in range(count)]


def test_only_saved_batches_are_recorded_and_counted(tmp_path, monkeypatch):
    env = Env(tmp_path)
    real, calls = env.rag.add_news, []

    def add(rows, now):
        calls.append(len(rows))
        if len(calls) == 2:
            raise RuntimeError("embedding down")
        return real(rows, now)

    monkeypatch.setattr(env.rag, "add_news", add)
    old = art(999, published=T0 - KEEP - SMALL)
    assert env.cycle(monkeypatch, old, *_numbered(STORE_BATCH + 3)) == STORE_BATCH
    assert [r["title"] for r in env.rows()] == [f"t{n}" for n in range(STORE_BATCH)]
    assert activity_details(tmp_path, "collected") == [
        f"{STORE_BATCH} articles (0 cleaned, 1 old)"]


def test_nothing_is_recorded_after_the_stop_signal(tmp_path, monkeypatch):
    stop = threading.Event()
    env = Env(tmp_path, stop_event=stop)
    real = env.rag.add_news

    def add(rows, now):
        stored = real(rows, now)
        stop.set()
        return stored

    monkeypatch.setattr(env.rag, "add_news", add)
    env.cycle(monkeypatch, art())
    assert env.rag.count_news() == 1
    assert env.rows() == []
    assert activity_details(tmp_path, "news_record_failed") == []


def test_no_write_turn_is_taken_when_there_is_nothing_new(tmp_path, monkeypatch):
    turns = []

    @contextmanager
    def counting():
        turns.append(1)
        yield

    env = Env(tmp_path, write_scope=counting)
    env.cycle(monkeypatch, art())
    first = len(turns)
    env.clock.advance(timedelta(minutes=30))
    env.cycle(monkeypatch)
    # 試行の記録・健康記録・更新の状態の 3 回。初回はそれに記事の記録が加わる
    assert (first, len(turns) - first) == (4, 3)


class _Ticking:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 10.0
        return self.t


def test_after_one_timeout_the_cycle_does_not_wait_again_and_the_next_one_does(
        tmp_path, monkeypatch):
    env = Env(tmp_path, monotonic=_Ticking())
    add_source(env.conn, "src2", url="https://example.invalid/feed2")
    tries = []

    def deferred(*a):
        tries.append(1)
        raise WriteDeferred()

    monkeypatch.setattr("agentic_fx.store.news_records.insert", deferred)
    articles = _numbered(STORE_BATCH + 1)
    assert env.cycle(monkeypatch, *articles) == 2 * len(articles)
    one_wait = len(tries)
    assert one_wait > 1
    assert activity_details(tmp_path, "news_record_failed") == ["src: _WriteTimeout"]
    env.clock.advance(timedelta(hours=1))
    env.cycle(monkeypatch)
    assert len(tries) == 2 * one_wait


# ---- 7: 掃除 --------------------------------------------------------------

def test_cleanup_removes_the_article_from_rag_but_not_the_record(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.cycle(monkeypatch, art())
    env.clock.advance(KEEP + timedelta(hours=1))
    env.feed = []
    env.cycle(monkeypatch)
    assert env.rag.count_news() == 0
    assert len(env.rows()) == 1


# ---- 9: 古い記事の除外 ----------------------------------------------------

@pytest.mark.parametrize("age,kept", [
    (KEEP - SMALL, True),
    (KEEP, False),
    (KEEP + SMALL, False),
    (-timedelta(hours=5), True),       # 未来の時刻
])
def test_publication_time_boundary(tmp_path, monkeypatch, age, kept):
    env = Env(tmp_path)
    assert env.cycle(monkeypatch, art(published=T0 - age)) == int(kept)
    assert env.rag.count_news() == len(env.rows()) == int(kept)


def test_an_old_article_stays_out_before_and_after_cleanup(tmp_path, monkeypatch):
    env = Env(tmp_path)
    published = T0 - timedelta(hours=1)
    env.cycle(monkeypatch, art(published=published))
    env.clock.advance(KEEP)
    env.cycle(monkeypatch)
    env.clock.advance(timedelta(hours=2))
    env.cycle(monkeypatch)
    env.cycle(monkeypatch)
    assert env.rag.count_news() == 0
    assert activity_details(tmp_path, "collected")[-1] == "0 articles (0 cleaned, 1 old)"


def test_an_old_article_updated_recently_is_not_new(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.cycle(monkeypatch, art(published=T0 - KEEP - SMALL, updated=T0))
    assert env.rag.count_news() == 0


def test_an_undated_article_is_accepted_first_and_kept_out_after_48_hours(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.cycle(monkeypatch, art(updated=T0 - timedelta(days=30)))
    assert env.rag.count_news() == 1
    env.clock.advance(KEEP - SMALL)
    assert env.cycle(monkeypatch) == 1
    env.clock.advance(SMALL)
    assert env.cycle(monkeypatch) == 0
    env.clock.advance(timedelta(hours=1))
    env.cycle(monkeypatch)
    assert env.rag.count_news() == 0


def test_an_article_already_in_rag_keeps_its_first_time_across_deploy(tmp_path, monkeypatch):
    env = Env(tmp_path)
    added = T0 - timedelta(hours=47)
    env.rag.add_news([{"url": "https://example.invalid/a1", "title": "headline",
                       "body": "old body", "source_name": "src"}], added)
    assert env.cycle(monkeypatch, art()) == 1
    assert env.rows()[0]["known_since"] == added.isoformat()
    assert env.added_at("https://example.invalid/a1") == added.isoformat()
    assert env.rag.search_news("x")[0]["body"] == "summary"
    env.clock.advance(timedelta(hours=2))
    env.cycle(monkeypatch)
    env.cycle(monkeypatch)
    assert env.rag.count_news() == 0


def test_recording_recovers_with_the_time_rag_kept(tmp_path, monkeypatch):
    env = Env(tmp_path)

    def boom(*a):
        raise sqlite3.DatabaseError("broken")

    with monkeypatch.context() as patch:
        patch.setattr("agentic_fx.store.news_records.insert", boom)
        for _ in range(3):
            env.cycle(monkeypatch, art())
            env.clock.advance(timedelta(hours=10))
    env.cycle(monkeypatch)
    assert [r["known_since"] for r in env.rows()] == [T0.isoformat()]
    env.clock.advance(timedelta(hours=19))
    env.cycle(monkeypatch)
    env.cycle(monkeypatch)
    assert env.rag.count_news() == 0


@pytest.mark.parametrize("old_last", [True, False])
def test_the_last_of_the_same_id_decides_even_across_batches(tmp_path, monkeypatch, old_last):
    env = Env(tmp_path)
    old = art(0, title="old", published=T0 - KEEP - SMALL)
    new = art(0, title="new", published=T0)
    first, last = (new, old) if old_last else (old, new)
    env.cycle(monkeypatch, first, *_numbered(STORE_BATCH + 1)[1:], last)
    titles = {r["title"] for r in env.rows()}
    assert ("new" in titles) is (not old_last)
    assert "old" not in titles


def test_headlines_differing_only_after_300_are_different(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.cycle(monkeypatch, art(title="t" * 300 + "a"))
    env.clock.advance(KEEP)
    assert env.cycle(monkeypatch, art(title="t" * 300 + "b")) == 1
    rows = env.rows()
    assert len(rows) == 2 and rows[0]["title"] == rows[1]["title"]
    assert rows[0]["title_key"] != rows[1]["title_key"]


def test_web_sources_are_never_excluded(tmp_path, monkeypatch):
    env = Env(tmp_path, fetcher="web")
    env.cycle(monkeypatch, art(rag_id="web:src"),
              art(2, published=T0 - timedelta(days=10)))
    env.clock.advance(KEEP + timedelta(hours=1))
    assert env.cycle(monkeypatch) == 2


def test_a_failed_lookup_excludes_nothing(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.cycle(monkeypatch, art())
    env.clock.advance(KEEP)

    def boom(*a):
        raise sqlite3.DatabaseError("broken")

    monkeypatch.setattr("agentic_fx.store.news_records.known_since", boom)
    assert env.cycle(monkeypatch) == 1


def test_health_counts_what_was_fetched(tmp_path, monkeypatch):
    env = Env(tmp_path)
    assert env.cycle(monkeypatch, art(published=T0 - KEEP - SMALL)) == 0
    record = news_health.read(env.conn, "src").record
    assert (record.last_outcome, record.last_count) == ("ok", 1)


# ---- 10: 旧 DB ------------------------------------------------------------

def test_an_old_database_gains_the_table_once_and_keeps_its_rows(tmp_path):
    conn = connect(tmp_path / "old.db")
    init_db(conn)
    conn.execute("DROP TABLE news_records")
    add_source(conn, "kept")
    conn.commit()

    def schema():
        return [tuple(r) for r in conn.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name")]

    init_db(conn)
    once = schema()
    assert any(r[1] == "news_records" for r in once)
    assert any(r[1] == "ix_news_records_first_seen" for r in once)
    news_records.insert(conn, [news_records.make_record(
        rag_id="id", source_name="kept", title="t", body="b", published=None,
        known_since=T0.isoformat(), now=T0)])
    init_db(conn)
    assert schema() == once
    assert [r[0] for r in conn.execute("SELECT name FROM news_sources")] == ["kept"]
    assert conn.execute("SELECT COUNT(*) FROM news_records").fetchone()[0] == 1


# ---- 取得の境界: 実物の配信から ---------------------------------------------

_ATOM = """<?xml version='1.0' encoding='utf-8'?><feed xmlns='http://www.w3.org/2005/Atom'>
<title>f</title>
<entry><title>updated only</title><link href='https://example.invalid/u'/>
<updated>2026-10-25T09:00:00Z</updated></entry>
<entry><title>both</title><link href='https://example.invalid/b'/>
<published>2026-10-20T09:00:00Z</published><updated>2026-10-25T10:00:00Z</updated></entry>
</feed>""".encode()
_UPDATED = T0.replace(hour=9)
_PUBLISHED = T0.replace(day=20, hour=9)


def test_the_feed_parser_keeps_publication_and_update_times_apart():
    rss_bytes = rss(rss_item("https://example.invalid/r", pub="Sun, 25 Oct 2026 09:00:00 GMT"))
    (from_rss,) = fetchers.parse_feed(rss_bytes, {}, "src")
    assert (from_rss.published, from_rss.updated) == (_UPDATED, None)
    updated_only, both = fetchers.parse_feed(_ATOM, {}, "src")
    assert (updated_only.published, updated_only.updated) == (None, _UPDATED)
    assert (both.published, both.updated) == (_PUBLISHED, None)


def test_the_two_times_survive_the_child_process_boundary(monkeypatch):
    monkeypatch.setattr(_guarded_child, "_download",
                        lambda url: (_ATOM, {}, "https://example.invalid/feed"))
    request = {"fetcher": "feed", "url": "https://example.invalid/feed", "name": "src"}
    sent = _guarded_child.handle({**request, "mode": "articles"})
    updated_only, both = guarded_fetch._articles(json.loads(_guarded_child._encode(sent)))
    assert (updated_only.published, updated_only.updated) == (None, _UPDATED)
    assert (both.published, both.updated) == (_PUBLISHED, None)


def test_the_source_check_still_shows_the_latest_date_of_an_updated_only_feed(monkeypatch):
    monkeypatch.setattr(_guarded_child, "_download",
                        lambda url: (_ATOM, {}, "https://example.invalid/feed"))
    result = _guarded_child.handle({"fetcher": "feed", "url": "https://example.invalid/feed",
                                    "name": "src", "mode": "check"})
    assert result["latest"] == _UPDATED.isoformat()


@pytest.mark.parametrize("zone", ["HST", "JST"])
def test_a_date_in_an_unknown_zone_is_not_used(zone, tmp_path, monkeypatch, caplog):
    pub = f"Sat, 17 Oct 2026 08:00:00 {zone}"
    atom = ("<?xml version='1.0' encoding='utf-8'?><feed xmlns='http://www.w3.org/2005/Atom'>"
            "<title>f</title><entry><title>u</title><link href='https://example.invalid/u'/>"
            f"<updated>{pub}</updated></entry></feed>").encode()
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        (from_rss,) = fetchers.parse_feed(
            rss(rss_item("https://example.invalid/r", pub=pub)), {}, "src")
        (from_atom,) = fetchers.parse_feed(atom, {}, "src")
    for article in (from_rss, from_atom):
        assert (article.published, article.updated) == (None, None)
    assert [zone in r.getMessage() for r in caplog.records] == [True, True]
    # 日付の無い記事と同じく、知ってからの時間で判定する
    env = Env(tmp_path)
    assert env.cycle(monkeypatch, from_rss) == 1
    env.clock.advance(KEEP)
    assert env.cycle(monkeypatch) == 0
