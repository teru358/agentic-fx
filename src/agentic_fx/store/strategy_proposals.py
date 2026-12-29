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
from pathlib import Path

_log = logging.getLogger("agentic_fx.store.strategy_proposals")

RECORDED = "recorded"
DELETED = "deleted"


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


def load(conn: sqlite3.Connection, run_id: int) -> list[tuple[int, int]] | None:
    """残した提案。読めない・無いは None。"""
    row = conn.execute("SELECT proposals FROM strategy_proposals WHERE run_id=?",
                       (run_id,)).fetchone()
    if row is None:
        return None
    try:
        return [(int(at), int(side))
                for at, side in json.loads(zlib.decompress(row[0]))]
    except (zlib.error, ValueError, TypeError):
        return None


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


def prune(conn: sqlite3.Connection, plugins_root: Path) -> int:
    """参照されない評価の提案を消し、評価の行を「消した」にする。評価の行は消さない。
    参照の確認と削除は 1 つの transaction。戻り値は消した件数。"""
    if not plugins_root.is_dir() or conn.execute(
            "SELECT 1 FROM strategy_proposals LIMIT 1").fetchone() is None:
        return 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        keep = _referenced(conn, plugins_root)
        gone = [(row[0],) for row in conn.execute("SELECT run_id FROM strategy_proposals")
                if row[0] not in keep]
        conn.executemany("DELETE FROM strategy_proposals WHERE run_id=?", gone)
        conn.executemany(f"UPDATE backtest_runs SET proposals_state='{DELETED}' WHERE id=?", gone)
        conn.commit()
        return len(gone)
    except _KeepAll:
        conn.rollback()
        _log.warning("strategy proposals not pruned: an approval payload is unreadable")
        return 0
    except BaseException:
        conn.rollback()
        raise
