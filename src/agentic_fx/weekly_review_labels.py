"""保存された週次判定の表示。"""

REASON_WORDS = {
    "no_recent_decisions": "直近 2 週に採否のある signal がない",
    "overdue_unterminated": "評価時刻が期限を超えた未終端がある",
    "deadline_unknown": "期限を読めない未終端がある",
    "generation_aged_insufficient": "現世代が 12 週に達しても N が 30 に届かない",
}


def presentation(row: dict) -> tuple[str, bool, str]:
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
        return ("observing", review, "観測中・要確認") if reasons else (
            "passed", review, "合格 (機械採点上は床超え)")
    return "stop_candidate", review, "停止候補"


def reason_text(reason: str, row: dict) -> str:
    if reason == "unscored_share":
        share = row.get("decisions", {}).get("unscored_share") or {}
        return f"採点できない採否が多い ({share.get('unscored', '記録なし')}/{share.get('total', '記録なし')} 件)"
    return REASON_WORDS.get(reason, reason)


def rule_note(week: dict) -> str | None:
    return "前の規則の判定" if week.get("rule_version") == 1 else None
