"""承認の詳細の上乗せ (payload の `excess`) の文。文はここだけで作り、各面は表示するだけ。

`lines` は数値の行、`warnings` は人に判断を促す行。古い依頼は「未計測」で、0 や合格に
読み替えない。読めない形は例外にせず、読めないと出す。
"""
from __future__ import annotations

import json
import math

NOT_MEASURED_LINE = "上乗せ: 未計測"
UNREADABLE_LINE = "上乗せの記録を読めません"

_SIDES = ("long", "short")
_SIDE_WORD = {"long": "買い", "short": "売り"}
_SIDE_VERB = {"long": "買う", "short": "売る"}
_TREND_WORD = {"long": "上昇", "short": "下落"}


class _Broken(ValueError):
    pass


def lines(payload: dict) -> list[str]:
    """strategy 以外の依頼には何も出さない。"""
    try:
        if not _applies(payload):
            return []
        if "excess" not in payload:
            return [NOT_MEASURED_LINE]
        return _lines(_read(payload["excess"]))
    except Exception:  # noqa: BLE001 - 表示で詳細全体を落とさない
        return [UNREADABLE_LINE]


def warnings(payload: dict) -> list[str]:
    """読めない形は例外にする (呼び手が「警告を読めません」を出す)。"""
    if not _applies(payload) or "excess" not in payload:
        return []
    return ["警告: " + text for text in _warnings(_read(payload["excess"]))]


def approval_lines(conn, approval_id: int) -> list[str]:
    """CLI の返答に添える、書いた依頼の警告と行。読めないときは何も足さない。"""
    try:
        row = conn.execute("SELECT payload_json FROM approval_requests WHERE id=?",
                           (approval_id,)).fetchone()
        payload = json.loads(row[0])
        try:
            warned = warnings(payload)
        except Exception:  # noqa: BLE001 — 読めないことは行の側が言う
            warned = []
        return warned + lines(payload)
    except Exception:  # noqa: BLE001 — 返答の添え書きで結果の報告を落とさない
        return []


def _applies(payload: dict) -> bool:
    return payload.get("kind") == "strategy" or "excess" in payload


def _number(value: object) -> "float | None":
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value):
        raise _Broken("number")
    return value


def _count(value: object) -> "int | None":
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise _Broken("count")
    return value


def _dict(value: object) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _Broken("dict")
    return value


def _list(value: object) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _Broken("list")
    return value


def _read(excess: object) -> dict:
    """形を確かめて、表示に要る値だけを取り出す。"""
    if not isinstance(excess, dict) or excess.get("rules") != 1:
        raise _Broken("rules")
    value = _number(excess.get("value"))
    reason = excess.get("reason")
    if (reason is not None and not isinstance(reason, str)) or (value is None and not reason):
        raise _Broken("reason")
    interval = excess.get("interval")
    if interval is not None:
        if not isinstance(interval, list) or len(interval) != 2:
            raise _Broken("interval")
        interval = [_number(bound) for bound in interval]
        if None in interval:
            interval = None
        elif interval[0] > interval[1]:
            raise _Broken("interval")
    declared = excess.get("declared")
    if declared is not None and any(side not in _SIDES for side in _list(declared)):
        raise _Broken("declared")
    by_direction = _dict(excess.get("by_direction"))
    proposals = _dict(excess.get("direction_proposals"))
    sides = {}
    for side in _SIDES:
        row = _dict(by_direction.get(side))
        # 採点と同じ期間の件数を先に使う。向きの検査の件数は in-sample だけ
        n = _count(row.get("proposals"))
        checked = _count(proposals.get(side))
        if n is None:
            n = checked
        if n is None:
            continue
        sides[side] = {"proposals": n, "scored": _count(row.get("scored")),
                       "mean_r": _number(row.get("mean_r")),
                       "baseline_r": _number(row.get("baseline_r")),
                       "value": _number(row.get("value"))}
    findings = []
    for found in _list(excess.get("findings")):
        if not isinstance(found, dict) or found.get("direction") not in (None, *_SIDES):
            raise _Broken("finding")
        findings.append((found.get("reason"), found.get("direction")))
    tried = excess.get("tried_versions")
    if tried is not None and not all(
            isinstance(pair, str) and _count(n) is not None
            for pair, n in _dict(tried).items()):
        raise _Broken("tried_versions")
    limits = _dict(excess.get("limits"))
    scored = _count(excess.get("scored"))
    min_scored = _count(limits.get("min_scored")) or 30
    # 値があるのに失敗の理由や件数の不足が並ぶ記録は、値を信じない
    if value is not None and (reason or scored is None or scored < min_scored):
        raise _Broken("value")
    share = _number(limits.get("max_unscorable_share"))
    return {"value": value, "reason": reason, "interval": interval,
            "scored": scored, "declared": declared,
            "sides": sides, "findings": findings, "tried": tried,
            "min_scored": min_scored,
            "min_proposals": _count(limits.get("min_direction_proposals")) or 10,
            "share": 0.05 if share is None else share,
            "seconds": _count(limits.get("timeout_seconds")) or 60}


