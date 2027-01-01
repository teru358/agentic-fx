"""固定 schema の event 投影と、client 側の cursor 規律。

永続化された event は cursor の後から何度でも同じ id で読める (at-least-once)。
生成は best-effort で、INSERT に失敗しても元の操作は失敗させない。
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from agentic_fx import improve_notice_codes
from . import trade_events
from .contracts import ErrorCode, OpsError

IMPROVE_CODE = "improve_run_changed"
PAPER_ACCOUNT_RECORD_COMPONENT = "paper_account_record"
APP_STATE_COMPONENT = "app_state"
PAPER_DD_GUARD_KIND = "paper_dd"

FIELDS = {
    "ops_request_terminal": frozenset({"endpoint_code", "result_code", "authenticated_principal"}),
    "approval_state_changed": frozenset({"state", "decision_code", "decided_by", "plugin_kind",
                                        "candidate_origin", "deploy_phase"}),
    "job_state_changed": frozenset({"job_kind", "state", "result_code"}),
    "plugin_deploy_changed": frozenset({"action", "state", "plugin", "revoked", "decided_by"}),
    "request_state_changed": frozenset({"kind", "state", "origin"}),
    "guard_state_changed": frozenset({"guard_kind", "state", "generation"}),
    "service_health_changed": frozenset({"component_code", "health_code"}),
    "event_stream_health": frozenset({"failure_count", "first_failed_at", "last_failed_at"}),
    "news_source_freshness": frozenset({"name", "state", "days", "line_days", "empty"}),
    IMPROVE_CODE: frozenset({"state", "trigger", "result_code", "reason_code", "tool_calls",
                             "repeat_run", "repeat_max_runs", "repeat_elapsed_sec",
                             "repeat_duration_sec", "directive_remaining_runs",
                             "directive_deadline_epoch"}),
    **trade_events.FIELDS,
}

# 値は code・識別子・時刻・数だけ。空白や非 ASCII を含む自由文は入れられない。
_SAFE_VALUE = re.compile(r"[A-Za-z0-9_.:+\-]{0,64}")
MAX_POLL_LIMIT = 500

# ref は code ごとに決まった識別子だけ (§4.3)。自由文を ref 経由で永続化させない。
_REF = {
    "ops_request_terminal": re.compile(r"audit:[0-9]{1,18}"),
    "approval_state_changed": re.compile(r"approval:[0-9]{1,18}"),
    "job_state_changed": re.compile(r"job:[0-9a-f]{32}"),
    "plugin_deploy_changed": re.compile(r"deploy:[0-9]{1,18}"),
    "request_state_changed": re.compile(r"request:[0-9]{1,18}"),
    "guard_state_changed": re.compile(r"instance"),
    "service_health_changed": re.compile(r"instance"),
    "event_stream_health": re.compile(r"instance"),
    "news_source_freshness": re.compile(r"news:[0-9]{1,18}"),
    trade_events.ORDER_CODE: trade_events.REF_PATTERN,
    trade_events.CLOSE_CODE: trade_events.REF_PATTERN,
    IMPROVE_CODE: re.compile(r"improve:[0-9]{1,18}"),
}


# 監理の指示から始まった mission にだけ付く (指示の残り)
_DIRECTIVE_FIELDS = ("directive_remaining_runs", "directive_deadline_epoch")


def _validate_improve_fields(fields: dict, ref: str | None) -> None:
    """改善 mission の開始・終了 event。値はすべて固定語と整数で、専用検査で全値を見る。"""
    if not isinstance(ref, str) or _REF[IMPROVE_CODE].fullmatch(ref) is None:
        raise EventSchemaError(IMPROVE_CODE)
    try:
        values = tuple(fields.get(key) for key in (
            "repeat_run", "repeat_elapsed_sec", "repeat_duration_sec"))
        maximum = fields.get("repeat_max_runs")
        if any(value is None for value in values) and any(
                value is not None for value in (*values, maximum)):
            raise ValueError("partial repeat context")
        if any(value is not None and (type(value) is not int or value < 0)
               for value in (*values, maximum)):
            raise ValueError("invalid repeat context")
        # 上限が無いときは欄を省かず null で書く
        if values[0] is not None and (
                "repeat_max_runs" not in fields or values[0] < 1 or values[2] < 60
                or maximum is not None and maximum < values[0]):
            raise ValueError("invalid repeat context")
        remaining, deadline = (fields.get(key) for key in _DIRECTIVE_FIELDS)
        if (remaining is not None and deadline is None
                or deadline is not None and "directive_remaining_runs" not in fields):
            raise ValueError("partial directive context")
        if any(value is not None and (type(value) is not int or value < 0)
               for value in (remaining, deadline)):
            raise ValueError("invalid directive context")
        improve_notice_codes.validate_state(fields["state"])
        improve_notice_codes.validate_trigger(fields["trigger"])
        if fields["state"] == "started":
            if any(fields[key] is not None
                   for key in ("result_code", "reason_code", "tool_calls")):
                raise ValueError("started carries no result")
        else:
            improve_notice_codes.validate_notice_fields(
                fields["result_code"], fields["reason_code"], fields["tool_calls"])
    except ValueError:
        raise EventSchemaError(IMPROVE_CODE) from None


# bot の側の検査 (afx_ops/notify/payload.py) と同じ範囲
_NEWS_DAYS_MAX = 999_999


def _valid_news_fields(fields: dict) -> bool:
    def count(value: object, top: int) -> bool:
        return type(value) is int and 0 <= value <= top
    name = fields["name"]
    return ((name is None or type(name) is str and _SAFE_VALUE.fullmatch(name) is not None)
            and fields["state"] in ("stale", "fresh")
            and all(fields[key] is None or count(fields[key], _NEWS_DAYS_MAX)
                    for key in ("days", "line_days"))
            and count(fields["empty"], 1))


class EventSchemaError(ValueError):
    """固定 schema 外の field または自由文を event に入れようとした。"""


def validate_fields(code: str, fields: dict, ref: str | None = None) -> None:
    optional = ({"plugin_kind", "candidate_origin", "deploy_phase"}
                if code == "approval_state_changed" else set())
    if code == IMPROVE_CODE:
        optional = {"repeat_run", "repeat_max_runs", "repeat_elapsed_sec", "repeat_duration_sec",
                    *_DIRECTIVE_FIELDS}
    if (code not in FIELDS or not isinstance(fields, dict)
            or not FIELDS[code] - optional <= set(fields) <= FIELDS[code]):
        raise EventSchemaError(code)
    if code in trade_events.TRADE_CODES:
        # 取引 event は ref 必須。field ごとの grammar と canonical、ref の整数範囲まで見る
        if not trade_events.valid_ref(ref) or not trade_events.valid_fields(code, fields):
            raise EventSchemaError(code)
        return
    if code == IMPROVE_CODE:
        _validate_improve_fields(fields, ref)
        return
    if ref is not None and (not isinstance(ref, str) or _REF[code].fullmatch(ref) is None):
        raise EventSchemaError(code)
    if code == "news_source_freshness" and not _valid_news_fields(fields):
        raise EventSchemaError(code)
    for value in fields.values():
        if value is None or (isinstance(value, int) and not isinstance(value, bool)):
            continue
        if not isinstance(value, str) or _SAFE_VALUE.fullmatch(value) is None:
            raise EventSchemaError(code)


@dataclass(frozen=True, slots=True)
class EventPage:
    events: list[dict]
    high_watermark: int


@dataclass(slots=True)
class _Failures:
    count: int = 0
    first: str | None = None
    last: str | None = None


class EventStore:
    def __init__(self, conn: sqlite3.Connection, *, wall_clock: Callable[[], datetime]) -> None:
        self._conn, self._wall_clock = conn, wall_clock
        self._failures = _Failures()
        self._failures_lock = threading.Lock()

    @staticmethod
    def _check_floor(not_before: datetime | None) -> None:
        if not_before is None:
            return
        if not isinstance(not_before, datetime) or not_before.tzinfo is None \
                or not_before.utcoffset() != timedelta(0):
            raise ValueError("not_before must be a UTC aware datetime")

    def _stamp(self, not_before: datetime | None) -> str:
        """event の時刻。`not_before` があれば UTC の ``max(wall clock, not_before)``。

        wall clock が後退しても、基準時刻より前の event を作らない。
        受理する下限は UTC の aware datetime だけ。"""
        self._check_floor(not_before)
        now = self._wall_clock()
        if not_before is None:
            return now.isoformat()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return max(now.astimezone(timezone.utc), not_before.astimezone(timezone.utc)).isoformat()

    def insert(self, code: str, ref: str, fields: dict, *,
               not_before: datetime | None = None) -> int:
        """1 件を INSERT するだけで commit しない。呼び出し側が transaction を所有する。

        schema と時刻の検査は ``emit`` と同じ。検査に落ちたら何も書かない。"""
        validate_fields(code, fields, ref)
        ts = self._stamp(not_before)
        cur = self._conn.execute(
            "INSERT INTO ops_events(ts,code,ref,fields_json) VALUES (?,?,?,?)",
            (ts, code, ref,
             json.dumps(fields, sort_keys=True, separators=(",", ":"))))
        return int(cur.lastrowid)

    def insert_data_feed_guard(self, state: str, generation: int, *,
                               not_before: datetime) -> int:
        """data_feed の guard event を commit せずに INSERT する (呼び出し側が transaction を所有)。"""
        return self.insert(
            "guard_state_changed", "instance",
            {"guard_kind": "data_feed", "state": state, "generation": generation},
            not_before=not_before)

    def insert_late_bar_guard(self, order_id: int, *, not_before: datetime) -> int:
        """後着足と食い違った注文の event を commit せずに INSERT する。"""
        return self.insert(
            "guard_state_changed", "instance",
            {"guard_kind": "late_bar", "state": "uncertain", "generation": order_id},
            not_before=not_before)

    def emit(self, code: str, ref: str, fields: dict, *,
             not_before: datetime | None = None) -> int:
        """1 件を永続化する。schema 違反は呼び出し側の誤りなので例外にする。"""
        event_id = self.insert(code, ref, fields, not_before=not_before)
        self._conn.commit()
        return event_id

    def emit_best_effort(self, code: str, ref: str, fields: dict, *,
                         not_before: datetime | None = None) -> int | None:
        """INSERT 障害を元操作へ伝えない。失敗はメモリ上で数えるだけにする。

        失敗した event には id が割り当てられない。次に INSERT が通ったとき、
        観測できた失敗の件数を ``event_stream_health`` として 1 回だけ試みる。
        """
        validate_fields(code, fields, ref)
        self._check_floor(not_before)
        try:
            event_id = self.emit(code, ref, fields, not_before=not_before)
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass
            now = self._wall_clock().isoformat()
            with self._failures_lock:
                self._failures.count += 1
                self._failures.first = self._failures.first or now
                self._failures.last = now
            return None
        with self._failures_lock:
            pending, self._failures = self._failures, _Failures()
        if pending.count:
            try:
                self.emit("event_stream_health", "instance", {
                    "failure_count": pending.count, "first_failed_at": pending.first,
                    "last_failed_at": pending.last})
            except Exception:
                # 健康 event 自体も best-effort。数え直しはしない。
                try:
                    self._conn.rollback()
                except Exception:
                    pass
        return event_id

    def unannounced_improve_finishes(self, *, since: str) -> list[sqlite3.Row]:
        """終端 snapshot があるのに、同じ ref の `finished` event がまだ無い改善 mission。

        完了の判定は code・ref・state=finished の 3 条件すべてで行う。`started` が
        あるだけでは完了扱いにしない。`since` (UTC の ISO 8601) より前に作られた snapshot は
        SQL で除く。"""
        return self._conn.execute(
            "SELECT n.mission_id,n.trigger,n.result_code,n.reason_code,n.tool_calls,"
            "n.created_at FROM improve_run_notices n WHERE n.created_at >= ? AND NOT EXISTS ("
            "SELECT 1 FROM ops_events e WHERE e.code='improve_run_changed' "
            "AND e.ref='improve:' || n.mission_id "
            "AND json_extract(e.fields_json,'$.state')='finished') "
            "ORDER BY n.created_at,n.mission_id", (since,)).fetchall()

    def poll(self, *, after: int, limit: int) -> EventPage:
        if type(after) is not int or after < 0 or type(limit) is not int \
                or not 1 <= limit <= MAX_POLL_LIMIT:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        # high watermark と行の取得を 1 つの読み取り tx にまとめる。別接続の commit が間に入っても、
        # 返す行が high watermark を超えない (超えると cursor 規律が正常時に巻き戻りと誤判定する)。
        own_tx = not self._conn.in_transaction
        if own_tx:
            self._conn.execute("BEGIN")
        try:
            high = self._conn.execute(
                "SELECT COALESCE(MAX(id),0) AS id FROM ops_events").fetchone()["id"]
            rows = self._conn.execute(
                "SELECT * FROM ops_events WHERE id>? ORDER BY id LIMIT ?",
                (after, limit)).fetchall()
        finally:
            if own_tx:
                self._conn.rollback()
        return EventPage([{"id": row["id"], "ts": row["ts"], "code": row["code"],
                           "ref": row["ref"], "fields": json.loads(row["fields_json"])}
                          for row in rows], int(high))


@dataclass(slots=True)
class EventCursor:
    """client が保存する cursor。表示を event id で冪等化してから進める。

    high watermark が前回より小さい page は DB の巻き戻りなどの異常なので、
    cursor を進めず ``health_error`` を立てる。
    """
    position: int = 0
    high_watermark: int = 0
    health_error: bool = False
    _seen: set[int] = field(default_factory=set)

    def consume(self, page: EventPage) -> list[dict]:
        if page.high_watermark < self.high_watermark:
            self.health_error = True
            return []
        fresh = [event for event in page.events
                 if event["id"] > self.position and event["id"] not in self._seen]
        for event in fresh:
            self._seen.add(event["id"])
        if fresh:
            self.position = max(event["id"] for event in fresh)
            self._seen = {i for i in self._seen if i > self.position - MAX_POLL_LIMIT}
        self.high_watermark = page.high_watermark
        return fresh


def kill_switch_event_states(conn: sqlite3.Connection, generation: int) -> list[tuple[str, str]]:
    """kill switch の ``guard_state_changed`` event のうち、指定した世代の (ts, state) を返す。

    ``ops_events`` を読むのはこの module だけにする。照合の規則は呼出し側が持つ。"""
    rows = conn.execute(
        "SELECT ts,json_extract(fields_json,'$.state') AS state FROM ops_events "
        "WHERE code='guard_state_changed' AND ref='instance' "
        "AND json_extract(fields_json,'$.guard_kind')='kill_switch' "
        "AND json_extract(fields_json,'$.generation')=?", (generation,)).fetchall()
    return [(row[0], row[1]) for row in rows]



def request_state_announced(conn: sqlite3.Connection, request_id: int, state: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM ops_events WHERE code='request_state_changed' AND ref=? "
        "AND json_extract(fields_json,'$.state')=? LIMIT 1",
        (f"request:{request_id}", state)).fetchone() is not None


def unnotified_paper_dd_trips(conn: sqlite3.Connection) -> list[tuple[int, str]]:
    """同じ generation の paper_dd の event がまだ無い作動 (id, tripped_at) を古い順に返す。"""
    rows = conn.execute(
        "SELECT t.id, t.tripped_at FROM paper_dd_trips t WHERE NOT EXISTS ("
        "SELECT 1 FROM ops_events e WHERE e.code='guard_state_changed' AND e.ref='instance' "
        "AND json_extract(e.fields_json,'$.guard_kind')=? "
        "AND json_extract(e.fields_json,'$.generation')=t.id) ORDER BY t.id",
        (PAPER_DD_GUARD_KIND,)).fetchall()
    return [(row[0], row[1]) for row in rows]


def paper_dd_trip_event_exists(conn: sqlite3.Connection, trip_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM ops_events WHERE code='guard_state_changed' AND ref='instance' "
        "AND json_extract(fields_json,'$.guard_kind')=? "
        "AND json_extract(fields_json,'$.generation')=? LIMIT 1",
        (PAPER_DD_GUARD_KIND, trip_id)).fetchone() is not None


def last_paper_account_record_health(conn: sqlite3.Connection) -> str | None:
    """口座記録の ``service_health_changed`` のうち最新の health_code。無ければ None。読むだけ。"""
    row = conn.execute(
        "SELECT json_extract(fields_json,'$.health_code') FROM ops_events "
        "WHERE code='service_health_changed' AND ref='instance' "
        "AND json_extract(fields_json,'$.component_code')=? "
        "ORDER BY id DESC LIMIT 1",
        (PAPER_ACCOUNT_RECORD_COMPONENT,)).fetchone()
    return None if row is None else row[0]


def last_app_state_health(conn: sqlite3.Connection) -> str | None:
    """状態ファイルの ``service_health_changed`` のうち最新の health_code。無ければ None。

    読めなかったときは例外のまま返す (「event なし」と同じにしない)。読むだけ。"""
    row = conn.execute(
        "SELECT json_extract(fields_json,'$.health_code') FROM ops_events "
        "WHERE code='service_health_changed' AND ref='instance' "
        "AND json_extract(fields_json,'$.component_code')=? "
        "ORDER BY id DESC LIMIT 1",
        (APP_STATE_COMPONENT,)).fetchone()
    return None if row is None else row[0]


def data_feed_guard_event_id(conn: sqlite3.Connection, *, generation: int, state: str) -> int | None:
    """data_feed の ``guard_state_changed`` のうち、指定した世代と state の最小の event id。

    guard_kind で絞るので kill switch の event とは一致しない。読むだけ。"""
    row = conn.execute(
        "SELECT MIN(id) FROM ops_events WHERE code='guard_state_changed' AND ref='instance' "
        "AND json_extract(fields_json,'$.guard_kind')='data_feed' "
        "AND json_extract(fields_json,'$.generation')=? "
        "AND json_extract(fields_json,'$.state')=?", (generation, state)).fetchone()
    return row[0]


_KILL_SWITCH_WHERE = ("code='guard_state_changed' AND ref='instance' "
                      "AND json_extract(fields_json,'$.guard_kind')='kill_switch'")


def kill_switch_event_history(conn: sqlite3.Connection, *, limit: int
                              ) -> tuple[list[tuple[int, str, object, object]], str | None, bool]:
    """kill switch の ``guard_state_changed`` を新しい順に最大 ``limit`` 件。

    返り値は ((id, ts, state, generation) の list、最古の記録時刻、``limit`` で打ち切ったか)。
    読むだけで、呼出し側の transaction に従う。"""
    rows = conn.execute(
        "SELECT id,ts,json_extract(fields_json,'$.state'),"
        "json_extract(fields_json,'$.generation') FROM ops_events "
        f"WHERE {_KILL_SWITCH_WHERE} ORDER BY id DESC LIMIT ?", (limit + 1,)).fetchall()
    first = conn.execute(
        f"SELECT MIN(ts) FROM ops_events WHERE {_KILL_SWITCH_WHERE}").fetchone()[0]
    clipped = len(rows) > limit
    return [tuple(row) for row in rows[:limit]], first, clipped
