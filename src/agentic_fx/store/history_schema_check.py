"""履歴を扱う CLI が「使用中」の DB を `init_db` なしで開くときの、表と列の検査。

要る表と列は、いまの版の `init_db` が作る形から導く (手書きの一覧を持たない)。この検査は何も書かず、
足りなければ呼出し側が `schema_not_ready` で断って daemon の再起動 (= 移行) を案内する。
"""
from __future__ import annotations

import sqlite3
from functools import lru_cache

from agentic_fx.store import db as _db

_init_db = _db.init_db        # 差し替えの影響を受けない参照

#: 履歴の同期・取込・衝突の解決が読み書きする表 (置換は未完の切替・配備 op も読む)
HISTORY_TABLES = (
    "ohlcv_history", "history_conflicts", "history_revisions", "history_sync_runs",
    "history_sync_series", "history_sync_series_state", "history_sync_gaps",
    "history_sync_resume", "history_sync_daily", "data_migrations", "datafeed_outage_state",
    "plugin_switch_journal", "plugin_deploy_ops",
    "history_chunks", "history_snapshots", "history_snapshot_chunks",
)


@lru_cache(maxsize=1)
def _expected() -> dict[str, tuple[str, ...]]:
    ref = sqlite3.connect(":memory:")
    ref.row_factory = sqlite3.Row
    try:
        _init_db(ref)
        return {table: tuple(r["name"] for r in ref.execute(f"PRAGMA table_info({table})"))
                for table in HISTORY_TABLES}
    finally:
        ref.close()


def missing_history_schema(conn: sqlite3.Connection) -> list[str]:
    """足りない表 (`表`) と列 (`表.列`)。読むだけで何も書かない。"""
    missing: list[str] = []
    for table, columns in _expected().items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if not have:
            missing.append(table)
            continue
        missing.extend(f"{table}.{column}" for column in columns if column not in have)
    return missing
