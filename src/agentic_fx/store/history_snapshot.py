"""評価に使った履歴の写し。

`ohlcv_history` を銘柄・足・出所・月ごとの塊に切り、中身の digest で 1 つだけ保存する。
snapshot は塊の一覧と修復世代の組で、どちらも書き換えない。
"""
from __future__ import annotations

import hashlib
import json
import logging
import shutil
import sqlite3
import zlib
from dataclasses import dataclass
from pathlib import Path

from agentic_fx.core.history_epoch import history_epoch

_log = logging.getLogger(__name__)

FORMAT_VERSION = 1
#: 塊の合計がこれを超えたら警告する (自動では消さない)
WARN_TOTAL_BYTES = 1024 ** 3
_SPARE_BYTES = 64 * 1024 ** 2
_BYTES_PER_ROW = 250

DDL = """
CREATE TABLE IF NOT EXISTS history_chunks (
  digest TEXT PRIMARY KEY,
  symbol TEXT NOT NULL, interval TEXT NOT NULL, source TEXT NOT NULL, month TEXT NOT NULL,
  row_count INTEGER NOT NULL, data BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS history_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  repair_generation TEXT NOT NULL,
  format_version INTEGER NOT NULL,
  manifest_digest TEXT NOT NULL,
  row_count INTEGER NOT NULL,
  UNIQUE(manifest_digest, repair_generation, format_version)
);
CREATE TABLE IF NOT EXISTS history_snapshot_chunks (
  snapshot_id INTEGER NOT NULL REFERENCES history_snapshots(id),
  digest TEXT NOT NULL REFERENCES history_chunks(digest),
  PRIMARY KEY (snapshot_id, digest)
);
"""


class HistorySnapshotError(RuntimeError):
    """写しを保存・復元できない。今の履歴で代えずに評価を止める。"""


@dataclass(frozen=True)
class CopiedHistory:
    """1 回の読取 transaction で取った中身。`new_chunks` は未保存の塊だけ。"""
    repair_generation: str
    digests: tuple[str, ...]
    new_chunks: tuple[tuple, ...]
    row_count: int


def require_free_space(directory: Path, row_count: int) -> None:
    needed = row_count * _BYTES_PER_ROW + _SPARE_BYTES
    free = shutil.disk_usage(directory).free
    if free < needed:
        raise HistorySnapshotError(
            f"not enough free space for the history snapshot: need {needed} bytes, have {free}")


def _manifest_digest(digests) -> str:
    return hashlib.sha256("\n".join(digests).encode("ascii")).hexdigest()


def _encode(key: tuple, rows: list) -> bytes:
    return json.dumps([FORMAT_VERSION, list(key), rows], separators=(",", ":")).encode("utf-8")


def read_history(conn: sqlite3.Connection, known: frozenset[str]) -> CopiedHistory:
    """足と修復世代を読む。呼び出し元が 1 つの読取 transaction を張る。"""
    epoch = history_epoch(conn)
    cursor = conn.cursor()
    cursor.row_factory = None
    cursor.execute(
        "SELECT symbol, interval, bar_time, source, open, high, low, close, volume, spread "
        "FROM ohlcv_history ORDER BY symbol, interval, bar_time, source")
    digests: list[str] = []
    new_chunks: list[tuple] = []
    group: tuple | None = None
    by_source: dict[str, list] = {}
    total = 0

    def flush() -> None:
        for source, rows in sorted(by_source.items()):
            key = (group[0], group[1], source, group[2])
            raw = _encode(key, rows)
            digest = hashlib.sha256(raw).hexdigest()
            digests.append(digest)
            if digest not in known:
                new_chunks.append((digest, *key, len(rows), zlib.compress(raw, 6)))
        by_source.clear()

    for symbol, interval, bar_time, source, *values in cursor:
        current = (symbol, interval, bar_time[:7])
        if current != group:
            if group is not None:
                flush()
            group = current
        by_source.setdefault(source, []).append([bar_time, *values])
        total += 1
    if group is not None:
        flush()
    return CopiedHistory(epoch, tuple(sorted(digests)), tuple(new_chunks), total)


def known_digests(conn: sqlite3.Connection) -> frozenset[str]:
    return frozenset(row[0] for row in conn.execute("SELECT digest FROM history_chunks"))


