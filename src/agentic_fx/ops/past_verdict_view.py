"""承認の詳細に出す、同じ戦略の過去の週次の判定。文はここだけで作り、各面は表示するだけ。

表示のたびに今の記録を引く (承認の payload と hash には入れない)。記録が無いことと読めない
ことは別の文にする。行の順は、見出し、同じ版、別の版 (新しい順)、残りの件数。
"""
from __future__ import annotations

import json
import sqlite3

from agentic_fx import weekly_review_labels as labels
from agentic_fx.loops.approval_facts import display_text

HEADER = "過去の週次の判定 (今の記録)"
NO_RECORD_LINE = HEADER + ": 過去の配備の判定なし"
UNREADABLE_LINE = HEADER + ": 読めません"
OTHER_VERSIONS = 3


def lines(conn: sqlite3.Connection, payload: object) -> list[str]:
    """strategy 以外の依頼には何も出さない。例外は出さない。"""
    try:
        if not isinstance(payload, dict) or payload.get("kind") != "strategy":
            return []
        name, content = payload.get("name"), payload.get("content_hash")
        if not (isinstance(name, str) and name and isinstance(content, str) and content):
            return [UNREADABLE_LINE]
        return _lines(_versions(conn, name), content)
    except Exception:  # noqa: BLE001 - 表示で詳細全体を落とさない
        return [UNREADABLE_LINE]


def _versions(conn: sqlite3.Connection, name: str) -> dict[str, dict]:
    """版ごとの最後の週の行と、停止の候補になった週。新しい版が後ろ。"""
    cursor = conn.execute(
        "SELECT s.week, s.content_hash, s.state, s.state_reason, s.sign, s.reasons_json, s.n, "
        "s.excess_value, s.excess_reason, w.rule_version FROM strategy_review_weekly s "
        "JOIN review_weeks w ON w.week=s.week WHERE s.name=? "
        "ORDER BY s.week, s.generation_source, s.generation_op_id", (name,))
    columns = [item[0] for item in cursor.description]
    out: dict[str, dict] = {}
    for values in cursor.fetchall():
        row = dict(zip(columns, values))
        row["reasons"] = json.loads(row["reasons_json"])
        seen = out.pop(row["content_hash"], None)
        stops = seen["stops"] if seen else set()
        if labels.presentation(row)[0] == "stop_candidate":
            stops.add(row["week"])
        out[row["content_hash"]] = {"row": row, "stops": stops}
    return out


def _line(head: str, version: dict) -> str:
    row = version["row"]
    text = (f"  {head}: 最後の週 {display_text(row['week'])} "
            f"{labels.presentation(row)[2]}、採点 {int(row['n'])} 件")
    if version["stops"]:
        text += f"、停止の候補になった週: {len(version['stops'])}"
    note = labels.rule_note(row)
    return text if note is None else f"{text}、{note}"


def _lines(versions: dict[str, dict], content: str) -> list[str]:
    if not versions:
        return [NO_RECORD_LINE]
    same = versions.pop(content, None)
    out = [HEADER, "  同じ版: 過去の配備の判定なし" if same is None else _line("同じ版", same)]
    others = list(reversed(versions.items()))
    for other, version in others[:OTHER_VERSIONS]:
        out.append(_line("別の版 " + (display_text(other[:12]) if other else "(版不明)"),
                         version))
    if len(others) > OTHER_VERSIONS:
        out.append(f"  ほかの別の版: {len(others) - OTHER_VERSIONS}")
    return out
