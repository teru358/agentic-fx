"""gate の in-sample の再生が出した提案 (通貨・建てる足の時刻・向き)。成績は持たない。

評価の行 (`backtest_runs`、通貨ごとに 1 行) の番号ごとに 1 行で、提案は圧縮して 1 つの値に
まとめる (提出の transaction で書く行数を通貨の数に抑える)。評価の行の `proposals_state` が
状態を持つ: NULL = 記録なし、`recorded` = 記録済み (0 件を含む)、`deleted` = 掃除で消した。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import zlib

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
