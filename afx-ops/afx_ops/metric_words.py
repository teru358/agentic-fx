"""成績行に添える項目 (勝率・max DD・kill switch 回数・DD 作動回数) の語と桁。

daemon 側 `agentic_fx/metric_words.py` の写し。別パッケージなので import せず、
リテラルの一致は daemon 側の test が `ast` で確かめる。"""
from __future__ import annotations

import math

WIN_RATE_LABEL = "勝率"
MAX_DD_LABEL = "max DD"
KILL_SWITCH_LABEL = "kill switch"
KILL_SWITCH_UNIT = "回"
DD_TRIPS_LABEL = "DD 作動"
DD_TRIPS_UNIT = "回 (記録のみ)"
PERCENT_FORMAT = "{:.1f}%"


def _percent(value: object) -> str | None:
    if type(value) in (int, float) and math.isfinite(value):
        return PERCENT_FORMAT.format(value * 100)
    return None


def metric_items(metrics: object) -> list[str]:
    """読める項目だけを 勝率・max DD・kill switch の順で返す。鍵が無い・型が違う項目は省く。"""
    if not isinstance(metrics, dict):
        return []
    items: list[str] = []
    win_rate = _percent(metrics.get("win_rate"))
    if win_rate is not None:
        items.append(f"{WIN_RATE_LABEL} {win_rate}")
    max_dd = _percent(metrics.get("max_drawdown"))
    if max_dd is not None:
        items.append(f"{MAX_DD_LABEL} {max_dd}")
    latches = metrics.get("kill_switch_latches")
    if type(latches) is int and latches >= 0:
        items.append(f"{KILL_SWITCH_LABEL} {latches}{KILL_SWITCH_UNIT}")
    trips = metrics.get("dd_trips")
    if type(trips) is int and trips >= 0:
        items.append(f"{DD_TRIPS_LABEL} {trips}{DD_TRIPS_UNIT}")
    fallback = metrics.get("spread_fallback_bars")
    if type(fallback) is int:
        items.append(f"spread 代用 {fallback}本 / 設定値 {metrics.get('spread_configured_bars', 0)}本"
                     f" / 足の値 {metrics.get('spread_observed_bars', 0)}本")
        items.append(f"連続 {metrics.get('spread_fallback_runs', 0)}区間")
        first, last = metrics.get("spread_fallback_first_at"), metrics.get("spread_fallback_last_at")
        if first is not None and last is not None:
            items.append(f"代用 {first} 〜 {last}")
        configured = metrics.get("spread_configured")
        if type(configured) in (int, float) and math.isfinite(configured):
            items.append(f"spread 設定 {configured:g}")
    return items
