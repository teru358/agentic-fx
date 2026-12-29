"""保存された週次判定の表示。報告・停止の依頼・監理の表示が、ここの語だけを使う。"""
from __future__ import annotations

from agentic_fx import weekly_excess, weekly_review
from agentic_fx.store import weekly_review as store

REASON_WORDS = {
    weekly_review.REASON_NO_RECENT_DECISIONS: "直近 2 週に採否のある signal がない",
    weekly_review.REASON_OVERDUE: "評価時刻が期限を超えた未終端がある",
    weekly_review.REASON_DEADLINE_UNKNOWN: "期限を読めない未終端がある",
    weekly_review.REASON_AGED_INSUFFICIENT: "現世代が 12 週に達しても N が 30 に届かない",
    weekly_review.REASON_UNSCORED_SHARE: "採点できない採否が多い",
}
PASS_NOTICE = "30 件ほどの合格は偶然でも起こる。強みの証明ではない"
# 上乗せを合格の条件にした最初の版
_EXCESS_RULE_VERSION = 3


def _excess_shortfall(row: dict) -> str | None:
    """合格にできない上乗せの理由。版を持たない行は今の規則で読む。"""
    if row.get("rule_version", store.RULE_VERSION) < _EXCESS_RULE_VERSION:
        return None
    value = row.get("excess_value")
    if value is None:
        return f"上乗せを計算できない: {_excess_word(row) or '未計測'}"
    if value <= weekly_excess.FLOOR:
        return f"上乗せが +{weekly_excess.FLOOR:.2f} 以下"
    return None


def _excess_word(row: dict) -> str | None:
    reason = row.get("excess_reason")
    return None if reason is None else weekly_excess.REASONS.get(reason, "理由を読めない")


def presentation(row: dict) -> tuple[str, bool, str]:
    """(判定の語、要確認か、文)。"""
    sign, reasons = row["sign"], row["reasons"]
    review = sign == "near_zero" or bool(reasons)
    if row["state"] != "ok":
        return "observing", review, f"観測中 (判定できない: {row.get('state_reason') or '-'})"
    if sign == "indeterminate":
        return "observing", review, "観測中 (判定できない)"
    if sign == "insufficient":
        return "observing", review, "観測中 (期間か件数が足りない)"
    if sign == "near_zero":
        return "observing", review, "観測中・要確認 (平均が 0 に近い)"
    if sign == "above_floor":
        if reasons:
            return "observing", review, "観測中・要確認 (平均は床超え)"
        shortfall = _excess_shortfall(row)
        if shortfall is not None:
            return "observing", review, f"観測中 ({shortfall})"
        return "passed", review, "合格 (機械採点上は床超え)"
    return "stop_candidate", review, "停止候補"


def reason_text(reason: str, row: dict) -> str:
    if reason == weekly_review.REASON_UNSCORED_SHARE:
        share = row.get("decisions", {}).get("unscored_share") or {}
        return f"{REASON_WORDS[reason]} ({share.get('unscored', '記録なし')}/{share.get('total', '記録なし')} 件)"
    return REASON_WORDS.get(reason, reason)


def excess_text(row: dict) -> str:
    value = row.get("excess_value")
    if value is None:
        word = _excess_word(row)
        return f"上乗せ: 計算できない ({word})" if word else "上乗せ: 未計測"
    low, high = row.get("excess_low"), row.get("excess_high")
    interval = "出せない" if low is None or high is None else f"{low:+.2f}〜{high:+.2f}"
    text = f"上乗せ {value:+.2f}R (90%: {interval}、{row.get('excess_count', '記録なし')} 件)"
    return text + ("。強みは未証明" if low is None or low <= 0 else "")


def rule_note(week: dict) -> str | None:
    """今より前の規則で確定した週の印。"""
    return "前の規則の判定" if week["rule_version"] < store.RULE_VERSION else None
