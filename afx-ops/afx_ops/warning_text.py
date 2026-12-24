"""承認の警告を読めないときの固定文言 (web と承認カードが共有する)。

正本は daemon 側 (`agentic_fx/ops/approval_warnings.py`)。一致は tests/ops の検査が pin する。
"""
from __future__ import annotations

WARNINGS_UNREADABLE = "警告: 警告を読めません。内容を確かめるまで承認しないでください"
