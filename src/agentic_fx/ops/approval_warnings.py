"""承認の詳細の `warnings`。警告の文はここだけで作り、CLI・web・承認カードは表示するだけ。

読めない値があるときは、警告なしに見せず「読めない」の 1 件を足す。
"""
from __future__ import annotations

from agentic_fx.loops import approval_facts
from agentic_fx.loops.approval_facts import display_text
from agentic_fx.ops import excess_view, reevaluation_view

FLOOR_FAILED = "floor_failed"
REPLAY_RULES_DIFFER = "replay_rules_differ"
INDICATOR_GATE = "indicator_gate"
# 承認カードは、この code の行が 1 件でも出し切れないと承認のボタンを外す
REJUDGE_FINDING = "rejudge_finding"
UNREADABLE = "warnings_unreadable"
EXCESS = "excess"
_INDICATOR_KEYS = ("gate_warnings", "similar_to", "scale_columns")
# floor_detail の上限。web の 1 項目の上限 (512 字) に文全体が収まる長さにする
DETAIL_LIMIT = 300

FLOOR_TEXT = "警告: 収益性の床を満たしていません"
RULES_TEXT = "警告: " + reevaluation_view.RULES_NOTE
UNREADABLE_TEXT = "警告: 警告を読めません。内容を確かめるまで承認しないでください"


def _item(code: str, text: str) -> dict:
    return {"code": code, "text": text}


def build(payload: dict, reevaluation: dict) -> list[dict]:
    """`reevaluation` は承認詳細が再評価の依頼に足す field (通常の依頼は空)。"""
    found: list[dict] = []
    broken = False
    try:
        # 長さの上限で後ろから落ちる表示があるので、止めた相手を先に並べる
        rejudged = approval_facts.rejudge_findings(payload)
        if rejudged is None:
            broken = True
        else:
            found += [_item(REJUDGE_FINDING, approval_facts.rejudge_line(row))
                      for row in rejudged]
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
                # 期間の違いは日をまたげば必ず出るので、警告にせず詳細の表示だけにする
        try:
            found += [_item(EXCESS, text) for text in excess_view.warnings(payload)]
        except Exception:  # noqa: BLE001 — ほかの警告は残す
            broken = True
        gate = {key: payload[key] for key in _INDICATOR_KEYS if key in payload}
        if gate:
            if approval_facts.gate_fields(gate).get("gate_unreadable"):
                broken = True
            found += [_item(INDICATOR_GATE, line) for line in approval_facts.gate_lines(gate)]
    except Exception:  # noqa: BLE001 — 警告の組立てで詳細全体を落とさない
        broken = True
    if broken:
        found.insert(0, _item(UNREADABLE, UNREADABLE_TEXT))
    return found


def lines(view: object) -> list[str]:
    """応答の `warnings` の値を端末に出す行。壊れた形は「読めない」を出し、黙って落とさない。
    key の無い応答は、呼び出し元が空の list を渡す。"""
    if not isinstance(view, list):
        return [UNREADABLE_TEXT]
    out = []
    for item in view:
        text = item.get("text") if isinstance(item, dict) else None
        out.append(display_text(text, DETAIL_LIMIT + 100)
                   if isinstance(text, str) and text else UNREADABLE_TEXT)
    return out
