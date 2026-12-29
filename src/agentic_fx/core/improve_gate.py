"""指示の回を始める前と終えた後に、必ず通る関所。

`ImproveSupervisor.submit_repeat` に渡す。どの呼び出しも失敗を握りつぶさないので、
呼び出し元は例外を「この回は走らせない / 次の回を始めない」として扱う。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from agentic_fx.core import improve_repeat as ir
from agentic_fx.store import db as db_mod
from agentic_fx.store import improve_directives as store

if TYPE_CHECKING:
    from agentic_fx.core.contracts import Clock

# mission を作れなかった回の固定語
FAILURE_NOT_STARTED = "mission_not_started"
#: 関所の読み書きが失敗したときの停止の理由
STOP_GATE_ERROR = "gate_error"


class DirectiveGate:
    def __init__(self, *, directive_id: int, db_path: Path, clock: "Clock") -> None:
        self._directive_id = directive_id
        self._db_path = db_path
        self._clock = clock
        self._deadline_at: datetime | None = None

    def choice(self) -> "tuple[str, str] | None":
        """指示に選んだ (backend, モデル)。設定に従う指示なら None。"""
        conn = db_mod.connect(self._db_path)
        try:
            directive = store.get(conn, self._directive_id)
            if directive is not None:
                self._deadline_at = datetime.fromisoformat(directive["deadline_at"])
            return store.choice(conn, self._directive_id)
        finally:
            conn.close()

    def past_deadline(self) -> bool:
        """`choice` で読んだ指示の期限を過ぎたか。期限は後から変わらないので DB を読まない。"""
        return self._deadline_at is not None and self._clock.now() >= self._deadline_at

    def refusal(self) -> str | None:
        """今予約したら断られる理由。予約と同じ規則を通し、予約そのものは残さない。"""
        conn = db_mod.connect(self._db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                reservation, reason = store.reserve(conn, self._directive_id, self._clock.now())
                if reservation is None:
                    # 期限などで指示を終えた場合があるので残す
                    conn.commit()
                return reason
            finally:
                if conn.in_transaction:
                    conn.rollback()
        finally:
            conn.close()

    def record_check_failure(self, reason: str) -> str | None:
        """回の前の確認の不合格を数える。その間に指示が終わっていれば、数えずに理由を返す。"""
        conn = db_mod.connect(self._db_path)
        try:
            with store.transaction(conn):
                if store.record_check_failure(conn, self._directive_id, reason):
                    return None
                directive = store.get(conn, self._directive_id)
                return (store.REFUSED_ENDED if directive is None
                        else directive["end_reason"] or store.REFUSED_ENDED)
        finally:
            conn.close()

    def reserve(self) -> "tuple[store.Reservation | None, str | None]":
        conn = db_mod.connect(self._db_path)
        try:
            with store.transaction(conn):
                return store.reserve(conn, self._directive_id, self._clock.now())
        finally:
            conn.close()

    def finish(self, reservation: "store.Reservation",
               outcome: "ir.MissionOutcome") -> str | None:
        """回の結果を書く。指示が終わっていれば理由を返す。"""
        conn = db_mod.connect(self._db_path)
        try:
            with store.transaction(conn):
                state, failure = self._result(conn, outcome)
                return store.finish_run(conn, reservation.run_id, state=state,
                                        failure=failure, now=self._clock.now(),
                                        idle=outcome.idle)
        finally:
            conn.close()

    @staticmethod
    def _result(conn, outcome: "ir.MissionOutcome") -> "tuple[str, str | None]":
        if outcome.status == ir.STATUS_SHUTDOWN:
            done = conn.execute("SELECT 1 FROM missions WHERE id=? AND status='completed'",
                                (outcome.mission_id,)).fetchone()
            if done is not None:
                # 停止が始まっても、最後まで終わった mission は失敗に数えない
                return store.COMPLETED, None
            return store.INTERRUPTED, ir.STATUS_SHUTDOWN
        if outcome.status == "completed":
            return store.COMPLETED, None
        if (outcome.status in ("failed", "timeout")
                and outcome.failure_class == ir.FAILURE_RESOURCE_EXHAUSTED):
            return store.FAILED, ir.FAILURE_RESOURCE_EXHAUSTED
        if outcome.mission_id is None:
            return store.FAILED, FAILURE_NOT_STARTED
        notice = conn.execute(
            "SELECT result_code, reason_code FROM improve_run_notices WHERE mission_id=?",
            (outcome.mission_id,)).fetchone()
        if (notice is not None and notice["result_code"] == "failed"
                and notice["reason_code"] is not None):
            return store.FAILED, notice["reason_code"]
        return store.FAILED, "timeout" if outcome.status == "timeout" else "failed"
