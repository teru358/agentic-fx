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

from agentic_fx.core import accounting, market_hours
from agentic_fx.core.contracts import NON_TERMINAL_STATUSES, Direction, EntryType
from agentic_fx.plugin import loader
from agentic_fx.store import (improve_directives, news_freshness, news_health, order_sources,
                              signal_forward, snapshots, weekly_review)
from agentic_fx.store.db import connect_readonly
from agentic_fx import overlap_view, weekly_review_labels
from agentic_fx import weekly_review as weekly_review_rules
from agentic_fx.plugin.read_model_inputs import collect_inputs

from . import (activity_events, excess_view, performance_view, position_version_view,
               redactor)
from .contracts import ErrorCode, OpsError
from .tail import tail_lines

UNKNOWN = "不明"
DEFAULT_HOURS = 24
MAX_HOURS = 168
MAX_POSITIONS = 200
MAX_CONFIG_ROWS = 200
MAX_DECISIONS = 10
DECISION_HOURS = 24
# `decided_by` の生の値は出さない。認証済みの主体から作った値だけを経路の固定語に写す
_DECISION_ROUTES = {"api:ops-bot": "Discord", "api:supervisor": "MCP",
                    "api:approver": "afx ctl", "api:ops-web-write": "web",
                    "shell": "対話シェル", "human_cli": "この機械の afx plugin の命令",
                    "system_reconcile": "自動の収束"}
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


# ------------------------------------------------------------ config

def _news_source(conn: sqlite3.Connection, check, row) -> dict:
    """ニュース源 1 件。保存した更新の状態と、最後の取得の記録を並べる。取得はしない。"""
    check()
    seen = news_freshness.read_view(conn, row)
    try:
        record = news_health.read(conn, row["name"]).record
    except ValueError:
        record = None
    return {
        "id": row["id"], "name": redactor.redact_identifier(row["name"]),
        "enabled": bool(row["enabled"]), "freshness": seen.state,
        "newest_at": seen.newest_at.isoformat() if seen.newest_at else None,
        "last_fetch_at": record.last_at.isoformat() if record and record.last_at else None,
        "last_fetch_outcome": record.last_outcome if record else None}

def config(conn: sqlite3.Connection, check, *,
           text: Callable[[object], tuple[str | None, bool]],
           policy_text: Callable[[object], tuple[str | None, bool]]) -> dict:
    """依頼の対象を選ぶための、方針・ニュース源・改善の課題。ニュース源の URL は読まない。

    ``text`` と ``policy_text`` は書かれた文を伏せて長さを限る (戻りは文と、切ったか)。"""
    def written(rows, text=text) -> list[dict]:
        out = []
        for row in rows:
            check()
            body, truncated = text(row["body"])
            item = {key: row[key] for key in row.keys() if key != "body"}
            out.append({**item, "text": body, "text_truncated": truncated})
        return out

    def count(source: str) -> int:
        return conn.execute(f"SELECT COUNT(*) FROM {source}").fetchone()[0]

    listed = "improvement_backlog WHERE status IN ('open','observation')"
    policies = conn.execute(
        "SELECT id, directive AS body FROM ops_policies ORDER BY id LIMIT ?",
        (MAX_CONFIG_ROWS,)).fetchall()
    backlog = conn.execute(
        f"SELECT id, status, idea AS body FROM {listed} ORDER BY id DESC LIMIT ?",
        (MAX_CONFIG_ROWS,)).fetchall()
    # 列がまだ無い DB でも一覧は返す
    columns = {row[1] for row in conn.execute("PRAGMA table_info(news_sources)")}
    changed_at = ", changed_at" if "changed_at" in columns else ""
    sources = conn.execute(
        f"SELECT id, name, enabled{changed_at} FROM news_sources ORDER BY id LIMIT ?",
        (MAX_CONFIG_ROWS,)).fetchall()
    return {
        "policies": written(policies, policy_text), "policies_total": count("ops_policies"),
        "news_sources": [_news_source(conn, check, row) for row in sources],
        "news_sources_total": count("news_sources"),
        "backlog": written(backlog), "backlog_total": count(listed)}


# ------------------------------------------------------------ health

def version() -> object:
    try:
        return metadata.version("agentic-fx")
    except metadata.PackageNotFoundError:
        return unknown("not_installed")


