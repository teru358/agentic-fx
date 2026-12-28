"""確定した最新の週の停止候補を、利用者の確認を待つ停止の依頼にする。

週次の処理が動くたびに照合する。確定とは別の transaction で書くので、途中で落ちても
次の実行が補う。自動では止めない。
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

from agentic_fx import weekly_review, weekly_review_labels
from agentic_fx.core import review_weeks
from agentic_fx.loops import econ_signal_report
from agentic_fx.ops import change_requests
from agentic_fx.ops.events import EventStore
from agentic_fx.plugin import read_model, switch
from agentic_fx.plugin.read_model import ReadInputs
from agentic_fx.store import supervise_requests as requests
from agentic_fx.store import weekly_review as store

_log = logging.getLogger(__name__)


def _candidates(conn: sqlite3.Connection, now: datetime) -> tuple[str | None, list[dict]]:
    """(週, 停止候補の行)。確定した最新の週が、猶予の過ぎた最新の週でなければ何も出さない
    (追いつきの途中の古い週と、時計が戻った間がこれに当たる)。打切りの週には行が無い。"""
    due = review_weeks.latest_due_week(now)
    week = store.latest_week(conn)
    if (due is None or week is None or week["week"] != due.isoformat()
            or now < datetime.fromisoformat(week["finalized_at"])):
        return None, []
    return week["week"], [row for row in store.strategies_of(conn, week["week"])
                          if row["sign"] == weekly_review.SIGN_STOP_CANDIDATE]


def _target_key(name: str) -> str:
    return change_requests.NewRequest(
        kind=requests.KIND_STRATEGY_STOP, reason="", name=name).target_key


def _wanted(conn: sqlite3.Connection, week: str, row: dict, now: datetime) -> bool:
    name, content = row["name"], row["content_hash"]
    waiting = requests.waiting_for(conn, _target_key(name))
    if waiting is not None and now < datetime.fromisoformat(waiting["expires_at"]):
        return False
    return not (requests.weekly_exists(conn, week, name, content)
                or requests.stop_rejected_recently(conn, name, content, now))


def _reason_text(week: str, row: dict) -> str:
    """固定の語と記録の数値だけで作る。"""
    text = (f"週次の評価 {week} で停止候補になりました。機械採点の平均 R は "
            f"{row['series']['all']['avg_r']:.2f} (採点 {row['n']} 件) で、"
            f"停止候補の線 -{weekly_review.ZERO_BAND:.2f} を下回っています。")
    words = [weekly_review_labels.reason_text(reason, row) for reason in row["reasons"]
             if reason in weekly_review_labels.REASON_WORDS or reason == "unscored_share"]
    if words:
        text += f" 要確認の理由: {'、'.join(words)}。"
    series = row["series"]["all"]
    if series.get("legacy_excluded"):
        text += f" 旧規則の採点 {series['legacy_rule_count']} 件は含めていません。"
    for note in econ_signal_report.score_notes(series, row.get("holes", {})):
        text += f" {note}。"
    return text


def propose_stops(conn: sqlite3.Connection, *, plugins_root: Path,
                  read_inputs: Callable[[sqlite3.Connection], ReadInputs],
                  clock: Callable[[], datetime],
                  write_scope: Callable | None = None) -> list[int]:
    """作った依頼の番号を返す。評価した版が今も配備されている戦略にだけ作る。"""
    now = clock()
    week, rows = _candidates(conn, now)
    rows = [row for row in rows if _wanted(conn, week, row, now)]
    if not rows:
        return []
    # 配備の走査は transaction の外で行い、走査の後に配備が動いた名前は次の実行に回す
    scanned = {row["name"]: switch.deploy_generation(conn, row["name"]) for row in rows}
    live = {target.name: target
            for target in read_model.forward_targets(read_inputs(conn))}
    created: list[int] = []
    with write_scope() if write_scope is not None else nullcontext():
        with requests.transaction(conn):
            expired = requests.expire(conn, now)
            for row in rows:
                name, content = row["name"], row["content_hash"]
                target = live.get(name)
                if (target is None or target.generation != row["generation"]
                        or not _wanted(conn, week, row, now)):
                    continue
                try:
                    snapshot = change_requests.strategy_state(conn, plugins_root, name)
                except change_requests.TargetUnreadable:
                    continue
                if (snapshot is None or snapshot["content_hash"] != content
                        or snapshot["generation"] != scanned[name]):
                    continue
                created.append(requests.create(
                    conn, kind=requests.KIND_STRATEGY_STOP, target_key=_target_key(name),
                    target={"name": name, "content_hash": content,
                            "generation": snapshot["generation"]},
                    snapshot=snapshot, body=None, reason_text=_reason_text(week, row), now=now,
                    origin=requests.WEEKLY, week=week, name=name, content_hash=content,
                    # 一意の鍵は評価した版の世代。配備の操作の番号は失敗した停止でも進む
                    generation=list(row["generation"])))
        events = EventStore(conn, wall_clock=clock)
        for request_id in expired:
            change_requests.emit_state(conn, events, request_id)
        for request_id in created:
            try:
                change_requests.announce_waiting(conn, events, request_id)
            except Exception as exc:  # noqa: BLE001 -- 欠けた知らせは定期の処理が出す
                _log.warning("weekly stop notice deferred id=%s error=%s", request_id,
                             type(exc).__name__)
    return created
