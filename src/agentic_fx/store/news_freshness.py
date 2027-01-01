"""ニュース源の更新が止まったかの判定と、その保存の行。

時刻と前の行と取得した記事から、次の行と知らせる内容を返す。読み書きは呼び出し側が持つ。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

from agentic_fx.datafeed.news_url import NewsInputError, validate_name
from agentic_fx.store import alert_state

PREFIX = alert_state.NEWS_FRESHNESS_PREFIX
MIN_LINE = timedelta(days=4)
MAX_LINE = timedelta(days=60)
EMPTY_LIMIT = timedelta(days=4)
FUTURE_TOLERANCE = timedelta(hours=1)
MIN_DATES = 5
LINE_FACTOR = 3
STATES = ("fresh", "stale", "unknown")


def key(source_id: int) -> str:
    return f"{PREFIX}{int(source_id)}"


@dataclass(frozen=True, slots=True)
class Row:
    changed_at: str | None
    state: str
    newest_at: datetime | None
    line_sec: int | None
    empty_since: datetime | None
    notified: str | None
    checked_at: datetime


@dataclass(frozen=True, slots=True)
class Notice:
    state: str
    days: int | None
    line_days: int | None
    empty: bool


@dataclass(frozen=True, slots=True)
class View:
    state: str
    newest_at: datetime | None
    days: int | None
    checked_at: datetime | None


def _registrable_name(name: str) -> str | None:
    """記録と通知に出してよい名前。登録の文法に合わなければ None。"""
    try:
        validate_name(name)
    except NewsInputError:
        return None
    return name


def label(source) -> str:
    """activity と log で源を指す語。"""
    return _registrable_name(source["name"]) or f"#{int(source['id'])}"


def event_fields(name: str, notice: Notice) -> dict:
    """通知に載せる項目。"""
    return {"name": _registrable_name(name), "state": notice.state, "days": notice.days,
            "line_days": notice.line_days, "empty": int(notice.empty)}


def _dates(articles, now: datetime) -> list[datetime]:
    """使える記事の日時。同じ日時は 1 つ、古い順。"""
    found = set()
    for article in articles:
        when = article.published or article.updated
        if when is not None and when <= now + FUTURE_TOLERANCE:
            found.add(min(when, now))
    return sorted(found)


def _line(dates: list[datetime]) -> timedelta | None:
    if len(dates) < MIN_DATES:
        return None
    gaps = sorted(b - a for a, b in zip(dates, dates[1:]))
    # まとめて出す源のまとまりの間を残し、飛び抜けて古い 1 件の間隔は使わない
    point = gaps[-2]
    return min(max(point * LINE_FACTOR, MIN_LINE), MAX_LINE)


def next_row(previous: Row | None, *, changed_at: str | None, fetcher: str, articles,
             now: datetime) -> tuple[Row, Notice | None]:
    """取得に成功した 1 回分。`previous` が別の `changed_at` のものなら使わない。"""
    now = now.astimezone(timezone.utc)
    if previous is not None and previous.changed_at != changed_at:
        previous = None
    newest = previous.newest_at if previous else None
    line_sec = previous.line_sec if previous else None
    empty_since = previous.empty_since if previous else None
    notified = previous.notified if previous else None
    newest = min(newest, now) if newest else None
    state, days, line_days, empty = "unknown", None, None, False
    # 最新の時刻が無いまま知らせた「止まった」は、0 件が続いたことだけが根拠
    was_empty = notified == "stale" and newest is None
    if fetcher == "feed":
        dates = _dates(articles, now)
        if dates and (newest is None or dates[-1] > newest):
            newest = dates[-1]
            measured = _line(dates)
            if measured is not None:
                line_sec = int(measured.total_seconds())
            elif line_sec is None:
                line_sec = int(MAX_LINE.total_seconds())
        empty_since = None if articles else min(empty_since or now, now)
        if articles and not dates:
            pass  # 届いているが日時が使えない回は、止まったとも戻ったとも言えない
        elif newest is not None:
            line = timedelta(seconds=line_sec)
            state = "stale" if now - newest > line else "fresh"
            days, line_days = (now - newest).days, line.days
        elif empty_since is not None and now - empty_since >= EMPTY_LIMIT:
            state, days, empty = "stale", (now - empty_since).days, True
    notice = None
    if state == "stale" and notified != "stale":
        notice = Notice("stale", days, line_days, empty)
        notified = "stale"
    elif notified == "stale" and (state == "fresh"
                                  or state == "unknown" and was_empty and articles):
        notice = Notice("fresh", None, None, False)
        notified = "fresh"
    return Row(changed_at, state, newest, line_sec, empty_since, notified, now), notice


def encode(row: Row) -> str:
    data = asdict(row)
    data["v"] = 1
    for name in ("newest_at", "empty_since", "checked_at"):
        if data[name] is not None:
            data[name] = data[name].isoformat()
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def _instant(value) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("naive timestamp")
    return parsed.astimezone(timezone.utc)


def parse(raw: str | None) -> Row | None:
    """保存した行。無いか壊れていれば None。"""
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        row = Row(data["changed_at"], data["state"], _instant(data["newest_at"]),
                  data["line_sec"], _instant(data["empty_since"]), data["notified"],
                  _instant(data["checked_at"]))
        line = row.line_sec
        since = (row.newest_at, row.empty_since)
        if (type(data["v"]) is not int or data["v"] != 1
                or row.state not in STATES or row.checked_at is None
                or row.notified not in (None, "fresh", "stale")
                or not (row.changed_at is None or isinstance(row.changed_at, str))
                or not (line is None or type(line) is int
                        and MIN_LINE.total_seconds() <= line <= MAX_LINE.total_seconds())
                or row.newest_at is not None and line is None
                or row.state == "fresh" and row.newest_at is None
                or row.state == "stale" and since == (None, None)
                or any(when is not None and when > row.checked_at for when in since)):
            return None
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return None
    return row


def view(raw: str | None, *, enabled: bool, changed_at: str | None) -> View:
    """一覧に出す状態。無効な源と、有効にし直す前の行は分からないとする。"""
    row = parse(raw) if enabled else None
    if row is None or row.changed_at != changed_at:
        return View("unknown", None, None, None)
    since = row.newest_at or row.empty_since
    days = (row.checked_at - since).days if since else None
    return View(row.state, row.newest_at, days, row.checked_at)


def read_view(conn: sqlite3.Connection, source) -> View:
    """源の行 (id・enabled・changed_at) の今の保存の状態。読むだけ。

    ``changed_at`` の列がまだ無い DB の行は分からないとする。
    """
    if "changed_at" not in source.keys():
        return View("unknown", None, None, None)
    enabled = bool(source["enabled"])
    raw = alert_state.get(conn, key(source["id"])) if enabled else None
    return view(raw, enabled=enabled, changed_at=source["changed_at"])
