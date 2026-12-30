"""改善の指示と、その回の記録。

指示は利用者の依頼 1 件で、目的・期限・回数は後から変えない。回は 1 mission 分で、
始める前に行を作って回数を消費する。通し番号・使った回数・連続の失敗は行から数え、
別の列には持たない (行は消さない)。

書込みは呼び出し元が `transaction` の中で行う。状態の列を書き換えるのは `_set_state`
だけで、指示の終わりは `_end_if_due` と `cancel` がそこを通る。
"""
from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agentic_fx.core import improve_repeat as ir

MANUAL_RUNS_WINDOW = timedelta(hours=24)
MAX_DEADLINE = timedelta(days=7)
#: 1 つの指示で、回の前の確認に落ちてよい回数。達したら続きを断る
CHECK_FAILURE_LIMIT = 3

ACTIVE = "active"
ENDED = "ended"
END_USED_UP = "used_up"
END_DEADLINE = "deadline"
END_CONSECUTIVE_FAILURES = "consecutive_failures"
END_RESOURCE_EXHAUSTED = "resource_exhausted"
END_CANCELLED = "cancelled"
END_IDLE_RUNS = ir.STOP_IDLE_RUNS

RESERVED = "reserved"
RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"
INTERRUPTED = "interrupted"
_OPEN = (RESERVED, RUNNING)

# 指示が終わる以外の理由で回を始めないときの固定語
REFUSED_ENDED = "directive_ended"
REFUSED_CLOCK = "clock_rewound"
REFUSED_RUNNING = "improve_running"


@dataclass(frozen=True)
class Reservation:
    run_id: int
    no: int
    remaining_runs: int | None
    deadline_at: datetime


def _iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("improve_directives: naive datetime は受け付けない")
    return moment.astimezone(timezone.utc).isoformat()


