"""`afx history sync / gaps list / conflicts list|show|resolve` の CLI。

sync・import (mt5)・resolve は afx が動いたままでも実行できる local CHANGE。DB は `open_history_db`
で開く: instance lock が取れたら `init_db` をして**すぐ放し**、取れなければ (保持者を決めつけず)
「使用中」として `init_db` を呼ばずに開く。bridge から取る sync・import は先に
`history-fetch.lock` を取り、「使用中」のときは各要求の前に `datafeed_outage_state` が ready かを見る。
gaps list と conflicts list/show は読み取り専用で、DB を作らず `mode=ro` で開く
(setup/enroll の保持者がいるときは読まない)。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from agentic_fx.backtest import history_resolve, history_sync
from agentic_fx.backtest.history_health import NO_BARS_RELPATH, NoBarsConfigError, load_no_bars
from agentic_fx.config import load_settings
from agentic_fx.store import history_sync as sync_store
from agentic_fx.datafeed import history_request
from agentic_fx.store import history_import
from agentic_fx.store.db import connect, connect_existing_rw, connect_observer_readonly, init_db
from agentic_fx.store.history_fetch_lock import (
    MANUAL_WAIT_SEC, HistoryFetchBusy, history_fetch_lock)
from agentic_fx.store.history_schema_check import missing_history_schema
from agentic_fx.store.instance_lock import InstanceAlreadyRunning, acquire_instance_lock

LOCKED_CODE = "instance_locked"
LOCKED_TEXT = (f"{LOCKED_CODE}: setup / enroll の実行中のため実行できません。"
               "終わってから再実行してください")
FETCH_BUSY_CODE = "history_fetch_busy"
FETCH_WAIT_TEXT = ("別の履歴の取得 (afx history sync・import・参照銘柄や見取り図の自動取得) が進行中です。"
                   "終わるまで最長 {minutes} 分待ちます")
FETCH_BUSY_TEXT = (f"{FETCH_BUSY_CODE}: 別の履歴の取得が終わらなかったため実行できません。"
                   "終わってから再実行してください")
SCHEMA_NOT_READY_CODE = "schema_not_ready"
SCHEMA_NOT_READY_TEXT = (f"{SCHEMA_NOT_READY_CODE}: 使用中の DB に、この操作に要る表または列が"
                         "ありません ({missing})。何も書いていません。daemon を再起動して schema を"
                         "導入してから再実行してください")
REPLACE_WAIT_TEXT = ("DB の控えを取ってから置換します。審査や配備の操作の最中なら、"
                     "終わるのをそれぞれ最長 10 分待ちます")
NOT_READY_CODE = "not_ready"
NOT_READY_TEXT = (f"{NOT_READY_CODE}: データ取得が ready ではないため、bridge には何も要求しません。"
                  "`afx status` で状態を確認してください")
NOT_INITIALIZED = "history_sync: not initialized (daemon を再起動して schema を導入してください)"

READONLY_COMMANDS = {("gaps", "list"), ("conflicts", "list"), ("conflicts", "show")}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def is_readonly(args: argparse.Namespace) -> bool:
    return (getattr(args, "history_command", None), _sub(args)) in READONLY_COMMANDS


def _sub(args: argparse.Namespace) -> str | None:
    return (getattr(args, "gaps_command", None) or getattr(args, "conflicts_command", None))


def is_history_change(args: argparse.Namespace) -> bool:
    command = getattr(args, "history_command", None)
    if command in ("import", "sync"):
        return True
    return command == "conflicts" and getattr(args, "conflicts_command", None) == "resolve"


class HistoryDbRefused(Exception):
    """DB を開かずに断る。text は人間向けの 1 行 (固定語から始まる)。"""

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text


@dataclass
class HistoryDb:
    conn: sqlite3.Connection
    in_use: bool        # instance lock を別の process が持っていた (保持者は決めつけない)


def outage_ready(conn: sqlite3.Connection) -> bool:
    """`datafeed_outage_state` が ready (行が無い間は daemon と同じく ready)。"""
    row = conn.execute("SELECT state FROM datafeed_outage_state WHERE id=1").fetchone()
    return row is None or row[0] == "ready"


@contextmanager
def open_history_db(root: Path) -> Iterator[HistoryDb]:
    """履歴の変更に使う DB 接続を開く。

    instance lock が取れたら `init_db` をして**すぐ放す** (長い取込の間、daemon の起動を妨げない)。
    取れなければ、setup・enroll の印があるときだけ断り、それ以外は「使用中」として
    `init_db` を呼ばずに既存の DB を開き、要る表と列を検査する (足りなければ断る)。"""
    db_dir = root / "data"
    db_path = db_dir / "agentic.db"
    try:
        lock = acquire_instance_lock(db_dir)
    except InstanceAlreadyRunning:
        lock = None
    conn = None
    try:
        if lock is not None:
            conn = connect(db_path)
            init_db(conn)
            in_use = False
        else:
            from agentic_fx.status import UNKNOWN_HOLDER, _locked_by

            if _locked_by(root) != UNKNOWN_HOLDER:
                raise HistoryDbRefused(LOCKED_TEXT)
            try:
                conn = connect_existing_rw(db_path)
            except FileNotFoundError:
                raise HistoryDbRefused(SCHEMA_NOT_READY_TEXT.format(missing="database")) from None
            missing = missing_history_schema(conn)
            if missing:
                raise HistoryDbRefused(SCHEMA_NOT_READY_TEXT.format(
                    missing=", ".join(missing[:5]) + (" ..." if len(missing) > 5 else "")))
            in_use = True
    except BaseException:
        if conn is not None:
            conn.close()
        raise
    finally:
        if lock is not None:
            lock.close()
    try:
        yield HistoryDb(conn, in_use)
    finally:
        conn.close()


def hold_fetch_lock(stack: ExitStack, root: Path) -> bool:
    """bridge から取る手動の操作が、取得の前から終わりまで持つ lock。最長 `MANUAL_WAIT_SEC` 待つ。取れなければ
    固定理由を出して False。"""
    def announce() -> None:
        print(FETCH_WAIT_TEXT.format(minutes=int(MANUAL_WAIT_SEC // 60)), file=sys.stderr)
    try:
        stack.enter_context(history_fetch_lock(root / "data", wait_sec=MANUAL_WAIT_SEC,
                                               on_wait=announce))
    except HistoryFetchBusy:
        print(FETCH_BUSY_TEXT, file=sys.stderr)
        return False
    return True


def ready_check_for(db: HistoryDb) -> Callable[[], bool] | None:
    """「使用中」のときだけ、各要求の前に見る ready の検査。空いていたときは見ない。"""
    return (lambda: outage_ready(db.conn)) if db.in_use else None


def register(history_sub, surface_kw) -> None:
    """`history` 配下に sync / gaps / conflicts を登録する。help は cli_surface から作る。"""
    sync = history_sub.add_parser("sync", **surface_kw("history sync", leaf=True))
    sync.add_argument("--rescan-holdout", action="store_true", dest="rescan_holdout",
                      help="現在の holdout を再検査して gap queue を作り直す (取得範囲は広げない)")
    sync.add_argument("--until-done", action="store_true", dest="until_done",
                      help="due の gap 取得が尽きる・失敗・進捗なしまで、上限付きの回を続ける")
    sync.add_argument("--day", action="append", dest="days", metavar="YYYY-MM-DD",
                      help="その UTC 日だけを bridge と照合し直す (繰り返せる。holdout の始まり以後の、"
                           "全部確定した日のみ)")
    sync.add_argument("--symbol", dest="symbol",
                      help="--day の照合を、この銘柄だけにする (省けば全銘柄)")

    gaps = history_sub.add_parser("gaps", **surface_kw("history gaps"))
    gaps_sub = gaps.add_subparsers(dest="gaps_command", required=True)
    gaps_sub.add_parser("list", **surface_kw("history gaps list", leaf=True))

    conflicts = history_sub.add_parser("conflicts", **surface_kw("history conflicts"))
    conflicts_sub = conflicts.add_subparsers(dest="conflicts_command", required=True)
    lst = conflicts_sub.add_parser("list", **surface_kw("history conflicts list", leaf=True))
    lst.add_argument("--state", choices=("open", "kept", "replaced", "superseded"),
                     help="この state の記録だけを表示する")
    show = conflicts_sub.add_parser("show", **surface_kw("history conflicts show", leaf=True))
    show.add_argument("conflict_id", type=int)
    resolve = conflicts_sub.add_parser("resolve", **surface_kw("history conflicts resolve",
                                                               leaf=True))
    resolve.add_argument("conflict_id", type=int)
    resolve.add_argument("--action", required=True, choices=history_resolve.ACTIONS,
                         help="keep-existing: 既存値を維持する判断を記録 / "
                              "replace-with-incoming: incoming 値で履歴を置き換える (epoch が変わる)")
    resolve.add_argument("--reason", required=True,
                         help="判断の理由 (人間専用の記録。ログや event には出さない)")


# ---- 読み取り専用 -------------------------------------------------------------

def _open_readonly(root: Path):
    """保持者を確かめて読み取り専用で開く。読まないときは (None, 固定の説明)。"""
    from agentic_fx.status import UNKNOWN_HOLDER, _locked_by, probe_instance_lock

    if probe_instance_lock(root) == "locked" and _locked_by(root) != UNKNOWN_HOLDER:
        return None, "setup / enroll の実行中のため読みません。終わってから再実行してください"
    db_path = root / "data" / "agentic.db"
    try:
        return connect_observer_readonly(db_path, force_ro=True), None
    except Exception:  # noqa: BLE001 - 作成も修復もせず、固定理由だけ
        return None, "database_unavailable: 履歴 DB を読み取り専用で開けませんでした"


def _has_table(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def dispatch_readonly(args: argparse.Namespace, root: Path) -> int:
    conn, message = _open_readonly(root)
    if conn is None:
        print(message)
        return 1
    try:
        if args.history_command == "gaps":
            return _gaps_list(conn, root)
        if args.conflicts_command == "list":
            return _conflicts_list(conn, args.state)
        return _conflicts_show(conn, args.conflict_id)
    finally:
        conn.close()


def _dataset_filter(root: Path):
    """現 dataset。settings が読めなければ全件 (None)。"""
    try:
        settings = load_settings(root / "config" / "settings.yaml")
        dataset = settings.backtest.dataset()
        return (dataset.source, dataset.base_interval)
    except Exception:  # noqa: BLE001
        return None


def _gaps_list(conn, root: Path) -> int:
    if not _has_table(conn, "history_sync_gaps"):
        print(NOT_INITIALIZED)
        return 0
    flt = _dataset_filter(root)
    where, params = ("WHERE source=? AND interval=?", list(flt)) if flt else ("", [])
    print("対象は holdout 内と直近です。in-sample は作りません。")
    cur = conn.execute(
        f"SELECT * FROM history_sync_gaps {where} ORDER BY symbol, day_utc, kind", params)
    rows = cur.fetchall()
    expired = 0
    shown = 0
    for r in rows:
        if r["state"] == "expired":
            expired += 1
            continue
        if r["state"] != "open":
            continue
        shown += 1
        detail = sync_store.gap_detail_text(sync_store.read_gap_detail(r["detail_json"]))
        print(f"gap symbol={r['symbol']} day={r['day_utc']} kind={r['kind']} "
              f"missing={r['missing_count'] if r['missing_count'] is not None else '-'} "
              f"attempts={r['attempts']} no_improve={r['no_improve_count']} "
              f"next_retry={r['next_retry_at'] or 'due'} first_seen={r['first_seen_at']}"
              + (f" {detail}" if detail else ""))
    if not shown:
        print("open gap はありません")
    if expired:
        print(f"expired: holdout 外、自動修復なし {expired} 日")
    scope = "WHERE source=? AND interval=? AND " if flt else "WHERE "
    states = conn.execute(
        f"SELECT * FROM history_sync_series_state {scope}symbol <> ? ORDER BY symbol",
        [*params, sync_store.CONTROL_SYMBOL]).fetchall()
    for s in states:
        print(f"series symbol={s['symbol']} last_processed_e={s['last_processed_e'] or 'uninitialized'} "
              f"attempts={s['attempts']} next_retry={s['next_retry_at'] or '-'} "
              f"last_error={s['last_error'] or '-'}")
    return 0


def _conflicts_list(conn, state: str | None) -> int:
    if not _has_table(conn, "history_conflicts"):
        print(NOT_INITIALIZED)
        return 0
    rows = conn.execute(
        "SELECT * FROM history_conflicts" + (" WHERE state=?" if state else "")
        + " ORDER BY id", ([state] if state else [])).fetchall()
    if not rows:
        print("conflict はありません")
    for r in rows:
        print(f"conflict id={r['id']} state={r['state']} source={r['source']} "
              f"interval={r['interval']} symbol={r['symbol']} bar_time={r['bar_time']} "
              f"seen={r['seen_count']} origin={r['origin']}/{r['last_origin']} "
              f"first_seen={r['first_seen_at']} last_seen={r['last_seen_at']}")
    return 0


def _conflicts_show(conn, conflict_id: int) -> int:
    if not _has_table(conn, "history_conflicts"):
        print(NOT_INITIALIZED)
        return 0
    r = conn.execute("SELECT * FROM history_conflicts WHERE id=?", (conflict_id,)).fetchone()
    if r is None:
        print(f"conflict_not_found: id={conflict_id}", file=sys.stderr)
        return 2
    for key in ("id", "state", "source", "interval", "symbol", "bar_time", "history_epoch",
                "origin", "last_origin", "seen_count", "first_seen_at", "last_seen_at",
                "first_run_id", "last_run_id", "existing_json", "incoming_json",
                "existing_digest", "incoming_digest", "resolved_at", "resolved_by",
                "resolution_action", "revision_id", "reason_ref"):
        print(f"{key}: {r[key]}")
    return 0


# ---- 変更 ---------------------------------------------------------------------

def run_sync_command(args: argparse.Namespace, root: Path, settings) -> int:
    """preflight と `--day` の検査は I/O の前 (lock も DB も開かない)。以降は fetch lock を取ってから
    DB を開く。"""
    days = getattr(args, "days", None)
    symbol = getattr(args, "symbol", None)
    try:
        history_sync.preflight(settings)
        if days is not None or symbol is not None:
            history_sync.plan_days(settings, _utc_now(), days=days or [], symbol=symbol,
                                   rescan=args.rescan_holdout, until_done=args.until_done)
    except history_sync.SyncRefused as exc:
        print(f"{exc.code}: 同期できません" + (f" ({exc.detail})" if exc.detail else ""),
              file=sys.stderr)
        return exc.rc
    try:
        no_bars = load_no_bars(root / NO_BARS_RELPATH)
    except NoBarsConfigError as exc:
        print(f"no_bars_unavailable: {exc}", file=sys.stderr)
        return 1
    with ExitStack() as stack:
        if not hold_fetch_lock(stack, root):
            return 1
        try:
            db = stack.enter_context(open_history_db(root))
        except HistoryDbRefused as exc:
            print(exc.text, file=sys.stderr)
            return 1
        ready_check = ready_check_for(db)
        if ready_check is not None and not ready_check():
            print(NOT_READY_TEXT, file=sys.stderr)
            return 1
        try:
            result = history_sync.run_sync(
                db.conn, settings, now=_utc_now(), no_bars=no_bars, rescan=args.rescan_holdout,
                until_done=args.until_done, ready_check=ready_check, days=days,
                symbol=symbol, run_kw=dict(history_import.MANUAL_WRITE_KW))
        except history_sync.SyncRefused as exc:   # 検査の後に日の確定の境をまたいだとき
            print(f"{exc.code}: 同期できません" + (f" ({exc.detail})" if exc.detail else ""),
                  file=sys.stderr)
            return exc.rc
        for line in history_sync.render(result, settings.backtest.dataset(),
                                        until_done=args.until_done):
            print(line)
        return result.rc


def run_resolve_command(args: argparse.Namespace, root: Path) -> int:
    db_path = root / "data" / "agentic.db"
    try:
        with open_history_db(root) as db:
            if args.action == "replace-with-incoming":
                print(REPLACE_WAIT_TEXT, file=sys.stderr)
            try:
                done = history_resolve.resolve(
                    db.conn, db_path, conflict_id=args.conflict_id, action=args.action,
                    reason=args.reason, root=root)
            except history_resolve.ResolveError as exc:
                print(f"{exc.code}: 解決しませんでした (conflict id={args.conflict_id})",
                      file=sys.stderr)
                if exc.hint:
                    print(exc.hint, file=sys.stderr)
                return exc.rc
    except HistoryDbRefused as exc:
        print(exc.text, file=sys.stderr)
        return 1
    note = "" if done.changed else " (すでに同じ状態です。変更なし)"
    print(f"resolved id={done.conflict_id} action={done.action} state={done.state}{note}")
    if done.revision_id is not None:
        print(f"revision={done.revision_id} backup={done.backup}")
        print("注意: 履歴の置換で epoch が変わります。旧 epoch に結びついた pending の承認・"
              "rollback は照合不一致になり得ます (売買・配備は自動では止まりません)")
    return 0
