"""注文の出所 (戦略か裁量か) と、戦略の配備の状態の語彙。出所は DB の記録だけで決める。"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

# 戦略の配備の状態
DEPLOYED, STOPPED, UNKNOWN = "deployed", "stopped", "unknown"


@dataclass(frozen=True, slots=True)
class OrderSource:
    """`unknown` があれば出所は分からない。無くて `strategies` が空なら裁量の注文。"""

    strategies: tuple[str, ...] = ()
    unknown: str | None = None
    versions: tuple[tuple[str, str], ...] = ()   # signal を出した (戦略名, content_hash)


def order_source(conn: sqlite3.Connection, intent_id: int | None) -> OrderSource:
    """裁量と言い切れるのは、判断の記録が読めて signal の判断でないときだけ。記録の欠けは
    不明にする (裁量とみなすと、止めた戦略の指値が約定する)。"""
    intent = None if intent_id is None else conn.execute(
        "SELECT i.payload_json,m.id AS mission,m.trigger FROM trade_intents i "
        "LEFT JOIN missions m ON m.id=i.mission_id WHERE i.id=?", (intent_id,)).fetchone()
    if intent is None:
        return OrderSource(unknown="no_intent_record")
    rows = conn.execute(
        "SELECT s.plugin,s.content_hash FROM signal_decisions d "
        "LEFT JOIN signals s ON s.id=d.signal_id WHERE d.trade_intent_id=?",
        (intent_id,)).fetchall()
    names = [row["plugin"] for row in rows]
    if names:
        if not all(isinstance(name, str) and name for name in names):
            return OrderSource(unknown="signal_record_missing")
        return OrderSource(
            strategies=tuple(sorted(set(names))),
            versions=tuple(sorted({(row["plugin"], row["content_hash"]) for row in rows})))
    try:
        payload = json.loads(intent["payload_json"])
    except (TypeError, ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict):
        return OrderSource(unknown="intent_unreadable")
    if (intent["mission"] is None
            or str(intent["trigger"] or "").startswith("signal")
            or payload.get("reasoning_source") == "strategy"):
        return OrderSource(unknown="decision_record_missing")
    return OrderSource()
