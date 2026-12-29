"""保存された週次判定の表示。報告・停止の依頼・監理の表示が、ここの語だけを使う。"""
from __future__ import annotations

from agentic_fx import weekly_review
from agentic_fx.store import weekly_review as store

REASON_WORDS = {
    weekly_review.REASON_NO_RECENT_DECISIONS: "直近 2 週に採否のある signal がない",
    weekly_review.REASON_OVERDUE: "評価時刻が期限を超えた未終端がある",
    weekly_review.REASON_DEADLINE_UNKNOWN: "期限を読めない未終端がある",
    weekly_review.REASON_AGED_INSUFFICIENT: "現世代が 12 週に達しても N が 30 に届かない",
    weekly_review.REASON_UNSCORED_SHARE: "採点できない採否が多い",
}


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
        return ("observing", review, "観測中・要確認 (平均は床超え)") if reasons else (
            "passed", review, "合格 (機械採点上は床超え)")
    return "stop_candidate", review, "停止候補"


def reason_text(reason: str, row: dict) -> str:
    if reason == weekly_review.REASON_UNSCORED_SHARE:
        share = row.get("decisions", {}).get("unscored_share") or {}
        return f"{REASON_WORDS[reason]} ({share.get('unscored', '記録なし')}/{share.get('total', '記録なし')} 件)"
    return REASON_WORDS.get(reason, reason)


def rule_note(week: dict) -> str | None:
    """今より前の規則で確定した週の印。"""
    return "前の規則の判定" if week["rule_version"] < store.RULE_VERSION else None