def _pick(source: object, keys: tuple[str, ...], optional: tuple[str, ...] = ()) -> dict:
    """``keys`` は在るはずの欄で、欠けていれば不明にする。``optional`` は在れば写す。"""
    if not isinstance(source, dict):
        return unknown("status_unreadable")
    return {**{key: source.get(key, unknown("missing_field")) for key in keys},
            **{key: source[key] for key in optional if key in source}}


_SNAPSHOT_KEYS = ("recorded_at", "age_seconds", "freshness", "balance", "equity", "hwm",
                  "drawdown_pct")


def account_snapshot(conn: sqlite3.Connection, now: datetime) -> dict:
    """資金保護が使う最新の口座 snapshot。鮮度の規則も Risk Gate と同じものを使う。"""
    row = snapshots.latest(conn)
    if row is None:
        return unknown("no_snapshot")
    recorded = _time(row["ts"])
    values = [row[key] for key in ("balance", "equity", "hwm")]
    if recorded is None or any(
            type(v) not in (int, float) or not math.isfinite(v) for v in values):
        return unknown("invalid_snapshot")
    balance, equity, hwm = values
    return {"recorded_at": row["ts"], "age_seconds": int((now - recorded).total_seconds()),
            "freshness": "stale" if accounting.is_stale(recorded, now) else "fresh",
            "balance": balance, "equity": equity, "hwm": hwm,
            "drawdown_pct": accounting.drawdown_pct(equity, hwm)}


def recent_decisions(conn: sqlite3.Connection, now: datetime) -> dict:
    """直近の承認・却下 (新しい順)。Discord が使えない間も決定に気づけるようにする。"""
    since = now - timedelta(hours=DECISION_HOURS)
    where = ("FROM approval_requests WHERE kind='plugin' "
             "AND status IN ('approved','rejected') AND decided_at>=?")
    bound = (since.astimezone(timezone.utc).isoformat(),)
    total = conn.execute(f"SELECT COUNT(*) {where}", bound).fetchone()[0]
    rows = conn.execute(
        f"SELECT id,status,payload_json,decided_by,decided_at {where} "
        "ORDER BY decided_at DESC, id DESC LIMIT ?", (*bound, MAX_DECISIONS)).fetchall()
    items = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError, RecursionError):
            payload = None
        name = payload.get("name") if isinstance(payload, dict) else None
        decided = _time(row["decided_at"])
        items.append({
            "id": row["id"], "name": _name(name), "status": row["status"],
            "route": _DECISION_ROUTES.get(row["decided_by"], UNKNOWN),
            "decided_at": row["decided_at"] if decided else unknown("invalid_time")})
    return {"items": items, "total": total}


def account_faults(snapshot: dict, now: datetime) -> list[dict]:
    if "reason" in snapshot:
        return [{"code": "account_snapshot_unreadable", "reason": snapshot["reason"]}]
    recorded = _time(snapshot["recorded_at"])
    if accounting.is_ahead(recorded, now):
        return [{"code": "account_snapshot_future", "since": snapshot["recorded_at"]}]
    # 閉場中は記録を更新しないので古くて正常。開いた後は、開場している時間だけで古さを数える
    if (market_hours.is_market_open(now)
            and market_hours.open_time_between(recorded, now)
            > timedelta(minutes=accounting.SNAPSHOT_MAX_AGE_MIN)):
        return [{"code": "account_snapshot_stale", "since": snapshot["recorded_at"]}]
    return []


def _cumulative_cuts(paper_dd: object) -> object:
    if not isinstance(paper_dd, dict):
        return unknown("not_recorded_in_this_mode")
    if paper_dd.get("cuts_unavailable") or not isinstance(paper_dd.get("cumulative"), dict):
        return unknown("cuts_unreadable")
    return paper_dd["cumulative"]


def _cuts_reliable(paper_dd: dict) -> bool:
    """累積の集計を信用できるか。壊れた行・値の欠け・有限でない値があれば False。"""
    cumulative = paper_dd.get("cumulative")
    if paper_dd.get("cuts_unavailable") or not isinstance(cumulative, dict):
        return False
    return cumulative.get("invalid_rows") == 0 and all(
        type(value) in (int, float) and math.isfinite(value)
        for value in (cumulative.get("rate_sum"), cumulative.get("limit_pct")))


