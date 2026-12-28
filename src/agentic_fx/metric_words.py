"""人間向けの成績行に添える項目 (勝率・max DD・kill switch 回数・DD 作動回数) の語と桁。

語と桁はここを正本とする。afx-ops の `afx_ops/metric_words.py` は別パッケージなので
同じリテラルの写しを持ち、一致は test が `ast` で確かめる。agent 向けの面では使わない。"""
from __future__ import annotations

import math

WIN_RATE_LABEL = "勝率"
MAX_DD_LABEL = "max DD"
KILL_SWITCH_LABEL = "kill switch"
KILL_SWITCH_UNIT = "回"
DD_TRIPS_LABEL = "DD 作動"
DD_TRIPS_UNIT = "回 (記録のみ)"
PERCENT_FORMAT = "{:.1f}%"


def _is_finite_number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _percent(value: object) -> str | None:
    if not _is_finite_number(value):
        return None
    return PERCENT_FORMAT.format(value * 100)


def spread_item(metrics: dict) -> str | None:
    """計算に使った spread の内訳。確認画面の文字数に限りがあるので 1 項目に収め、区間は代用があるときだけ出す。"""
    fallback = metrics.get("spread_fallback_bars")
    if type(fallback) is not int:
        return None
    text = (f"spread 足{metrics.get('spread_observed_bars', 0)}"
            f"/設定{metrics.get('spread_configured_bars', 0)}/代用{fallback}本")
    configured = metrics.get("spread_configured_pips")
    if type(configured) in (int, float) and math.isfinite(configured):
        text += f" 設定値{configured:g}pips"
    if fallback:
        text += f" 代用{metrics.get('spread_fallback_runs', 0)}区間"
        first, last = metrics.get("spread_fallback_first_at"), metrics.get("spread_fallback_last_at")
        if type(first) is str and type(last) is str:
            text += f" {first[:10]}〜{last[:10]}(UTC)"
    return text


def spread_short(metrics: dict) -> str | None:
    """比較の行に添える短い形。画面の数に上限があるので、代用の本数だけを出す。"""
    fallback = metrics.get("spread_fallback_bars")
    return f"spread代用{fallback}本" if type(fallback) is int else None


def metric_items(metrics: object) -> list[str]:
    """勝率・max DD・kill switch 回数・DD 作動回数のうち、読める項目だけを順に返す。
    鍵が無い (旧 payload)・型が違う項目は黙って省く。"""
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
    coverage = spread_item(metrics)
    if coverage is not None:
        items.append(coverage)
    return items
