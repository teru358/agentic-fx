"""paper の DD 記録専用規則 — 方針の判定と作動 (trip) の記録。

paper は資金が仮想なので、DD で取引を止めず、閾値に届いた地点を台帳に
記録して仮想 HWM を付け直す (cut)。backtest の再生も同じ規則。live (LATCH) は止める。
"""
from __future__ import annotations

import enum
import math
import sqlite3
import threading

from agentic_fx.core.paper_broker import PaperBroker
from agentic_fx.store import snapshots
from agentic_fx.store.db import AUTO_DD_CUT_SOURCE


class DDPolicy(enum.Enum):
    RECORD_ONLY = "record_only"
    LATCH = "latch"


class PaperDDRecordError(Exception):
    """MTM と作動の記録が確定できなかった (rollback 済み、tick は続ける)。"""


def dd_policy_for(broker: object) -> DDPolicy:
    """broker の種類から方針を導く。呼出し元は service.py と、ops 未注入の Commands。

    厳密に PaperBroker のときだけ RECORD_ONLY。subclass・wrapper・未知の
    broker は LATCH (明示的に対応を足すまで止める側)。
    """
    return (DDPolicy.RECORD_ONLY if type(broker) is PaperBroker
            else DDPolicy.LATCH)


def validate_policy(policy: object, broker: object) -> DDPolicy:
    """注入された方針の検査。不正値・RECORD_ONLY なのに paper でない broker は構築エラー。"""
    if not isinstance(policy, DDPolicy):
        raise TypeError(f"dd_policy must be DDPolicy, got {policy!r}")
    if policy is DDPolicy.RECORD_ONLY and type(broker) is not PaperBroker:
        raise ValueError(
            "RECORD_ONLY は PaperBroker (厳密一致) にだけ許される: "
            f"{type(broker).__name__}")
    return policy


def require_finite(**values: float) -> None:
    for name, v in values.items():
        if not isinstance(v, (int, float)) or not math.isfinite(v):
            raise PaperDDRecordError(f"non-finite accounting value: {name}")


def _drawdown_pct(equity: float, hwm: float) -> float:
    if hwm <= 0:
        return 0.0
    return max(0.0, (hwm - equity) / hwm * 100.0)


def trip_in_txn(conn: sqlite3.Connection, source: dict,
                threshold_pct: float) -> dict | None:
    """今 INSERT した paper snapshot (source) が DD 閾値に届いていれば、
    同じ transaction 内で cut の snapshot と台帳を INSERT する。

    commit する関数は使わない。戻り値は作動の情報 (無ければ None)。
    失敗は例外で、呼び出し側 (record_snapshot) が全体を rollback する。
    """
    from agentic_fx.core import accounting
    from agentic_fx.core.timeutil import as_utc
    from datetime import datetime

    if not (isinstance(threshold_pct, (int, float))
            and math.isfinite(threshold_pct) and 0 < threshold_pct <= 100):
        raise PaperDDRecordError(f"invalid drawdown threshold: {threshold_pct!r}")
    equity, hwm, balance = source["equity"], source["hwm"], source["balance"]
    require_finite(equity=equity, hwm=hwm, balance=balance)
    if equity <= 0 or hwm <= 0:
        return None  # 対象外 (既存の保護が効く)
    dd = _drawdown_pct(equity, hwm)
    if dd < threshold_pct:
        return None
    now = as_utc(datetime.fromisoformat(source["ts"]))
    before = accounting.daily_start_equity(conn, now)
    if before is None:
        raise PaperDDRecordError("daily start equity unknown before cut")
    cur = conn.execute(
        "INSERT INTO account_snapshots (ts, balance, equity, hwm, cashflow, "
        "source) VALUES (?,?,?,?,?,?)",
        (source["ts"], balance, equity, equity, 0.0, AUTO_DD_CUT_SOURCE))
    cut_id = cur.lastrowid
    cut = hwm - equity
    cut_pct = cut / hwm * 100.0
    cur = conn.execute(
        "INSERT INTO paper_dd_trips (tripped_at, source_snapshot_id, "
        "cut_snapshot_id, hwm_before, hwm_after, equity, balance, "
        "drawdown_pct, threshold_pct, cut, cut_pct) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (source["ts"], source["id"], cut_id, hwm, equity, equity, balance,
         dd, threshold_pct, cut, cut_pct))
    trip_id = cur.lastrowid
    latest = snapshots.latest(conn)
    if latest is None or latest["id"] != cut_id \
            or latest["source"] != AUTO_DD_CUT_SOURCE \
            or latest["equity"] != latest["hwm"] \
            or latest["balance"] != balance or latest["equity"] != equity:
        raise PaperDDRecordError("cut snapshot postcondition failed")
    after = accounting.daily_start_equity(conn, now)
    if after is None or after != before:
        raise PaperDDRecordError("daily start equity changed by cut")
    return {"id": trip_id, "source_snapshot_id": source["id"],
            "cut_snapshot_id": cut_id, "hwm_before": hwm, "hwm_after": equity,
            "equity": equity, "balance": balance, "drawdown_pct": dd,
            "threshold_pct": threshold_pct, "cut": cut, "cut_pct": cut_pct,
            "tripped_at": source["ts"]}


