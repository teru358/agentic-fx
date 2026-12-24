"""口座スナップショットと HWM (入出金調整済み) — 設計書 §5 kill switch 定義。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from agentic_fx.core import time_cutover
from agentic_fx.core.timeutil import as_utc
from agentic_fx.store import snapshots


class SnapshotOutOfOrder(ValueError):
    """record_snapshot が時系列逆行の挿入を拒否した (時計異常)。"""


def _refuse_commits_while_residual(conn: sqlite3.Connection) -> None:
    """rollback できず未確定の書込みが残ったら、接続に commit を拒否させる。"""
    block = getattr(conn, "block_commit", None)
    if block is not None and conn.in_transaction:
        block("transaction_residual")


def _require_in_order(prev: dict | None, now: datetime) -> None:
    # HWM 連鎖は時系列順の挿入を前提とした累積計算であり、out-of-order 挿入は HWM を
    # 巻き戻しうる (fail-open の方向) ため拒否する。同一 ts は許可 (now == prev_ts は OK)。
    if prev is not None and now < datetime.fromisoformat(prev["ts"]):
        raise SnapshotOutOfOrder(
            f"record_snapshot: now ({now.isoformat()}) is older than "
            f"the latest snapshot ts ({prev['ts']}) — 時系列順の挿入"
            "が必要です (HWM 連鎖の巻き戻りを防止)")


def require_clock_in_order(conn: sqlite3.Connection, now: datetime) -> None:
    """最新の snapshot より前の時刻なら `SnapshotOutOfOrder`。読むだけで書かない。"""
    _require_in_order(snapshots.latest(conn), as_utc(now))


def record_snapshot(conn: sqlite3.Connection, *, now: datetime, balance: float,
                    equity: float, cashflow: float = 0.0,
                    source: str = "paper",
                    paper_dd_threshold_pct: float | None = None) -> dict:
    """口座 snapshot を 1 transaction で記録する。

    ``paper_dd_threshold_pct`` を渡した呼び出し (paper の記録専用規則) は、
    同じ transaction の中で DD 作動の判定と仮想 HWM の cut まで確定する。
    その経路では時刻逆行 (``SnapshotOutOfOrder``) 以外の失敗をすべて
    ``PaperDDRecordError`` に包み、transaction 全体を rollback する。
    """
    from agentic_fx.core import paper_dd

    record_only = paper_dd_threshold_pct is not None
    try:
        now = as_utc(now)
        # read-modify-write を単一トランザクションで (HWM の巻き戻り防止)
        conn.execute("BEGIN IMMEDIATE")
        prev = snapshots.latest(conn)
        _require_in_order(prev, now)
        prev_hwm = (prev["hwm"] + cashflow) if prev else equity
        if record_only:
            # max() が非有限の直前 HWM を有限値で上書きしてしまう前に検査する
            paper_dd.require_finite(prev_hwm=prev_hwm, balance=balance,
                                    equity=equity, cashflow=cashflow)
        hwm = max(prev_hwm, equity)
        if record_only:
            paper_dd.require_finite(balance=balance, equity=equity, hwm=hwm,
                                    cashflow=cashflow)
        cur = conn.execute(
            "INSERT INTO account_snapshots (ts, balance, equity, hwm, "
            "cashflow, source) VALUES (?,?,?,?,?,?)",
            (now.isoformat(), balance, equity, hwm, cashflow, source))
        trip = None
        if record_only:
            trip = paper_dd.trip_in_txn(
                conn,
                {"id": cur.lastrowid, "ts": now.isoformat(),
                 "balance": balance, "equity": equity, "hwm": hwm,
                 "cashflow": cashflow, "source": source},
                paper_dd_threshold_pct)
        conn.commit()
    except BaseException as e:
        try:
            conn.rollback()
        except BaseException as rollback_error:  # noqa: BLE001
            _refuse_commits_while_residual(conn)
            # KeyboardInterrupt・SystemExit は握らず伝播させる。通常の失敗は
            # 記録専用なら元の例外を優先する
            if (not isinstance(rollback_error, Exception) or not record_only
                    or not isinstance(e, Exception)):
                raise
        if record_only and isinstance(e, Exception) \
                and not isinstance(e, (SnapshotOutOfOrder,
                                       paper_dd.PaperDDRecordError)):
            raise paper_dd.PaperDDRecordError(
                f"{type(e).__name__}: {e}") from e
        raise
    result = {"ts": now.isoformat(), "balance": balance, "equity": equity,
              "hwm": hwm, "cashflow": cashflow, "source": source}
    if record_only:
        result["trip"] = trip
    return result


def drawdown_pct(equity: float, hwm: float) -> float:
    if hwm <= 0:
        return 0.0
    return max(0.0, (hwm - equity) / hwm * 100.0)


def drawdown_kill_reached(equity: float, hwm: float, kill_pct: float) -> bool:
    """現在 DD が kill 閾値以上か (一致で停止)。"""
    return drawdown_pct(equity, hwm) >= kill_pct


def daily_start_snapshot(conn: sqlite3.Connection, now: datetime,
                         day_start: datetime, *,
                         max_age_hours: float = 48.0
                         ) -> tuple[float, str] | None:
    """Reference equity for a day beginning at ``day_start`` and its snapshot ts."""
    now = as_utc(now)
    row = snapshots.first_since(conn, day_start)
    if row is None:
        row = snapshots.last_before(conn, day_start)
        if row is None:
            return None
        age = now - datetime.fromisoformat(row["ts"])
        if age > timedelta(hours=max_age_hours):
            return None  # 陳腐化 → fail closed
    # 日初以降の入出金を加算 (入金を損失/利益に混ぜない)
    cf = conn.execute(
        "SELECT COALESCE(SUM(cashflow), 0) AS cf FROM account_snapshots "
        "WHERE ts > ? AND ts <= ?",
        (row["ts"], now.isoformat())).fetchone()["cf"]
    return row["equity"] + cf, row["ts"]


def daily_start_equity(conn: sqlite3.Connection, now: datetime, *,
                       max_age_hours: float = 48.0) -> float | None:
    now = as_utc(now)

    def reference(day_start: datetime) -> float | None:
        found = daily_start_snapshot(conn, now, day_start,
                                     max_age_hours=max_age_hours)
        return None if found is None else found[0]

    return time_cutover.daily_base(conn, now, reference)


SNAPSHOT_MAX_AGE_MIN = 10.0
# 時計の細かな補正として許す、記録が今より先にある幅
SNAPSHOT_MAX_AHEAD = timedelta(minutes=1)


def is_ahead(ts: datetime, now: datetime) -> bool:
    """記録時刻が今より `SNAPSHOT_MAX_AHEAD` を超えて先か (時計が戻った)。"""
    return ts - now > SNAPSHOT_MAX_AHEAD


def is_stale(ts: datetime, now: datetime, *,
             max_age_min: float = SNAPSHOT_MAX_AGE_MIN) -> bool:
    """記録時刻から ``max_age_min`` 分を超えて経っているか、記録が今より 1 分を超えて先なら陳腐
    (どちらもちょうどは新鮮)。"""
    return now - ts > timedelta(minutes=max_age_min) or is_ahead(ts, now)


def current_account(conn: sqlite3.Connection, now: datetime, *,
                    max_age_min: float = SNAPSHOT_MAX_AGE_MIN
                    ) -> tuple[float, float] | None:
    now = as_utc(now)
    row = snapshots.latest(conn)
    if row is None:
        return None
    if is_stale(datetime.fromisoformat(row["ts"]), now, max_age_min=max_age_min):
        return None  # 陳腐化 → fail closed
    return row["equity"], row["hwm"]
