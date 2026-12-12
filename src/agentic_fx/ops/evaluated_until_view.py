"""承認詳細の「評価は <日時> の足まで (<n> 日遅れ)」の材料と文言。

材料は履歴の検査証跡から作る小さな構造 `{"bar": <UTC ISO>, "days_behind": <int>}` だけで、
証跡の他の中身は載せない。文言はここ 1 か所で作り、対話シェル・`afx ctl`・web が共有する
(web の afx-ops は本体を import しないので、`afx_ops/evaluated_until_text.py` に写しを持ち、
tests/ops の 2 package 検査が一致を pin する)。
"""
from __future__ import annotations

from datetime import datetime
from typing import Callable

LINE_FORMAT = "評価は {bar} の足まで ({days} 日遅れ)"
MAX_DAYS = 36500


def build(payload: object) -> dict | None:
    """承認 payload の履歴の検査証跡から材料を作る。証跡が無い・読めないときは None。"""
    if not isinstance(payload, dict):
        return None
    from agentic_fx.backtest import history_evidence
    found = history_evidence.evaluated_until(payload.get("history_guard"))
    if found is None:
        return None
    bar, days = found
    return {"bar": bar.isoformat(), "days_behind": days}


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


def lines(view: object, when: Callable[[str], str]) -> list[str]:
    """表示の行。材料が無い・形が違うときは行を出さない。`when` は時刻の表示 tz への換算。"""
    if not _valid(view):
        return []
    return [LINE_FORMAT.format(bar=when(view["bar"]), days=view["days_behind"])]