def _r(value: float) -> str:
    return f"{value:+.2f}".replace("-", "−")


def _reason_word(data: dict) -> str:
    return {
        "limit_not_scorable": "指値の提案がある",
        "too_few_scored": f"採点できた提案が {data['min_scored']} 件未満",
        "too_many_unscorable": f"採点できない提案か基準が {data['share'] * 100:g}% を超える",
        "timeout": f"制限時間 {data['seconds']} 秒を超えた",
        "measure_failed": "計算に失敗した",
        "not_measured": "測っていない",
    }.get(data["reason"], "理由は不明")


def _lines(data: dict) -> list[str]:
    value, interval = data["value"], data["interval"]
    if value is None:
        out = [f"上乗せは計算できません ({_reason_word(data)})"]
    else:
        band = ("区間は出せません" if interval is None else
                f"90%: {_r(interval[0])}〜{_r(interval[1])}")
        count = "" if data["scored"] is None else f"、{data['scored']:,} 件"
        verdict = ("誤差の外 (試した版の数に注意)"
                   if interval is not None and interval[0] > 0 else "強みは未証明")
        out = [f"上乗せ {_r(value)}R ({band}{count})。{verdict}"]
    declared = data["declared"]
    for side, row in data["sides"].items():
        word = _SIDE_WORD[side]
        text = f"{word} {row['proposals']:,} 件"
        if row["mean_r"] is not None and row["baseline_r"] is not None:
            if row["scored"] != row["proposals"] and row["scored"] is not None:
                text += f" (採点 {row['scored']:,} 件)"
            text += (f" 平均 {_r(row['mean_r'])}R "
                     f"(選ばず{_SIDE_VERB[side]}と {_r(row['baseline_r'])}R)")
        elif row["proposals"] and row["scored"] is not None:
            text += f" (採点 {row['scored']:,} 件)"
        if not row["proposals"] and declared is not None and side not in declared:
            text += f"。{word}の宣言なし"
        out.append(text)
    if declared is None:
        out.append("向きの宣言なし")
    tried = data["tried"]
    if not tried:
        shown = "未計測"
    elif len(tried) == 1:
        shown = f"{next(iter(tried.values())):,} (独立した試行の数ではない)"
    else:
        shown = ("、".join(f"{pair[:12]} {n:,}" for pair, n in sorted(tried.items()))
                 + " (独立した試行の数ではない)")
    out.append("同じ通貨・足で試した版: " + shown)
    return out


def _warnings(data: dict) -> list[str]:
    out = []
    value, reason = data["value"], data["reason"]
    if value is None:
        if reason == "limit_not_scorable":
            out.append("指値の提案があるので上乗せを計算できません")
        else:
            out.append(f"上乗せを計算できません ({_reason_word(data)})")
    elif value <= 0:
        out.append(f"上乗せが 0 以下です ({_r(value)}R)")
    if data["declared"] is None:
        out.append("向きの宣言がありません")
    # 向きの検査は in-sample だけなので、holdout だけで出た向きもここで足す
    undeclared = {side for found, side in data["findings"]
                  if found == "direction_undeclared" and side}
    if data["declared"] is not None:
        undeclared |= {side for side, row in data["sides"].items()
                       if row["proposals"] and side not in data["declared"]}
    for side in _SIDES:
        if side in undeclared:
            out.append(f"宣言していない向き ({_SIDE_WORD[side]}) の提案があります")
    for found, side in data["findings"]:
        if found == "direction_missing" and side:
            out.append(f"宣言した向き ({_SIDE_WORD[side]}) の in-sample の提案が "
                       f"{data['min_proposals']} 件未満です")
        elif found == "limit_not_scorable" and reason != "limit_not_scorable":
            out.append("指値の提案があります")
    counts = {side: row["proposals"] for side, row in data["sides"].items()}
    for side, other in (("long", "short"), ("short", "long")):
        if counts.get(side) and counts.get(other) == 0:
            out.append(f"{_SIDE_WORD[side]}だけ。相場の{_TREND_WORD[side]}に"
                       "頼っていないか確かめてください")
    for side, row in data["sides"].items():
        if (row["value"] is not None and row["value"] <= 0
                and (row["scored"] or 0) >= data["min_scored"]):
            out.append(f"{_SIDE_WORD[side]}は選ばず建てた場合より悪い")
    return out
