"""orders 状態遷移規則 — 設計書 §12 の遷移図を機械可読化。store は無検証 CRUD のまま。"""
from __future__ import annotations

import itertools
import sqlite3
import threading
from collections.abc import Callable, Sequence
from datetime import datetime

from agentic_fx.core.contracts import OrderStatus as S
from agentic_fx.store import order_protection, orders
from agentic_fx.store.db import rollback_or_block


class LockFreeCounter:
    """加算側が lock も I/O も待たない counter。`incr()` は `next()` 1 回 (GIL 下で不可分)。

    読み取り側は自分の読み取りで進んだ分を差し引く。読む thread 同士だけが内部 lock で直列になる。
    """

    def __init__(self) -> None:
        self._count = itertools.count()
        self._reads = 0
        self._read_lock = threading.Lock()

    def incr(self) -> None:
        next(self._count)

    def value(self) -> int:
        with self._read_lock:
            seen = next(self._count) - self._reads
            self._reads += 1
            return seen


# observer が例外を投げた回数。transition は数えるだけで、記録や通知は読み手が行う。
observer_failures = LockFreeCounter()


class IllegalTransition(Exception):
    pass


class ObserverError(Exception):
    """observer の登録・解除の誤り (同じ接続への重複登録など)。"""


# commit の後に (遷移後の行, 遷移前 status, 遷移先 status) で呼ばれる読み取り専用の関数。
# observer は flock もファイル I/O もしない。例外は握りつぶされ、遷移の結果に影響しない。
Observer = Callable[[dict, str, str], None]


class _Registry:
    """接続ごとに observer を 1 つだけ持つ登録簿。接続を強参照するので解除が要る。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_conn: dict[int, tuple[sqlite3.Connection, Observer]] = {}

    def add(self, conn: sqlite3.Connection, fn: Observer) -> object:
        if not callable(fn):
            raise ObserverError("observer must be callable")
        with self._lock:
            if id(conn) in self._by_conn:
                raise ObserverError("observer already registered for this connection")
            self._by_conn[id(conn)] = (conn, fn)
        return _Token(id(conn), fn)

    def remove(self, token: object) -> None:
        if not isinstance(token, _Token):
            raise ObserverError("unknown observer token")
        with self._lock:
            held = self._by_conn.get(token.conn_id)
            if held is not None and held[1] is token.fn:
                del self._by_conn[token.conn_id]

    def get(self, conn: sqlite3.Connection) -> Observer | None:
        held = self._by_conn.get(id(conn))
        return held[1] if held is not None and held[0] is conn else None


class _Token:
    __slots__ = ("conn_id", "fn")

    def __init__(self, conn_id: int, fn: Observer) -> None:
        self.conn_id, self.fn = conn_id, fn


_REGISTRY = _Registry()


def observe(conn: sqlite3.Connection, fn: Observer) -> object:
    """接続 `conn` 上の遷移を commit の後に観測する。同じ接続への重複登録は拒否する。"""
    return _REGISTRY.add(conn, fn)


def unobserve(token: object) -> None:
    """登録を解く。解除済みの token は何もしない。"""
    _REGISTRY.remove(token)


TERMINAL: frozenset[S] = frozenset(
    {S.CLOSED, S.CANCELLED, S.REJECTED, S.EXPIRED, S.INVALIDATED})

ALLOWED: dict[S, frozenset[S]] = {
    S.APPROVAL_PENDING: frozenset(
        {S.SUBMITTING, S.REJECTED, S.EXPIRED, S.INVALIDATED}),
    S.SUBMITTING: frozenset({S.SUBMITTED, S.REJECTED, S.SUBMIT_UNKNOWN}),
    S.SUBMITTED: frozenset(
        {S.PENDING_FILL, S.PROTECTION_PENDING, S.SUBMIT_UNKNOWN}),
    S.PENDING_FILL: frozenset(
        {S.PROTECTION_PENDING, S.EXPIRED, S.CANCELLING}),
    S.CANCELLING: frozenset(
        {S.CANCELLED, S.CANCEL_UNKNOWN, S.PROTECTION_PENDING,
         S.EXPIRED}),  # 取消/約定競合、期限切れ取消の broker 確認後
    S.CANCEL_UNKNOWN: frozenset({S.CANCELLED, S.PROTECTION_PENDING}),
    S.PROTECTION_PENDING: frozenset({S.OPEN, S.CLOSING}),  # 保護確認失敗→緊急クローズ
    S.OPEN: frozenset({S.CLOSING}),
    S.CLOSING: frozenset({S.CLOSED, S.CLOSE_UNKNOWN}),
    S.CLOSE_UNKNOWN: frozenset({S.CLOSED, S.CLOSING}),
    S.SUBMIT_UNKNOWN: frozenset(
        {S.SUBMITTED, S.PENDING_FILL, S.PROTECTION_PENDING, S.REJECTED}),
}


def transition(conn: sqlite3.Connection, order_id: int, to: S,
               now: datetime, **fields) -> dict:
    cur = _checked_status(conn, order_id, to)
    orders.update_fields(conn, order_id, now=now, status=to, **fields)
    new = orders.get(conn, order_id)
    _notify(conn, new, cur, to)
    return new


def _checked_status(conn: sqlite3.Connection, order_id: int, to: S) -> S:
    row = orders.get(conn, order_id)
    if row is None:
        raise IllegalTransition(f"order {order_id} not found")
    cur = S(row["status"])
    if cur in TERMINAL or to not in ALLOWED.get(cur, frozenset()):
        raise IllegalTransition(f"{cur.value} -> {to.value} is not allowed")
    return cur


def _notify(conn: sqlite3.Connection, new: dict | None, cur: S, to: S) -> None:
    observer = _REGISTRY.get(conn)
    if observer is not None and new is not None:
        try:
            observer(dict(new), cur.value, to.value)
        except Exception:  # noqa: BLE001 — 通知は注文処理を止めない。数えるだけ
            observer_failures.incr()


def transition_with_record(conn: sqlite3.Connection, order_id: int,
                           steps: Sequence[tuple[S, dict]], now: datetime, *,
                           record: dict | None) -> dict:
    """続けて起こる遷移と保護の記録 (`order_protection`) を 1 つの transaction で確定する。

    `record` が None なら保護の記録は書かない (約定していない注文に水位を作らない)。

    途中で落ちたら全部が無かったことになる。observer は commit の後に、遷移の順で呼ぶ。
    失敗したら rollback して例外を返す。rollback できなければ接続に commit を拒否させ、
    後続の処理が途中の書込みを確定させないようにする。
    """
    if not steps:
        raise ValueError("steps must not be empty")
    if conn.in_transaction:
        raise sqlite3.OperationalError("a transaction is already open on this connection")
    seen: list[tuple[dict, S, S]] = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        for to, fields in steps:
            cur = _checked_status(conn, order_id, to)
            orders.write_fields(conn, order_id, now=now, status=to, **fields)
            seen.append((orders.get(conn, order_id), cur, to))
        if record is not None:
            order_protection.write(conn, order_id, now=now, **record)
        conn.commit()
    except BaseException:
        rollback_or_block(conn)
        raise
    for new, cur, to in seen:
        _notify(conn, new, cur, to)
    return seen[-1][0]
