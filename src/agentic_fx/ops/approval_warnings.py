"""承認の詳細の `warnings`。警告の文はここだけで作り、CLI・web・承認カードは表示するだけ。

読めない値があるときは、警告なしに見せず「読めない」の 1 件を足す。
"""
from __future__ import annotations

from agentic_fx.loops.approval_facts import display_text
from agentic_fx.ops import reevaluation_view

FLOOR_FAILED = "floor_failed"
REPLAY_RULES_DIFFER = "replay_rules_differ"
PERIOD_DIFFERS = "period_differs"
UNREADABLE = "warnings_unreadable"
# floor_detail の上限。web の 1 項目の上限 (512 字) に文全体が収まる長さにする
DETAIL_LIMIT = 300

FLOOR_TEXT = "警告: 収益性の床を満たしていません"
RULES_TEXT = "警告: " + reevaluation_view.RULES_NOTE
PERIOD_TEXT = "警告: 前回とは評価の期間が違う比較です"
UNREADABLE_TEXT = "警告: 警告を読めません。内容を確かめるまで承認しないでください"


def _item(code: str, text: str) -> dict:
    return {"code": code, "text": text}


def build(payload: dict, reevaluation: dict) -> list[dict]:
    """`reevaluation` は承認詳細が再評価の依頼に足す field (通常の依頼は空)。"""
    found: list[dict] = []
    broken = False
    try:
        label, detail = payload.get("floor_warning"), payload.get("floor_detail")
        if any(value is not None and not isinstance(value, str) for value in (label, detail)):
            broken = True
        if label or detail:
            tail = ": " + display_text(detail, DETAIL_LIMIT) if isinstance(
                detail, str) and detail else ""
            found.append(_item(FLOOR_FAILED, FLOOR_TEXT + tail))
        if payload.get("candidate_origin") == reevaluation_view.ORIGIN:
            view = reevaluation.get("reevaluation")
            if not isinstance(view, dict):
                broken = True
            else:
                if view.get("rules_differ") is True:
                    found.append(_item(REPLAY_RULES_DIFFER, RULES_TEXT))
                # 再評価は常に前回と評価の時点が違う (詳細の表示と同じ扱い)
                found.append(_item(PERIOD_DIFFERS, PERIOD_TEXT))
    except Exception:  # noqa: BLE001 — 警告の組立てで詳細全体を落とさない
        broken = True
    if broken:
        found.insert(0, _item(UNREADABLE, UNREADABLE_TEXT))
    return found


def lines(view: object) -> list[str]:
    """応答の `warnings` を端末に出す行。壊れた形は「読めない」を出し、黙って落とさない。"""
    if view is None:
        return []
    if not isinstance(view, list):
        return [UNREADABLE_TEXT]
    out = []
    for item in view:
        text = item.get("text") if isinstance(item, dict) else None
        out.append(display_text(text, DETAIL_LIMIT + 100)
                   if isinstance(text, str) and text else UNREADABLE_TEXT)
    return out
