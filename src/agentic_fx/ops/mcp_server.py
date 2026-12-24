"""``afx mcp``: 運用 API を読むだけの stdio MCP server。

supervisor の鍵と ``ApiClient`` だけを使い、DB・設定・``plugins/`` は自分では開かない。
道具の失敗は固定の文を道具の応答にして返し、server は終わらない。stdout には
JSON-RPC の行だけを書く。
"""
from __future__ import annotations

import json
import logging
import re
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, TextIO

from agentic_fx.loops import approval_facts
from agentic_fx.plugin import loader
from agentic_fx.tools.mcp_shim import _SUPPORTED_PROTOCOL_VERSIONS, McpShimDispatcher
from agentic_fx.tools.registry import ToolDef, ToolRegistry

from . import keys, redactor
from .client import MESSAGES, ApiClient, ClientError
from .contracts import Principal

MAX_RESPONSE_BYTES = 32 * 1024
MAX_REQUEST_BYTES = 64 * 1024
# 応答の 1 行のうち、本文のほか (jsonrpc の枠と id) に見込む長さ
_ENVELOPE_BYTES = 512
_MAX_ID_CHARS = 128
_log = logging.getLogger(__name__)

UNKNOWN = "不明"
NO_WARNINGS_FIELD = "警告の欄が無い"

# 失敗の固定文: (何が起きているか, 次にすること)
_FAILURES = {
    "no_key": ("supervisor の鍵を読めません",
               "作業 root (--root) を確かめ、daemon を止めて `afx keys enroll supervisor` を"
               "実行してから起動し直すよう利用者に依頼してください"),
    "daemon_unreachable": ("afx の daemon に接続できません",
                           "daemon が動いているかの確認と起動を利用者に依頼してください"),
    "rejected_key": ("daemon が supervisor の鍵を受け付けません",
                     "鍵を登録・交換した後は daemon の再起動が要ります。利用者に依頼してください"),
    "forbidden": ("この読取の権限がありません",
                  "daemon の版と鍵の登録を利用者に確認してください"),
    "busy": ("daemon が混雑しているか停止中で、要求を受け付けません",
             "少し待ってから呼び直してください。続くなら利用者に知らせてください"),
    "old_daemon": ("daemon にこの読取の口がありません (版が古い可能性があります)",
                   "afx の更新と再起動を利用者に依頼してください"),
    "not_found": ("対象がありません", "引数の無い一覧で id を確かめてください"),
    "request_failed": ("daemon から結果を得られませんでした",
                       "少し待ってから呼び直してください。続くなら利用者に知らせてください"),
}
_CODE = re.compile(r"[a-z_]{1,40}")
# server が列挙した値を載せる欄。高エントロピーの判定だけを掛けない
_IDENTIFIER_KEYS = frozenset({"event"})
_HEX64 = re.compile(r"[0-9a-f]{64}")

# 承認の材料のうち、親の process が作る欄。ここに無い欄は untrusted_text へ分ける。
_TRUSTED_APPROVAL_KEYS = frozenset({
    "id", "kind", "status", "decided_by", "decided_at", "expires_at", "warnings",
    "gate_warnings", "gate_lines", "gate_unreadable", "similar_to", "scale_columns",
    "quality_matches", "quality_matches_omitted", "candidate_origin", "reevaluation",
    "deploy_phase", "evaluated_until", "in_sample", "holdout", "baseline",
    "baseline_hash_warning", "base_check", "display_timezone",
})
_DROPPED_APPROVAL_KEYS = frozenset({"payload_sha256", "asserted_actor"})


class _Failed(Exception):
    def __init__(self, reason: str, detail: str | None = None) -> None:
        super().__init__(reason)
        self.reason, self.detail = reason, detail


# ------------------------------------------------------------ redaction