def status_sections(status: dict | None, snapshot: dict, now: datetime) -> dict:
    """status の応答と口座 snapshot から、監理に要る欄だけを写す。"""
    money = {key: snapshot.get(key, unknown(snapshot.get("reason", "missing_field")))
             for key in _SNAPSHOT_KEYS}
    if status is None:
        return {"data": unknown("status_unreadable"), "account": money,
                "current_faults": [{"code": "status_unreadable"},
                                   *account_faults(snapshot, now)]}
    data = _pick(status.get("data"), ("state", "phase", "next_action", "stopped_since",
                                      "observe_failed", "problems", "source"))
    paper_dd = status.get("paper_dd")
    record = paper_dd.get("account_record") if isinstance(paper_dd, dict) else None
    kill = status.get("kill_switch")
    kill_keys = ("latched", "latched_at", "reconcile_required")
    broken = isinstance(kill, dict) and "state_error" in kill
    account = {
        **money,
        "account_record": (_pick(record, ("state", "since")) if record
                           else unknown("not_recorded_in_this_mode")),
        "cumulative_cuts": _cumulative_cuts(paper_dd),
        "kill_switch": _pick(kill, () if broken else kill_keys, ("record_only", "state_error")),
        "uncertain_results_last_7_days": status.get("uncertain_orders",
                                                    unknown("missing_field")),
    }
    references = (unknown("read_failed") if status.get("references_unavailable")
                  else status.get("references", []))
    return {"data": data, "account": account, "references": references,
            "current_faults": current_faults(status) + account_faults(snapshot, now),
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
    clock_sync = status.get("clock_sync")
    if isinstance(clock_sync, dict):
        add("clock_sync_unconfirmed", since=clock_sync.get("since"))
    if status.get("references_unavailable"):
        add("reference_unreadable")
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
        # 累積の警告は過去の合計で、資金が戻っても消えない。障害にせず account の欄だけに出す
        if not _cuts_reliable(paper_dd):
            add("paper_dd_cuts_unreadable")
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


def anomalies(path: Path | None, *, now: datetime, hours: int,
              check: Callable[[], None]) -> dict:
    """activity の時間内の異常を event 名ごとに数える。summary の文は読み捨てる。

    分類表に無い名前は、名前を返さず件数だけを数える。
    """
    since = now - timedelta(hours=hours)
    base = {"hours": hours, "since": since.astimezone(timezone.utc).isoformat()}
    if path is None or not Path(path).is_file():
        return {**base, **unknown("activity_log_missing")}
    found: dict[str, dict] = {}
    oldest: list[datetime] = []
    skipped = [0]
    unclassified = [0]

    def keep(line: str) -> bool:
        check()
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
        if ts >= since and event not in activity_events.NORMAL:
            if event not in activity_events.ANOMALY:
                unclassified[0] += 1
                return False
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
            "partial_reason": "scan_limit" if partial else None,
            "unclassified": {"count": unclassified[0]}, "items": items}


# ------------------------------------------------------------ positions

