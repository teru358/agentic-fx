"""Human-facing history conflict identity and persistence helpers."""
from __future__ import annotations

import hashlib
import json
import math

from agentic_fx.store.db import values_match

_FIELDS = ("open", "high", "low", "close", "volume", "spread")


def values_equal(existing, incoming):
    return all(values_match(a, b) for a, b in zip(existing[:5], incoming[:5], strict=True))


def canonical_values(values):
    if len(values) != len(_FIELDS):
        raise ValueError("expected six values")
    normalized = []
    for value in values:
        if value is None:
            normalized.append(None)
        else:
            number = float(value)
            if not math.isfinite(number):
                raise ValueError("non-finite value")
            normalized.append(0.0 if number == 0 else number)
    payload = json.dumps(dict(zip(_FIELDS, normalized)), separators=(",", ":"), allow_nan=False)
    identity = json.dumps(dict(zip(_FIELDS, [*normalized[:5], None])), separators=(",", ":"), allow_nan=False)
    return payload, hashlib.sha256(identity.encode("utf-8")).hexdigest()


def upsert(conn, *, source, interval, symbol, bar_time, history_epoch,
           existing, incoming, origin, seen_at, run_id=None, verified_run_id=None):
    """`verified_run_id` は、遮断・検査不足を通過して確定した MT5 取得の run (sync) だけが渡す。
    再観測のたびに上書きするので、検証を伴わない観測は証明を NULL に戻す。"""
    existing_json, existing_digest = canonical_values(existing)
    incoming_json, incoming_digest = canonical_values(incoming)
    conn.execute("""
        INSERT INTO history_conflicts
          (source, interval, symbol, bar_time, history_epoch,
           existing_json, incoming_json, existing_digest, incoming_digest,
           origin, last_origin, first_seen_at, last_seen_at, first_run_id, last_run_id,
           bridge_verified_run_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, interval, symbol, bar_time, history_epoch,
                    existing_digest, incoming_digest) DO UPDATE SET
          incoming_json = excluded.incoming_json,
          last_seen_at = max(history_conflicts.last_seen_at, excluded.last_seen_at),
          seen_count = history_conflicts.seen_count + 1,
          last_origin = excluded.last_origin, last_run_id = excluded.last_run_id,
          bridge_verified_run_id = excluded.bridge_verified_run_id
    """, (source, interval, symbol, bar_time, history_epoch, existing_json,
          incoming_json, existing_digest, incoming_digest, origin, origin,
          seen_at, seen_at, run_id, run_id, verified_run_id))



def is_kept(conn, *, source, interval, symbol, bar_time, existing, incoming):
    """残すと決着した記録と、今の履歴の値・今の値の両方が同じか。

    渡した欄数だけを比べる (4 本値だけ、または 6 値)。世代は見ない: 別の足の置換で世代が
    変わっても、値の両側が同じなら決着済み。
    """
    for row in conn.execute(
            "SELECT existing_json, incoming_json FROM history_conflicts WHERE source=? "
            "AND interval=? AND symbol=? AND bar_time=? AND state='kept'",
            (source, interval, symbol, bar_time)):
        recorded = [json.loads(value) for value in row]
        if all(values_match(side[name], value)
               for side, values in zip(recorded, (existing, incoming), strict=True)
               for name, value in zip(_FIELDS[:5], values[:5])):
            return True
    return False


def is_known(conn, *, source, interval, symbol, bar_time, history_epoch,
             existing, incoming):
    """Whether the exact same observation is already an open or kept record.

    Replaced and superseded records are never known: a re-observation of them
    counts as new for the circuit breaker.
    """
    _, existing_digest = canonical_values(existing)
    _, incoming_digest = canonical_values(incoming)
    row = conn.execute(
        "SELECT 1 FROM history_conflicts WHERE source=? AND interval=? AND symbol=? "
        "AND bar_time=? AND history_epoch=? AND existing_digest=? AND incoming_digest=? "
        "AND state IN ('open','kept')",
        (source, interval, symbol, bar_time, history_epoch,
         existing_digest, incoming_digest)).fetchone()
    return row is not None