def clean(value: object, key: str | None = None, *, trusted: bool = True) -> object:
    """文字列を伏せ字に通す。``trusted`` の欄の欄名と識別子は、高エントロピーの判定を掛けない。"""
    if isinstance(value, dict):
        redact = redactor.redact_identifier if trusted else redactor.redact_strict
        return {redact(k): clean(v, k, trusted=trusted) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v, key, trusted=trusted) for v in value]
    if not isinstance(value, str):
        return value
    if key is not None and redactor.is_credential_key(key):
        return redactor.REDACTED
    if key is not None and "hash" in key and _HEX64.fullmatch(value):
        return value[:12]
    if trusted and (key in _IDENTIFIER_KEYS
                    or key == "name" and loader.is_canonical_plugin_name(value)):
        return redactor.redact_identifier(value)
    return redactor.redact_strict(value)


def approval_view(data: dict) -> dict:
    """承認 1 件の材料を、機械の記録と agent の書いた文に分ける。"""
    out: dict = {}
    untrusted: dict = {}
    for key, value in data.items():
        if key in _DROPPED_APPROVAL_KEYS:
            continue
        if key == "parent_facts":
            # 形の検査を通る表は固定語と数値だけなので、機械の記録として扱える
            try:
                approval_facts.validate_parent_facts(value)
            except approval_facts.FactsError:
                if value is not None:
                    untrusted[key] = clean(value, key, trusted=False)
            else:
                out[key] = clean(value, key)
        elif key in _TRUSTED_APPROVAL_KEYS:
            out[key] = clean(value, key)
        else:
            untrusted[redactor.redact_strict(key)] = clean(value, key, trusted=False)
    change = data.get("change")
    if isinstance(change, dict):
        name = change.get("name")
        if isinstance(name, str) and loader.is_canonical_plugin_name(name):
            out["name"] = redactor.redact_identifier(name)
    if "warnings" not in data:
        out["warnings_field"] = NO_WARNINGS_FIELD
    if untrusted:
        out["untrusted_text"] = untrusted
    return out


# ------------------------------------------------------------ size

def _size(payload: dict) -> int:
    """応答の行に載る byte 数。本文は JSON の文字列としてもう一度 escape される。"""
    text = json.dumps(payload, ensure_ascii=False, default=str)
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8", "replace")) + _ENVELOPE_BYTES


def _container(payload: dict, path: str) -> list | None:
    node: object = payload
    for part in path.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return node if isinstance(node, list) else None


def _count(payload: dict, found: dict, totals: dict, narrow: str) -> None:
    """一覧の総数・表示数・省略の印を付ける。"""
    payload["total_items"] = totals
    payload["shown_items"] = {path: len(items) for path, items in found.items()}
    payload["truncated"] = any(
        totals[path] is None or len(items) < totals[path] for path, items in found.items())
    if payload["truncated"]:
        payload["narrow_by"] = narrow


def fit(payload: dict, lists: tuple[str, ...], narrow: str,
        totals: dict[str, object] | None = None) -> dict:
    """上限を超える応答は、一覧の末尾の項目か大きい欄を丸ごと外して、外したことを返す。

    ``totals`` を渡した一覧には、大きさに関係なく総数・表示数・省略の印を付ける。
    """
    if totals is not None:
        found = {path: items for path in totals
                 if (items := _container(payload, path)) is not None}
        if found:
            totals = {path: totals[path] for path in found}
            _count(payload, found, totals, narrow)
    if _size(payload) <= MAX_RESPONSE_BYTES:
        return payload
    payload = json.loads(json.dumps(payload, ensure_ascii=False, default=str))
    found = {path: items for path in lists
             if (items := _container(payload, path)) is not None}
    totals = payload.get("total_items") or {path: len(items) for path, items in found.items()}
    payload.update(truncated=True, narrow_by=narrow, total_items=totals)
    while _size(payload) > MAX_RESPONSE_BYTES and any(found.values()):
        max(found.values(), key=lambda items: len(json.dumps(items, ensure_ascii=False))).pop()
    payload["shown_items"] = {path: len(items) for path, items in found.items()}
    omitted: list[str] = []
    keep = {"fetched_at", "id", "kind", "status", "name", "truncated", "narrow_by",
            "total_items", "shown_items", "warnings_field", "omitted_fields"}
    while _size(payload) > MAX_RESPONSE_BYTES:
        fields = [(None, key) for key in payload
                  if key not in keep | {"warnings", "untrusted_text"}]
        fields += [("untrusted_text", key) for key in payload.get("untrusted_text", ())]
        if not fields:
            # 警告の欄だけで上限を超える
            fields = [(None, key) for key in payload if key not in keep]
        if not fields:
            break
        parent, key = max(fields, key=lambda f: len(json.dumps(
            (payload[f[0]] if f[0] else payload)[f[1]], ensure_ascii=False)))
        del (payload[parent] if parent else payload)[key]
        omitted.append(f"{parent}.{key}" if parent else key)
        payload["omitted_fields"] = omitted
    return payload


