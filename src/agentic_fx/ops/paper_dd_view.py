"""paper の DD 記録専用規則の表示用の写し (status・performance が同じ形で使う)。

台帳は 2 つ (自動の作動・手動の付け直し) を別枠で出し、累積の警告だけを合算で判定する。
読むだけで、台帳にも口座にも書かない。"""
from __future__ import annotations

import sqlite3

from agentic_fx.store.db import (CUMULATIVE_CUT_WARNING_MULTIPLE, cumulative_cut_warning,
                                 read_cut_totals)


def cuts_block(conn: sqlite3.Connection, threshold_pct: float) -> dict:
    """累積 cut の別枠の集計と警告。警告の比較先は今の閾値 × 3 (厳密に超えたときだけ)。"""
    totals = read_cut_totals(conn)
    auto, manual = totals["auto"], totals["manual"]
    last = totals["last_trip"]
    cumulative = auto["cut_pct"] + manual["cut_pct"]
    invalid = auto["invalid"] + manual["invalid"]
    return {
        "trips": {"count": auto["count"], "rate_sum": auto["cut_pct"],
                  "last_id": None if last is None else last["id"],
                  "tripped_at": None if last is None else last["tripped_at"],
                  "last_rate": None if last is None else last["cut_pct"]},
        "manual_rebases": {"count": manual["count"], "rate_sum": manual["cut_pct"]},
        "cumulative": {"rate_sum": cumulative,
                       "limit_pct": CUMULATIVE_CUT_WARNING_MULTIPLE * threshold_pct,
                       "warning": invalid > 0 or cumulative_cut_warning(cumulative, threshold_pct),
                       "invalid_rows": invalid},
    }


def status_block(conn: sqlite3.Connection | None, threshold_pct: float,
                 health: dict | None) -> dict:
    """RECORD_ONLY の status 用。口座記録の故障 (DD 記録を含む) の状態と累積 cut。

    台帳が読めないときも状態は返し、累積は ``cuts_unavailable`` にする。"""
    block: dict = {"record_only": True, "account_record": dict(health or {})}
    try:
        if conn is None:
            raise sqlite3.Error("no connection")
        block.update(cuts_block(conn, threshold_pct))
    except sqlite3.Error:
        block["cuts_unavailable"] = True
    return block


def warning_line(block: dict) -> str | None:
    cumulative = block.get("cumulative")
    if not isinstance(cumulative, dict) or cumulative.get("warning") is not True:
        return None
    if cumulative.get("invalid_rows"):
        return ("警告: cut の台帳に有限でない値の行があり、累積 cut 率を信用できません。"
                "止めてはいません。台帳を確認してください")
    return ("警告: 累積 cut 率 (自動の作動と手動の付け直しの各回率の合計) が現在の DD 閾値の "
            f"{CUMULATIVE_CUT_WARNING_MULTIPLE} 倍を超えています。止めてはいません。"
            "損失が大きくなっていないか確認してください")


#: status の kill switch 行の語 (paper の記録のみ)。
KILL_SWITCH_WORD = "記録のみ (paper)"
_RECORD_ONLY_REFUSAL = ("paper の DD kill switch は記録のみです。取引は止まらず、"
                        "解除や HWM の付け直しの操作は要りません")
#: ctl が何も送らずに返す文 (preflight)。
RECORD_ONLY_NOT_SENT = _RECORD_ONLY_REFUSAL + " (変更の要求は送っていません)"
#: server が拒否した後の文 (ctl の写像)と shell の文。
RECORD_ONLY_UNCHANGED = _RECORD_ONLY_REFUSAL + " (何も変えていません)"
_ACCOUNT_RECORD_WORDS = {"ok": "正常", "unverified": "確認待ち (起動後の口座確認待ち)",
                         "failed": "故障 (口座記録の故障。DD 記録を含む)"}


def leftover_lines(latched: bool, marker: bool) -> list[str]:
    """記録のみの間に state へ残ったラッチ・解除途中の印の診断。取引には効いていない。
    解除の案内は出さない (起動時の整理で消える)。"""
    lines = []
    if latched:
        lines.append("診断: 旧ラッチの残りあり (取引には効いていません)")
    if marker:
        lines.append("診断: 旧い解除途中の印の残りあり (取引には効いていません)")
    return lines


def _pct(value: object) -> str:
    return f"{value:.2f}%" if type(value) in (int, float) else "-"


def _count(value: object) -> str:
    return str(value) if type(value) is int else "-"


def status_lines(block: object, when) -> list[str]:
    """status に足す行。``when`` は時刻の値を表示 tz の文字列にする関数。

    `afx ctl killswitch reset` の案内は出さない (paper は止めず、解除する物が無い)。"""
    if not isinstance(block, dict):
        return []
    lines = []
    record = block.get("account_record")
    if isinstance(record, dict):
        state = record.get("state")
        text = f"口座記録: {_ACCOUNT_RECORD_WORDS.get(state, '不明')}"
        if state == "failed":
            text += f" 開始 {when(record.get('since'))} 回数 {_count(record.get('failures'))}"
            if record.get("cause") == "residual":
                text += (" この故障の間に、未確定の書込みが接続に残ったことがあります"
                         " (その間は exits・強制決済も止まっていた可能性があります)")
        lines.append(text)
    if block.get("cuts_unavailable") is True:
        lines.append("DD の作動の記録: 読めません")
        return lines
    trips, manual = block.get("trips"), block.get("manual_rebases")
    cumulative = block.get("cumulative")
    if isinstance(trips, dict):
        text = f"DD の作動 (記録のみ): {_count(trips.get('count'))} 回"
        if trips.get("last_id") is not None:
            text += (f"、直近 #{_count(trips.get('last_id'))} {when(trips.get('tripped_at'))} "
                     f"cut 率 {_pct(trips.get('last_rate'))}")
        lines.append(text)
    if isinstance(trips, dict) and isinstance(manual, dict) and isinstance(cumulative, dict):
        lines.append(
            f"累積 cut 率: 自動 {_pct(trips.get('rate_sum'))} ({_count(trips.get('count'))} 回) "
            f"+ 手動 {_pct(manual.get('rate_sum'))} ({_count(manual.get('count'))} 回) "
            f"= {_pct(cumulative.get('rate_sum'))} "
            f"(警告の水準 {_pct(cumulative.get('limit_pct'))})")
    warning = warning_line(block)
    if warning is not None:
        lines.append(warning)
    return lines
