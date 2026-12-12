"""承認詳細の「評価は <日時> の足まで (<n> 日遅れ)」の文言 (web が使う)。

材料は daemon の承認詳細の `evaluated_until` (`{"bar", "days_behind"}`)。文言の正本は daemon 側
(`agentic_fx/ops/evaluated_until_view.py`) で、afx-ops は本体を import しないので写しを持つ。
両 package の文言一致は tests/ops の 2 package 検査が pin する。
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

LINE_FORMAT = "評価は {bar} の足まで ({days} 日遅れ)"
MAX_DAYS = 36500


def _valid(view: object) -> bool:
    if type(view) is not dict:
        return False
    bar, days = view.get("bar"), view.get("days_behind")
    if type(bar) is not str or type(days) is not int or not 0 <= days <= MAX_DAYS:
        return False
    try:
        return datetime.fromisoformat(bar).tzinfo is not None
    except ValueError:
        return False


def line(view: object, when: Callable[[str], str]) -> str | None:
    if not _valid(view):
        return None
    return LINE_FORMAT.format(bar=when(view["bar"]), days=view["days_behind"])
