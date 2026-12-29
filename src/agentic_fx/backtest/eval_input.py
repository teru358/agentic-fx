"""評価の入力: 固定した履歴・評価の時刻・修復世代・無足日一覧を 1 つにまとめる。

`EvalInput.connect()` の接続は読取専用で、`eval_input` 属性を持つ。評価の関数へは
この接続を履歴の接続として渡し、結果の保存には別の接続を使う。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import platform
import shutil
import sqlite3
import tempfile
import threading
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from agentic_fx.store import history_lease, history_snapshot
from agentic_fx.store.history_snapshot import HistorySnapshotError

_log = logging.getLogger(__name__)

TMP_DIR_NAME = "eval-tmp"
_LOCK_NAME = "lock"

#: 写しを取れないときに評価を止める例外
CAPTURE_ERRORS = (HistorySnapshotError, history_lease.HistoryLeaseBusy, OSError, sqlite3.Error)


class _InputConnection(sqlite3.Connection):
    eval_input: "EvalInput | None" = None

    def close(self) -> None:
        owner, self.eval_input = self.eval_input, None
        try:
            super().close()
        finally:
            if owner is not None:
                owner._drop()


def eval_input_of(conn: object) -> "EvalInput | None":
    owner = getattr(conn, "eval_input", None)
    return owner if isinstance(owner, EvalInput) else None


class EvalInput:
    def __init__(self, *, snapshot_id: int, repair_generation: str, eval_now: datetime,
                 directory: Path, lock_file) -> None:
        self.snapshot_id = snapshot_id
        self.repair_generation = repair_generation
        #: 写しを取った実時刻。今の履歴の遅れはこの時刻で測る
        self.check_now = eval_now
        #: 写しの最新の確定足から決めた、この入力の評価が共通に使う時刻
        self.boundary: datetime | None = None
        self.directory = directory
        self.db_path = directory / "history.db"
        self.no_bars_path = directory / "no_bars.yaml"
        self._lock_file = lock_file
        self._mutex = threading.Lock()
        self._open = 0
        self._released = False

    @property
    def eval_now(self) -> datetime:
        return self.check_now if self.boundary is None else self.boundary

    def fix_boundary(self, settings: Any) -> None:
        from agentic_fx.backtest import history_health
        from agentic_fx.datafeed.price_provider import history_symbols

        dataset = settings.backtest.dataset()
        if dataset.unconfigured:
            return
        conn = self.connect()
        try:
            self.boundary = history_health.evaluation_boundary(
                conn, dataset=dataset,
                pairs=history_symbols(list(settings.pairs), settings.account_currency),
                now=self.check_now,
                grace=timedelta(seconds=settings.datafeed.closed_bar_grace_sec))
        finally:
            conn.close()

    def connect(self) -> sqlite3.Connection:
        with self._mutex:
            if self._released:
                raise HistorySnapshotError("the evaluation input is already released")
            conn = sqlite3.connect(
                f"file:{quote(str(self.db_path.resolve()), safe='/')}?mode=ro", uri=True,
                check_same_thread=False, factory=_InputConnection)
            conn.row_factory = sqlite3.Row
            conn.eval_input = self
            self._open += 1
        return conn

    def _drop(self) -> None:
        with self._mutex:
            self._open -= 1
        self._remove_if_unused()

    def release(self) -> None:
        """持ち主が使い終えた。開いている接続があれば、最後の close で消す。"""
        with self._mutex:
            self._released = True
        self._remove_if_unused()

    def _remove_if_unused(self) -> None:
        with self._mutex:
            if not self._released or self._open > 0 or self._lock_file is None:
                return
            lock_file, self._lock_file = self._lock_file, None
        shutil.rmtree(self.directory, ignore_errors=True)
        lock_file.close()

    def __enter__(self) -> "EvalInput":
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


def _db_file(conn: sqlite3.Connection) -> Path | None:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return Path(row[2]) if row[2] else None
    return None


def tmp_base(data_dir: Path | None) -> Path:
    if data_dir is None:
        return Path(tempfile.gettempdir()) / f"afx-{TMP_DIR_NAME}"
    return data_dir / TMP_DIR_NAME


@contextmanager
def _base_lock(base: Path):
    base.mkdir(parents=True, exist_ok=True)
    with open(base / ".lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def _sweep_locked(base: Path) -> int:
    removed = 0
    for entry in base.iterdir():
        if not entry.is_dir() or entry.is_symlink():
            continue
        try:
            with open(entry / _LOCK_NAME, "a") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError:
            continue  # 持ち主がいる
    return removed


def sweep_orphans(data_dir: Path | None) -> int:
    """持ち主のいない一時 dir を消す。"""
    base = tmp_base(data_dir)
    if not base.is_dir():
        return 0
    with _base_lock(base):
        return _sweep_locked(base)


def _new_directory(base: Path):
    with _base_lock(base):
        _sweep_locked(base)
        directory = base / uuid.uuid4().hex
        directory.mkdir()
        lock_file = open(directory / _LOCK_NAME, "a")
        fcntl.flock(lock_file, fcntl.LOCK_EX)
    return directory, lock_file


def _restored(save_conn: sqlite3.Connection, snapshot_id: int, data_dir: Path | None,
              eval_now: datetime, no_bars_source: Path | None) -> EvalInput:
    epoch, row_count = history_snapshot.describe(save_conn, snapshot_id)
    directory, lock_file = _new_directory(tmp_base(data_dir))
    result = EvalInput(snapshot_id=snapshot_id, repair_generation=epoch, eval_now=eval_now,
                       directory=directory, lock_file=lock_file)
    try:
        history_snapshot.require_free_space(directory, row_count)
        history_snapshot.restore(save_conn, snapshot_id, result.db_path)
        # 写せない一覧は現在のもので代用せず、写しの失敗にする
        if no_bars_source is not None:
            try:
                shutil.copyfile(no_bars_source, result.no_bars_path)
            except FileNotFoundError:
                pass
    except OSError as exc:
        result.release()
        raise HistorySnapshotError("cannot restore the snapshot") from exc
    except BaseException:
        result.release()
        raise
    return result


def capture(conn: sqlite3.Connection, *, eval_now: datetime,
            no_bars_path: Path | None = None,
            write_scope: Callable | None = None,
            settings: Any = None) -> EvalInput:
    """`conn` の DB の履歴を写して保存し、復元した評価の入力を返す。

    DB が file なら読取と保存に専用の接続を開く。履歴の lease は写しを読む間だけ持つ。"""
    if conn.in_transaction:
        raise HistorySnapshotError("cannot capture inside an open transaction")
    db_file = _db_file(conn)
    data_dir = None if db_file is None else db_file.parent
    if db_file is None:
        reader = writer = conn
        opened: list[sqlite3.Connection] = []
    else:
        from agentic_fx.store.db import connect, connect_readonly
        reader, writer = connect_readonly(db_file), connect(db_file)
        opened = [reader, writer]
    try:
        known = history_snapshot.known_digests(writer)
        with history_lease.history_shared_lease(conn):
            reader.execute("BEGIN")
            try:
                copied = history_snapshot.read_history(reader, known)
            finally:
                reader.rollback()
        with write_scope() if write_scope is not None else nullcontext():
            history_snapshot.require_free_space(
                data_dir or Path(tempfile.gettempdir()), copied.row_count)
            snapshot_id = history_snapshot.save(
                writer, copied, created_at=datetime.now(timezone.utc).isoformat())
        result = _restored(writer, snapshot_id, data_dir, eval_now, no_bars_path)
        if settings is not None:
            try:
                result.fix_boundary(settings)
            except BaseException:
                result.release()
                raise
        return result
    finally:
        for extra in opened:
            extra.close()


def restore_saved(conn: sqlite3.Connection, snapshot_id: int, *, data_dir: Path | None,
                  eval_now: datetime) -> EvalInput:
    """保存済みの snapshot から評価の入力を作る (`conn` は読取だけに使う)。"""
    return _restored(conn, snapshot_id, data_dir, eval_now, None)


def environment() -> dict:
    """再現はしないが、違いを示すための環境の識別。"""
    import numpy
    import pandas

    from agentic_fx.store.backtest_runs import core_commit

    # 版の記録は診断の材料なので、取れなくても評価は止めない
    try:
        commit = core_commit()
    except Exception:  # noqa: BLE001
        commit = "unknown"
    return {"core_commit": commit, "python": platform.python_version(),
            "numpy": numpy.__version__, "pandas": pandas.__version__}


def loadable_datafeed(values: dict) -> dict:
    """`retention` と `cache_retention_days` は併記できないので、読み戻せる形にする。"""
    if values.get("retention") is not None:
        values = {k: v for k, v in values.items() if k != "cache_retention_days"}
    return values


def settings_inputs(settings: Any) -> dict:
    """再生が結果を決めるのに読む設定の値。"""
    dumped = {name: getattr(settings, name).model_dump(mode="json")
              for name in ("risk", "backtest", "paper", "datafeed", "plugin", "schedule")}
    dumped["datafeed"] = loadable_datafeed(dumped["datafeed"])
    dumped["account_currency"] = settings.account_currency
    dumped["pairs"] = list(settings.pairs)
    dumped["worker"] = {"snapshot_max_age_sec": settings.worker.snapshot_max_age_sec}
    return dumped


def run_inputs(eval_input: EvalInput, settings: Any, *, symbol: str, dataset,
               conversion: list[str], eval_timeframe: str, now: datetime,
               intent_source: object) -> dict:
    """結果を変える入力の一覧 (本番の DB の中だけに置く)。"""
    from agentic_fx.backtest.metrics import REPLAY_RULES

    describe = getattr(intent_source, "evaluation_inputs", None)
    from agentic_fx.backtest import history_health

    try:
        no_bars = [entry.as_dict() for entry in
                   history_health.load_no_bars(eval_input.no_bars_path).entries]
    except history_health.NoBarsConfigError:
        no_bars = "unreadable"
    return {
        "version": 1,
        "eval_now": eval_input.eval_now.isoformat(),
        "now": now.isoformat(),
        "symbol": symbol, "conversion": list(conversion),
        "source": dataset.source, "base_interval": dataset.base_interval,
        "eval_timeframe": eval_timeframe,
        "settings": settings_inputs(settings),
        "no_bars": no_bars,
        "intent": describe() if callable(describe) else None,
        "replay_rules": REPLAY_RULES,
        "env": environment(),
    }


def canonical_json(value: dict) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=str)


def cache_key(eval_input: EvalInput, inputs: dict, *, content_hash: str, pair: str,
              name: str, artifact_hash: str) -> str:
    blob = canonical_json({
        "snapshot": eval_input.snapshot_id, "eval_now": eval_input.eval_now.isoformat(),
        "inputs": inputs, "content_hash": content_hash, "pair": pair,
        "name": name, "artifact_hash": artifact_hash})
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