# ---- 口座記録の故障状態 (メモリのみ。再起動では必ず unverified から始まる) ----

HEALTH_UNVERIFIED = "unverified"
HEALTH_OK = "ok"
HEALTH_FAILED = "failed"
REASON_RECORD_FAILED = "口座記録の故障 (DD 記録を含む)"
REASON_UNVERIFIED = "起動後の口座確認待ち"
REASON_TRANSACTION_RESIDUAL = "transaction_residual"
# 故障の原因。residual は未確定の transaction が接続に残る故障で、exits・強制決済も止まる。
CAUSE_RECORD = "record"
CAUSE_RESIDUAL = "residual"
EVENT_FAILED = "failed"
EVENT_RESIDUAL = "residual"
EVENT_RESTORED = "restored"

# 通知 (service_health_changed) の対象になる遷移。unverified→ok と failed→failed は出さない。
_NOTIFIED = {(HEALTH_UNVERIFIED, HEALTH_FAILED): "failed",
             (HEALTH_OK, HEALTH_FAILED): "failed",
             (HEALTH_FAILED, HEALTH_OK): "restored"}
_PENDING_EVENTS_MAX = 64


class PaperDDHealth:
    """MTM と作動の記録が確定できているかの状態 (RECORD_ONLY 専用)。

    ok 以外の間は新規 open と指値約定を止める (close・cancel・exits は続ける)。
    状態の読み書きは core_lock の保持中だけ。status 用の ``snapshot()`` は
    lock を取らない表示専用の写し。
    """

    def __init__(self, lock) -> None:
        self._lock = lock
        self._state = HEALTH_UNVERIFIED
        self._since: str | None = None
        self._failures = 0
        self._last_reason: str | None = None
        self._cause: str | None = None
        # 起動前に最後の通知が故障のままだったとき、最初の ok で restored を出す
        self._restore_armed = False
        self._history: list[dict] = []
        # 未配送の通知対象の遷移 (古い順)。配送側 (core_lock の外) が読むので専用の
        # lock で守る。保存に失敗した分は残して再試行し、溢れたら古い方から捨てる。
        self._pending_lock = threading.Lock()
        self._pending_events: list[dict] = []
        self._event_seq = 0
        self._snap = self._build_snapshot()

    def _assert_owned(self) -> None:
        assert self._lock._is_owned(), "PaperDDHealth は core_lock の保持中だけ"

    def _build_snapshot(self) -> dict:
        return {"state": self._state, "since": self._since,
                "failures": self._failures, "last_reason": self._last_reason,
                "cause": self._cause}

    def _move(self, to: str, now) -> dict | None:
        """状態を移す。変わらなければ None、変わったら通知用の遷移 (対象外でも dict)。
        通知の queue への公開は呼出し側が状態・since・snapshot を更新し終えてから
        ``_publish`` で行う。"""
        if to == self._state:
            return None
        self._history.append({"at": None if now is None else now.isoformat(),
                              "from": self._state, "to": to})
        move = {"code": _NOTIFIED.get((self._state, to)),
                "at": None if now is None else now.isoformat()}
        self._state = to
        return move

    def _publish(self, move: dict | None) -> None:
        if move is None or move["code"] is None:
            return
        with self._pending_lock:
            self._event_seq += 1
            self._pending_events.append(
                {"seq": self._event_seq, "code": move["code"], "at": move["at"]})
            del self._pending_events[:-_PENDING_EVENTS_MAX]

    def check(self) -> str | None:
        """新規 open・指値約定を止める理由。ok なら None。"""
        self._assert_owned()
        if self._state == HEALTH_OK:
            return None
        return (REASON_RECORD_FAILED if self._state == HEALTH_FAILED
                else REASON_UNVERIFIED)

    def arm_restore_notice(self) -> None:
        """起動前の最後の通知が故障だった。最初の ok (unverified から) で restored を通知する。"""
        self._assert_owned()
        self._restore_armed = True

    def record_valid(self, now) -> str | None:
        """有効な MTM と作動判定が commit できた。failed から戻ったとき "restored"。"""
        self._assert_owned()
        was_failed = self._state == HEALTH_FAILED
        was_unverified = self._state == HEALTH_UNVERIFIED
        move = self._move(HEALTH_OK, now)
        if was_unverified and self._restore_armed and move is not None:
            move["code"] = EVENT_RESTORED
        self._restore_armed = False
        if was_failed:
            self._since = None
        self._last_reason = None
        self._cause = None
        self._snap = self._build_snapshot()
        self._publish(move)
        return "restored" if was_failed else None

    def _fail(self, now, reason: str, *, count: bool, cause: str) -> str | None:
        if count:
            self._failures += 1
        self._last_reason = reason
        self._restore_armed = False
        was_residual = self._cause == CAUSE_RESIDUAL
        if cause == CAUSE_RESIDUAL:
            self._cause = CAUSE_RESIDUAL
        elif self._cause is None:
            self._cause = cause
        move = self._move(HEALTH_FAILED, now)
        entered = move is not None
        if cause == CAUSE_RESIDUAL:
            if move is None and not was_residual:
                # すでに failed (通常の記録故障) の後に残存へ移った: 1 回だけ通知する
                move = {"code": EVENT_RESIDUAL, "at": None if now is None else now.isoformat()}
            elif move is not None and move["code"] == EVENT_FAILED:
                move["code"] = EVENT_RESIDUAL
        if entered:
            self._since = None if now is None else now.isoformat()
        self._snap = self._build_snapshot()
        self._publish(move)
        return "failed" if move is not None else None

    def record_failure(self, now, reason: str) -> str | None:
        """記録の失敗 (回数に数える)。ok / unverified から failed へ落ちたとき "failed"。"""
        self._assert_owned()
        return self._fail(now, reason, count=True, cause=CAUSE_RECORD)

    def note_residual(self, now) -> str | None:
        """未確定の transaction が接続に残っている。failed にして理由を
        ``transaction_residual`` にするが、失敗回数は増やさない (同じ記録失敗の続き、
        または rollback の再試行にすぎない)。"""
        self._assert_owned()
        return self._fail(now, REASON_TRANSACTION_RESIDUAL, count=False,
                          cause=CAUSE_RESIDUAL)

    def note_skipped(self, reason: str) -> None:
        """見送り (stale・評価の例外・時刻逆行)。状態は変えず理由だけ残す。"""
        self._assert_owned()
        self._last_reason = reason
        self._snap = self._build_snapshot()

    def snapshot(self) -> dict:
        """lock を取らない表示専用の写し。"""
        return dict(self._snap)

    def history(self) -> list[dict]:
        self._assert_owned()
        return list(self._history)

    def pending_events(self) -> list[dict]:
        """通知の配送側が読む未配送の遷移 (古い順、seq・code・at)。lock を取らない側から呼ぶ。"""
        with self._pending_lock:
            return [dict(e) for e in self._pending_events]

    def ack_event(self, seq: int) -> None:
        """配送できた遷移を消費済みにする (それ以前の分も含む)。"""
        with self._pending_lock:
            self._pending_events = [e for e in self._pending_events if e["seq"] > seq]
