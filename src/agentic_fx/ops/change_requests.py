"""利用者の確認を待つ依頼の中身: 受ける形、対象の今の状態、確認の材料、実行、起動時の回復。

対象・前後・影響・警告はここで自分で読んで作る。依頼の本文から受け取る文 (方針の本文と
理由) は 1 行にして制御文字を除き、材料では `written` と `reason_text` にだけ置く。
呼び出し元が transaction と event を持つ。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
from collections.abc import Callable, Collection
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from agentic_fx.core.contracts import NON_TERMINAL_STATUSES, EntryType
from agentic_fx.datafeed import news_url
from agentic_fx.plugin import deploy_disable, deploy_ops, loader, switch
from agentic_fx.policy_projection import POLICY_TEXT_LIMIT, insert_policy, policies_not_delivered
from agentic_fx.store import news_sources, order_sources
from agentic_fx.store import plugin_deploy_ops as deploy_store
from agentic_fx.store import supervise_requests as store

from . import redactor, settings_requests
from .contracts import ErrorCode, OpsError, Principal
from .events import request_state_announced
from .redactor import has_secret

_log = logging.getLogger(__name__)

REASON_TEXT_LIMIT = 1000
_POSITION_STATUSES = ("open", "protection_pending", "closing", "close_unknown")
_FIELDS = {
    store.KIND_STRATEGY_STOP: frozenset({"kind", "name", "reason"}),
    store.KIND_POLICY_ADD: frozenset({"kind", "text", "reason"}),
    store.KIND_POLICY_REPLACE: frozenset({"kind", "policy_id", "text", "reason"}),
    store.KIND_POLICY_REMOVE: frozenset({"kind", "policy_id", "reason"}),
    store.KIND_NEWS_SOURCE_SET: frozenset({"kind", "source_id", "enabled", "reason"}),
    store.KIND_NEWS_SOURCE_ADD: frozenset({"kind", "name", "url", "fetcher", "reason"}),
    store.KIND_SETTINGS_APPLY: frozenset({"kind", "changes", "reason"}),
}
_CHANGES_LIMIT = 32
_CHANGE_VALUE_CHARS = 200
NEWS_FETCHERS = ("feed", "web")
# 追加するニュース源の URL・見出しと、設定の値を含む材料をそのまま返す相手。ほかの鍵
# (bot・web) には返さず、承認も選ばせない
FULL_VIEW = frozenset({Principal.SUPERVISOR, Principal.APPROVER, Principal.OPERATOR})
FULL_VIEW_KINDS = frozenset({store.KIND_NEWS_SOURCE_ADD, store.KIND_SETTINGS_APPLY})
HEADLINE_LIMIT = 3
_HEADLINE_CHARS = 80
UNSHOWABLE_HEADLINE = "表示できない見出し"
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
    fetcher: str | None = None
    # 正規化した URL。repr に出さない
    url: str | None = field(default=None, repr=False)
    # 設定の変更 (項目と値)。None は今の file をそのまま反映。値は repr に出さない
    changes: dict | None = field(default=None, repr=False)
    # 形は正しいが受けない理由 (固定の語)
    refusal: str | None = None

    @property
    def target_key(self) -> str:
        if self.kind == store.KIND_STRATEGY_STOP:
            return f"strategy_stop:{self.name}"
        if self.kind == store.KIND_POLICY_ADD:
            return f"policy_add:{sha(self.text)}"
        # 配備前から待つ削除とも同じ番号を共有する。
        if self.kind in (store.KIND_POLICY_REMOVE, store.KIND_POLICY_REPLACE):
            return f"policy_remove:{self.policy_id}"
        if self.kind == store.KIND_NEWS_SOURCE_ADD:
            return f"news_source_add:{sha(self.url)}"
        if self.kind == store.KIND_SETTINGS_APPLY:
            return store.KIND_SETTINGS_APPLY
        if self.kind == store.KIND_NEWS_SOURCE_SET:
            return f"news_source_set:{self.source_id}"
        raise ValueError("unknown request kind")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def one_line(text: str) -> str:
    """改行で見出しや警告に似せられないように 1 行にする。"""
    return " ".join(redactor.strip_controls(text).split())


def body_has_secret(text: str) -> bool:
    """端末で書かれた方針は検査を通っていないので、出す前と写す前に見る。"""
    return has_secret(text) or redactor.has_shown_secret(one_line(text))


def written_text(value: object, limit: int, has_secret: Callable[[str], bool]) -> str:
    """保存してよい形の 1 行の文。空・長すぎ・秘密の形は、値を含めず invalid_argument。"""
    if not isinstance(value, str) or len(value) > limit:
        raise OpsError(ErrorCode.INVALID_ARGUMENT)
    text = one_line(value)
    if not text or has_secret(value) or has_secret(text) or redactor.has_shown_secret(text):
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
    elif kind == store.KIND_POLICY_REPLACE:
        fields["text"] = written_text(body["text"], POLICY_TEXT_LIMIT, has_secret)
        fields["policy_id"] = positive_id(body["policy_id"])
    elif kind == store.KIND_POLICY_REMOVE:
        fields["policy_id"] = positive_id(body["policy_id"])
    elif kind == store.KIND_NEWS_SOURCE_ADD:
        fields.update(_news_fields(body))
    elif kind == store.KIND_SETTINGS_APPLY:
        fields["changes"] = _settings_changes(body["changes"])
    elif kind == store.KIND_NEWS_SOURCE_SET:
        fields["source_id"] = positive_id(body["source_id"])
        if type(body["enabled"]) is not bool:
            raise invalid
        fields["enabled"] = body["enabled"]
    else:
        raise ValueError("unknown request kind")
    return NewRequest(**fields)


def _settings_changes(value: object) -> dict | None:
    """項目名と 1 つの値の組。どの項目を変えてよいかは後で決める。"""
    if value is None:
        return None
    if not isinstance(value, dict) or not 1 <= len(value) <= _CHANGES_LIMIT:
        raise OpsError(ErrorCode.INVALID_ARGUMENT)
    for path, item in value.items():
        if (not isinstance(path, str) or not 0 < len(path) <= _CHANGE_VALUE_CHARS
                or type(item) not in (str, int, float, bool)
                or (isinstance(item, str) and len(item) > _CHANGE_VALUE_CHARS)
                or (isinstance(item, float) and not math.isfinite(item))):
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
    return dict(value)


def _news_fields(body: dict) -> dict:
    """名前・取得方式・URL。鍵らしい部分のある URL は持たずに ``secret_url`` にする。
    どの失敗にも入力を含めない。"""
    name, url, fetcher = body["name"], body["url"], body["fetcher"]
    invalid = OpsError(ErrorCode.INVALID_ARGUMENT)
    if fetcher not in NEWS_FETCHERS or not isinstance(url, str) \
            or len(url) > news_url.MAX_URL_CHARS:
        raise invalid
    try:
        news_url.validate_name(name)
        parts = urlsplit(url)
        secret = parts.username is not None or parts.password is not None or "#" in url
        normalized = None if secret else news_url.normalize_url(url)
    except ValueError:
        raise invalid from None
    if redactor.redact_identifier(name) != name:
        raise invalid
    fields = {"name": name, "fetcher": fetcher}
    if secret or news_url.looks_secret(url):
        return {**fields, "refusal": "secret_url"}
    return {**fields, "url": normalized}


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


def _projected_missing(conn, text: str, policy_id: int | None = None) -> list[int]:
    rows = [(int(row[0]), row[1]) for row in conn.execute(
        "SELECT id, directive FROM ops_policies ORDER BY id")]
    if policy_id is None:
        sequence = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='ops_policies'").fetchone()
        policy_id = max(max((row[0] for row in rows), default=0),
                        sequence[0] if sequence else 0) + 1
        rows.append((policy_id, text))
    else:
        rows = [(identifier, text if identifier == policy_id else old)
                for identifier, old in rows]
    return policies_not_delivered(rows)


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
    elif request.kind == store.KIND_POLICY_REPLACE:
        text = _policy(conn, request.policy_id)
        if text is None:
            return "target_not_found", None
        if body_has_secret(text):
            return "secret_text", None
        if one_line(text) == request.text:
            return "no_change", None
        if any(one_line(row[1]) == request.text for row in conn.execute(
                "SELECT id, directive FROM ops_policies WHERE id != ?", (request.policy_id,))):
            return "duplicate_text", None
        if request.policy_id in _projected_missing(conn, request.text, request.policy_id):
            return "not_delivered", None
        body, target = request.text, {"policy_id": request.policy_id}
        snapshot = {"text": text, "text_sha256": sha(text)}
    elif request.kind == store.KIND_POLICY_REMOVE:
        text = _policy(conn, request.policy_id)
        if text is None:
            return "target_not_found", None
        if body_has_secret(text):
            return "secret_text", None
        body, target = text, {"policy_id": request.policy_id}
        snapshot = {"text_sha256": sha(text)}
    elif request.kind == store.KIND_NEWS_SOURCE_SET:
        snapshot = _source(conn, request.source_id)
        if snapshot is None:
            return "target_not_found", None
        if snapshot["enabled"] == request.enabled:
            return "no_change", None
        target = {"source_id": request.source_id, "name": snapshot["name"],
                  "enabled": request.enabled}
    else:
        raise ValueError("unknown request kind")
    if store.waiting_count(conn) >= store.WAITING_LIMIT:
        return "too_many_waiting", None
    return None, store.create(
        conn, kind=request.kind, target_key=request.target_key, target=target,
        snapshot=snapshot, body=body, reason_text=request.reason, now=now, **columns)


def news_refusal(conn: sqlite3.Connection,
                 request: NewRequest) -> tuple[str | None, int | None]:
    """追加する源を作れない理由と、同じ URL の待ちの番号。受付と作成の両方で見る。"""
    existing = store.waiting_for(conn, request.target_key)
    if existing is not None:
        return "already_waiting", existing["id"]
    if news_sources.find_duplicate(conn, request.name, request.url) is not None:
        return "already_exists", None
    if store.waiting_count(conn) >= store.WAITING_LIMIT:
        return "too_many_waiting", None
    return None, None


def headline(text: str) -> str:
    """外部の見出しを 1 行にする。鍵や URL に見えるものは中身を残さない。"""
    line = one_line(text)
    if has_secret(text) or has_secret(line):
        return UNSHOWABLE_HEADLINE
    return line[:_HEADLINE_CHARS]


def create_news_request(conn: sqlite3.Connection, request: NewRequest, found,
                        now: datetime) -> int:
    """取得の確認の結果から依頼を作る。transaction の中で呼ぶ。"""
    target = {"name": request.name, "fetcher": request.fetcher,
              # 取得の側と同じ ASCII の形 (似た字の host 名も見分けられる)
              "host": httpx.URL(request.url).raw_host.decode("ascii"),
              "final_host": one_line(found.final_host)}
    lines = [headline(text) for text in found.headlines[:HEADLINE_LIMIT]]
    snapshot = {
        "checked": {"at": now.isoformat(), "articles": found.articles,
                    "with_body": found.with_body, "latest": found.latest},
        "headlines": [line for line in lines if line]}
    return store.create(
        conn, kind=request.kind, target_key=request.target_key, target=target,
        snapshot=snapshot, body=request.url, reason_text=request.reason, now=now,
        name=request.name)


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
    target = json.loads(row["target_json"])
    if row["kind"] == store.KIND_NEWS_SOURCE_ADD:
        # 宛先は host までも一覧や応答の控えに広げない (確認の材料にだけ出す)
        target = {key: target[key] for key in ("name", "fetcher")}
    shown = {**{key: row[key] for key in keys}, "target": target}
    if row["kind"] == store.KIND_SETTINGS_APPLY:
        shown["stage"] = row["stage"]
        shown["detail"] = json.loads(row["detail_json"] or "{}")
    return shown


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


def materials(conn: sqlite3.Connection, plugins_root: Path | None, row: sqlite3.Row, *,
              now: datetime | None = None,
              improve: tuple[bool, bool] | None = None) -> dict:
    """``now`` と ``improve`` (走行中か, 続くか) は、設定の反映の材料だけが使う。"""
    target = json.loads(row["target_json"])
    before: dict = {}
    after: dict = {}
    effects: list[str] = []
    warnings: list[str] = []
    written = [{"label": "reason", "text": row["reason_text"]}]
    unreadable: list[str] = []
    extra: dict = {}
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
    elif kind == store.KIND_SETTINGS_APPLY:
        parts = settings_requests.material_parts(conn, row, now=now, improve=improve)
        effects, warnings, unreadable = (
            parts["effects"], parts["warnings"], parts["unreadable"])
        extra = parts["extra"]
    elif kind == store.KIND_NEWS_SOURCE_ADD:
        snapshot = json.loads(row["snapshot_json"])
        before, after = {"exists": False}, {"enabled": True}
        effects = ["starts_news_collection"]
        extra["checked"] = snapshot["checked"]
        if row["body"]:
            written.append({"label": "url", "text": row["body"]})
        else:
            unreadable.append("url")
        written += [{"label": f"headline_{number}", "text": text}
                    for number, text in enumerate(snapshot["headlines"], 1)]
    elif kind == store.KIND_POLICY_REPLACE:
        old = json.loads(row["snapshot_json"])["text"]
        before, after = {"chars": len(one_line(old))}, {"chars": len(row["body"])}
        effects = ["changes_policy_of_every_mission"]
        for label, text in (("policy_before", old), ("policy_text", row["body"])):
            if body_has_secret(text):
                unreadable.append(label)
            else:
                written.append({"label": label, "text": one_line(text)})
        missing = _projected_missing(conn, row["body"], target["policy_id"])
        if missing:
            extra["policies_not_delivered"] = missing
            warnings.append(f"policies_not_delivered={len(missing)}")
    elif kind in (store.KIND_POLICY_ADD, store.KIND_POLICY_REMOVE):
        count = conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0]
        step = 1 if kind == store.KIND_POLICY_ADD else -1
        before, after = {"policies": count}, {"policies": count + step}
        effects = ["changes_policy_of_every_mission"]
        if body_has_secret(row["body"]):
            unreadable.append("policy_text")
        else:
            written.append({"label": "policy_text", "text": one_line(row["body"])})
        if kind == store.KIND_POLICY_ADD:
            missing = _projected_missing(conn, row["body"])
            if missing:
                extra["policies_not_delivered"] = missing
                warnings.append(f"policies_not_delivered={len(missing)}")
    else:
        raise ValueError("unknown request kind")
    view = {"target": target, "before": before, "after": after, "effects": effects,
            "warnings": warnings, "written": written, "unreadable": unreadable, **extra}
    digest = sha(json.dumps({"id": row["id"], "kind": kind, **view},
                            ensure_ascii=False, sort_keys=True))
    choices = []
    if row["state"] == store.WAITING:
        choices = ["reject"] if unreadable else ["approve", "reject"]
    return {"digest": digest, **view, "choices": choices}


def shown_to(principal, row: sqlite3.Row, view: dict) -> dict:
    """読む鍵に返してよい形にする。``digest`` は全部の材料のまま変えない。"""
    if row["kind"] not in FULL_VIEW_KINDS or principal in FULL_VIEW:
        return view
    view = {key: value for key, value in view.items() if key not in ("changes", "models")}
    # 予定の時刻は設定の値から決まる
    effects = [word for word in view["effects"] if not word.startswith("next_improve_at=")]
    return {**view, "effects": effects, "written": [w for w in view["written"] if w["label"] == "reason"],
            "unreadable": [*view["unreadable"], "omitted_for_channel"],
            "choices": ["reject"] if view["choices"] else []}


# ------------------------------------------------------------------ 実行

def target_matches(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """方針とニュース源の対象が作成の時点のままか。適用と同じ transaction の中で呼ぶ。"""
    snapshot = json.loads(row["snapshot_json"])
    target = json.loads(row["target_json"])
    if row["kind"] == store.KIND_POLICY_ADD:
        return not _has_directive(conn, row["body"])
    if row["kind"] == store.KIND_POLICY_REPLACE:
        identifier = target["policy_id"]
        text = _policy(conn, identifier)
        return (text is not None and sha(text) == snapshot["text_sha256"]
                and not any(one_line(item[0]) == row["body"] for item in conn.execute(
                    "SELECT directive FROM ops_policies WHERE id != ?", (identifier,)))
                and identifier not in _projected_missing(conn, row["body"], identifier))
    if row["kind"] == store.KIND_POLICY_REMOVE:
        text = _policy(conn, target["policy_id"])
        return text is not None and sha(text) == snapshot["text_sha256"]
    if row["kind"] == store.KIND_NEWS_SOURCE_ADD:
        return news_sources.find_duplicate(conn, target["name"], row["body"]) is None
    if row["kind"] == store.KIND_NEWS_SOURCE_SET:
        return _source(conn, target["source_id"]) == snapshot
    raise ValueError("unknown request kind")


def apply_change(conn: sqlite3.Connection, row: sqlite3.Row, now: datetime) -> None:
    """方針とニュース源の変更を書く。commit は呼び出し元が状態と一緒に行う。"""
    target = json.loads(row["target_json"])
    if row["kind"] == store.KIND_POLICY_ADD:
        insert_policy(conn, row["body"], request_id=f"supervise:{row['id']}", now=now,
                      commit=False)
    elif row["kind"] == store.KIND_POLICY_REPLACE:
        cursor = conn.execute("UPDATE ops_policies SET directive=? WHERE id=?",
                              (row["body"], target["policy_id"]))
        if cursor.rowcount != 1:
            raise RuntimeError("policy update failed")
    elif row["kind"] == store.KIND_POLICY_REMOVE:
        conn.execute("DELETE FROM ops_policies WHERE id=?", (target["policy_id"],))
    elif row["kind"] == store.KIND_NEWS_SOURCE_ADD:
        # 取得の library を読み込むので、使うときだけ import する
        from agentic_fx import news_cli
        from agentic_fx.datafeed import guarded_fetch
        news_cli.add_requested_source(conn, target["name"], target["fetcher"], row["body"],
                                      guarded_fetch.ADDED_BY_REQUEST, now)
    elif row["kind"] == store.KIND_NEWS_SOURCE_SET:
        # 取得の library を読み込むので、使うときだけ import する
        from agentic_fx import news_cli
        news_cli.switch_source(conn, target["source_id"], target["name"], target["enabled"], now)
    else:
        raise ValueError("unknown request kind")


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
        # 設定の反映は、起動の時に読んだ設定から決める
        if request_id in started_here or row["kind"] == store.KIND_SETTINGS_APPLY:
            continue
        try:
            state, outcome = _record_result(conn, request_id) or (store.UNKNOWN, "no_record")
            if _finish(conn, request_id, state, outcome, now):
                recovered.append(request_id)
        except Exception as exc:  # noqa: BLE001 -- 残した分は次の定期の処理で決める
            _log.warning("request recovery deferred id=%s error=%s", request_id,
                         type(exc).__name__)
    return recovered
