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
MONTH_DAYS = 30.44
ESTIMATE_MIN_DAYS = 60
ESTIMATE_NOTE = "(足の数から概算)"
TIMEFRAME_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440}


def _percent(value: object) -> str | None:
    if type(value) in (int, float) and math.isfinite(value):
        return PERCENT_FORMAT.format(value * 100)
    return None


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
    coverage = spread_item(metrics)
    if coverage is not None:
        items.append(coverage)
    return items


def _count(value: object, least: int = 0) -> bool:
    # 桁が多すぎる値は表示も割り算もできないので読めない扱い
    return type(value) is int and least <= value < 10 ** 9


def _timeframe(value: object) -> str | None:
    return value if type(value) is str and value in TIMEFRAME_MINUTES else None


def timeframe_text(eval_timeframe: object, base_interval: object) -> str | None:
    """検証の時間足。決まった足の名前だけを出す。"""
    judged, replayed = _timeframe(eval_timeframe), _timeframe(base_interval)
    if judged and replayed:
        return f"{judged} 足で判断 (再生は {replayed} 足)"
    if judged:
        return f"{judged} 足で判断"
    return f"再生は {replayed} 足" if replayed else None


def frequency_items(metrics: object, eval_timeframe: object = None) -> list[str]:
    """取引の頻度と期間、月ごとの偏り。読めない項目は省く。
    日数の記録が無い古い成績は、足の数と足の長さから概算する。"""
    if not isinstance(metrics, dict) or not _count(metrics.get("trades")):
        return []
    trades, days, note = metrics["trades"], metrics.get("eval_days"), ""
    if days is None:
        bars, judged = metrics.get("eval_bars"), _timeframe(eval_timeframe)
        if not _count(bars) or judged is None:
            return []
        # 市場は週に約 120 時間開く。短い期間の概算は誤差が大きいので出さない
        estimated = bars * TIMEFRAME_MINUTES[judged] / 60 / 120 * 7
        if estimated < ESTIMATE_MIN_DAYS:
            return []
        days, note = int(estimated + 0.5), f" {ESTIMATE_NOTE}"
    if not _count(days, 1):
        return []
    months = days / MONTH_DAYS
    if months < 1:
        return [f"約 {days} 日で {trades} 回{note}"]
    rate = f"月に約 {trades / months:.1f} 回" if trades else "月に 0 回"
    items = [f"{rate} (約 {months:.1f} か月で {trades} 回){note}"]
    blocks, active, peak = (metrics.get(key) for key in
                            ("month_blocks", "month_blocks_active", "month_blocks_peak"))
    if (not note and _count(blocks, 1) and _count(active) and active <= blocks
            and _count(peak) and peak <= trades):
        items.append(f"取引のあった月 {active}/{blocks}・最多の月 {peak} 回")
    return items


# 取引の頻度と時間足は補助の表示。上限のある面では、入りきらないときに先に落とす
FREQUENCY_KEYS = ("eval_days", "month_blocks", "month_blocks_active", "month_blocks_peak",
                  "eval_bars", "eval_timeframe")


def _without_keys(value: object) -> object:
    if isinstance(value, dict):
        return {key: _without_keys(item) for key, item in value.items()
                if key not in FREQUENCY_KEYS}
    return [_without_keys(item) for item in value] if isinstance(value, list) else value


def without_frequency(data: dict) -> dict:
    """承認の詳細から、取引の頻度と時間足の材料を除いた写し。"""
    plain = {key: value for key, value in data.items()
             if key not in ("eval_timeframe", "base_interval")}
    change = plain.get("change")
    if isinstance(change, dict) and "performance" in change:
        plain["change"] = {**change, "performance": _without_keys(change["performance"])}
    if "reevaluation" in plain:
        plain["reevaluation"] = _without_keys(plain["reevaluation"])
    return plain