# 約定しているはずの状態。約定の値が無ければ欠落にする。
_FILLED = ("open", "protection_pending", "closing", "close_unknown")


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _positive(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _checked(value: object, valid: Callable[[object], bool], *, required: bool) -> object:
    if value is None:
        return unknown("missing_value") if required else None
    return value if valid(value) else unknown("invalid_value")


def _order_item(row: sqlite3.Row) -> dict:
    """注文 1 件。状態ごとの必須の値・範囲・列挙値・時刻を確かめ、外れた欄は不明にする。"""
    filled = row["status"] in _FILLED
    quantity = row["quantity"]

    def time(value):
        return _time(value) is not None

    def part(value):
        # 約定数量は発注数量を超えない
        return (_positive(value) if filled else value == 0 or _positive(value)) and (
            not _positive(quantity) or value <= quantity)

    rules = {
        "pair": (lambda v: isinstance(v, str) and 0 < len(v) <= 16, True),
        "direction": (lambda v: v in set(Direction), True),
        "entry_type": (lambda v: v in set(EntryType), True),
        "expires_at": (time, False), "created_at": (time, True), "filled_at": (time, filled),
        "quantity": (_positive, True), "filled_quantity": (part, filled),
        "avg_fill_price": (_positive, filled),
        "requested_price": (_positive, row["entry_type"] == EntryType.LIMIT),
        "stop_loss": (_positive, True), "take_profit": (_positive, False),
    }
    item = {"id": row["id"], "status": row["status"]}
    for key, (valid, required) in rules.items():
        item[key] = _checked(row[key], valid, required=required)
    protected = row["protected"] is not None
    for key, valid, required in (
            ("applied_through", time, False), ("deadline_at", time, False),
            ("missing_bars", lambda v: type(v) is int and v >= 0, True),
            ("missing_from", time, False)):
        item[key] = (_checked(row[key], valid, required=required) if protected
                     else unknown("no_protection_record"))
    item["uncertainty"] = {
        "result_unknown": row["status"].endswith("_unknown"),
        "uncertain_bars": row["uncertainties"]}
    return item


def positions(conn: sqlite3.Connection, check, *, pair: str | None = None,
              plugins_root: Path | None = None) -> dict:
    where = f"o.status IN ({','.join('?' * len(NON_TERMINAL_STATUSES))})"
    args: tuple = NON_TERMINAL_STATUSES
    if pair is not None:
        where, args = f"{where} AND o.pair=?", (*args, pair)
    total = conn.execute(f"SELECT COUNT(*) FROM orders o WHERE {where}", args).fetchone()[0]
    rows = conn.execute(
        "SELECT o.id,o.pair,o.direction,o.entry_type,o.status,o.quantity,o.filled_quantity,"
        "o.avg_fill_price,o.requested_price,o.stop_loss,o.take_profit,o.expires_at,"
        "o.created_at,o.filled_at,o.intent_id,p.order_id AS protected,p.applied_through,p.deadline_at,"
        "p.missing_bars,p.missing_from,"
        "(SELECT COUNT(*) FROM order_uncertainties u WHERE u.order_id=o.id) AS uncertainties "
        "FROM orders o LEFT JOIN order_protection p ON p.order_id=o.id "
        f"WHERE {where} ORDER BY o.id LIMIT ?", (*args, MAX_POSITIONS)).fetchall()
    out = []
    live = position_version_view.scan(plugins_root) if rows else None
    for row in rows:
        check()
        out.append({**_order_item(row), **_source_item(conn, row["intent_id"], live)})
    return {"total": total, "positions": out}


def _source_item(conn: sqlite3.Connection, intent_id: int | None, live) -> dict:
    """注文の元の戦略 (`source`)。裁量と、記録から分からないものを分けて示す。出した版が
    配備中の版と違う戦略があれば `version_notes` を足す。"""
    source = order_sources.order_source(conn, intent_id)
    if source.unknown is not None:
        return {"source": unknown(source.unknown)}
    if not source.strategies:
        return {"source": {"kind": "discretionary"}}
    item = {"source": {"kind": "strategy", "strategies": list(source.strategies)}}
    notes = position_version_view.notes(live, source.versions)
    return {**item, "version_notes": notes} if notes else item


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
    for side, values in row["series"].items():
        for key in ("legacy_rule_count", "gap"):
            if key in values:
                out["series"][side][key] = values[key]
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
    label, needs_review, text = weekly_review_labels.presentation(row)
    return {**head, "evaluation": week["evaluation"], "label": label, "needs_review": needs_review,
            "label_text": text, "rule_note": weekly_review_labels.rule_note(week), "sign": row["sign"],
            "excess_text": weekly_review_labels.excess_text(row),
            "excess_notice": weekly_review_labels.PASS_NOTICE if label == "passed" else None,
            "state": row["state"], "state_reason": row["state_reason"],
            "reasons": row["reasons"], "n": row["n"],
            "reason_texts": [weekly_review_labels.reason_text(reason, row)
                             for reason in row["reasons"]]}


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
            "warnings": ([floor] if isinstance(floor, str) and floor else [])
            + _excess_warnings(payload)}


def _excess_warnings(payload: dict) -> list[str]:
    try:
        return excess_view.warnings(payload)
    except Exception:  # noqa: BLE001 - 一覧の残りは返す
        return [excess_view.UNREADABLE_LINE]