# ------------------------------------------------------------ API

class Reader:
    """supervisor の鍵で運用 API を読む。失敗は固定の理由語にする。"""

    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    def get(self, path: str, params: dict | None = None) -> dict:
        try:
            keys.read_token(keys.key_dir(self._root), Principal.SUPERVISOR)
        except (keys.KeySetError, OSError, ValueError):
            raise _Failed("no_key") from None
        try:
            reply = ApiClient(self._root, Principal.SUPERVISOR).request(
                "GET", path, params=params)
        except ClientError as err:
            # client の文面は socket や鍵の場所を含むので、理由語に置き換える
            for key, reason in (("unauthenticated", "rejected_key"), ("forbidden", "forbidden"),
                                ("unavailable", "busy")):
                if err.message == MESSAGES[key]:
                    raise _Failed(reason) from None
            raise _Failed("daemon_unreachable") from None
        if reply.data is None:
            code = reply.code if _CODE.fullmatch(reply.code or "") else None
            if code == "not_found":
                raise _Failed("not_found")
            raise _Failed("request_failed", code)
        return reply.data


def _failure(exc: _Failed) -> dict:
    happened, next_step = _FAILURES[exc.reason]
    out = {"value": UNKNOWN, "reason": exc.reason, "message": happened, "next": next_step,
           "fetched_at": _now()}
    if exc.detail is not None:
        out["code"] = exc.detail
    return out


def _supervise(reader: Reader, path: str, params: dict | None = None) -> dict:
    try:
        return reader.get(path, params)
    except _Failed as exc:
        # 対象の id を持たない口の 404 は、daemon にその口が無いということ
        raise _Failed("old_daemon") if exc.reason == "not_found" else exc


# ------------------------------------------------------------ tools

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_registry(reader: Reader) -> ToolRegistry:
    def health(hours: int = 24) -> dict:
        data = clean(_supervise(reader, "/v1/supervise/health", {"hours": hours}))
        return fit(data, ("anomalies.items", "current_faults"),
                   "afx_health の hours を小さくしてください")

    def positions(pair: str | None = None) -> dict:
        data = clean(_supervise(reader, "/v1/supervise/positions",
                                None if pair is None else {"pair": pair}))
        return fit(data, ("positions",), "afx_positions の pair を指定してください",
                   {"positions": data.get("total")})

    def strategies(name: str | None = None) -> dict:
        data = clean(_supervise(reader, "/v1/supervise/strategies",
                                None if name is None else {"name": name}))
        return fit(data, ("strategies",), "afx_strategies の name を指定してください",
                   {"strategies": data.get("total")})

    def approvals(id: int | None = None) -> dict:  # noqa: A002 - 道具の引数名
        if id is None:
            fetched_at = _now()
            data = clean(reader.get("/v1/approvals", {"limit": 200}))
            return fit({"fetched_at": fetched_at, **data}, ("approvals", "open_journals"),
                       "afx_approvals に id を指定してください",
                       {"approvals": data.get("total")})
        fetched_at = _now()
        view = approval_view(reader.get(f"/v1/approvals/{id}"))
        return fit({"fetched_at": fetched_at, **view}, (),
                   f"全文は利用者の端末の `afx ctl approval show {id}` で確認してください")

    def guarded(func):
        def call(**arguments):
            try:
                return func(**arguments)
            except _Failed as exc:
                return _failure(exc)
            except Exception:  # noqa: BLE001 - 例外の文面 (path を含み得る) は返さない
                _log.warning("mcp tool failed", exc_info=True)
                return _failure(_Failed("request_failed"))
        return call

    def schema(**properties) -> dict:
        return {"type": "object", "properties": properties, "additionalProperties": False}

    registry = ToolRegistry()
    registry.register_all([
        ToolDef("afx_health", "afx の稼働・データ・口座記録・直近の取引判断・今の障害・時間内の異常の集計",
                schema(hours={"type": "integer", "minimum": 1, "maximum": 168}), guarded(health)),
        ToolDef("afx_positions", "建玉と待機中の注文ごとの SL/TP と保護の進み具合",
                schema(pair={"type": "string", "maxLength": 16}), guarded(positions)),
        ToolDef("afx_strategies", "配備中の戦略ごとの前方成績・週次評価・直近の再評価",
                schema(name={"type": "string", "maxLength": 64}), guarded(strategies)),
        ToolDef("afx_approvals",
                "引数なしは承認待ちの一覧、id を指定すると 1 件の材料 (読むだけ。決定はできない)",
                schema(id={"type": "integer", "minimum": 1, "maximum": 2 ** 63 - 1}),
                guarded(approvals)),
    ])
    return registry


