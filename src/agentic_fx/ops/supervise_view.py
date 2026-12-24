"""監理用の読取 (稼働・建玉・配備中の戦略)。

返すのは固定語・数値・時刻・plugin 名だけで、activity の文や agent の書いた文は読み出さない。
読めない欄は ``unknown(理由)`` にして、正常や空と区別する。
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from importlib import metadata
from pathlib import Path

from agentic_fx.core.contracts import NON_TERMINAL_STATUSES
from agentic_fx.plugin import loader
from agentic_fx.store import signal_forward, weekly_review
from agentic_fx.store.db import connect_readonly
from agentic_fx.weekly_review import Judgement

from . import performance_view
from .contracts import ErrorCode, OpsError
from .tail import tail_lines

UNKNOWN = "不明"
DEFAULT_HOURS = 24
MAX_HOURS = 168
MAX_POSITIONS = 200
_ANOMALY_SUFFIX = re.compile(
    r"^[a-z][a-z0-9_]{0,60}_(error|failed|unavailable|unknown|breach|conflict|timeout|corrupt"
    r"|mismatch|invalid|crashed|fatal|exceeded)$")
# 語尾では拾えない異常
_ANOMALY_EXTRA = frozenset({
    "broker_rejected", "close_retry_deferred", "data_unhealthy", "datafeed_stopped", "fatal_thread_death",
    "kill_switch_latched", "late_bar_uncertain", "limit_fill_held", "paper_dd_trip",
    "price_source_fallback", "protection_close_late", "snapshot_protection_behind_skip",
    "snapshot_stale_bar_skip", "snapshot_stale_rate_skip", "stranded_order_recovered",
})


def unknown(reason: str) -> dict:
    return {"value": UNKNOWN, "reason": reason}


def read(db_path: Path | None, interrupt: Callable[[], OpsError | None],
         build: Callable[[sqlite3.Connection, Callable[[], None]], dict]) -> dict:
    """短命の読取専用接続の 1 transaction で ``build`` する。busy と打ち切りは ``OpsError``。"""
    def check() -> None:
        error = interrupt()
        if error is not None:
            raise error

    check()
    if db_path is None:
        return unknown("database_unreadable")
    conn = None
    try:
        conn = connect_readonly(db_path)
        conn.set_progress_handler(lambda: int(interrupt() is not None),
                                  performance_view.PROGRESS_OPS)
        conn.execute("BEGIN")
        return build(conn, check)
    except sqlite3.Error as exc:
        check()
        if performance_view._is_busy(exc):
            raise OpsError(ErrorCode.DATABASE_BUSY) from None
        return unknown("database_unreadable")
    finally:
        if conn is not None:
            conn.close()


def _number(value: object) -> object:
    """記録が無い (None) はそのまま、数でない値は不明にする。"""
    if value is None:
        return None
    if type(value) in (int, float) and math.isfinite(value):
        return value
    return unknown("invalid_value")


def _name(value: object) -> object:
    if isinstance(value, str) and loader.is_canonical_plugin_name(value):
        return value
    return unknown("invalid_name")


def _short_hash(value: object) -> object:
    return value[:12] if isinstance(value, str) and value else unknown("no_content_hash")


# ------------------------------------------------------------ health

def version() -> object:
    try:
        return metadata.version("agentic-fx")
    except metadata.PackageNotFoundError:
        return unknown("not_installed")


def _pick(source: object, keys: tuple[str, ...]) -> dict:
    if not isinstance(source, dict):
        return unknown("status_unreadable")
    return {key: source[key] for key in keys if key in source}


def status_sections(status: dict | None) -> dict:
    """status の応答から、監理に要る欄だけを写す。"""
    if status is None:
        return {"data": unknown("status_unreadable"), "account": unknown("status_unreadable"),
                "current_faults": unknown("status_unreadable")}
    data = _pick(status.get("data"), ("state", "phase", "next_action", "stopped_since",
                                      "observe_failed", "problems", "source"))
    paper_dd = status.get("paper_dd")
    record = paper_dd.get("account_record") if isinstance(paper_dd, dict) else None
    account = {
        "balance": _number(status.get("balance")), "equity": _number(status.get("equity")),
        "account_record": (_pick(record, ("state", "since")) if record
                           else unknown("not_recorded_in_this_mode")),
        "kill_switch": _pick(status.get("kill_switch"), (
            "latched", "latched_at", "reconcile_required", "record_only", "state_error")),
        "uncertain_results_last_7_days": status.get("uncertain_orders",
                                                    unknown("status_unreadable")),
    }
    return {"data": data, "account": account, "current_faults": current_faults(status),
            "bot": _pick(status.get("bot_health"), ("state", "interaction"))}


def current_faults(status: dict) -> list[dict]:
    """今の時点で成り立っている障害だけ。過去の記録は anomalies に分ける。"""
    faults: list[dict] = []

    def add(code: str, **extra) -> None:
        faults.append({"code": code, **extra})

    health = status.get("health")
    if not isinstance(health, dict):
        add("health_unknown")
    elif health.get("latched"):
        add("failure_latched_since_start", failures=health.get("failures"))
    data = status.get("data")
    if not isinstance(data, dict) or data.get("state") is None:
        add("data_state_unknown")
    else:
        if data["state"] != "ready":
            add("data_stopped", since=data.get("stopped_since"))
        if data.get("observe_failed"):
            add("data_observe_failed")
    for row in status.get("references") or ():
        if isinstance(row, dict) and row.get("state") != "ok":
            add("reference_not_ok", symbol=row.get("symbol"), state=row.get("state"))
    kill_switch = status.get("kill_switch")
    if not isinstance(kill_switch, dict) or "state_error" in kill_switch:
        add("kill_switch_state_unreadable")
    elif not kill_switch.get("record_only"):
        if kill_switch.get("latched"):
            add("kill_switch_latched", since=kill_switch.get("latched_at"))
        if kill_switch.get("reconcile_required"):
            add("kill_switch_release_unfinished")
    paper_dd = status.get("paper_dd")
    if isinstance(paper_dd, dict):
        record = paper_dd.get("account_record")
        state = record.get("state") if isinstance(record, dict) else None
        if state != "ok":
            add("account_record_not_ok", state=state or UNKNOWN)
    bot = status.get("bot_health")
    state = bot.get("state") if isinstance(bot, dict) else None
    if state not in ("healthy", "not_configured"):
        add("bot_not_healthy", state=state or UNKNOWN)
    deploy = status.get("plugin_deploy_ops")
    if isinstance(deploy, dict):
        if deploy.get("unavailable"):
            add("plugin_deploy_state_unreadable")
        elif deploy.get("attention"):
            add("plugin_deploy_needs_attention", count=len(deploy["attention"]))
    if status.get("guard_notice_pending"):
        add("guard_notice_pending")
    return faults


def last_trade_decision(conn: sqlite3.Connection, check) -> dict:
    mission = conn.execute(
        "SELECT id,status,trigger,started_at,finished_at FROM missions "
        "WHERE loop='trade' ORDER BY id DESC LIMIT 1").fetchone()
    result_unknown = conn.execute(
        "SELECT COUNT(*) FROM orders WHERE status IN "
        "('submit_unknown','cancel_unknown','close_unknown')").fetchone()[0]
    if mission is None:
        return {"decision": {"state": "none"}, "result_unknown_orders": result_unknown}
    intents = conn.execute(
        "SELECT action,gate_result,reject_category FROM trade_intents "
        "WHERE mission_id=? ORDER BY id LIMIT 10", (mission["id"],)).fetchall()
    return {"decision": {**dict(mission), "intents": [dict(row) for row in intents]},
            "result_unknown_orders": result_unknown}


def anomalies(path: Path | None, *, now: datetime, hours: int) -> dict:
    """activity の時間内の異常を event 名ごとに数える。summary の文は読み捨てる。"""
    since = now - timedelta(hours=hours)
    base = {"hours": hours, "since": since.astimezone(timezone.utc).isoformat()}
    if path is None or not Path(path).is_file():
        return {**base, **unknown("activity_log_missing")}
    found: dict[str, dict] = {}
    oldest: list[datetime] = []
    skipped = [0]

    def keep(line: str) -> bool:
        fields = line.split("\t")
        try:
            ts = datetime.fromisoformat(fields[0])
            if ts.tzinfo is None:
                raise ValueError("naive")
            event = fields[2]
        except (ValueError, IndexError):
            skipped[0] += 1
            return False
        oldest[:] = [min([ts, *oldest])]
        if ts >= since and (event in _ANOMALY_EXTRA or _ANOMALY_SUFFIX.fullmatch(event)):
            row = found.setdefault(event, {"event": event, "count": 0,
                                           "first_at": ts, "last_at": ts})
            row["count"] += 1
            row["first_at"] = min(row["first_at"], ts)
            row["last_at"] = max(row["last_at"], ts)
        return False

    try:
        tail = tail_lines(Path(path), 1, keep=keep)
    except OSError:
        return {**base, **unknown("activity_log_unreadable")}
    # 読む量の上限で期間の先頭まで届かなかったら、件数は下限でしかない
    partial = tail.truncated and (not oldest or oldest[0] >= since)
    items = [{**row, "first_at": row["first_at"].isoformat(),
              "last_at": row["last_at"].isoformat()}
             for row in sorted(found.values(), key=lambda r: (r["last_at"], r["event"]),
                               reverse=True)]
    state = "partial" if partial or skipped[0] else "ok"
    return {**base, "state": state, "unreadable_lines": skipped[0],
            "partial_reason": "scan_limit" if partial else None, "items": items}


# ------------------------------------------------------------ positions

def positions(conn: sqlite3.Connection, check) -> dict:
    marks = ",".join("?" * len(NON_TERMINAL_STATUSES))
    total = conn.execute(f"SELECT COUNT(*) FROM orders WHERE status IN ({marks})",
                         NON_TERMINAL_STATUSES).fetchone()[0]
    rows = conn.execute(
        "SELECT o.id,o.pair,o.direction,o.entry_type,o.status,o.quantity,o.filled_quantity,"
        "o.avg_fill_price,o.requested_price,o.stop_loss,o.take_profit,o.expires_at,"
        "o.created_at,o.filled_at,p.order_id AS protected,p.applied_through,p.deadline_at,"
        "p.missing_bars,p.missing_from,"
        "(SELECT COUNT(*) FROM order_uncertainties u WHERE u.order_id=o.id) AS uncertainties "
        "FROM orders o LEFT JOIN order_protection p ON p.order_id=o.id "
        f"WHERE o.status IN ({marks}) ORDER BY o.id LIMIT ?",
        (*NON_TERMINAL_STATUSES, MAX_POSITIONS)).fetchall()
    out = []
    for row in rows:
        check()
        item = {key: row[key] for key in (
            "id", "pair", "direction", "entry_type", "status", "expires_at", "created_at",
            "filled_at")}
        for key in ("quantity", "filled_quantity", "avg_fill_price", "requested_price",
                    "stop_loss", "take_profit"):
            item[key] = _number(row[key])
        protected = row["protected"] is not None
        for key in ("applied_through", "deadline_at", "missing_bars", "missing_from"):
            item[key] = row[key] if protected else unknown("no_protection_record")
        item["uncertainty"] = {
            "result_unknown": row["status"].endswith("_unknown"),
            "uncertain_bars": row["uncertainties"]}
        out.append(item)
    return {"total": total, "positions": out}


# ------------------------------------------------------------ strategies

_SERIES_KEYS = ("n", "wins", "losses", "avg_r", "pf", "pf_state", "level")
_GENERATION_NUMBERS = {name: number
                       for number, name in signal_forward.GENERATION_SOURCE_NAMES.items()}


def _forward(row: dict) -> dict:
    out = {"state": row["state"], "reason": row["reason"]}
    if row["state"] != signal_forward.STATE_OK:
        return out
    out["window"] = row["window"]
    out["series"] = {side: {key: values[key] for key in _SERIES_KEYS}
                     for side, values in row["series"].items()}
    out["holes"] = row["holes"]
    return out


def _weekly(week: dict | None, rows: dict, forward: dict) -> dict:
    """最新の週の確定のうち、今の配備 (内容と世代) の行だけを返す。"""
    if week is None:
        return unknown("no_week_recorded")
    head = {"week": week["week"]}
    if week["status"] != weekly_review.STATUS_COMPLETED:
        return {**head, **unknown("week_aborted")}
    generation = forward.get("generation")
    if generation is None:
        return {**head, **unknown("generation_unknown")}
    row = rows.get((forward["name"], forward["content_hash"],
                    _GENERATION_NUMBERS.get(generation["source"]), generation["op_id"]))
    if row is None:
        return {**head, **unknown("not_in_latest_week")}
    # 利用者が週次の報告で読む判定と同じ導出にする
    label = Judgement(row["sign"], row["reasons"]).display
    return {**head, "evaluation": week["evaluation"], "label": label, "sign": row["sign"],
            "state": row["state"], "state_reason": row["state_reason"],
            "reasons": row["reasons"], "n": row["n"]}


def _reevaluation(conn: sqlite3.Connection, name: str, deployed_hash: str) -> dict:
    row = conn.execute(
        "SELECT id,status,created_at,decided_at,payload_json FROM approval_requests "
        "WHERE kind='plugin' AND CASE WHEN json_valid(payload_json) THEN "
        "json_extract(payload_json,'$.candidate_origin')='reevaluation' AND "
        "json_extract(payload_json,'$.name')=? ELSE 0 END ORDER BY id DESC LIMIT 1",
        (name,)).fetchone()
    if row is None:
        return {"state": "none"}
    try:
        payload = json.loads(row["payload_json"])
    except (ValueError, RecursionError):
        return unknown("payload_unreadable")
    floor = payload.get("floor_warning")
    content = payload.get("content_hash")
    return {"approval_id": row["id"], "status": row["status"], "created_at": row["created_at"],
            "decided_at": row["decided_at"], "version": _short_hash(content),
            "same_version_as_deployed": bool(deployed_hash) and content == deployed_hash,
            "warnings": [floor] if isinstance(floor, str) and floor else []}


def strategies(conn: sqlite3.Connection, check, *, plugins_root: Path | None,
               now: datetime) -> dict:
    section = performance_view._forward_section(conn, plugins_root, now, check)
    if section["state"] != "ok":
        return unknown("plugins_unreadable")
    week = weekly_review.latest_week(conn)
    rows = {}
    if week is not None:
        rows = {(r["name"], r["content_hash"], r["generation_source"], r["generation_op_id"]): r
                for r in weekly_review.strategies_of(conn, week["week"])}
    out = []
    for forward in section["strategies"]:
        check()
        generation = forward.get("generation")
        out.append({
            "name": _name(forward["name"]),
            "version": _short_hash(forward["content_hash"]),
            "deployed_at": (generation["started_at"] if generation is not None
                            else unknown("generation_unknown")),
            "forward": _forward(forward),
            "weekly": _weekly(week, rows, forward),
            "reevaluation": _reevaluation(conn, forward["name"], forward["content_hash"]),
        })
    return {"total": len(out) + section["omitted"], "omitted": section["omitted"],
            "unreadable_entries": section["unreadable_entries"], "strategies": out}
