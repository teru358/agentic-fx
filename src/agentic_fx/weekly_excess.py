"""週次の確定で、採点された signal の上乗せを評価用の履歴から出す。

計算できないときは値を持たず、`REASONS` の固定語だけを返す。
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from agentic_fx._safe_error import safe_error_text
from agentic_fx.backtest import excess
from agentic_fx.backtest.runner import parse_timeframe
from agentic_fx.backtest.timeframes import ceil_to_bucket
from agentic_fx.datafeed.price_provider import _SPECS
from agentic_fx.plugin import strategy_gate

_log = logging.getLogger(__name__)

# 合格に要る上乗せ (これを超えること)
FLOOR = 0.05
# 同期を待てば解けることがある理由
HISTORY_INCOMPLETE = "history_incomplete"

REASONS = {
    "history_unconfigured": "評価用の履歴が設定されていない",
    "approval_unreadable": "承認の記録から評価の条件を読めない",
    "source_changed": "履歴の source が承認時と違う",
    "base_interval_changed": "履歴の足の幅が承認時と違う",
    "timeframe_changed": "戦略の足が承認時と違う",
    "pair_changed": "通貨が承認時か今の設定と違う",
    "signal_unreadable": "signal の記録を読めない",
    "signal_bar_missing": "signal の足が評価用の履歴に無い",
    "history_incomplete": "履歴が窓の終わりまで届かない",
    "timeframe_unsupported": "この戦略の足は上乗せの計算に対応していない",
    "limit_not_scorable": "指値の signal がある",
    "too_few_scored": "採点できた signal が 30 件未満",
    "too_many_unscorable": "採点できないものが 5% を超える",
    "timeout": "計算が制限時間を超えた",
    "measure_failed": "計算に失敗した",
}
# 採点の関数が返す語のうち、そのまま記録するもの
_MEASURE_REASONS = frozenset(("limit_not_scorable", "too_few_scored", "too_many_unscorable",
                              "timeout"))


class _Unavailable(Exception):
    pass


def condition_of(payload: object) -> dict | None:
    """承認 payload から、上乗せの計算に使う条件を取り出す。読めなければ None。"""
    if not isinstance(payload, dict):
        return None
    out = {key: payload.get(key) for key in ("eval_source", "base_interval", "eval_timeframe")}
    if not all(isinstance(value, str) and value for value in out.values()):
        return None
    # 通貨の持ち方は承認の経路ごとに違う
    listed = payload.get("pairs")
    if isinstance(listed, list) and listed:
        pairs = [pair for pair in listed if isinstance(pair, str)]
    else:
        pairs = []
        for key in ("metrics", "in_sample"):
            raw = payload.get(key)
            if isinstance(raw, dict) and raw and all(isinstance(v, dict) for v in raw.values()):
                pairs = [pair for pair in raw if isinstance(pair, str)]
                break
    if not pairs:
        return None
    return {**out, "pairs": sorted(pairs)}


def _empty(reason: str | None) -> dict:
    return {"excess_value": None, "excess_low": None, "excess_high": None,
            "excess_count": None, "excess_reason": reason}


def _finite(value: object) -> float:
    number = float(value)      # numpy の型は保存できない
    if not math.isfinite(number):
        raise ValueError("non-finite excess")
    return number


def _price(value: object) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise _Unavailable("signal_unreadable")
    return float(value)


def _history_time(at: datetime) -> str:
    """履歴の `bar_time` と文字列のまま比べられる形にする。"""
    return at.astimezone(timezone.utc).isoformat()


def _parsed(signals: list[dict], *, condition: dict, pairs: list[str]) -> list[dict]:
    """signal の記録を読み、承認の条件と今の設定に合うことを確かめる。"""
    out = []
    for signal in signals:
        try:
            body = json.loads(signal["payload_json"])
            direction, entry_type = body["direction"], body["entry_type"]
            stop_loss, take_profit = body["stop_loss"], body.get("take_profit")
            opened = datetime.fromisoformat(signal["bar_ts"])
        except (TypeError, ValueError, KeyError):
            raise _Unavailable("signal_unreadable") from None
        if (direction not in ("long", "short") or entry_type not in ("market", "limit")
                or opened.tzinfo is None):
            raise _Unavailable("signal_unreadable")
        eval_timeframe = strategy_gate._eval_timeframe(signal["timeframe"])
        if eval_timeframe != condition["eval_timeframe"]:
            raise _Unavailable("timeframe_changed")
        pair = signal["pair"]
        if pair not in condition["pairs"] or pair not in pairs or pair not in _SPECS:
            raise _Unavailable("pair_changed")
        out.append({"pair": pair, "direction": direction, "entry_type": entry_type,
                    "stop_loss": _price(stop_loss),
                    "take_profit": None if take_profit is None else _price(take_profit),
                    "opened": opened})
    return out


def _require_history(conn: sqlite3.Connection, pairs: list[str], *, dataset, end: datetime) -> None:
    """窓の終わりまでの足が揃っていること。終わり以後の足は、手前の欠けを埋めない。

    精算の時刻の後に入る signal もあるので、窓の最後の足まで要る。"""
    for pair in pairs:
        latest = conn.execute(
            "SELECT MAX(bar_time) FROM ohlcv_history WHERE symbol=? AND interval=? "
            "AND source=? AND bar_time<?",
            (pair, dataset.base_interval, dataset.source, _history_time(end))).fetchone()[0]
        if latest is None or datetime.fromisoformat(latest) < end - dataset.width:
            raise _Unavailable(HISTORY_INCOMPLETE)


def _proposal(conn: sqlite3.Connection, signal: dict, *, dataset,
              width: timedelta) -> excess.Proposal:
    opened = signal.pop("opened")
    closed = opened + width
    # 判断足の終値は、再生の集約と同じく足の中の最後の base 足
    last = conn.execute(
        "SELECT close FROM ohlcv_history WHERE symbol=? AND interval=? AND source=? "
        "AND bar_time>=? AND bar_time<? ORDER BY bar_time DESC LIMIT 1",
        (signal["pair"], dataset.base_interval, dataset.source,
         _history_time(opened), _history_time(closed))).fetchone()
    if last is None:
        raise _Unavailable("signal_bar_missing")
    return excess.Proposal(decided_at=closed, signal_close=float(last[0]), **signal)


def _prepare(conn: sqlite3.Connection, signals: list[dict], *, condition: dict | None,
             settings, start: datetime, end: datetime) -> tuple:
    """計算に要る条件と履歴の到達を確かめる。(dataset, signal, 通貨, 幅) を返す。"""
    if len(signals) < excess.MIN_SCORED:       # 履歴が揃っても足りない
        raise _Unavailable("too_few_scored")
    dataset = settings.backtest.dataset()
    if dataset.unconfigured:
        raise _Unavailable("history_unconfigured")
    if condition is None:
        raise _Unavailable("approval_unreadable")
    if condition["eval_source"] != dataset.source:
        raise _Unavailable("source_changed")
    if condition["base_interval"] != dataset.base_interval:
        raise _Unavailable("base_interval_changed")
    eval_timeframe = condition["eval_timeframe"]
    parsed = _parsed(signals, condition=condition, pairs=list(settings.pairs))
    try:
        width = parse_timeframe(eval_timeframe)
        ceil_to_bucket(start, eval_timeframe)
    except ValueError:
        raise _Unavailable("timeframe_unsupported") from None
    # 履歴が届いても計算できないものは、同期を待たせずに理由を返す
    if any(signal["entry_type"] != "market" for signal in parsed):
        raise _Unavailable("limit_not_scorable")
    if sum(signal["take_profit"] is not None for signal in parsed) < excess.MIN_SCORED:
        raise _Unavailable("too_few_scored")
    pairs = sorted({signal["pair"] for signal in parsed})
    # 同期の遅れを「signal の足が無い」と読まないよう、足を引く前に到達を見る
    _require_history(conn, pairs, dataset=dataset, end=end)
    return dataset, parsed, pairs, width


def history_incomplete(conn: sqlite3.Connection, signals: list[dict], *,
                       condition: dict | None, settings, start: datetime,
                       end: datetime) -> bool:
    """履歴が届けば計算できる週か。読取の失敗はここでは判断しない。"""
    try:
        _prepare(conn, signals, condition=condition, settings=settings, start=start, end=end)
    except _Unavailable as exc:
        return str(exc) == HISTORY_INCOMPLETE
    except Exception:  # noqa: BLE001 - 理由は計算の側が付ける
        return False
    return False


def _measure(conn: sqlite3.Connection, signals: list[dict], *, condition: dict | None,
             settings, start: datetime, end: datetime, content_hash: str,
             history: Callable[[], sqlite3.Connection] | None) -> dict:
    checked = _prepare(conn, signals, condition=condition, settings=settings, start=start,
                       end=end)
    if history is not None:
        # 写しは計算できる週だけ取り、条件は写しでも確かめ直す
        conn = history()
        checked = _prepare(conn, signals, condition=condition, settings=settings,
                           start=start, end=end)
    dataset, parsed, pairs, width = checked
    eval_timeframe = condition["eval_timeframe"]    # signal の足が窓の始まりより前に始まっていても、同じ足を読めるようにする
    begin = min([start, *(signal["opened"] for signal in parsed)])
    proposals = [_proposal(conn, signal, dataset=dataset, width=width) for signal in parsed]
    result = excess.measure_excess(
        proposals, history_conn=conn, settings=settings, dataset=dataset, pairs=pairs,
        eval_timeframe=eval_timeframe, start=begin, baseline_start=start, end=end,
        content_hash=content_hash)
    count = int(result["scored"])
    if result["value"] is None:
        reason = result["reason"]
        return {**_empty(reason if reason in _MEASURE_REASONS else "measure_failed"),
                "excess_count": count}
    interval = result["interval"]
    low, high = (None, None) if interval is None else map(_finite, interval)
    return {"excess_value": _finite(result["value"]), "excess_low": low,
            "excess_high": high, "excess_count": count, "excess_reason": None}


def measure(conn: sqlite3.Connection, signals: list[dict], *, condition: dict | None,
            settings, start: datetime, end: datetime, content_hash: str,
            on_error: Callable[[Exception], None] | None = None,
            history: Callable[[], sqlite3.Connection] | None = None) -> dict:
    """保存する上乗せの列を返す。`on_error` は失敗を理由に変える前に呼ばれ、送出すれば
    呼び出し元へ伝わる (競合など、週の確定をやり直すもの)。`history` は固定した履歴の接続を
    返す (省略時は `conn` を読む)。"""
    try:
        return _measure(conn, signals, condition=condition, settings=settings, start=start,
                        end=end, content_hash=content_hash, history=history)
    except _Unavailable as exc:
        return _empty(str(exc))
    except Exception as exc:  # noqa: BLE001 - 上乗せの失敗で週の確定を止めない
        if on_error is not None:
            on_error(exc)
        _log.warning("weekly excess unavailable: %s", safe_error_text(exc))
        return _empty("measure_failed")