# ------------------------------------------------------------ JSON-RPC

def _error(rpc_id: object, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}


def handle(line: bytes, dispatcher: McpShimDispatcher) -> dict | None:
    """要求 1 行の応答。通知と、こちらへの応答には None。"""
    try:
        request = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return _error(None, -32700, "parse error")
    if not isinstance(request, dict):
        return _error(None, -32600, "invalid request")
    rpc_id = request.get("id")
    method = request.get("method")
    if method is None and ("result" in request or "error" in request):
        return None
    if request.get("jsonrpc") != "2.0":
        return _error(None, -32600, "invalid request")
    if isinstance(rpc_id, bool) or not isinstance(rpc_id, (str, int, type(None))) or (
            len(str(rpc_id)) > _MAX_ID_CHARS):
        return _error(None, -32600, "invalid request")
    if not isinstance(method, str):
        return _error(rpc_id, -32600, "invalid request")
    if "id" not in request:
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rpc_id, "result": {}}
    params = request.get("params")
    if params is not None and not isinstance(params, dict):
        return _error(rpc_id, -32602, "invalid params")
    if method == "initialize":
        requested = (params or {}).get("protocolVersion")
        if isinstance(requested, str) and requested not in _SUPPORTED_PROTOCOL_VERSIONS:
            # 知らない版には、こちらが対応する最新の版を返して相手に選ばせる
            request = {**request, "params": {**params,
                                             "protocolVersion": _SUPPORTED_PROTOCOL_VERSIONS[-1]}}
    answers: list[dict] = []
    try:
        dispatcher.respond(request, answers.append)
    except Exception:  # noqa: BLE001 - 1 件の失敗で server を落とさない
        _log.warning("mcp request failed", exc_info=True)
        return _error(rpc_id, -32603, "internal error")
    return answers[0]


def serve(root: Path, stdin: BinaryIO, stdout: TextIO) -> None:
    registry = build_registry(Reader(root))
    dispatcher = McpShimDispatcher(registry=registry, allowed=registry.names())
    while True:
        line = stdin.readline(MAX_REQUEST_BYTES + 1)
        if not line:
            return
        if len(line) > MAX_REQUEST_BYTES and not line.endswith(b"\n"):
            while line and not line.endswith(b"\n"):
                line = stdin.readline(MAX_REQUEST_BYTES)
            response: dict | None = _error(None, -32600, "request too large")
        elif not line.strip():
            continue
        else:
            response = handle(line, dispatcher)
        if response is None:
            continue
        text = json.dumps(response, ensure_ascii=False)
        if len(text.encode("utf-8", "replace")) > MAX_RESPONSE_BYTES:
            text = json.dumps(_error(response.get("id"), -32603, "response too large"))
        # 孤立した surrogate は書けないので置き換える
        stdout.write(text.encode("utf-8", "replace").decode("utf-8") + "\n")
        stdout.flush()


def main(root: Path) -> int:
    out = sys.stdout
    # 道具の実行中の print が JSON-RPC に混ざらないようにする
    sys.stdout = sys.stderr

    def stop(_signum, _frame):
        raise SystemExit(0)

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        serve(root, sys.stdin.buffer, out)
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    finally:
        signal.signal(signal.SIGTERM, previous)
        sys.stdout = out
    return 0
