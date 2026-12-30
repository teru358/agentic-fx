"""利用者の確認を待つ依頼と、確認なしで行う作業の件数の記録。

状態の列を書き換えるのは `set_state` だけで、許す遷移は `_SOURCES` の表で決まる。
書込みは呼び出し元が `transaction` の中で行う。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from agentic_fx.store.improve_directives import transaction

__all__ = ["transaction"]

WAITING = "waiting"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
REJECTED = "rejected"
WITHDRAWN = "withdrawn"
EXPIRED = "expired"
INVALIDATED = "invalidated"
UNKNOWN = "unknown"

SUPERVISOR = "supervisor"
WEEKLY = "weekly"

KIND_STRATEGY_STOP = "strategy_stop"
KIND_POLICY_ADD = "policy_add"
KIND_POLICY_REMOVE = "policy_remove"
KIND_POLICY_REPLACE = "policy_replace"
KIND_NEWS_SOURCE_SET = "news_source_set"
KIND_NEWS_SOURCE_ADD = "news_source_add"
KIND_SETTINGS_APPLY = "settings_apply"

# 設定の反映の段。handed_off の後は、必ず停止へ進む
STAGE_DRAINING = "draining"
STAGE_HANDED_OFF = "handed_off"
# unit の開始の上限を使い切らないための、設定の反映の回数
APPLY_LIMIT = 3
APPLY_WINDOW = timedelta(minutes=30)

WAITING_LIMIT = 5
TTL = {SUPERVISOR: timedelta(hours=24), WEEKLY: timedelta(days=7)}
FINISHED_LIMIT = 20
TASK_WINDOW = timedelta(hours=24)
# 却下した停止を、同じ版について週次で出し直さない期間
REJECT_COOLDOWN = timedelta(weeks=4)

# 方針の変更は DB に書いたが、方針の file をまだ作り直せていない。作り直せたら applied にする
APPLIED = "applied"
APPLIED_FILE_PENDING = "applied_file_pending"

# 遷移先ごとの、遷移元として許す状態
_SOURCES = {
    RUNNING: (WAITING,),
    DONE: (WAITING, RUNNING),
    FAILED: (WAITING, RUNNING),
    REJECTED: (WAITING,),
    WITHDRAWN: (WAITING,),
    EXPIRED: (WAITING,),
    INVALIDATED: (WAITING, RUNNING),
    UNKNOWN: (RUNNING,),
}


def _iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("supervise_requests: naive datetime は受け付けない")
    return moment.astimezone(timezone.utc).isoformat()


def is_due(row: sqlite3.Row, now: datetime) -> bool:
    return now >= datetime.fromisoformat(row["expires_at"])


def set_state(conn: sqlite3.Connection, request_id: int, state: str, now: datetime, *,
              outcome: str | None = None, decided_by: str | None = None,
              decided_via: str | None = None, detail: dict | None = None) -> bool:
    """許された遷移元にある行だけを書き換える。書き換えなければ False。

    期限を過ぎた待ちは、どの遷移を頼まれても期限切れにして False を返す。呼び出し元は
    commit してから断る (例外で抜けると期限切れも巻き戻る)。"""
    sources = _SOURCES[state]
    if state != EXPIRED and WAITING in sources:
        row = get(conn, request_id)
        if row is not None and row["state"] == WAITING and is_due(row, now):
            set_state(conn, request_id, EXPIRED, now, outcome="expired")
            return False
    columns: dict = {"state": state}
    if outcome is not None:
        columns["outcome"] = outcome
    if detail:
        columns["detail_json"] = json.dumps(detail, ensure_ascii=False)
    if decided_by is not None:
        columns.update(decided_by=decided_by, decided_via=decided_via, decided_at=_iso(now))
    if state != RUNNING:
        columns["finished_at"] = _iso(now)
    assignments = ",".join(f"{name}=?" for name in columns)
    marks = ",".join("?" * len(sources))
    cursor = conn.execute(
        f"UPDATE supervise_requests SET {assignments} WHERE id=? AND state IN ({marks})",
        (*columns.values(), request_id, *sources))
    return cursor.rowcount == 1


def create(conn: sqlite3.Connection, *, kind: str, target_key: str, target: dict,
           snapshot: dict, body: str | None, reason_text: str, now: datetime,
           origin: str = SUPERVISOR, week: str | None = None, name: str | None = None,
           content_hash: str | None = None, generation: list | None = None) -> int:
    """同じ対象の待ちがあれば DB の一意制約で失敗する。"""
    return conn.execute(
        "INSERT INTO supervise_requests (kind,origin,state,target_key,target_json,"
        "snapshot_json,body,reason_text,created_at,expires_at,week,name,content_hash,"
        "generation) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (kind, origin, WAITING, target_key, json.dumps(target, ensure_ascii=False),
         json.dumps(snapshot, ensure_ascii=False), body, reason_text, _iso(now),
         _iso(now + TTL[origin]), week, name, content_hash,
         None if generation is None else json.dumps(generation))).lastrowid


def get(conn: sqlite3.Connection, request_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM supervise_requests WHERE id=?",
                        (request_id,)).fetchone()


def waiting_for(conn: sqlite3.Connection, target_key: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM supervise_requests WHERE target_key=? AND state=?",
                        (target_key, WAITING)).fetchone()


def waiting_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM supervise_requests WHERE state=? AND origin=?",
                        (WAITING, SUPERVISOR)).fetchone()[0]


def listing(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """待ち・実行中の全部と、直近に終わったもの。"""
    open_rows = conn.execute(
        "SELECT * FROM supervise_requests WHERE state IN (?,?) ORDER BY id DESC",
        (WAITING, RUNNING)).fetchall()
    finished = conn.execute(
        "SELECT * FROM supervise_requests WHERE state NOT IN (?,?) "
        "ORDER BY finished_at DESC, id DESC LIMIT ?",
        (WAITING, RUNNING, FINISHED_LIMIT)).fetchall()
    return [*open_rows, *finished]


def running(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM supervise_requests WHERE state=? ORDER BY id",
                        (RUNNING,)).fetchall()


def open_settings_apply(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """待ちか実行中の設定の反映。合わせて 1 件まで。"""
    return conn.execute(
        "SELECT * FROM supervise_requests WHERE kind=? AND state IN (?,?) ORDER BY id LIMIT 1",
        (KIND_SETTINGS_APPLY, WAITING, RUNNING)).fetchone()


def recent_applies(conn: sqlite3.Connection, now: datetime) -> int:
    """直近に再起動まで進んだ設定の反映の数。"""
    return conn.execute(
        "SELECT COUNT(*) FROM supervise_requests WHERE kind=? AND stage=? AND "
        "(finished_at IS NULL OR julianday(finished_at) > julianday(?))",
        (KIND_SETTINGS_APPLY, STAGE_HANDED_OFF, _iso(now - APPLY_WINDOW))).fetchone()[0]


def set_stage(conn: sqlite3.Connection, request_id: int, stage: str, *,
              after: str | None) -> bool:
    """実行中の依頼の段を 1 つ進める。書き換えなければ False。"""
    return conn.execute(
        "UPDATE supervise_requests SET stage=? WHERE id=? AND state=? AND stage IS ?",
        (stage, request_id, RUNNING, after)).rowcount == 1


def expire(conn: sqlite3.Connection, now: datetime) -> list[int]:
    """期限を過ぎた待ちを期限切れにし、その番号を返す。"""
    due = [row["id"] for row in conn.execute(
        "SELECT id, expires_at FROM supervise_requests WHERE state=?", (WAITING,))
        if is_due(row, now)]
    return [request_id for request_id in due
            if set_state(conn, request_id, EXPIRED, now, outcome="expired")]


def has_due(conn: sqlite3.Connection, now: datetime) -> bool:
    return any(is_due(row, now) for row in conn.execute(
        "SELECT expires_at FROM supervise_requests WHERE state=?", (WAITING,)))


def waiting_ids(conn: sqlite3.Connection) -> list[int]:
    return [row[0] for row in conn.execute(
        "SELECT id FROM supervise_requests WHERE state=? ORDER BY id", (WAITING,))]


def file_pending_ids(conn: sqlite3.Connection) -> list[int]:
    return [row[0] for row in conn.execute(
        "SELECT id FROM supervise_requests WHERE state=? AND outcome=? ORDER BY id",
        (DONE, APPLIED_FILE_PENDING))]


def mark_file_written(conn: sqlite3.Connection, request_ids: list[int]) -> None:
    """方針の file に反映できた依頼の結果を applied にする。状態は変えない。"""
    conn.executemany(
        "UPDATE supervise_requests SET outcome=? WHERE id=? AND state=? AND outcome=?",
        [(APPLIED, request_id, DONE, APPLIED_FILE_PENDING) for request_id in request_ids])


def weekly_exists(conn: sqlite3.Connection, week: str, name: str, content_hash: str) -> bool:
    """その週がその版について既に提案したか (終わり方は問わない)。"""
    return conn.execute(
        "SELECT 1 FROM supervise_requests WHERE origin=? AND week=? AND name=? "
        "AND content_hash=?", (WEEKLY, week, name, content_hash)).fetchone() is not None


def stop_rejected_recently(conn: sqlite3.Connection, name: str, content_hash: str,
                           now: datetime) -> bool:
    """その版の停止を、直近に利用者が却下したか (依頼を作った者は問わない)。"""
    return any(now < datetime.fromisoformat(row[0]) + REJECT_COOLDOWN for row in conn.execute(
        "SELECT decided_at FROM supervise_requests WHERE kind=? AND state=? AND name=? "
        "AND content_hash=?", (KIND_STRATEGY_STOP, REJECTED, name, content_hash)))


# ------------------------------------------------------------------ 件数の上限

def task_count(conn: sqlite3.Connection, bucket: str, now: datetime) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM supervise_tasks WHERE bucket=? AND julianday(at) > julianday(?)",
        (bucket, _iso(now - TASK_WINDOW))).fetchone()[0]


def record_task(conn: sqlite3.Connection, bucket: str, now: datetime,
                job_id: str | None = None) -> None:
    conn.execute("INSERT INTO supervise_tasks (bucket, at, job_id) VALUES (?,?,?)",
                 (bucket, _iso(now), job_id))


def finish_task(conn: sqlite3.Connection, job_id: str, outcome: str,
                request_id: int | None = None) -> None:
    conn.execute("UPDATE supervise_tasks SET outcome=?, request_id=? WHERE job_id=?",
                 (outcome, request_id, job_id))


def recent_tasks(conn: sqlite3.Connection, bucket: str, limit: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM supervise_tasks WHERE bucket=? ORDER BY id DESC LIMIT ?",
                        (bucket, limit)).fetchall()
