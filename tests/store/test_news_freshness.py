"""ニュース源の更新が止まったかの判定 (純粋な計算) と保存の行。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.datafeed.fetchers import Article
from agentic_fx.store import alert_state, news_freshness as nf

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
HOUR, DAY = timedelta(hours=1), timedelta(days=1)
CHANGED = "2026-01-01T00:00:00+00:00"


def art(when: datetime | None, updated: datetime | None = None) -> Article:
    return Article(url="https://example.invalid/a", title="t", body="b",
                   published=when, source_name="s", updated=updated)


def feed(*ages: timedelta, now: datetime = NOW) -> list[Article]:
    return [art(now - a) for a in ages]


def step(prev, articles, now=NOW, fetcher="feed", changed=CHANGED):
    return nf.next_row(prev, changed_at=changed, fetcher=fetcher, articles=articles, now=now)


def every(gap: timedelta, count: int, newest_age: timedelta = timedelta(0), now=NOW):
    return feed(*(newest_age + gap * i for i in range(count)), now=now)


def test_hourly_feed_gets_the_four_day_floor():
    row, notice = step(None, every(HOUR, 30))
    assert (row.state, row.line_sec, notice) == ("fresh", 4 * 86400, None)
    assert row.newest_at == NOW


def test_monthly_feed_gets_three_times_its_interval():
    row, _ = step(None, every(30 * DAY, 8))
    assert (row.state, row.line_sec) == ("fresh", 60 * 86400)
    row, _ = step(None, every(15 * DAY, 8))
    assert row.line_sec == 45 * 86400


def test_one_very_old_article_does_not_stretch_the_line():
    ages = [DAY * 2 * i for i in range(5)] + [900 * DAY]
    row, _ = step(None, feed(*ages))
    assert row.line_sec == 6 * 86400


def test_line_uses_the_second_longest_interval():
    # 間隔は 1 日が 8 本と 10 日が 1 本
    ages = [DAY * i for i in range(9)] + [18 * DAY]
    row, _ = step(None, feed(*ages))
    assert row.line_sec == 4 * 86400


def test_same_instant_counts_once_and_fewer_than_five_cannot_be_measured():
    articles = every(DAY, 4) + every(DAY, 4)
    row, _ = step(None, articles)
    assert row.line_sec == 60 * 86400


def test_updated_is_used_only_without_published():
    row, _ = step(None, [art(None, NOW - DAY), art(NOW - 3 * DAY, NOW)])
    assert row.newest_at == NOW - DAY


def test_slightly_future_is_now_and_far_future_is_ignored():
    row, _ = step(None, [art(NOW + timedelta(minutes=50)), art(NOW + 2 * HOUR)])
    assert row.newest_at == NOW
    row, notice = step(None, [art(NOW + 2 * HOUR), art(NOW + 30 * DAY)])
    assert (row.state, row.newest_at, notice) == ("unknown", None, None)
    # 先の日時だけが混ざっても、過去の日時で判断する
    row, _ = step(None, [art(NOW + 30 * DAY), art(NOW - 100 * DAY)])
    assert row.state == "stale"


def test_web_and_undated_sources_are_unknown():
    for fetcher, articles in (("web", []), ("web", every(DAY, 6, 100 * DAY)),
                              ("feed", [art(None)])):
        row, notice = step(None, articles, fetcher=fetcher)
        assert (row.state, notice) == ("unknown", None)


def test_empty_source_without_history_is_stale_after_four_days():
    row, notice = step(None, [])
    assert (row.state, row.empty_since, notice) == ("unknown", NOW, None)
    row, notice = step(row, [], now=NOW + 4 * DAY - HOUR)
    assert (row.state, notice) == ("unknown", None)
    row, notice = step(row, [], now=NOW + 4 * DAY)
    assert row.state == "stale"
    assert notice == nf.Notice("stale", days=4, line_days=None, empty=True)


def test_articles_end_the_empty_run():
    row, _ = step(None, [])
    row, _ = step(row, [art(None)], now=NOW + 3 * DAY)
    assert row.empty_since is None
    row, notice = step(row, [], now=NOW + 5 * DAY)
    assert (row.state, notice) == ("unknown", None)


def test_monthly_source_going_empty_waits_for_its_line():
    row, _ = step(None, every(15 * DAY, 8))
    row, notice = step(row, [], now=NOW + 45 * DAY)
    assert (row.state, notice) == ("fresh", None)
    row, notice = step(row, [], now=NOW + 45 * DAY + HOUR)
    assert notice == nf.Notice("stale", days=45, line_days=45, empty=False)


def test_line_is_kept_while_the_newest_article_does_not_advance():
    five = every(DAY, 5)
    row, _ = step(None, five)
    assert row.line_sec == 4 * 86400
    later, notice = step(row, five[:4], now=NOW + DAY)
    assert (later.line_sec, later.state, notice) == (4 * 86400, "fresh", None)
    stale, _ = step(later, five[:4], now=NOW + 5 * DAY)
    assert stale.state == "stale"
    back, notice = step(stale, five[:3], now=NOW + 6 * DAY)
    assert (back.state, back.line_sec, notice) == ("stale", 4 * 86400, None)
    # 最新が同じなら、間隔の広い中身に替わっても測り直さない
    sparse, _ = step(row, every(10 * DAY, 6), now=NOW + DAY)
    assert sparse.line_sec == 4 * 86400
    # 最新が後ろに下がっても、古くはしない
    older, _ = step(row, every(DAY, 8, 3 * DAY))
    assert (older.newest_at, older.line_sec) == (NOW, 4 * 86400)


def test_advancing_without_enough_dates_keeps_the_stored_line():
    row, _ = step(None, every(DAY, 8))
    row, _ = step(row, feed(-HOUR / 2, now=NOW + DAY), now=NOW + DAY)
    assert row.line_sec == 4 * 86400


def test_clock_going_back_pulls_stored_times_to_now():
    row, _ = step(None, every(DAY, 6))
    back, _ = step(row, [], now=NOW - 10 * DAY)
    assert back.newest_at == NOW - 10 * DAY
    row, _ = step(None, [])
    back, _ = step(row, [], now=NOW - DAY)
    assert back.empty_since == NOW - DAY


OLD = every(HOUR, 6, 10 * DAY)
NEW = every(HOUR, 6)
UNDATED = [art(None)]


@pytest.mark.parametrize(("events", "expected"), [
    ([OLD, OLD, OLD], ["stale", None, None]),
    ([NEW, NEW], [None, None]),
    ([OLD, NEW, NEW], ["stale", "fresh", None]),
])
def test_state_changes_are_told_once(events, expected):
    row, told = None, []
    for articles in events:
        # 保存した行を読み直しても (再起動) 同じ
        row = nf.parse(nf.encode(row)) if row else None
        row, notice = step(row, articles)
        told.append(notice.state if notice else None)
    assert told == expected


def test_unknown_in_between_does_not_repeat_the_notice():
    row, notice = step(None, OLD)
    assert notice.state == "stale"
    row, notice = step(row, UNDATED, now=NOW + DAY)
    assert (row.state, notice) == ("unknown", None)
    row, notice = step(row, OLD, now=NOW + 2 * DAY)
    assert (row.state, notice) == ("stale", None)


def test_reenabled_source_starts_over():
    row, _ = step(None, OLD)
    again, notice = step(row, OLD, changed="2026-11-01T00:00:00+00:00")
    assert notice.state == "stale"
    fresh, _ = step(None, NEW)
    again, _ = step(fresh, [], changed="x")
    assert (again.newest_at, again.state) == (None, "unknown")


def test_row_round_trips_and_broken_values_are_dropped():
    row, _ = step(None, OLD)
    assert nf.parse(nf.encode(row)) == row
    good = json.loads(nf.encode(row))
    for raw in ("", "x", "[]", "null", json.dumps({**good, "v": 2}),
                json.dumps({**good, "state": "odd"}), json.dumps({**good, "newest_at": 5}),
                json.dumps({**good, "newest_at": "2026-01-01T00:00:00"}),
                json.dumps({**good, "line_sec": -1}), json.dumps({**good, "line_sec": True}),
                json.dumps({**good, "line_sec": 10**30}),
                json.dumps({**good, "notified": "?"}),
                json.dumps({**good, "line_sec": None}),
                json.dumps({k: v for k, v in good.items() if k != "checked_at"})):
        assert nf.parse(raw) is None, raw


def test_alert_state_accepts_the_key():
    alert_state._check(nf.key(3))
    with pytest.raises(ValueError):
        alert_state._check("news_source_freshness.")


def test_view_ignores_disabled_missing_and_outdated_rows():
    row, _ = step(None, OLD)
    raw = nf.encode(row)
    assert nf.view(raw, enabled=True, changed_at=CHANGED) == nf.View(
        "stale", row.newest_at, 10, NOW)
    assert nf.view(raw, enabled=False, changed_at=CHANGED) == nf.View("unknown", None, None, None)
    assert nf.view(raw, enabled=True, changed_at="x") == nf.View("unknown", None, None, None)
    assert nf.view(None, enabled=True, changed_at=CHANGED) == nf.View("unknown", None, None, None)
    assert nf.view("{", enabled=True, changed_at=CHANGED) == nf.View("unknown", None, None, None)


def test_rows_with_impossible_values_are_dropped():
    row, _ = step(None, NEW)
    good = json.loads(nf.encode(row))
    later = (NOW + DAY).isoformat()
    for change in ({"line_sec": 0}, {"line_sec": 4 * 86400 - 1}, {"line_sec": 60 * 86400 + 1},
                   {"v": True}, {"v": 1.0}, {"newest_at": None, "line_sec": None},
                   {"state": "stale", "newest_at": None, "line_sec": None},
                   {"newest_at": later}, {"empty_since": later}):
        assert nf.parse(json.dumps({**good, **change})) is None, change
    for line in (4 * 86400, 60 * 86400):
        assert nf.parse(json.dumps({**good, "line_sec": line})) is not None


def test_a_source_row_without_changed_at_column_is_unknown():
    assert nf.read_view(None, {"id": 1, "enabled": 1}) == nf.View("unknown", None, None, None)


def test_weekly_batches_are_not_reported_as_stopped():
    # 週に 1 回、分単位でずれた 5 本。配信には 15 本残る
    start = NOW - 30 * 7 * DAY
    published = [start + 7 * DAY * week + timedelta(minutes=3 * i)
                 for week in range(40) for i in range(5)]
    row, told, now = None, [], start + 3 * 7 * DAY + HOUR
    while now < start + 38 * 7 * DAY:
        row, notice = step(row, [art(when) for when in
                                 [w for w in published if w <= now][-15:]], now=now)
        told += [notice] if notice else []
        now += 6 * HOUR
    assert (told, row.line_sec) == ([], 21 * 86400 - 36 * 60)


def test_hourly_feed_with_one_article_from_300_days_ago_keeps_four_days():
    row, _ = step(None, every(HOUR, 30) + feed(300 * DAY))
    assert row.line_sec == 4 * 86400


def test_articles_arriving_end_a_notice_for_an_empty_source():
    row, _ = step(None, [])
    row, notice = step(row, [], now=NOW + 5 * DAY)
    assert notice.empty
    row, notice = step(row, UNDATED, now=NOW + 6 * DAY)
    assert (row.state, notice) == ("unknown", nf.Notice("fresh", None, None, False))
    row, notice = step(row, UNDATED, now=NOW + 7 * DAY)
    assert notice is None
    row, notice = step(row, [], now=NOW + 8 * DAY)
    assert notice is None
    row, notice = step(row, [], now=NOW + 12 * DAY)
    assert notice == nf.Notice("stale", days=4, line_days=None, empty=True)


def test_old_articles_after_an_empty_notice_are_not_a_recovery():
    row, _ = step(None, [])
    row, _ = step(row, [], now=NOW + 5 * DAY)
    row, notice = step(row, OLD, now=NOW + 6 * DAY)
    assert (row.state, notice) == ("stale", None)


@pytest.mark.parametrize("articles", [UNDATED, [art(NOW + 400 * DAY)]])
def test_articles_without_usable_dates_are_unknown_and_tell_nothing(articles):
    row, _ = step(None, NEW)
    later, notice = step(row, articles, now=NOW + 30 * DAY)
    assert (later.state, later.notified, notice) == ("unknown", None, None)
    assert (later.newest_at, later.line_sec) == (row.newest_at, row.line_sec)
    stale, _ = step(None, OLD)
    kept, notice = step(stale, articles, now=NOW + DAY)
    assert (kept.state, kept.notified, notice) == ("unknown", "stale", None)
    # 0 件の回は保存した時刻と線で判断する
    empty, notice = step(later, [], now=NOW + 31 * DAY)
    assert (empty.state, notice.state) == ("stale", "stale")