def _live_evaluation(conn: sqlite3.Connection, evaluation, name: str,
                     content_hash: str) -> dict:
    if not content_hash:
        return unknown("strategy_unreadable")
    if evaluation is None:
        return unknown("evaluation_unavailable")
    try:
        return evaluation.describe(conn, name, content_hash)
    except sqlite3.OperationalError:  # busy と打ち切りは read() が扱う
        raise
    except Exception:  # noqa: BLE001 - 取れなくても一覧の残りは返す
        return unknown("evaluation_unavailable")


def _live_overlaps(conn, check, plugins_root: Path | None, now: datetime):
    """配備中どうしの重なり。読めなければ None (一覧の残りは返す)。"""
    if plugins_root is None:
        return None
    try:
        inputs = collect_inputs(plugins_root, conn)
        return overlap_view.live_overlaps(
            conn, inputs, weekly_review_rules.targets_as_of(inputs, now).targets, now, check)
    except (sqlite3.OperationalError, OpsError):  # busy と打ち切りは read() が扱う
        raise
    except Exception:  # noqa: BLE001
        return None


def strategies(conn: sqlite3.Connection, check, *, plugins_root: Path | None,
               now: datetime, name: str | None = None, evaluation=None) -> dict:
    section = performance_view._forward_section(conn, plugins_root, now, check, name=name)
    if section["state"] != "ok":
        return unknown("plugins_unreadable")
    week = weekly_review.latest_week(conn)
    rows = {}
    if week is not None:
        rows = {(r["name"], r["content_hash"], r["generation_source"], r["generation_op_id"]): r
                for r in weekly_review.strategies_of(conn, week["week"])}
    live = _live_overlaps(conn, check, plugins_root, now)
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
            "live_evaluation": _live_evaluation(conn, evaluation, forward["name"],
                                                forward["content_hash"]),
            "overlap": (overlap_view.UNREADABLE_LINE if live is None
                        else overlap_view.strongest_partner(live, forward["name"])),
        })
    return {"total": len(out) + section["omitted"], "omitted": section["omitted"],
            "unreadable_entries": section["unreadable_entries"], "strategies": out}


# ------------------------------------------------------------ 改善の指示

# 長く続く指示でも応答が遅くならないよう、載せる回を絞る。総数は used_runs で分かる
_MAX_DIRECTIVE_RUNS = 200


def _design(raw: object) -> dict:
    empty = {"directions": "unknown", "stop_width": "unknown", "reward_ratio": "unknown"}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return empty
    if not isinstance(value, dict) or type(value.get("v")) is not int or value["v"] != 1:
        return empty
    directions = value.get("directions")
    if directions not in (["long"], ["short"], ["long", "short"]):
        directions = "unknown"
    width = value.get("stop_width")
    if width not in ("constant", "varies"):
        width = "unknown"
    ratio = value.get("reward_ratio")
    if ratio == "none":
        ratio = None
    elif (type(ratio) not in (int, float) or not 0 < ratio <= 1000000
            or not math.isfinite(ratio)
            or not math.isclose(ratio * 10, round(ratio * 10), abs_tol=1e-7)):
        ratio = "unknown"
    return {"directions": directions, "stop_width": width, "reward_ratio": ratio}


def _base(raw: object) -> str:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return "unknown"
    if not isinstance(value, dict) or type(value.get("v")) is not int or value["v"] != 1:
        return "unknown"
    base = value.get("base")
    return base if base in ("above", "below") else "unknown"


def _level(raw: object, settings, pair: str) -> str:
    from agentic_fx.plugin.strategy_gate import floor_fail_items
    try:
        metrics = json.loads(raw)
        if not isinstance(metrics, dict) or type(metrics.get("evaluable")) is not bool:
            return "far"
        if not metrics["evaluable"]:
            return "few_trades"
        def number(v):
            return type(v) in (int, float) and math.isfinite(v)
        if (type(metrics.get("trades")) is not int or metrics["trades"] <= 0
                or not number(metrics.get("avg_r"))
                or "pf" not in metrics or (metrics["pf"] is not None and
                                           (not number(metrics["pf"]) or metrics["pf"] < 0))
                or not number(metrics.get("max_drawdown")) or metrics["max_drawdown"] < 0
                or type(metrics.get("eval_bars")) is not int or metrics["eval_bars"] <= 0):
            return "far"
        failed = floor_fail_items({pair: metrics}, settings=settings, scope="in_sample")
        if not failed:
            return "met"
        if (all(item.kind in ("pf", "avg_r") for item in failed)
                and (metrics["pf"] is None or (metrics["pf"] >= settings.improve.gate.min_pf * 0.9
                     or math.isclose(metrics["pf"], settings.improve.gate.min_pf * 0.9, rel_tol=1e-10)))):
            return "near"
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError, OverflowError):
        pass
    return "far"


