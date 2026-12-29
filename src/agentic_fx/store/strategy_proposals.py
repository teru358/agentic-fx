"""gate の in-sample の再生が出した提案 (通貨・建てる足の時刻・向き)。成績は持たない。

評価の行 (`backtest_runs`、通貨ごとに 1 行) の番号ごとに 1 行で、提案は圧縮して 1 つの値に
まとめる (提出の transaction で書く行数を通貨の数に抑える)。評価の行の `proposals_state` が
状態を持つ: NULL = 記録なし、`recorded` = 記録済み (0 件を含む)、`deleted` = 掃除で消した。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import zlib
from contextlib import nullcontext
from pathlib import Path
from typing import Callable

_log = logging.getLogger("agentic_fx.store.strategy_proposals")

RECORDED = "recorded"
DELETED = "deleted"

# 1 回の掃除の transaction で消す件数
PRUNE_BATCH = 50


class Unreadable(Exception):
    """残した提案が壊れている。"""


class TooLarge(Exception):
    """展開した大きさが上限を超える。"""


def pack(proposals) -> dict[str, tuple[bytes, int]] | None:
    """`[(pair, 秒, +1|-1), ...]` を通貨ごとの (圧縮した値, 件数) にする。transaction の外で呼ぶ。
    None (記録なし) と読めない形は None。"""
    if proposals is None:
        return None
    try:
        by_pair: dict[str, list] = {}
        for pair, at, side in proposals:
            by_pair.setdefault(pair, []).append([int(at), int(side)])
        return {pair: (_encode(rows), len(rows)) for pair, rows in by_pair.items()}
    except Exception:  # noqa: BLE001 - 参考の記録で提出を落とさない
        _log.warning("strategy proposals could not be packed", exc_info=True)
        return None


def _encode(rows: list) -> bytes:
    return zlib.compress(json.dumps(sorted(rows), separators=(",", ":")).encode())


def save(conn: sqlite3.Connection, run_ids: dict, packed: dict | None) -> None:
    """評価の行と同じ transaction の中で、通貨ごとの in-sample の番号に提案を残す。
    commit はしない。失敗はこの分だけを戻して、提出は続ける。"""
    if packed is None:
        return
    conn.execute("SAVEPOINT proposals")
    try:
        for pair, run_id in run_ids.items():
            blob, count = packed.get(pair) or (_encode([]), 0)
            conn.execute("INSERT INTO strategy_proposals (run_id, proposals) VALUES (?,?)",
                         (run_id, blob))
            conn.execute("UPDATE backtest_runs SET proposals_state=?, proposals_count=? "
                         "WHERE id=?", (RECORDED, count, run_id))
        conn.execute("RELEASE proposals")
    except Exception:  # noqa: BLE001
        conn.execute("ROLLBACK TO proposals")
        conn.execute("RELEASE proposals")
        _log.warning("strategy proposals could not be saved", exc_info=True)


def load(conn: sqlite3.Connection, run_id: int, *,
         max_bytes: int | None = None) -> list[tuple[int, int]] | None:
    """残した提案。無いは None。壊れていれば `Unreadable`、`max_bytes` を超えれば `TooLarge`。"""
    found = load_sized(conn, run_id, max_bytes=max_bytes)
    return None if found is None else found[0]


def load_sized(conn: sqlite3.Connection, run_id: int, *, max_bytes: int | None = None):
    """`load` と同じで、(提案, 展開した大きさ) を返す。展開は上限の次の 1 byte で止める。"""
    row = conn.execute("SELECT proposals FROM strategy_proposals WHERE run_id=?",
                       (run_id,)).fetchone()
    if row is None:
        return None
    try:
        unpacker = zlib.decompressobj()
        raw = unpacker.decompress(row[0], 0 if max_bytes is None else max_bytes + 1)
        if max_bytes is not None and len(raw) > max_bytes:
            raise TooLarge
        if not unpacker.eof:
            raise Unreadable
        rows = []
        for at, side in json.loads(raw):
            if type(at) is not int or side not in (1, -1):
                raise Unreadable
            rows.append((at, side))
        return rows, len(raw)
    except (zlib.error, ValueError, TypeError, RecursionError) as exc:
        raise Unreadable from exc


class _KeepAll(Exception):
    """参照を全部は確かめられない。何も消さない。"""


def _exists(path: Path) -> bool:
    """無いと確かめられたときだけ False。"""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _referenced(conn: sqlite3.Connection, plugins_root: Path) -> set[int]:
    """承認待ち・配備中・rollback で戻せる版の承認が使った評価の番号。"""
    keep: set[int] = set()
    for row in conn.execute(
            "SELECT status, payload_json FROM approval_requests WHERE kind='plugin'"):
        try:
            payload = json.loads(row[1])
            run_ids = payload.get("run_ids")
            ids = [] if run_ids is None else list(run_ids["in_sample"].values())
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            raise _KeepAll from exc
        if not ids:
            continue
        if row[0] != "pending":
            name, artifact = payload.get("name"), payload.get("artifact_hash")
            if isinstance(name, str) and name and isinstance(artifact, str) and artifact:
                live = plugins_root / name
                # 版の dir が残る承認済みの版は rollback で戻せる。配備中の版は状態に
                # よらず残し、版に分けていない配置は区別できないので残す
                versioned = row[0] == "approved" and _exists(
                    plugins_root / ".versions" / name / artifact)
                plain = live.is_dir() and not live.is_symlink()
                deployed = live.is_symlink() and os.readlink(live).endswith("/" + artifact)
                if not (versioned or plain or deployed):
                    continue
        keep.update(ids)
    return keep


def _references(conn: sqlite3.Connection) -> set:
    """承認が指している評価の (承認の番号, 状態, 評価の番号)。"""
    return {tuple(row) for row in conn.execute(
        "SELECT a.id, a.status, j.value FROM approval_requests a, json_each("
        "CASE WHEN json_valid(a.payload_json) THEN a.payload_json ELSE '{}' END, "
        "'$.run_ids.in_sample') j "
        "WHERE a.kind='plugin'")}


def prune(conn: sqlite3.Connection, plugins_root: Path,
          write_scope: Callable = nullcontext) -> int:
    """参照されない評価の提案を消し、評価の行を「消した」にする。評価の行は消さない。

    候補は読むだけで探し、無ければ書かない。消すのは `PRUNE_BATCH` 件ずつの短い transaction
    で、その中では候補を探した後に参照が増えていないことだけを確かめる。戻り値は消した件数。"""
    if not plugins_root.is_dir():
        return 0
    held = [row[0] for row in conn.execute("SELECT run_id FROM strategy_proposals")]
    if not held:
        return 0
    newest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM approval_requests").fetchone()[0]
    # 参照の控えは、候補を選ぶ前に取る
    known = _references(conn)
    try:
        keep = _referenced(conn, plugins_root)
    except _KeepAll:
        _log.warning("strategy proposals not pruned: an approval payload is unreadable")
        return 0
    candidates = [run_id for run_id in held if run_id not in keep]
    removed = 0
    for start in range(0, len(candidates), PRUNE_BATCH):
        batch = candidates[start:start + PRUNE_BATCH]
        removed += _delete(conn, batch, known, newest, write_scope)
    return removed


def _delete(conn, batch: list, known: set, newest: int, write_scope: Callable) -> int:
    with write_scope():
        conn.execute("BEGIN IMMEDIATE")
        try:
            added = _references(conn) - known
            added_ids = {run_id for _approval, _status, run_id in added}
            # 後から増えた読めない依頼は、何を指すか分からない
            if conn.execute(
                    "SELECT 1 FROM approval_requests WHERE kind='plugin' AND id > ? "
                    "AND NOT json_valid(payload_json) LIMIT 1", (newest,)).fetchone():
                added_ids = set(batch)
            gone = [(run_id,) for run_id in batch if run_id not in added_ids]
            conn.executemany("DELETE FROM strategy_proposals WHERE run_id=?", gone)
            conn.executemany(
                f"UPDATE backtest_runs SET proposals_state='{DELETED}' WHERE id=?", gone)
            conn.commit()
            return len(gone)
        except BaseException:
            conn.rollback()
            raise
