"""承認の警告を読めないときの固定文言 (web と承認カードが共有する)。

正本は daemon 側 (`agentic_fx/ops/approval_warnings.py`)。一致は tests/ops の検査が pin する。
"""
from __future__ import annotations

WARNINGS_UNREADABLE = "警告: 警告を読めません。内容を確かめるまで承認しないでください"

# 承認の Confirm を出さないときの案内
WARNINGS_NOT_FETCHED = ("承認の警告を確かめられないので、確認を出しません。少し待ってから、"
                        "もう一度押してください。続くときは `afx ctl approval show` で確かめてください")
_UNREADABLE_CODE = "warnings_unreadable"


def unreadable(data: object) -> bool:
    """応答の `warnings` を読めないか。key の無い応答は警告なしとして扱う。"""
    if type(data) is not dict or "warnings" not in data:
        return False
    view = data["warnings"]
    return type(view) is not list or any(
        type(item) is not dict or type(item.get("text")) is not str or not item["text"]
        or item.get("code") == _UNREADABLE_CODE for item in view)


# 上乗せの記録を読めないときの固定文言。正本は daemon 側 (`agentic_fx/ops/excess_view.py`)
EXCESS_UNREADABLE = "上乗せの記録を読めません"


def excess_lines(data: object) -> list[str]:
    """daemon が作った `excess_lines`。壊れた形は「読めない」の 1 行、key の無い応答は空。"""
    if type(data) is not dict or "excess_lines" not in data:
        return []
    view = data["excess_lines"]
    if type(view) is not list or any(type(line) is not str or not line for line in view):
        return [EXCESS_UNREADABLE]
    return view


# 過去の週次の判定を読めないときの固定文言。正本は daemon 側 (`agentic_fx/ops/past_verdict_view.py`)
PAST_VERDICT_UNREADABLE = "過去の週次の判定 (今の記録): 読めません"


def past_verdict_lines(data: object) -> list[str]:
    """daemon が作った `past_verdict_lines`。壊れた形は「読めない」の 1 行、key の無い応答は空。
    先頭の 2 行は見出しと同じ版で、残りは別の版。"""
    if type(data) is not dict or "past_verdict_lines" not in data:
        return []
    view = data["past_verdict_lines"]
    if type(view) is not list or any(type(line) is not str or not line for line in view):
        return [PAST_VERDICT_UNREADABLE]
    return view


# 戦略の重なりを読めないときの固定文言。正本は daemon 側 (`agentic_fx/overlap_view.py`)
OVERLAP_UNREADABLE = "戦略の重なり: 読めません"


def overlap_omitted_line(count: int) -> str:
    return f"ほか {count} 行は省略。承認の詳細で確認"


def overlap_lines(data: object) -> list[str]:
    """daemon が作った `overlap_lines`。壊れた形は「読めない」の 1 行、key の無い応答は空。"""
    if type(data) is not dict or "overlap_lines" not in data:
        return []
    view = data["overlap_lines"]
    if type(view) is not list or any(type(line) is not str or not line for line in view):
        return [OVERLAP_UNREADABLE]
    return view