def _trials(conn: sqlite3.Connection, mission_id: int | None, settings, *, levels: bool) -> dict:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(backtest_runs)")}
    if "design_json" not in columns:
        return {"state": "not_recorded", "items": [], "omitted": 0}
    rows = conn.execute(
        "SELECT id,plugin_ref,pair,timeframe,content_hash,design_json,"
        + ("metrics_json " if levels else "NULL AS metrics_json ") +
        "FROM backtest_runs WHERE mission_id=? AND scope='in_sample' "
        "AND variant='candidate' AND design_json IS NOT NULL ORDER BY id", (mission_id,)).fetchall()
    groups = {}
    timeframes = {}
    for row in rows:
        ref = row["plugin_ref"]
        name = ref.rsplit("/", 1)[-1] if isinstance(ref, str) else ""
        key = (name, row["pair"])
        timeframes.setdefault(key, set()).add(row["timeframe"])
        group = groups.setdefault(key, {})
        group[row["content_hash"]] = row
    items = []
    ordered = sorted(groups.items(), key=lambda entry: max(r["id"] for r in entry[1].values()), reverse=True)
    for (name, pair), versions in ordered:
        records = sorted(versions.values(), key=lambda row: row["id"])
        designs = [_design(row["design_json"]) for row in records]
        item = {"name": _name(name), "pair": pair,
                "timeframes": sorted(timeframes[(name, pair)]),
                "versions": len(records), "last": designs[-1],
                "mixed": [key for key in designs[-1] if any(d[key] != designs[0][key] for d in designs[1:])]}
        if levels:
            counts = dict.fromkeys(("met", "near", "far", "few_trades"), 0)
            for row in records:
                counts[_level(row["metrics_json"], settings, pair)] += 1
            item["levels"] = counts
            base_counts = dict.fromkeys(("above", "below", "unknown"), 0)
            for row in records:
                base_counts[_base(row["design_json"])] += 1
            item["base"] = base_counts
        items.append(item)
    return {"state": "recorded" if items else "not_recorded",
            "items": items[:5], "omitted": max(0, len(items) - 5)}


def valid_history_args(history: object, before: object) -> bool:
    return (type(history) is bool and
            (before is None or (history and type(before) is int and 1 <= before <= 2 ** 63 - 1)))


def history(conn: sqlite3.Connection, check, *, before: int | None) -> dict:
    rows = conn.execute(
        "SELECT id,finished_at FROM missions WHERE loop='improve' AND finished_at IS NOT NULL "
        "AND (? IS NULL OR id<?) ORDER BY id DESC LIMIT 16", (before, before)).fetchall()
    runs = []
    for row in rows[:15]:
        check()
        outcome = _run_outcome(conn, row["id"])
        from agentic_fx.loops.improve_context import project_handover
        from agentic_fx.loops.improve_run_summary import dto_of
        summary = dto_of(conn.execute("SELECT summary_version,state,summary_json FROM improve_run_summaries WHERE mission_id=?", (row["id"],)).fetchone())
        idea = ((summary or {}).get("items", {}).get("hypothesis") or {}).get("idea")
        note = _without_figures(project_handover(idea)) if idea else ""
        if not note and outcome["handover"]:
            note = outcome["handover"][0]
        runs.append({"mission_id": row["id"], "finished_at": row["finished_at"],
                     "trials": _trials(conn, row["id"], None, levels=False),
                     "candidates": outcome["candidates"], "note": note[:200] if note else "記録なし"})
    return {"history": {"runs": runs, "before": runs[-1]["mission_id"] if len(rows) > 15 else None}}