def save(conn: sqlite3.Connection, copied: CopiedHistory, *, created_at: str) -> int:
    """塊・snapshot・一覧を 1 transaction で保存して snapshot id を返す。一覧・修復世代・
    形式の版がすべて同じ snapshot があれば使い回す。"""
    manifest = _manifest_digest(copied.digests)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany(
            "INSERT OR IGNORE INTO history_chunks "
            "(digest, symbol, interval, source, month, row_count, data) VALUES (?,?,?,?,?,?,?)",
            copied.new_chunks)
        found = conn.execute(
            "SELECT id FROM history_snapshots WHERE manifest_digest=? AND repair_generation=? "
            "AND format_version=?",
            (manifest, copied.repair_generation, FORMAT_VERSION)).fetchone()
        if found is not None:
            snapshot_id = int(found[0])
        else:
            snapshot_id = conn.execute(
                "INSERT INTO history_snapshots (created_at, repair_generation, format_version, "
                "manifest_digest, row_count) VALUES (?,?,?,?,?)",
                (created_at, copied.repair_generation, FORMAT_VERSION, manifest,
                 copied.row_count)).lastrowid
            conn.executemany(
                "INSERT INTO history_snapshot_chunks (snapshot_id, digest) VALUES (?,?)",
                [(snapshot_id, digest) for digest in copied.digests])
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    total = conn.execute("SELECT COALESCE(SUM(LENGTH(data)), 0) FROM history_chunks").fetchone()[0]
    if total > WARN_TOTAL_BYTES:
        _log.warning("history snapshots use %d bytes (over %d)", total, WARN_TOTAL_BYTES)
    return snapshot_id


def describe(conn: sqlite3.Connection, snapshot_id: int) -> tuple[str, int]:
    """(修復世代, 行数)。"""
    row = conn.execute(
        "SELECT repair_generation, row_count, format_version FROM history_snapshots WHERE id=?",
        (snapshot_id,)).fetchone()
    if row is None:
        raise HistorySnapshotError(f"history snapshot {snapshot_id} does not exist")
    if row[2] != FORMAT_VERSION:
        raise HistorySnapshotError(f"history snapshot {snapshot_id} has an unknown format")
    return str(row[0]), int(row[1])


def restore(conn: sqlite3.Connection, snapshot_id: int, path: Path) -> None:
    """snapshot を新しい SQLite file に戻す。塊と一覧の digest が合わなければ失敗する。"""
    from agentic_fx.store.db import _OHLCV_HISTORY_DDL

    describe(conn, snapshot_id)
    row = conn.execute("SELECT manifest_digest, row_count FROM history_snapshots WHERE id=?",
                       (snapshot_id,)).fetchone()
    manifest, row_count = row[0], row[1]
    chunks = conn.execute(
        "SELECT s.digest, c.symbol, c.interval, c.source, c.month FROM history_snapshot_chunks s "
        "LEFT JOIN history_chunks c ON c.digest=s.digest WHERE s.snapshot_id=? "
        "ORDER BY c.symbol, c.interval, c.month, c.source", (snapshot_id,)).fetchall()
    if _manifest_digest(sorted(c[0] for c in chunks)) != manifest:
        raise HistorySnapshotError(f"history snapshot {snapshot_id}: chunk list digest mismatch")
    target = sqlite3.connect(path)
    try:
        target.execute("PRAGMA synchronous=OFF")
        target.executescript(_OHLCV_HISTORY_DDL)
        restored = 0
        for digest, *_ in chunks:
            data = conn.execute("SELECT data FROM history_chunks WHERE digest=?",
                                (digest,)).fetchone()
            try:
                raw = zlib.decompress(data[0]) if data is not None else b""
            except zlib.error:
                raw = b""
            if hashlib.sha256(raw).hexdigest() != digest:
                raise HistorySnapshotError(
                    f"history snapshot {snapshot_id}: chunk digest mismatch")
            _version, (symbol, interval, source, _month), rows = json.loads(raw)
            target.executemany(
                "INSERT INTO ohlcv_history (symbol, interval, bar_time, source, open, high, "
                "low, close, volume, spread) VALUES (?,?,?,?,?,?,?,?,?,?)",
                ((symbol, interval, r[0], source, *r[1:]) for r in rows))
            restored += len(rows)
        if restored != row_count:
            raise HistorySnapshotError(f"history snapshot {snapshot_id}: row count mismatch")
        target.commit()
    finally:
        target.close()
