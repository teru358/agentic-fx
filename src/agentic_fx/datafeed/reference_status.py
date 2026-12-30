"""Read-only view of reference series for ``status`` (API thread, no locks)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agentic_fx.datafeed import sources
from agentic_fx.plugin.reference_time import DEFAULT_MAX_AGE_FACTOR

REFERENCE_STATES = ("ok", "stale", "missing", "fetch_failed", "budget_deferred",
                    "source_unavailable", "plan_failed", "symbol_rejected")
_FETCH_PROBLEMS = REFERENCE_STATES[3:]
# 足が閉じてから、確定の猶予と取得の周期を経て保存されるまでの余裕
_ARRIVAL_ALLOWANCE_SEC = 180


def reference_rows(conn, ingest, now: datetime, *, symbols,
                   storage_source: str) -> list[dict]:
    """One row per referenced ``(symbol, native interval, source)`` among the readable symbols.

    ``ingest.reference_fetch_state`` is an immutable snapshot replaced by the
    scheduler thread; the rest is read through ``conn``.  A stale row carries
    ``age_seconds`` measured from the end of the newest closed bar.
    """
    readable = set(symbols)
    registry = ingest.registry
    fetch_state = ingest.reference_fetch_state
    now = now.astimezone(timezone.utc)
    rows = []
    for symbol, interval in registry.keys():
        if symbol not in readable or not registry.is_referenced(symbol, interval):
            continue
        width = timedelta(minutes=sources.INTERVAL_MIN[interval])
        newest = conn.execute(
            "SELECT MAX(bar_time) FROM ohlcv_cache WHERE symbol=? AND interval=? AND source=?",
            (symbol, interval, storage_source)).fetchone()[0]
        problem = fetch_state.get((symbol, interval))
        problem = problem if problem in _FETCH_PROBLEMS else None
        age = None
        if newest is None:
            state = problem or "missing"
        else:
            end = datetime.fromisoformat(newest).astimezone(timezone.utc) + width
            age = max(0, int((now - end).total_seconds()))
            bar = int(width.total_seconds())
            limit = registry.max_age_seconds(symbol, interval)
            if limit is None:
                limit = DEFAULT_MAX_AGE_FACTOR * bar
            if age <= limit:
                state = "ok"
            else:
                # max_age は判断の時刻との差。表示は足の途中でも読むので、次の足が
                # 届くはずの時刻までは古いと数えない
                state = problem or ("ok" if age <= bar + _ARRIVAL_ALLOWANCE_SEC else "stale")
        rows.append({"symbol": symbol, "interval": interval, "source": storage_source,
                     "state": state, "age_seconds": age if state == "stale" else None})
    return rows
