"""承認 payload の `excess`。strategy の依頼を作る経路は全部ここで作る。"""
from __future__ import annotations

import logging
import math
import sqlite3
from collections.abc import Iterable, Sequence

from agentic_fx.backtest import excess as excess_module
from agentic_fx.plugin import strategy_gate

_log = logging.getLogger(__name__)


def fields(conn, *, kind: str, meta, content_hash: str, excess: dict | None,
           directions: dict | None, rows: Iterable[dict] = ()) -> dict:
    """payload に足す欄。strategy 以外と、測った結果が無いときは空。"""
    if kind != "strategy":
        return {}
    built = build(
        conn, excess=excess, directions=directions,
        pairs=list(getattr(meta, "pairs", ())),
        timeframe=strategy_gate._eval_timeframe(getattr(meta, "timeframe", None)),
        content_hash=content_hash, pending_rows=rows)
    return {} if built is None else {"excess": built}


def build(conn, *, excess: dict | None, directions: dict | None,
          pairs: Sequence[str], timeframe: str, content_hash: str,
          pending_rows: Iterable[dict] = ()) -> dict | None:
    """`timeframe` は `backtest_runs` の値 (`eval_timeframe`)。`pending_rows` はまだ
    書いていないかもしれない `backtest_runs` の行で、書く前後で数が変わらないようにする。
    測った結果が何も無ければ None (画面は「未計測」)。"""
    if not isinstance(excess, dict) and not isinstance(directions, dict):
        return None
    out = dict(excess) if isinstance(excess, dict) else {
        "rules": 1, "value": None, "reason": "not_measured"}
    directions = directions if isinstance(directions, dict) else {}
    limits = out.get("limits")
    limits = dict(limits) if isinstance(limits, dict) else {
        "min_scored": excess_module.MIN_SCORED,
        "max_unscorable_share": excess_module.MAX_UNSCORABLE,
        "timeout_seconds": excess_module.MAX_SECONDS}
    limits["min_direction_proposals"] = strategy_gate.MIN_DIRECTION_PROPOSALS
    limits["max_failing_value"] = 0
    return json_safe({
        **out,
        "limits": limits,
        "declared": directions.get("declared"),
        "direction_proposals": directions.get("proposals"),
        "limit_proposals": directions.get("limit_proposals"),
        "findings": directions.get("findings"),
        "tried_versions": _tried_versions(
            conn, pairs=pairs, timeframe=timeframe, content_hash=content_hash,
            pending_rows=pending_rows)})


def _tried_versions(conn, *, pairs, timeframe, content_hash, pending_rows) -> dict | None:
    """改善ループ・人の提出・`plugin try` で in-sample を回した、同じ pair・足の内容の
    違う版の数。再評価の行と `backtest run` の行は数えない。"""
    try:
        pending = list(pending_rows)
        counts = {}
        for pair in pairs:
            seen = {row[0] for row in conn.execute(
                "SELECT DISTINCT content_hash FROM backtest_runs WHERE "
                "((scope='in_sample' AND issued_by='harness' "
                "AND COALESCE(mission_outcome,'')!='reevaluation') "
                "OR (scope='human_custom' AND issued_by='human_cli' "
                "AND json_extract(params_json,'$.try')=1)) "
                "AND variant='candidate' AND kind='strategy' "
                "AND pair=? AND timeframe=?", (pair, timeframe))}
            seen.update(
                row.get("content_hash") for row in pending
                if row.get("scope") == "in_sample" and row.get("kind") == "strategy"
                and row.get("variant", "candidate") == "candidate"
                and row.get("pair") == pair and row.get("timeframe") == timeframe)
            seen.add(content_hash)
            counts[pair] = len(seen)
        return counts
    except (sqlite3.Error, AttributeError, TypeError):
        _log.warning("could not count tried versions", exc_info=True)
        return None


def json_safe(value: object) -> object:
    """numpy の型と有限でない数を、JSON に書ける値にする。"""
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if value is None or isinstance(value, str):
        return value
    item = getattr(value, "item", None)   # numpy の scalar
    if callable(item):
        value = item()
    if isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return float(value) if math.isfinite(value) else None
    return str(value)