def improve(conn: sqlite3.Connection, check, *, now: datetime, settings) -> dict:
    """指示 (最新の 1 件) と、その新しい回。成績の数値は返さず、段と合否だけを返す。"""
    latest = improve_directives.latest(conn)
    directive, rows = None, []
    if latest is not None:
        rows = improve_directives.runs(conn, latest["id"])
        directive = {
            **{key: latest[key] for key in (
                "id", "state", "end_reason", "objective", "created_at", "deadline_at",
                "ended_at", "max_runs", "idle_limit", "backend", "model", "check_failures", "check_failure")},
            "used_runs": len(rows),
            "remaining_runs": (None if latest["max_runs"] is None
                               else latest["max_runs"] - len(rows)),
            "consecutive_failures": improve_directives.consecutive_failures(conn, latest["id"]),
            "consecutive_idle": improve_directives.consecutive_idle(conn, latest["id"])}
    runs = []
    for row in rows[:_MAX_DIRECTIVE_RUNS]:
        check()
        mission = conn.execute("SELECT runner, model FROM missions WHERE id=?",
                               (row["mission_id"],)).fetchone()
        runs.append({**{key: row[key] for key in (
            "no", "state", "mission_id", "started_at", "finished_at", "failure")},
            "backend": mission["runner"] if mission else None,
            "model": mission["model"] if mission else None,
            **_run_outcome(conn, row["mission_id"]),
            "trials": _trials(conn, row["mission_id"], settings, levels=True)})
    return {"seq": improve_directives.seq(conn), "directive": directive, "runs": runs,
            "omitted_runs": max(0, len(rows) - len(runs)), "manual_runs_24h": improve_directives.manual_runs_24h(conn, now)}


# 残すのは参照系列の名前と時間足だけ。名前らしい形で見分けると `win12` のような成績が残る
_FIGURE_RE = re.compile(
    r"(?P<keep>(?<![A-Za-z0-9_])(?:(?:US|us)500(?![A-Za-z0-9])"
    r"|\d{1,3}(?:min|[mhdw])(?![A-Za-z0-9_])))"
    r"|\d[\d,]*(?:\.\d+)?(?:\s*%)?")
_STOP_RE = re.compile(r"。(?=[A-Za-z0-9])")


def space_after_stop(text: str) -> str:
    """「1h。PF」は、句点が host の区切りに読まれて接続先に見える。空白を挟んで避ける。"""
    return _STOP_RE.sub("。 ", text)


def _without_figures(text: str) -> str:
    """成績の言い方は数え切れないので、語では選ばずに数そのものを伏せる。"""
    return space_after_stop(_FIGURE_RE.sub(lambda m: m["keep"] or "***", text))


def _run_outcome(conn: sqlite3.Connection, mission_id: int | None) -> dict:
    """保存済みの要約と申し送りにあるものだけを写す。無ければ空。"""
    from agentic_fx.loops.improve_context import project_handover
    from agentic_fx.loops.improve_run_summary import dto_of

    notice = conn.execute(
        "SELECT result_code, reason_code, observation_text FROM improve_run_notices "
        "WHERE mission_id=?", (mission_id,)).fetchone()
    if notice is None:
        return {"candidates": [], "handover": []}
    summary = dto_of(conn.execute(
        "SELECT summary_version, state, summary_json FROM improve_run_summaries "
        "WHERE mission_id=?", (mission_id,)).fetchone())
    items = summary["items"] if summary is not None else {}
    candidates = []
    if "tried" in items:
        result = notice["result_code"]
        if result == "submitted":
            stage, passed = result, True
        elif result == "gate_failed":
            floor = items.get("floor") or {}
            stage = floor.get("failed_stage") or notice["reason_code"] or result
            # 床の段が無い unprofitable は、holdout の床の不合格と見分けを付けない
            if stage == "unprofitable":
                stage = "holdout"
            passed = False
        else:
            stage, passed = result, None
        candidates.append({"name": items["tried"]["plugin"],
                           "kind": items["tried"]["kind"] or "unknown",
                           "stage": stage, "passed": passed})
    handover = _without_figures(project_handover(notice["observation_text"]))
    if not handover:
        idea = _without_figures(project_handover((items.get("hypothesis") or {}).get("idea")))
        if idea:
            handover = "仮説: " + idea
    return {"candidates": candidates, "handover": [handover] if handover else []}
