"""利用者の確認を待つ依頼の中身: 受ける形、対象の今の状態、確認の材料、実行、起動時の回復。

対象・前後・影響・警告はここで自分で読んで作る。依頼の本文から受け取る文 (方針の本文と
理由) は 1 行にして制御文字を除き、材料では `written` と `reason_text` にだけ置く。
呼び出し元が transaction と event を持つ。
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable, Collection
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from agentic_fx._safe_error import safe_text
from agentic_fx.core.contracts import NON_TERMINAL_STATUSES, EntryType
from agentic_fx.plugin import deploy_disable, deploy_ops, loader, switch
from agentic_fx.policy_projection import POLICY_TEXT_LIMIT, insert_policy
from agentic_fx.store import order_sources
from agentic_fx.store import plugin_deploy_ops as deploy_store
from agentic_fx.store import supervise_requests as store

from . import redactor
from .contracts import ErrorCode, OpsError
from .events import request_state_announced

_log = logging.getLogger(__name__)

REASON_TEXT_LIMIT = 1000
_POSITION_STATUSES = ("open", "protection_pending", "closing", "close_unknown")
_FIELDS = {
    store.KIND_STRATEGY_STOP: frozenset({"kind", "name", "reason"}),
    store.KIND_POLICY_ADD: frozenset({"kind", "text", "reason"}),
    store.KIND_POLICY_REMOVE: frozenset({"kind", "policy_id", "reason"}),
    store.KIND_NEWS_SOURCE_SET: frozenset({"kind", "source_id", "enabled", "reason"}),
}
# 停止の操作の記録の段階を、依頼の状態と結果の語に写す
_RECORD_RESULTS = {
    "done": (store.DONE, "disabled"),
    "foreign": (store.FAILED, "foreign"),
    "needs_retry": (store.FAILED, "needs_retry"),
    "intent": (store.UNKNOWN, "incomplete"),
}


class TargetUnreadable(Exception):
    """対象の今の状態を読めない。変わったとも同じとも言えない。"""


class NotWaiting(Exception):
    """先に別の経路が決めた。"""


@dataclass(frozen=True, slots=True)
class NewRequest:
    kind: str
    reason: str
    name: str | None = None
    text: str | None = None
    policy_id: int | None = None
    source_id: int | None = None
    enabled: bool | None = None

    @property
    def target_key(self) -> str:
        if self.kind == store.KIND_STRATEGY_STOP:
            return f"strategy_stop:{self.name}"
        if self.kind == store.KIND_POLICY_ADD:
            return f"policy_add:{sha(self.text)}"
        if self.kind == store.KIND_POLICY_REMOVE:
            return f"policy_remove:{self.policy_id}"
        return f"news_source_set:{self.source_id}"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def one_line(text: str) -> str:
    """改行で見出しや警告に似せられないように 1 行にする。"""
    return " ".join(redactor.strip_controls(text).split())


def has_secret(text: str) -> bool:
    """保存してはいけない形 (鍵の値・URL・path・接続先・長い token や番号) を含むか。"""
    # 印の数では比べない (値の全体が伏せられると減る)。元から印のある文も断る
    return safe_text(text) != text or redactor.REDACTED in redactor.redact_strict(text)


def body_has_secret(text: str) -> bool:
    """端末で書かれた方針は検査を通っていないので、出す前と写す前に見る。"""
    return has_secret(text) or has_secret(one_line(text))


def written_text(value: object, limit: int, has_secret: Callable[[str], bool]) -> str:
    """保存してよい形の 1 行の文。空・長すぎ・秘密の形は、値を含めず invalid_argument。"""
    if not isinstance(value, str) or len(value) > limit:
        raise OpsError(ErrorCode.INVALID_ARGUMENT)
    text = one_line(value)
    if not text or has_secret(value) or has_secret(text):
        raise OpsError(ErrorCode.INVALID_ARGUMENT)
    return text


def positive_id(value: object) -> int:
    if type(value) is not int or not 1 <= value < 2 ** 62:
        raise OpsError(ErrorCode.INVALID_ARGUMENT)
    return value


def plugin_name(value: object) -> str:
    if not isinstance(value, str) or not loader.is_canonical_plugin_name(value):
        raise OpsError(ErrorCode.INVALID_ARGUMENT)
    return value


def parse(body: object, has_secret: Callable[[str], bool]) -> NewRequest:
    invalid = OpsError(ErrorCode.INVALID_ARGUMENT)
    kind = body.get("kind") if isinstance(body, dict) else None
    if not isinstance(kind, str) or kind not in _FIELDS or set(body) != _FIELDS[kind]:
        raise invalid
    fields: dict = {"kind": kind,
                    "reason": written_text(body["reason"], REASON_TEXT_LIMIT, has_secret)}
    if kind == store.KIND_STRATEGY_STOP:
        fields["name"] = plugin_name(body["name"])
    elif kind == store.KIND_POLICY_ADD:
        fields["text"] = written_text(body["text"], POLICY_TEXT_LIMIT, has_secret)
    elif kind == store.KIND_POLICY_REMOVE:
        fields["policy_id"] = positive_id(body["policy_id"])
    else:
        fields["source_id"] = positive_id(body["source_id"])
        if type(body["enabled"]) is not bool:
            raise invalid
        fields["enabled"] = body["enabled"]
    return NewRequest(**fields)


# ------------------------------------------------------------------ 対象の状態

def strategy_state(conn: sqlite3.Connection, plugins_root: Path, name: str) -> dict | None:
    """配備中の strategy の今の状態。配備が無い・strategy でないなら None。"""
    try:
        identity = deploy_store.live_identity(plugins_root, name)
        if identity is None or identity.kind != "symlink":
            return None
        if identity.content_hash is None:
            raise TargetUnreadable()
        meta, _reason = loader.discover_one_with_reason(
            (plugins_root / name).resolve(), name)
    except (OSError, ValueError) as exc:
        raise TargetUnreadable() from exc
    if meta is None:
        raise TargetUnreadable()
    if meta.kind != "strategy":
        return None
    expect = deploy_ops.observe(
        plugins_root, name, open_row=deploy_store.get_open_by_name(conn, name),
        cascade=(), identity=identity)
    # DB から読み戻した形 (tuple は list) と比べられるようにする
    return json.loads(json.dumps({
        "content_hash": identity.content_hash,
        "generation": switch.deploy_generation(conn, name), "expect": asdict(expect)}))


def _policy(conn: sqlite3.Connection, policy_id: int) -> str | None:
    row = conn.execute("SELECT directive FROM ops_policies WHERE id=?",
                       (policy_id,)).fetchone()
    return None if row is None else row[0]


def _source(conn: sqlite3.Connection, source_id: int) -> dict | None:
    row = conn.execute("SELECT name, enabled, changed_at FROM news_sources WHERE id=?",
                       (source_id,)).fetchone()
    return None if row is None else {
        "name": row["name"], "enabled": bool(row["enabled"]), "changed_at": row["changed_at"]}


def _has_directive(conn: sqlite3.Connection, text: str) -> bool:
    return any(one_line(row[0]) == text
               for row in conn.execute("SELECT directive FROM ops_policies"))


def register(conn: sqlite3.Connection, plugins_root: Path | None, request: NewRequest,
             now: datetime) -> tuple[str | None, int | None]:
    """transaction の中で呼ぶ。戻りは (作らない理由, 作った依頼か待っている依頼の番号)。"""
    existing = store.waiting_for(conn, request.target_key)
    if existing is not None:
        return "already_waiting", existing["id"]
    body, columns = None, {}
    if request.kind == store.KIND_STRATEGY_STOP:
        if plugins_root is None:
            raise OpsError(ErrorCode.INVALID_STATE)
        try:
            snapshot = strategy_state(conn, plugins_root, request.name)
        except TargetUnreadable:
            raise OpsError(ErrorCode.INVALID_STATE) from None
        if snapshot is None:
            return "target_not_found", None
        target = {"name": request.name, "content_hash": snapshot["content_hash"],
                  "generation": snapshot["generation"]}
        columns = {"name": request.name, "content_hash": snapshot["content_hash"],
                   "generation": snapshot["generation"]}
    elif request.kind == store.KIND_POLICY_ADD:
        if _has_directive(conn, request.text):
            return "no_change", None
        body, target, snapshot = request.text, {}, {}
    elif request.kind == store.KIND_POLICY_REMOVE:
        text = _policy(conn, request.policy_id)
        if text is None:
            return "target_not_found", None
        if body_has_secret(text):
            return "secret_text", None
        body, target = text, {"policy_id": request.policy_id}
        snapshot = {"text_sha256": sha(text)}
    else:
        snapshot = _source(conn, request.source_id)
        if snapshot is None:
            return "target_not_found", None
        if snapshot["enabled"] == request.enabled:
            return "no_change", None
        target = {"source_id": request.source_id, "name": snapshot["name"],
                  "enabled": request.enabled}
    if store.waiting_count(conn) >= store.WAITING_LIMIT:
        return "too_many_waiting", None
    return None, store.create(
        conn, kind=request.kind, target_key=request.target_key, target=target,
        snapshot=snapshot, body=body, reason_text=request.reason, now=now, **columns)


def emit_state(conn: sqlite3.Connection, events, request_id: int) -> None:
    """依頼の今の状態を知らせる。commit の後に呼ぶ。"""
    row = store.get(conn, request_id)
    events.emit_best_effort("request_state_changed", f"request:{request_id}", {
        "kind": row["kind"], "state": row["state"], "origin": row["origin"]})


def announce_waiting(conn: sqlite3.Connection, events, request_id: int) -> None:
    """待ちの依頼をまだ知らせていなければ知らせる。照合と保存を 1 つの transaction で行うので、
    別の thread が同時に呼んでも 1 回だけになる。"""
    with store.transaction(conn):
        row = store.get(conn, request_id)
        if (row["state"] == store.WAITING
                and not request_state_announced(conn, request_id, store.WAITING)):
            events.insert("request_state_changed", f"request:{request_id}", {
                "kind": row["kind"], "state": row["state"], "origin": row["origin"]})


def public(row: sqlite3.Row) -> dict:
    keys = ("id", "kind", "state", "origin", "created_at", "expires_at", "decided_at",
            "decided_via", "finished_at", "outcome", "reason_text")
    return {**{key: row[key] for key in keys}, "target": json.loads(row["target_json"])}


# ------------------------------------------------------------------ 確認の材料

def _order_effects(conn: sqlite3.Connection, name: str) -> tuple[int, int, int]:
    """(この戦略の建玉, この戦略の未約定の指値, 出所の分からない注文) の件数。"""
    marks = ",".join("?" * len(NON_TERMINAL_STATUSES))
    positions = limits = unknown = 0
    for row in conn.execute(
            f"SELECT intent_id, status, entry_type FROM orders WHERE status IN ({marks})",
            tuple(str(status) for status in NON_TERMINAL_STATUSES)):
        source = order_sources.order_source(conn, row["intent_id"])
        if source.unknown is not None:
            unknown += 1
        elif name not in source.strategies:
            continue
        elif row["status"] in _POSITION_STATUSES:
            positions += 1
        elif row["entry_type"] == str(EntryType.LIMIT):
            limits += 1
    return positions, limits, unknown


def materials(conn: sqlite3.Connection, plugins_root: Path | None, row: sqlite3.Row) -> dict:
    target = json.loads(row["target_json"])
    before: dict = {}
    after: dict = {}
    effects: list[str] = []
    warnings: list[str] = []
    written = [{"label": "reason", "text": row["reason_text"]}]
    unreadable: list[str] = []
    kind = row["kind"]
    if kind == store.KIND_STRATEGY_STOP:
        before = {"deployed": True, "content_hash": target["content_hash"]}
        after = {"deployed": False}
        effects = ["stops_new_signals", "discards_pending_signals",
                   "keeps_open_positions_with_sl_tp_and_expiry",
                   "cancels_pending_limit_orders"]
        try:
            if plugins_root is None:
                raise TargetUnreadable()
            strategy_state(conn, plugins_root, target["name"])
        except TargetUnreadable:
            unreadable.append("target")
        try:
            positions, limits, unknown = _order_effects(conn, target["name"])
        except sqlite3.Error:
            unreadable.append("orders")
        else:
            effects += [f"open_positions={positions}", f"pending_limit_orders={limits}"]
            if unknown:
                warnings.append(f"orders_of_unknown_source={unknown}")
    elif kind == store.KIND_NEWS_SOURCE_SET:
        before = {"enabled": not target["enabled"]}
        after = {"enabled": target["enabled"]}
        effects = ["starts_news_collection" if target["enabled"] else "stops_news_collection"]
    else:
        count = conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0]
        step = 1 if kind == store.KIND_POLICY_ADD else -1
        before, after = {"policies": count}, {"policies": count + step}
        effects = ["changes_policy_of_every_mission"]
        if body_has_secret(row["body"]):
            unreadable.append("policy_text")
        else:
            written.append({"label": "policy_text", "text": one_line(row["body"])})
    view = {"target": target, "before": before, "after": after, "effects": effects,
            "warnings": warnings, "written": written, "unreadable": unreadable}
    digest = sha(json.dumps({"id": row["id"], "kind": kind, **view},
                            ensure_ascii=False, sort_keys=True))
    choices = []
    if row["state"] == store.WAITING:
        choices = ["reject"] if unreadable else ["approve", "reject"]
    return {"digest": digest, **view, "choices": choices}


# ------------------------------------------------------------------ 実行

def target_matches(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """方針とニュース源の対象が作成の時点のままか。適用と同じ transaction の中で呼ぶ。"""
    snapshot = json.loads(row["snapshot_json"])
    target = json.loads(row["target_json"])
    if row["kind"] == store.KIND_POLICY_ADD:
        return not _has_directive(conn, row["body"])
    if row["kind"] == store.KIND_POLICY_REMOVE:
        text = _policy(conn, target["policy_id"])
        return text is not None and sha(text) == snapshot["text_sha256"]
    return _source(conn, target["source_id"]) == snapshot


def apply_change(conn: sqlite3.Connection, row: sqlite3.Row, now: datetime) -> None:
    """方針とニュース源の変更を書く。commit は呼び出し元が状態と一緒に行う。"""
    target = json.loads(row["target_json"])
    if row["kind"] == store.KIND_POLICY_ADD:
        insert_policy(conn, row["body"], request_id=f"supervise:{row['id']}", now=now,
                      commit=False)
    elif row["kind"] == store.KIND_POLICY_REMOVE:
        conn.execute("DELETE FROM ops_policies WHERE id=?", (target["policy_id"],))
    else:
        # 取得の library を読み込むので、使うときだけ import する
        from agentic_fx import news_cli
        news_cli.switch_source(conn, target["source_id"], target["name"], target["enabled"], now)


def _finish(conn: sqlite3.Connection, request_id: int, state: str, outcome: str,
            now: datetime) -> bool:
    with store.transaction(conn):
        return store.set_state(conn, request_id, state, now, outcome=outcome)


def _record_result(conn: sqlite3.Connection, request_id: int) -> tuple[str, str] | None:
    found = conn.execute(
        "SELECT phase FROM plugin_deploy_ops WHERE request_id=? ORDER BY op_id DESC LIMIT 1",
        (request_id,)).fetchone()
    return None if found is None else _RECORD_RESULTS.get(found["phase"],
                                                          (store.UNKNOWN, "incomplete"))


def stop_strategy(conn: sqlite3.Connection, plugins_root: Path, row: sqlite3.Row, *,
                  clock: Callable[[], datetime], decided_by: str, decided_via: str | None,
                  settings, activity, deadline: float, stop_event,
                  check: Callable[[sqlite3.Row], None],
                  on_running: Callable[[], None]) -> None:
    """停止を行い、依頼を終わりの状態にする。

    「実行中」は lock の中で、状態を変える直前に書く。それより前の失敗は例外のまま返し、
    依頼は待ちに残る (照合に外れた場合だけ無効にする)。``check`` は見せた材料との照合で、
    lock を待つ間に変わった分を見つけるため、「実行中」にする transaction の中で呼ぶ。"""
    request_id = row["id"]
    name = json.loads(row["target_json"])["name"]
    snapshot = json.loads(row["snapshot_json"])
    expect = dict(snapshot["expect"])
    expect["cascade"] = tuple(expect["cascade"])

    def decide(state: str, outcome: str | None = None) -> None:
        with store.transaction(conn):
            moved = store.set_state(conn, request_id, state, clock(), outcome=outcome,
                                    decided_by=decided_by, decided_via=decided_via)
        if not moved:
            raise NotWaiting()

    def before_apply() -> None:
        with store.transaction(conn):
            now = clock()
            current = store.get(conn, request_id)
            if current["state"] != store.WAITING:
                raise NotWaiting()
            if not store.is_due(current, now):
                # A→B→A のように live が戻っても、配備の世代は進んでいる
                if switch.deploy_generation(conn, name) != snapshot["generation"]:
                    raise deploy_ops.StateChangedError("deploy generation changed")
                check(current)
            moved = store.set_state(conn, request_id, store.RUNNING, now,
                                    decided_by=decided_by, decided_via=decided_via)
        if not moved:
            raise NotWaiting()
        on_running()

    def waiting() -> bool:
        return store.get(conn, request_id)["state"] == store.WAITING

    try:
        result = deploy_disable.disable_plugin(
            conn, plugins_root, name, revoke=False, force=False, now=clock(),
            actor=decided_by, settings=settings, activity=activity, deadline=deadline,
            stop_event=stop_event, expect=deploy_ops.Expectation(**expect),
            request_id=request_id, before_apply=before_apply)
    except deploy_ops.StateChangedError:
        decide(store.INVALIDATED, "target_changed")
        return
    except NotWaiting:
        raise
    except Exception:
        if waiting():
            raise
        _finish(conn, request_id, *(_record_result(conn, request_id) or (store.FAILED, "error")),
                clock())
        return
    state = store.DONE if result.outcome == "disabled" else store.FAILED
    if waiting():
        # 何も変えずに断られた (使っている戦略がある等)
        decide(state, result.outcome)
        return
    _finish(conn, request_id, state, result.outcome, clock())


def recover(conn: sqlite3.Connection, now: datetime,
            started_here: Collection[int] = ()) -> list[int]:
    """前の process が実行中のまま残した依頼を、配備操作の記録から決める。やり直さない。

    起動時は配備操作の回復の後に呼び、決められなかった分は定期の処理がもう一度呼ぶ。
    ``started_here`` はこの process がいま実行している番号で、触らない。1 件の失敗で残りを止めない。"""
    recovered = []
    for row in store.running(conn):
        request_id = row["id"]
        if request_id in started_here:
            continue
        try:
            state, outcome = _record_result(conn, request_id) or (store.UNKNOWN, "no_record")
            if _finish(conn, request_id, state, outcome, now):
                recovered.append(request_id)
        except Exception as exc:  # noqa: BLE001 -- 残した分は次の定期の処理で決める
            _log.warning("request recovery deferred id=%s error=%s", request_id,
                         type(exc).__name__)
    return recovered
