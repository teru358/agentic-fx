"""`afx_market` の中身: 最新の相場の見取り図。記録を読むだけで、計算し直さない。

返すのは固定語・数値・時刻・通貨と銘柄の名前だけ。
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta, timezone, tzinfo

from agentic_fx.core.market_hours import is_market_open, open_time_between
from agentic_fx.store import market_maps

STALE_AFTER = timedelta(hours=3)
NOTE = "今の状態の説明で、予測ではない。未採点"
ZONES_NAME = "取引の多い価格帯 (近似。建玉ではない)"
CURRENT, STALE, CLOSED = "現在", "古い", "閉場中。最後の状態"
_PERIODS = ("4h", "24h", "5d")
_TIMEFRAMES = ("1d", "4h", "1h")
_HOUR = timedelta(hours=1)
_MISSING = {
    "not_configured": "market_map.symbols が空なので、見取り図は作りません",
    "source_disabled": "MT5 の価格 (datafeed.mt5) が使えない設定なので、見取り図は作りません",
    "no_table": "見取り図の表がありません。daemon の版を確かめてください",
    "not_created_yet": "見取り図はまだ作られていません",
}
#: 応答に出る固定の文。読み手の側は、伏せ字の整形で字を変えずにそのまま出す
FIXED_TEXTS = frozenset({NOTE, ZONES_NAME, CURRENT, STALE, CLOSED, *_MISSING.values()})


def _times(value: str, zone: tzinfo) -> dict:
    t = datetime.fromisoformat(value)
    return {"local": t.astimezone(zone).isoformat(), "utc": t.astimezone(timezone.utc).isoformat()}


def _rounded(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)


def _percent(value: float | None) -> float | None:
    return None if value is None else round(value * 100, 4)


def _cross(entry: dict) -> dict:
    return {"change_pct": _percent(entry["change"]),
            "vs_usual": _rounded(entry["standardized"], 2)}


def _day_before(end: datetime) -> datetime:
    """開場している時間で 24 時間前に終わった足の終わり。"""
    t, count = end, 25
    while count:
        t -= _HOUR
        if is_market_open(t):
            count -= 1
    return t + _HOUR


def _strength(row: dict, before: dict | None, zone: tzinfo) -> dict:
    result = row["result"]
    if before is not None and before["rules_version"] != row["rules_version"]:
        before = None
    out = {}
    for label in _PERIODS:
        period, crosses = result["strength"][label], result["crosses"][label]
        ranking = period["ranking"]
        entry: dict = {"included": period["included"], "unknown": period["unknown"]}
        extremes = None
        if ranking is None:
            entry |= {"ranking": None, "reason": "fewer_than_5_currencies"}
        else:
            previous = None
            if before is not None:
                then = before["result"]["strength"][label]
                if then["ranking"] is not None and then["included"] == period["included"]:
                    previous = then["ranking"]
                    entry["compared_with"] = _times(before["last_bar_at"], zone)
            entry["ranking"] = []
            for place, currency in enumerate(ranking):
                item = {"currency": currency,
                        "value_pct": _percent(period["strength"][currency])}
                if previous is not None:
                    item["rank_change"] = previous.index(currency) - place
                entry["ranking"].append(item)
            extremes = ranking[0] + ranking[-1]
            entry["strongest_weakest"] = {"pair": extremes, **_cross(crosses[extremes])}
        entry["traded"] = {pair: _cross(value) for pair, value in crosses.items()
                           if pair in result["profiles"]}
        out[label] = entry
    return out


def _trends(trends: dict) -> dict:
    return {pair: {**{frame: {"direction": entry[frame]["direction"],
                              "flow": _rounded(entry[frame]["flow"], 2),
                              "position_pct": _rounded(entry[frame]["position"], 1)}
                      for frame in _TIMEFRAMES},
                   "alignment": entry["alignment"]}
            for pair, entry in trends.items()}


def _zones(profiles: dict) -> dict:
    pairs = {pair: entry if "zones" not in entry else
             {"zones": [{"lower": round(z["lower"], 6), "upper": round(z["upper"], 6)}
                        for z in entry["zones"]]}
             for pair, entry in profiles.items()}
    return {"name": ZONES_NAME, "pairs": pairs}


def market_map(conn: sqlite3.Connection, check: Callable[[], None], *, configured: bool, fetching: bool,
               now: datetime, zone: tzinfo = timezone.utc) -> dict:
    """古い (最後の足が 3 時間以上前) ときは強弱を出さない。閉場中は、開場している時間で数える。
    時刻は `zone` (利用者の時間帯) と UTC の両方で返す。"""
    def missing(state: str) -> dict:
        return {"state": state, "message": _MISSING[state]}

    if not configured:
        return missing("not_configured")
    if not market_maps.table_exists(conn):
        return missing("no_table")
    row = market_maps.latest(conn)
    if row is None:
        return missing("not_created_yet" if fetching else "source_disabled")
    check()
    last = datetime.fromisoformat(row["last_bar_at"])
    market_open = is_market_open(now)
    age = now - last if market_open else open_time_between(last, now)
    state = STALE if age >= STALE_AFTER else CURRENT if market_open else CLOSED
    result = row["result"]
    out = {"state": state, "market_open": market_open, "note": NOTE,
           "as_of": _times(row["last_bar_at"], zone),
           "created_at": _times(row["created_at"], zone),
           "rules_version": row["rules_version"]}
    if state != STALE:
        before = market_maps.at(conn, _day_before(last).isoformat())
        out["strength"] = _strength(row, before, zone)
    out["trends"] = _trends(result["trends"])
    out["price_zones"] = _zones(result["profiles"])
    return out
