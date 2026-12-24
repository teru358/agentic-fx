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
