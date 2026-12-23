"""status の固定案内。afx-ops には byte 一致の写しを置く。"""
from __future__ import annotations

PHASES = ("starting", "ready", "stopped", "unknown")
PAIRS = frozenset({("starting", "wait_recovery"), ("ready", "none"),
                   ("stopped", "wait_recovery"), ("unknown", "check_status")})
_REASON = {
    "starting": "起動直後で、最初の開場中の観測を待っています。新しい取引を止めています",
    "ready": "なし (データによる停止はありません)",
    "stopped": "データの取得が止まっているため、新しい取引を止めています",
    "unknown": "状態を確認できません",
}
_ACTION = {
    "none": "不要です",
    "wait_recovery": "回復すると自動で再開します。操作は不要です",
    "check_status": "状態を確認できません。時間をおいて `afx ctl status` を再実行してください",
}
_PROBLEM_REASONS = {"stalled": "足の到着が停滞", "failed": "取得に失敗", "empty": "応答が空"}


def checked_pair(feed: dict) -> tuple[str, str]:
    phase, action = feed.get("phase"), feed.get("next_action")
    if type(phase) is str and type(action) is str and (phase, action) in PAIRS:
        return phase, action
    return "unknown", "check_status"


def guidance_lines(feed: object) -> tuple[str, str] | None:
    if type(feed) is not dict or ("phase" not in feed and "next_action" not in feed):
        return None
    phase, action = checked_pair(feed)
    reason = _REASON[phase]
    if phase == "stopped" and feed.get("observe_failed") is True:
        reason = "状態を保存できないため止めています。保護は続けています"
    elif phase == "stopped":
        problems = feed.get("problems")
        if type(problems) is list:
            details = []
            for item in problems:
                if type(item) is not dict:
                    continue
                pair, interval, why = item.get("pair"), item.get("interval"), item.get("reason")
                if type(pair) is str and type(interval) is str and type(why) is str and why in _PROBLEM_REASONS:
                    details.append(f"{pair}/{interval}: {_PROBLEM_REASONS[why]}")
            if details:
                reason += " (" + "; ".join(details) + ")"
    text = _ACTION[action]
    source = feed.get("source")
    if phase in ("starting", "stopped") and type(source) is str and source.startswith("mt5"):
        text += "。MT5 と bridge が起動しているか確認してください"
    return "停止理由: " + reason, "次の操作: " + text
