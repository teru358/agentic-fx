"""収集を通した、更新が止まった源の記録と通知。"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import timedelta
from email.utils import format_datetime
from pathlib import Path

import pytest

from agentic_fx.datafeed import _guarded_child, guarded_fetch
from agentic_fx.datafeed.fetchers import parse_feed
from agentic_fx.ops.events import EventSchemaError, EventStore
from agentic_fx.store import alert_state, news_freshness, news_sources

from tests.datafeed.news_support import (
    T0, activity_details, activity_lines, add_source, make_env, rss, rss_item)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "afx-ops"))

from afx_ops.gate.render import render_event, wants_ops_event  # noqa: E402
from afx_ops.notify.payload import PayloadError, encode_event  # noqa: E402

DAY = timedelta(days=1)
SECRET_URL = "https://example.invalid/feed?token=sekret-value"


def entries(*ages: timedelta, title: str = "secret headline", base=T0):
    items = [rss_item(f"https://example.invalid/{i}", title=title,
                      pub=format_datetime(base - age)) for i, age in enumerate(ages)]
    return parse_feed(rss(*items), {}, "src")


OLD = entries(*(10 * DAY + timedelta(hours=i) for i in range(6)))


def serve(monkeypatch, outcome):
    """以後の取得は outcome (記事の list、例外、呼ぶと記事を返すもの) を返す。"""
    def fetch(url, name, *, timeout_sec):
        value = outcome() if callable(outcome) else outcome
        if isinstance(value, BaseException):
            raise value
        return value
    monkeypatch.setattr("agentic_fx.datafeed.fetchers.fetch_feed", fetch)


def stored(conn, source_id):
    return news_freshness.parse(alert_state.get(conn, news_freshness.key(source_id)))


def events(conn):
    return [(r["code"], r["ref"], json.loads(r["fields_json"]))
            for r in conn.execute("SELECT * FROM ops_events ORDER BY id")]


def env(tmp_path, monkeypatch, outcome, name="src"):
    conn, rag, clock, collector = make_env(tmp_path)
    source_id = add_source(conn, name=name, url=SECRET_URL)
    serve(monkeypatch, outcome)
    return conn, rag, clock, collector, source_id


def test_old_only_feed_is_stale_and_told_once(tmp_path, monkeypatch):
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch, OLD)
    assert collector.collect() == 0
    assert stored(conn, sid).state == "stale"
    expected = [("news_source_freshness", f"news:{sid}",
                 {"name": "src", "state": "stale", "days": 10, "line_days": 4, "empty": 0})]
    assert events(conn) == expected
    assert activity_details(tmp_path, "news_source_stale") == ["src: 10 日"]
    clock.advance(DAY)
    collector.collect()
    assert events(conn) == expected
    assert stored(conn, sid).checked_at == clock.now()


def test_recovery_is_told_and_nothing_secret_leaves(tmp_path, monkeypatch):
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch, OLD)
    collector.collect()
    clock.advance(DAY)
    serve(monkeypatch, entries(timedelta(0), base=clock.now()))
    assert collector.collect() == 1
    assert events(conn)[-1][2] == {"name": "src", "state": "fresh", "days": None,
                                   "line_days": None, "empty": 0}
    assert activity_details(tmp_path, "news_source_recovered") == ["src"]
    written = json.dumps(events(conn)) + "".join(
        line for line in activity_lines(tmp_path) if "news_source_" in line)
    for secret in ("sekret", "example.invalid", "headline"):
        assert secret not in written


def test_empty_feed_is_told_after_four_days(tmp_path, monkeypatch):
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch, [])
    collector.collect()
    clock.advance(4 * DAY)
    collector.collect()
    assert [f for _c, _r, f in events(conn)] == [
        {"name": "src", "state": "stale", "days": 4, "line_days": None, "empty": 1}]


def test_failed_fetch_leaves_the_row(tmp_path, monkeypatch):
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch, OLD)
    collector.collect()
    before = alert_state.get(conn, news_freshness.key(sid))
    clock.advance(DAY)
    serve(monkeypatch, OSError("down"))
    collector.collect()
    assert alert_state.get(conn, news_freshness.key(sid)) == before


@pytest.mark.parametrize("toggles", [[False], [False, True]])
def test_source_changed_during_the_fetch_is_not_written(tmp_path, monkeypatch, toggles):
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch, OLD)

    def change():
        for enabled in toggles:
            news_sources.set_enabled(conn, sid, enabled, now=clock.now())
        return OLD

    serve(monkeypatch, change)
    collector.collect()
    assert alert_state.get(conn, news_freshness.key(sid)) is None
    assert events(conn) == []


def test_reenabled_source_is_told_again(tmp_path, monkeypatch):
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch, OLD)
    collector.collect()
    clock.advance(DAY)
    news_sources.set_enabled(conn, sid, False, now=clock.now())
    news_sources.set_enabled(conn, sid, True, now=clock.now())
    collector.collect()
    assert [f["state"] for _c, _r, f in events(conn)] == ["stale", "stale"]


def test_row_and_notice_are_written_together_and_collection_goes_on(tmp_path, monkeypatch):
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch, OLD)

    def refuse(self, *args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(EventStore, "insert", refuse)
    collector.collect()
    assert alert_state.get(conn, news_freshness.key(sid)) is None
    assert events(conn) == []
    assert activity_details(tmp_path, "news_source_stale") == []
    assert activity_details(tmp_path, "collected") != []
    row = news_sources.list_all(conn)[0]
    assert conn.execute("SELECT value FROM alert_state WHERE key=?",
                        (f"news_source_health.{row['name']}",)).fetchone() is not None


def test_articles_are_kept_when_the_row_cannot_be_written(tmp_path, monkeypatch):
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch,
                                           entries(timedelta(hours=1)))
    monkeypatch.setattr(news_freshness, "next_row",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert collector.collect() == 1
    assert len(rag.added) == 1


def test_unreadable_row_is_not_replaced_and_does_not_repeat(tmp_path, monkeypatch):
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch, OLD)
    collector.collect()
    before = alert_state.get(conn, news_freshness.key(sid))
    clock.advance(DAY)
    with monkeypatch.context() as patch:
        real = alert_state.get

        def unreadable(c, key):
            if key.startswith(news_freshness.PREFIX):
                raise sqlite3.OperationalError("disk I/O error")
            return real(c, key)

        patch.setattr(alert_state, "get", unreadable)
        collector.collect()
    assert alert_state.get(conn, news_freshness.key(sid)) == before
    collector.collect()
    assert len(events(conn)) == 1


def test_broken_row_starts_over(tmp_path, monkeypatch):
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch, OLD)
    alert_state.set(conn, news_freshness.key(sid), "{", now=T0)
    collector.collect()
    assert stored(conn, sid).state == "stale"


def test_store_failure_still_updates_the_row(tmp_path, monkeypatch):
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch,
                                           entries(timedelta(hours=1)))

    def broken(articles, now):
        raise RuntimeError("rag down")

    rag.add_news = broken
    collector.collect()
    assert stored(conn, sid).state == "fresh"


def test_name_outside_the_grammar_is_left_out_of_the_notice(tmp_path, monkeypatch):
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch, OLD, name="古い 源")
    collector.collect()
    [(_code, _ref, fields)] = events(conn)
    assert fields["name"] is None
    assert _text(conn).startswith(f"[ニュース]\n#{sid} - 更新が止まっています\n")


def _event(conn):
    row = conn.execute("SELECT * FROM ops_events ORDER BY id DESC LIMIT 1").fetchone()
    return {"id": row["id"], "ts": row["ts"], "code": row["code"], "ref": row["ref"],
            "fields": json.loads(row["fields_json"])}


def _text(conn):
    return render_event(_event(conn)).content


def test_notices_reach_the_bot_as_fixed_sentences(tmp_path, monkeypatch):
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch, OLD, name="boj")
    collector.collect()
    assert _text(conn) == ("[ニュース]\nboj - 更新が止まっています\n最新の記事は 10 日前、"
                           "ふだんの線は 4 日。続けるか止めるかを決めてください。")
    event = _event(conn)
    assert wants_ops_event(encode_event(event), "default")
    serve(monkeypatch, entries(timedelta(0)))
    collector.collect()
    assert _text(conn) == "[ニュース]\nboj - 更新が戻りました"
    empty = {**event, "fields": {**event["fields"], "empty": 1, "line_days": None, "days": 5}}
    assert render_event(empty).content == ("[ニュース]\nboj - 記事が届いていません\n"
                                           "記事が 1 件も届かない状態が 5 日続いています。")


@pytest.mark.parametrize("change", [
    {"url": "x"}, {"name": "two words"}, {"name": 5}, {"empty": True}, {"empty": 2},
    {"days": -1}, {"days": 1_000_000}, {"line_days": -1}, {"line_days": 1_000_000},
    {"state": "other"}, {"state": None}])
def test_unknown_or_unsafe_fields_are_refused(tmp_path, change):
    conn = make_env(tmp_path)[0]
    fields = {"name": "src", "state": "stale", "days": 1, "line_days": 4, "empty": 0}
    event = {"id": 1, "ts": "2026-10-11T00:00:00+00:00", "code": "news_source_freshness",
             "ref": "news:1", "fields": {**fields, **change}}
    with pytest.raises(PayloadError):
        encode_event(event)
    with pytest.raises(EventSchemaError):
        EventStore(conn, wall_clock=lambda: T0).insert(
            "news_source_freshness", "news:1", event["fields"])
    with pytest.raises(PayloadError):
        encode_event({**event, "fields": fields, "ref": "news:x"})


def test_an_updated_only_feed_is_dated_across_the_child_process(tmp_path, monkeypatch):
    atom = ("<?xml version='1.0' encoding='utf-8'?><feed xmlns='http://www.w3.org/2005/Atom'>"
            "<title>f</title><entry><title>u</title><link href='https://example.invalid/u'/>"
            "<updated>2026-10-20T08:00:00+09:00</updated></entry></feed>").encode()
    monkeypatch.setattr(_guarded_child, "_download",
                        lambda url: (atom, {}, "https://example.invalid/feed"))
    sent = _guarded_child.handle({"fetcher": "feed", "url": "https://example.invalid/feed",
                                  "name": "src", "mode": "articles"})
    received = guarded_fetch._articles(json.loads(_guarded_child._encode(sent)))
    conn, _rag, _clock, collector, sid = env(tmp_path, monkeypatch, received)
    collector.collect()
    assert stored(conn, sid).newest_at.isoformat() == "2026-10-19T23:00:00+00:00"


def test_a_broken_threshold_does_not_keep_a_live_source_stale(tmp_path, monkeypatch):
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch, OLD)
    collector.collect()
    key = news_freshness.key(sid)
    data = json.loads(alert_state.get(conn, key))
    alert_state.set(conn, key, json.dumps({**data, "line_sec": 0}), now=T0)
    clock.advance(DAY)
    serve(monkeypatch, entries(timedelta(hours=1), base=clock.now()))
    collector.collect()
    assert stored(conn, sid).state == "fresh"


def test_a_name_outside_the_grammar_is_not_written_to_activity_or_log(
        tmp_path, monkeypatch, caplog):
    name = "https://example.invalid/?k=namecanary"
    conn, rag, clock, collector, sid = env(tmp_path, monkeypatch, OLD, name=name)
    collector.collect()
    clock.advance(DAY)
    serve(monkeypatch, entries(timedelta(0), base=clock.now()))
    collector.collect()
    lines = [line for line in activity_lines(tmp_path)
             if line.split("\t")[2] in ("news_source_stale", "news_source_recovered")]
    assert [line.split("\t")[3] for line in lines] == [f"#{sid}: 10 日", f"#{sid}"]
    monkeypatch.setattr(news_freshness, "next_row",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    caplog.clear()
    collector.collect()
    warned = [r.getMessage() for r in caplog.records if "freshness" in r.getMessage()]
    assert warned == [f"news source #{sid} freshness update failed (RuntimeError)"]