@contextlib.contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """読んで確かめてから書くまでを、他の書込みが割り込まない 1 つの transaction にする。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _set_state(conn: sqlite3.Connection, table: str, row_id: int,
               expect: tuple[str, ...], state: str, **columns) -> bool:
    assignments = "".join(f", {name}=?" for name in columns)
    marks = ",".join("?" * len(expect))
    cursor = conn.execute(
        f"UPDATE {table} SET state=?{assignments} WHERE id=? AND state IN ({marks})",
        (state, *columns.values(), row_id, *expect))
    return cursor.rowcount == 1


# ------------------------------------------------------------------ 読取

def seq(conn: sqlite3.Connection) -> int:
    """指示の作成・終了、回の予約・終了、回の前の確認の不合格のたびに 1 増える通し番号。"""
    return conn.execute(
        "SELECT (SELECT COUNT(*) + COUNT(ended_at) + COALESCE(SUM(check_failures), 0)"
        " FROM improve_directives)"
        " + (SELECT COUNT(*) + COUNT(finished_at) FROM improve_directive_runs)").fetchone()[0]


def latest(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM improve_directives ORDER BY id DESC LIMIT 1").fetchone()


def get(conn: sqlite3.Connection, directive_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM improve_directives WHERE id=?",
                        (directive_id,)).fetchone()


def choice(conn: sqlite3.Connection, directive_id: int) -> tuple[str, str] | None:
    """指示に選んだ (backend, モデル)。設定に従う指示なら None。"""
    row = conn.execute("SELECT backend, model FROM improve_directives WHERE id=?",
                       (directive_id,)).fetchone()
    return None if row is None or row["backend"] is None else (row["backend"], row["model"])


def runs(conn: sqlite3.Connection, directive_id: int) -> list[sqlite3.Row]:
    """新しい順。"""
    return conn.execute(
        "SELECT * FROM improve_directive_runs WHERE directive_id=? ORDER BY no DESC",
        (directive_id,)).fetchall()


def notice_fields(conn: sqlite3.Connection, mission_id: int) -> dict:
    """指示から始まった mission の通知に添える、指示の残り。指示が無ければ空。"""
    row = conn.execute(
        "SELECT d.max_runs - r.no AS remaining, d.deadline_at FROM improve_directive_runs r "
        "JOIN improve_directives d ON d.id = r.directive_id WHERE r.mission_id=?",
        (mission_id,)).fetchone()
    if row is None:
        return {}
    return {"directive_remaining_runs": row["remaining"],
            "directive_deadline_epoch": int(
                datetime.fromisoformat(row["deadline_at"]).timestamp())}


def consecutive_failures(conn: sqlite3.Connection, directive_id: int) -> int:
    count = 0
    for row in runs(conn, directive_id):
        if row["state"] in _OPEN:
            continue
        if row["state"] == COMPLETED:
            break
        count += 1
    return count


def consecutive_idle(conn: sqlite3.Connection, directive_id: int) -> int:
    """新しい順に続いた空回りの回。終わっていない回と失敗・中断の回は飛ばす。
    完了した回で空回りと分からないもの (NULL を含む) があれば、そこで切れる。"""
    count = 0
    for row in runs(conn, directive_id):
        if row["state"] != COMPLETED:
            continue
        if row["idle"] != 1:
            break
        count += 1
    return count


def has_open_run(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM improve_directive_runs WHERE state IN (?,?) LIMIT 1",
                        _OPEN).fetchone() is not None


def manual_runs_24h(conn: sqlite3.Connection, now: datetime) -> int:
    """直近 24 時間に、経路を問わず手動で始まった改善の数。`trigger` の NULL は手動。"""
    return conn.execute(
        "SELECT COUNT(*) FROM improvement_runs WHERE mission_id IS NOT NULL "
        "AND COALESCE(trigger,'manual')='manual' AND julianday(started_at) > julianday(?)",
        (_iso(now - MANUAL_RUNS_WINDOW),)).fetchone()[0]


def _clock_rewound(conn: sqlite3.Connection, now: datetime) -> bool:
    row = conn.execute(
        "SELECT MAX(at) FROM ("
        "SELECT created_at AS at FROM improve_directives"
        " UNION ALL SELECT ended_at FROM improve_directives"
        " UNION ALL SELECT started_at FROM improve_directive_runs"
        " UNION ALL SELECT finished_at FROM improve_directive_runs)").fetchone()
    # 書くときに UTC の ISO 8601 にそろえているので、時刻として比べられる
    return row[0] is not None and now < datetime.fromisoformat(row[0])


# ------------------------------------------------------------------ 書込み

def _end_if_due(conn: sqlite3.Connection, directive_id: int, now: datetime) -> str | None:
    """終わる条件を 1 か所で判定する。終わっていれば (今終えた場合も) その理由を返す。"""
    directive = get(conn, directive_id)
    if directive["state"] != ACTIVE:
        return directive["end_reason"]
    rows = runs(conn, directive_id)
    open_run = any(row["state"] in _OPEN for row in rows)
    reason = None
    if rows and rows[0]["failure"] == ir.FAILURE_RESOURCE_EXHAUSTED:
        reason = END_RESOURCE_EXHAUSTED
    elif consecutive_failures(conn, directive_id) >= ir.CONSECUTIVE_FAILURE_LIMIT:
        reason = END_CONSECUTIVE_FAILURES
    elif (directive["max_runs"] is not None
            and len(rows) >= directive["max_runs"] and not open_run):
        reason = END_USED_UP
    elif (directive["idle_limit"] is not None
            and consecutive_idle(conn, directive_id) >= directive["idle_limit"]):
        reason = END_IDLE_RUNS
    elif now >= datetime.fromisoformat(directive["deadline_at"]):
        reason = END_DEADLINE
    if reason is not None:
        _set_state(conn, "improve_directives", directive_id, (ACTIVE,), ENDED,
                   end_reason=reason, ended_at=_iso(now))
    return reason


def expire(conn: sqlite3.Connection, now: datetime) -> None:
    """誰も回を始めないまま期限などの条件を満たした指示を終える。"""
    row = conn.execute("SELECT id FROM improve_directives WHERE state=?", (ACTIVE,)).fetchone()
    if row is not None:
        _end_if_due(conn, row["id"], now)


def create(conn: sqlite3.Connection, *, objective: str, deadline_at: datetime,
           max_runs: int | None, now: datetime, backend: str | None = None,
           model: str | None = None, idle_limit: int | None = None) -> int:
    """有効な指示が既にあれば DB の一意制約で失敗する。"""
    if (backend is None) != (model is None):
        raise ValueError("backend and model must be given together")
    return conn.execute(
        "INSERT INTO improve_directives (state, objective, created_at, deadline_at, max_runs, "
        "backend, model, idle_limit) VALUES (?,?,?,?,?,?,?,?)",
        (ACTIVE, objective, _iso(now), _iso(deadline_at), max_runs, backend, model, idle_limit)).lastrowid


def cancel(conn: sqlite3.Connection, directive_id: int, now: datetime) -> bool:
    return _set_state(conn, "improve_directives", directive_id, (ACTIVE,), ENDED,
                      end_reason=END_CANCELLED, ended_at=_iso(now))


def record_check_failure(conn: sqlite3.Connection, directive_id: int, reason: str) -> bool:
    """回の前の確認の不合格を数える。回数は消費しない。終わった指示には書かない。"""
    return conn.execute(
        "UPDATE improve_directives SET check_failures=check_failures+1, check_failure=? "
        "WHERE id=? AND state=?", (reason, directive_id, ACTIVE)).rowcount == 1


def reserve(conn: sqlite3.Connection, directive_id: int,
            now: datetime) -> "tuple[Reservation | None, str | None]":
    """回を始める条件を確かめ、通れば行を作って回数を消費する。

    戻りは (予約, None) か (None, 始めない理由)。期限などで指示を終える場合があるので、
    拒否でも呼び出し元は commit する。"""
    directive = get(conn, directive_id)
    if directive is None:
        return None, REFUSED_ENDED
    if _clock_rewound(conn, now):
        return None, REFUSED_CLOCK
    ended = _end_if_due(conn, directive_id, now)
    if ended is not None:
        return None, ended
    if has_open_run(conn):
        return None, REFUSED_RUNNING
    no = len(runs(conn, directive_id)) + 1
    run_id = conn.execute(
        "INSERT INTO improve_directive_runs (directive_id, no, state, started_at) "
        "VALUES (?,?,?,?)", (directive_id, no, RESERVED, _iso(now))).lastrowid
    remaining = None if directive["max_runs"] is None else directive["max_runs"] - no
    return Reservation(run_id, no, remaining,
                       datetime.fromisoformat(directive["deadline_at"])), None


def bind_mission(conn: sqlite3.Connection, run_id: int, mission_id: int) -> None:
    """mission を作る transaction の中で呼ぶ。"""
    if not _set_state(conn, "improve_directive_runs", run_id, (RESERVED,), RUNNING,
                      mission_id=mission_id):
        raise RuntimeError("improve directive run is not reserved")


def finish_run(conn: sqlite3.Connection, run_id: int, *, state: str, failure: str | None,
               now: datetime, idle: bool | None = None) -> str | None:
    """回の結果を書く。指示が終わっていれば (この回で終わる場合も) その理由を返す。"""
    if not _set_state(conn, "improve_directive_runs", run_id, _OPEN, state,
                      failure=failure, finished_at=_iso(now),
                      idle=None if idle is None else int(idle)):
        raise RuntimeError("improve directive run is already finished")
    directive_id = conn.execute("SELECT directive_id FROM improve_directive_runs WHERE id=?",
                                (run_id,)).fetchone()[0]
    return _end_if_due(conn, directive_id, now)


def recover(conn: sqlite3.Connection, now: datetime) -> int:
    """前の process が終わらせなかった回を中断にする。消費した回数は戻さず、続きも始めない。"""
    with transaction(conn):
        open_runs = conn.execute(
            "SELECT id FROM improve_directive_runs WHERE state IN (?,?) ORDER BY id",
            _OPEN).fetchall()
        for row in open_runs:
            finish_run(conn, row["id"], state=INTERRUPTED, failure=INTERRUPTED, now=now)
    return len(open_runs)
