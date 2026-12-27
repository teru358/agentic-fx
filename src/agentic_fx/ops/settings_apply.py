"""承認された設定の反映: 待って、file を入れ替え、再起動へ渡し、起動の後に結果を決める。

進行役の thread は 1 本で、自分の DB 接続を持つ。待つ間は transaction も承認の列も
core lock も持たない。`handed_off` の記録が境目で、それより前に終われば閉じた受付を必ず
開き直し、記録した後は必ず停止へ進む。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path

from agentic_fx.activity import ActivityLog, Category
from agentic_fx.config import Settings, load_settings_text
from agentic_fx.core import unit_admission
from agentic_fx.setup import candidate_logs, last_good
from agentic_fx.setup import settings_exchange as exchange
from agentic_fx.setup.running_settings import RunningSettings
from agentic_fx.store import supervise_requests as store

from . import settings_requests as requests

_log = logging.getLogger(__name__)

POLL_SEC = 1.0
APPLIED_PROTECTED = "applied_protected"
APPLIED_UNVERIFIED = "applied_unverified"

#: 最初の周に出たら、例外が無くても保護を確かめたと言わない activity の event
PROTECTION_FAULTS = frozenset("""
account_unknown_cancel_pending close_retry_deferred close_retry_failed close_unknown
closed_bar_unavailable day_close_deferred day_close_window_unreadable exit_check_error
ingest_commit_failed ingest_prepare_failed late_bar_settle_error late_bar_uncertain
limit_expire_error limit_fill_error maintain_reservations_error mark_to_market_error
outage_observe_failed paper_dd_record_failed reconcile_error reconcile_pending
snapshot_out_of_order snapshot_protection_behind_skip snapshot_stale_bar_skip
snapshot_stale_rate_skip stopped_limit_error submit_unknown
""".split())


@dataclass(frozen=True)
class Parts:
    """外を動かす部品。test はここを差し替える。"""
    #: (候補の設定, 停止の合図) → 動いたか
    try_improve_model: Callable[[Settings, threading.Event], bool]
    try_trade_model: Callable[[Settings, threading.Event], bool]
    #: 再起動のための停止を始める。何度呼んでもよい
    request_restart: Callable[[], None]
    improve_wait_sec: float
    trade_wait_sec: float
    swap_in: Callable[..., exchange.Swap] = exchange.swap_in
    swap_out: Callable[..., str | None] = exchange.swap_out
    monotonic: Callable[[], float] = time.monotonic
    #: 承認の答えを読む側に残す時間。待つものが無い反映は、その前に API を閉じてしまう
    answer_sec: float = 2.0
    probes: requests.Probes = field(default_factory=requests.Probes)


@dataclass(frozen=True)
class _End:
    state: str
    outcome: str
    kept: str | None = None
    #: 候補で起動できなかった理由 (固定の文と項目名だけ)
    cause: str | None = None

    @property
    def detail(self) -> dict | None:
        found = {"kept_file": self.kept, "start_error": self.cause}
        return {key: value for key, value in found.items() if value} or None


class _HandOff(Enum):
    RECORDED = "recorded"
    NOT_RECORDED = "not_recorded"
    UNKNOWN = "unknown"


class _Stopped(Exception):
    """反映と関係のない停止が始まった。行は draining のまま残し、次の起動で決める。"""


class SettingsApply:
    def __init__(self, root: Path, running: RunningSettings, *, improve, trade,
                 connect: Callable[[], sqlite3.Connection], clock: Callable[[], datetime],
                 stop_event: threading.Event, parts: Parts,
                 activity: ActivityLog) -> None:
        self.root, self.running, self.parts = Path(root), running, parts
        self._improve, self._trade = improve, trade
        self._connect, self._clock, self._stop = connect, clock, stop_event
        self._activity = activity
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        #: DB に書けなかった結果。定期の処理が書き直す
        self._unsaved: dict[int, _End] = {}
        #: 読んだ設定が候補と同じだった依頼。最初の周の後に結果を付ける
        self._awaiting_cycle: list[int] = []
        self._cycle: tuple[bool, bool] | None = None
        self._leftovers_read = False
        self._started_here: set[int] = set()
        #: 承認の記録が誤りで終わり、進行役を始めなかった依頼
        self._never_started: set[int] = set()
        self._flush_lock = threading.Lock()
        #: 起動できなかった file の hash と理由。印は後で消えるので、始めに読んでおく
        self._failed_starts: dict[str, tuple[last_good.Reason, ...]] = {}
        mark, fallback = last_good.read_mark(self.root), running.fallback
        if mark is not None:
            self._failed_starts[mark.sha256] = mark.reasons
        if fallback is not None and fallback.failed_sha256 is not None:
            self._failed_starts[fallback.failed_sha256] = fallback.reasons

    @property
    def path(self) -> Path:
        return requests.settings_path(self.root)

    # ---------------------------------------------------------------- 依頼

    def prepare(self, changes: dict | None, pairs: list[str]) -> requests.Prepared:
        return requests.prepare(self.root, self.running, changes, pairs=pairs,
                                probes=self.parts.probes, stop=self._stop)

    def mismatch(self, conn: sqlite3.Connection, row: sqlite3.Row) -> str | None:
        return requests.current_mismatch(conn, row, running=self.running, root=self.root)

    def improve_state(self) -> tuple[bool, bool]:
        return self._improve.intake_view()

    @property
    def improve_closed(self) -> bool:
        return self._improve.intake_closed

    # ---------------------------------------------------------------- 進行

    def expect(self, request_id: int) -> None:
        """「実行中」にする前に呼ぶ。前の process の残りと間違えないため。"""
        self._started_here.add(request_id)

    def not_started(self, request_id: int) -> None:
        """承認の記録が誤りで終わり、進行役を始めない。

        誤りを返した commit が書けていることもある。次の定期の処理が、実行中の行があれば終わらせる。"""
        self._started_here.discard(request_id)
        self._never_started.add(request_id)
        self._leftovers_read = False

    def start(self, request_id: int) -> None:
        """承認の transaction の commit の後に呼ぶ。すぐ返る。"""
        self.expect(request_id)
        thread = threading.Thread(target=self.run, args=(request_id,), daemon=True,
                                  name="afx-settings-apply")
        self._thread = thread
        try:
            thread.start()
        except Exception as exc:  # noqa: BLE001 -- 進行役のいない依頼を「実行中」に残さない
            _log.error("settings apply could not start id=%s error=%s", request_id,
                       type(exc).__name__)
            self._thread = None
            self._remember(request_id, _End(store.FAILED, "internal_error"))

    def join(self, timeout: float) -> None:
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(max(0.0, timeout))

    def run(self, request_id: int) -> None:
        self.expect(request_id)
        owner = f"settings_apply:{request_id}"
        conn, end, handed_off, stopped = None, None, False, False
        try:
            conn = self._connect()
            end = self._drive(conn, request_id, owner)
            handed_off = end is None
        except _Stopped:
            stopped = True
        except Exception as exc:  # noqa: BLE001 -- 例外の文は設定の値を含みうる
            _log.error("settings apply failed id=%s error=%s", request_id, type(exc).__name__)
            end = _End(store.FAILED, "internal_error", self._left_behind(request_id))
        finally:
            if handed_off:
                self.parts.request_restart()
            elif not stopped:
                # 停止の途中で開き直すと、終わる process に新しい仕事が入る
                self._reopen(owner)
        try:
            if end is not None:
                self._remember(request_id, end)
                if conn is not None:
                    self.flush(conn)
            elif handed_off:
                self._activity.write(Category.SYSTEM, "settings_apply_handed_off",
                                     f"request={request_id}")
        except Exception as exc:  # noqa: BLE001 -- 書けなかった分は定期の処理が書く
            _log.warning("settings apply result deferred id=%s error=%s", request_id,
                         type(exc).__name__)
        finally:
            if conn is not None:
                conn.close()

    def _reopen(self, owner: str) -> None:
        for intake in (self._trade, self._improve):
            try:
                intake.open_intake(owner)
            except Exception:  # noqa: BLE001 -- 片方の失敗でもう片方を閉じたままにしない
                _log.exception("settings apply could not reopen an intake")

    def _left_behind(self, request_id: int) -> str | None:
        name = exchange.kept_name(request_id)
        try:
            return name if (self.path.parent / name).exists() else None
        except OSError:
            return None

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise _Stopped

    def _wait_until(self, ready: Callable[[], bool], limit_sec: float) -> bool:
        deadline = self.parts.monotonic() + limit_sec
        while True:
            self._check_stop()
            if ready():
                return True
            remaining = deadline - self.parts.monotonic()
            if remaining <= 0:
                return False
            self._stop.wait(min(POLL_SEC, remaining))

    def _model_works(self, trial, candidate: Settings) -> bool:
        works = trial(candidate, self._stop)
        # 停止で打ち切られた確認を、モデルの失敗にしない
        self._check_stop()
        return works

    def _drive(self, conn: sqlite3.Connection, request_id: int, owner: str) -> _End | None:
        """終わりの結果。`handed_off` を記録したか、していないと言えなければ None。"""
        parts = self.parts
        row = store.get(conn, request_id)
        snapshot = json.loads(row["snapshot_json"])
        roles = {model["role"] for model in snapshot["models"]}
        with candidate_logs.withheld():
            candidate = load_settings_text(row["body"])
        self._check_stop()
        if not self._improve.close_intake(owner):
            return _End(store.FAILED, "internal_error")
        # file を変える前に待つ。変えた後だと、入れ替わったまま動く時間が延びる
        self._stop.wait(parts.answer_sec)
        self._check_stop()
        if not self._wait_until(self._improve.intake_idle, parts.improve_wait_sec):
            return _End(store.FAILED, "improve_wait_timeout")
        if "improve" in roles and not self._model_works(parts.try_improve_model, candidate):
            return _End(store.FAILED, "model_check_failed")
        if not self._wait_until(lambda: self._trade.try_close_intake(owner),
                                parts.trade_wait_sec):
            return _End(store.FAILED, "trade_wait_timeout")
        if "trade" in roles and not self._model_works(parts.try_trade_model, candidate):
            return _End(store.FAILED, "model_check_failed")
        # systemctl の答えを待つ分があるので、照合と交換の前に済ませる
        if parts.probes.check_restart().refusal is not None:
            return _End(store.FAILED, unit_admission.UNIT_NOT_RESTARTING)
        self._check_stop()
        mismatch = self.mismatch(conn, row)
        if mismatch is not None:
            return _End(store.INVALIDATED, mismatch)
        candidate_sha256 = snapshot["candidate_sha256"]
        if json.loads(row["target_json"])["mode"] == "file":
            return (_End(store.FAILED, "internal_error")
                    if self._hand_off(conn, request_id, candidate_sha256)
                    is _HandOff.NOT_RECORDED else None)
        swap = parts.swap_in(self.path, row["body"].encode("utf-8"),
                             base_sha256=snapshot["base_sha256"], request_id=request_id)
        if swap.status != "exchanged":
            changed = swap.status == "changed"
            return _End(store.INVALIDATED if changed else store.FAILED,
                        "file_changed" if changed else "exchange_failed", swap.kept)
        # 確かめられないときに戻すと、記録した後に動き続けることになりうる。停止へ進み、
        # 次の起動が読んだ設定で決める
        if self._hand_off(conn, request_id, candidate_sha256) is not _HandOff.NOT_RECORDED:
            return None
        return _End(store.FAILED, "internal_error", parts.swap_out(
            self.path, candidate_sha256=candidate_sha256, request_id=request_id))

    def _hand_off(self, conn: sqlite3.Connection, request_id: int,
                  candidate_sha256: str) -> "_HandOff":
        handed = self._record_hand_off(conn, request_id)
        if handed is _HandOff.RECORDED:
            # 利用者が承認したので、前に起動できなかった内容でももう一度試す
            try:
                last_good.clear_mark(self.root, only=candidate_sha256)
            except Exception as exc:  # noqa: BLE001 -- 記録の後は、必ず停止へ進む
                _log.warning("failed start mark was not cleared id=%s error=%s", request_id,
                             type(exc).__name__)
        return handed

    def _record_hand_off(self, conn: sqlite3.Connection, request_id: int) -> "_HandOff":
        # 先に始まった停止は反映の停止ではない。入れ替えた file は次の起動が読む
        self._check_stop()
        try:
            with store.transaction(conn):
                moved = store.set_stage(conn, request_id, store.STAGE_HANDED_OFF,
                                        after=store.STAGE_DRAINING)
            return _HandOff.RECORDED if moved else _HandOff.NOT_RECORDED
        except Exception as exc:  # noqa: BLE001 -- 何で失敗しても、書けたかを確かめる
            _log.warning("settings apply hand-off not recorded id=%s error=%s", request_id,
                         type(exc).__name__)
            # commit の失敗は、書けた後のこともある。書けていれば戻さず停止へ進む
            try:
                recorded = store.get(conn, request_id)["stage"] == store.STAGE_HANDED_OFF
            except Exception:  # noqa: BLE001
                return _HandOff.UNKNOWN
            return _HandOff.RECORDED if recorded else _HandOff.NOT_RECORDED

    # ---------------------------------------------------------------- 結果の記録

    def _remember(self, request_id: int, end: _End) -> None:
        with self._lock:
            self._unsaved[request_id] = end

    def flush(self, conn: sqlite3.Connection) -> list[int]:
        """決まった結果を書く。進行役と定期の処理が、それぞれの接続で呼ぶ。"""
        with self._flush_lock:
            return self._flush(conn)

    def _flush(self, conn: sqlite3.Connection) -> list[int]:
        if not self._leftovers_read:
            self._read_leftovers(conn)
        self._decide_after_cycle(conn)
        with self._lock:
            waiting = dict(self._unsaved)
        written = []
        for request_id, end in waiting.items():
            with store.transaction(conn):
                moved = store.set_state(conn, request_id, end.state, self._clock(),
                                        outcome=end.outcome, detail=end.detail)
            with self._lock:
                self._unsaved.pop(request_id, None)
            if moved:
                written.append(request_id)
                self._announce(conn, request_id)
                self._activity.write(
                    Category.SYSTEM, "settings_apply_finished",
                    f"request={request_id} state={end.state} outcome={end.outcome}")
        return written

    def _announce(self, conn: sqlite3.Connection, request_id: int) -> None:
        from .change_requests import emit_state
        from .events import EventStore

        emit_state(conn, EventStore(conn, wall_clock=self._clock), request_id)

    # ---------------------------------------------------------------- 起動の後

    def _read_leftovers(self, conn: sqlite3.Connection) -> None:
        """前の process が残した反映を、この process が読んだ設定で決める。やり直さない。

        起動の時に読めなければ、次の定期の処理がもう一度読む。"""
        self._awaiting_cycle.clear()
        for row in store.running(conn):
            if row["kind"] != store.KIND_SETTINGS_APPLY or row["id"] in self._started_here:
                continue
            if row["id"] in self._never_started:
                self._remember(row["id"], _End(store.FAILED, "internal_error"))
                continue
            snapshot = json.loads(row["snapshot_json"])
            if self.running.sha256 == snapshot["candidate_sha256"]:
                # 再起動はしたので、短い間の回数に数える
                if row["stage"] == store.STAGE_DRAINING:
                    with store.transaction(conn):
                        store.set_stage(conn, row["id"], store.STAGE_HANDED_OFF,
                                        after=store.STAGE_DRAINING)
                self._awaiting_cycle.append(row["id"])
                continue
            if self._candidate_did_not_start(conn, row, snapshot):
                self._remember(row["id"], _End(
                    store.FAILED, "start_failed", self._put_back(row, snapshot),
                    last_good.reason_text(self._failed_starts[snapshot["candidate_sha256"]])))
                continue
            # 反映していないので、元の file は残す。消すのは自分が書いた候補だけ
            kept = exchange.settle_kept(self.path, request_id=row["id"],
                                        removable={snapshot["candidate_sha256"]})
            handed_off = row["stage"] == store.STAGE_HANDED_OFF
            self._remember(row["id"], _End(store.UNKNOWN, "outcome_unknown", kept)
                           if handed_off else
                           _End(store.FAILED, "stopped_before_apply", kept))
        self._leftovers_read = True

    def _candidate_did_not_start(self, conn: sqlite3.Connection, row: sqlite3.Row,
                                 snapshot: dict) -> bool:
        """候補の内容で起動できなかったか。"""
        if snapshot["candidate_sha256"] not in self._failed_starts:
            return False
        if row["stage"] == store.STAGE_HANDED_OFF:
            return True
        # 入れ替えた後、記録の前に止まった。候補で起動を試したので、記録した時と同じに扱う
        if (json.loads(row["target_json"])["mode"] == "file"
                or requests.file_sha256(self.path) != snapshot["candidate_sha256"]):
            return False
        with store.transaction(conn):
            store.set_stage(conn, row["id"], store.STAGE_HANDED_OFF, after=store.STAGE_DRAINING)
        return True

    def _put_back(self, row: sqlite3.Row, snapshot: dict) -> str | None:
        """入れ替えた file を反映の前の内容に戻し、別名に残った file の名前を返す。

        本来の名前が候補のままで、別名が元の file のときだけ戻す。結果を DB に書く前に
        止まっても、次の起動がもう一度呼ぶ。何度呼んでもよい。"""
        request_id, candidate = row["id"], snapshot["candidate_sha256"]
        if json.loads(row["target_json"])["mode"] != "file":
            alias = self.path.parent / exchange.kept_name(request_id)
            if requests.file_sha256(alias) == snapshot["base_sha256"]:
                self.parts.swap_out(self.path, candidate_sha256=candidate,
                                    request_id=request_id)
        return exchange.settle_kept(self.path, request_id=request_id, removable={candidate})

    @property
    def cycle_noted(self) -> bool:
        return self._cycle is not None

    def note_cycle(self, *, ok: bool, marked: bool) -> None:
        """最初の周の終わり。`ok` は誤りなく終わったか、`marked` は時価評価を記録したか。"""
        if self._cycle is None:
            self._cycle = (ok, marked)

    def _decide_after_cycle(self, conn: sqlite3.Connection) -> None:
        cycle = self._cycle
        if cycle is None:
            return
        while self._awaiting_cycle:
            request_id = self._awaiting_cycle[0]
            ok, marked = cycle
            protected = ok and (marked or requests.open_positions(conn) == 0)
            snapshot = json.loads(store.get(conn, request_id)["snapshot_json"])
            kept = exchange.settle_kept(
                self.path, request_id=request_id,
                removable={snapshot["candidate_sha256"], snapshot["base_sha256"]})
            self._remember(request_id, _End(
                store.DONE, APPLIED_PROTECTED if protected else APPLIED_UNVERIFIED, kept))
            self._awaiting_cycle.pop(0)
