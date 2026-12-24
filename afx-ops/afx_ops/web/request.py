"""有界 HTTP 入力を DTO 表示へ写す transport 非依存 adapter。

既定は読取り専用。書込みが有効なとき (`write_context` を渡されたとき) だけ、承認・却下・改善の
開始の 2 段の POST を受ける。
"""
from __future__ import annotations

import functools
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import parse_qsl

from afx_ops.api_client import ApiError, with_detail
from afx_ops.warning_text import unreadable as warnings_unreadable
from afx_ops.web import (auth, improve_pages, perf_pages, plugin_pages, render, tabs, write,
                         write_pages)
from afx_ops.web.headers import response_headers
from afx_ops.web.routes import RouteMatch, resolve_route

MAX_REQUEST_LINE = 2048
MAX_HEADER_BYTES = 8192
MAX_BODY_BYTES = 65536
_METHOD = re.compile(r"[A-Z]+\Z")
_TARGET = re.compile(r"/[!-~]*\Z")
_INTEGER = re.compile(r"[1-9][0-9]{0,2}\Z")
_NOT_FOUND_METHODS = frozenset({"plugin", "improve_detail"})
_ACTIVITY_CATEGORIES = frozenset(tabs.ACTIVITY_CATEGORIES)


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    query: dict[str, str]
    headers: tuple[tuple[str, str], ...] = ()
    body: bytes = b""


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]
    body: bytes


class _Reject(Exception):
    def __init__(self, status: int) -> None:
        self.status = status


# renderer が reply の形の不一致で落ちたときの例外型


class _Upstream(Exception):
    """daemon との通信の失敗 (transport 例外・timeout)。502 にする。"""


@dataclass(frozen=True)
class HostPolicy:
    """`Host` header の許可。全 bind で、設定の address と port に完全一致するものだけを通す。

    loopback の bind は設定 IPv4 の他に ASCII case-insensitive の `localhost` も通す。
    port は `:<設定 port>` を要求し、設定 port が 80 のときだけ省略を許す。
    """

    bind: str
    port: int
    loopback: bool

    def allows(self, values: list[str]) -> bool:
        if len(values) != 1:
            return False
        host, sep, port = values[0].partition(":")
        if sep:
            if port != str(self.port):
                return False
        elif self.port != 80:
            return False
        if host == self.bind:
            return True
        return self.loopback and host.isascii() and host.lower() == "localhost"


def _parse_target(target: str) -> tuple[str, dict[str, str]]:
    if not _TARGET.fullmatch(target) or "#" in target or "%" in target:
        raise _Reject(400)
    path, mark, raw_query = target.partition("?")
    if not path or "//" in path or "/../" in path or path.endswith("/..") or "/./" in path:
        raise _Reject(400)
    try:
        pairs = parse_qsl(raw_query, keep_blank_values=True, strict_parsing=bool(mark),
                          encoding="ascii", errors="strict") if mark else []
    except ValueError:
        raise _Reject(400) from None
    query: dict[str, str] = {}
    for key, value in pairs:
        if not key or key in query or not key.isascii() or not value.isascii():
            raise _Reject(400)
        query[key] = value
    return path, query


def parse_request_line(line: bytes) -> tuple[str, str, dict[str, str]]:
    """ASCII の origin-form HTTP/1.1 request line を、path と query に分ける。

    transport 側が request line を個別に検査する際にも同じ規則を使えるよう、公開する。
    """
    if not isinstance(line, bytes) or len(line) > MAX_REQUEST_LINE:
        raise ValueError("request line")
    try:
        decoded = line.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("request line") from exc
    parts = decoded.split(" ")
    if len(parts) != 3 or not _METHOD.fullmatch(parts[0]) or parts[2] != "HTTP/1.1":
        raise ValueError("request line")
    try:
        path, query = _parse_target(parts[1])
    except _Reject as exc:
        raise ValueError("request line") from exc
    return parts[0], path, query


def parse_http_request(raw: bytes) -> Request:
    """request line / header / body の大きさと HTTP/1.1 の最小形を先に確かめる。"""
    if not isinstance(raw, bytes):
        raise _Reject(400)
    end = raw.find(b"\r\n\r\n")
    if end < 0:
        raise _Reject(413 if len(raw) > MAX_HEADER_BYTES else 400)
    head, body = raw[:end], raw[end + 4:]
    line_end = head.find(b"\r\n")
    request_line = head if line_end < 0 else head[:line_end]
    if len(request_line) > MAX_REQUEST_LINE or len(head) + 4 > MAX_HEADER_BYTES:
        raise _Reject(413)
    try:
        method, path, query = parse_request_line(request_line)
    except ValueError:
        raise _Reject(400)
    headers: list[tuple[str, str]] = []
    content_length = 0
    saw_length = False
    saw_host = False
    for raw_line in head.split(b"\r\n")[1:]:
        try:
            header = raw_line.decode("ascii")
        except UnicodeDecodeError:
            raise _Reject(400) from None
        name, sep, value = header.partition(":")
        if not sep or not name or not name.isascii() or name != name.strip() or "\r" in value:
            raise _Reject(400)
        lowered = name.lower()
        if lowered == "content-length":
            if saw_length or not value.strip().isdigit():
                raise _Reject(400)
            saw_length = True
            content_length = int(value.strip())
        elif lowered == "transfer-encoding":
            raise _Reject(400)
        elif lowered == "host":
            saw_host = True
        headers.append((name, value.strip(" \t")))
    if content_length > MAX_BODY_BYTES or len(body) > MAX_BODY_BYTES:
        raise _Reject(413)
    if not saw_host:
        raise _Reject(400)
    if content_length != len(body):
        raise _Reject(400)
    return Request(method, path, query, tuple(headers), body)


def _positive(query: dict[str, str], name: str, *, maximum: int, default: int) -> int:
    if set(query) - {name}:
        raise _Reject(400)
    value = query.get(name)
    if value is None:
        return default
    if _INTEGER.fullmatch(value) is None:
        raise _Reject(400)
    number = int(value)
    if number > maximum:
        raise _Reject(400)
    return number


def _change_of(client, approval_id: int, detail) -> dict | None:
    """承認 #N に足す変更内容。取れなくても (古い daemon、通信失敗) 本体のページは出す。"""
    if getattr(detail, "status", None) != 200 or type(getattr(detail, "data", None)) is not dict:
        return None
    fetch = getattr(client, "approval_change", None)
    if fetch is None:
        return None
    try:
        reply = fetch(approval_id)
    except Exception:  # noqa: BLE001 — 変更内容が取れないだけでページ全体を失敗させない
        return None
    if getattr(reply, "status", None) != 200 or type(getattr(reply, "data", None)) is not dict:
        return None
    return reply.data


def _list_of(value: object, element: type) -> bool:
    return type(value) is list and all(type(item) is element for item in value)


def _check_reply_shape(route: str, data: dict) -> None:
    """renderer を呼ぶ前に、reply が route ごとの期待の形かを見る。外れていれば `_Upstream` (502)。

    ここを通った reply で renderer が投げた例外は、adapter 自身の欠陥として 500 になる。
    """
    if route == "status":
        valid = type(data.get("jobs", [])) is list
    elif route == "approvals":
        valid = (_list_of(data.get("approvals"), dict)
                 and ("open_journals" not in data or _list_of(data["open_journals"], dict)))
    elif route == "approval":
        valid = type(data.get("id")) is int and type(data.get("change", {})) in (dict, type(None))
    elif route == "log":
        valid = type(data.get("lines", [])) is list and type(data.get("log", [])) is list
    elif route == "activity":
        valid = type(data.get("lines", [])) is list
    elif route == "plugins":
        valid = (_list_of(data.get("plugins"), dict) and type(data.get("sources", {})) is dict
                 and (not data.get("invalid_pending") or type(data["invalid_pending"]) is list))
    elif route == "plugin":
        valid = type(data.get("plugin")) is dict and type(data["plugin"].get("name")) is str
    elif route == "improve_list":
        valid = _list_of(data.get("runs"), dict) and type(data.get("has_more")) is bool
    elif route == "improve_detail":
        valid = type(data.get("id")) is int
    elif route == "performance":
        valid = (all(_list_of(data.get(key), dict) for key in
                     ("points", "hwm_steps", "marks", "strategies"))
                 and type(data.get("stats")) is dict)
    else:
        valid = False
    if not valid:
        raise _Upstream


def _call(report, function, *args, **kwargs):
    """daemon への呼出し。transport 例外・timeout は `_Upstream` (502) にする。"""
    try:
        return function(*args, **kwargs)
    except ApiError as error:
        report(with_detail(f"reason={_fixed_word(error.reason, 'other')}", error.detail))
        raise _Upstream from None
    except Exception as error:  # noqa: BLE001 — 原因の文は外へ出さない
        report(f"error={type(error).__name__}")
        raise _Upstream from None


_FIXED_WORD = re.compile(r"[a-z_]{1,40}")


def _fixed_word(value: object, fallback: str | None) -> str | None:
    if type(value) is str and _FIXED_WORD.fullmatch(value):
        return value
    return fallback


class _Reporter:
    """502 にした理由を、固定語と整数だけで stderr に残す (例外文・要求由来の値は出さない)。

    `enabled` は出力の直前に評価する。None なら常に出す。
    """

    def __init__(self, route: str, enabled: Callable[[], bool] | None) -> None:
        self._route = _fixed_word(route, "other")
        self._enabled = enabled

    def __call__(self, detail: str) -> None:
        if self._enabled is not None and not self._enabled():
            return
        print(f"afx-ops: web_upstream {detail} route={self._route}", file=sys.stderr, flush=True)


def _report_bad_reply(reply: object, report: _Reporter) -> None:
    status = getattr(reply, "status", None)
    detail = f"status={status}" if type(status) is int else "status=none"
    code = _fixed_word(getattr(reply, "code", None), None)
    if code is not None:
        detail += f" code={code}"
    report(detail)


def _invoke(match: RouteMatch, query: dict[str, str], client, report: _Reporter,
            writable: bool = False):
    method = match.route.client_method
    if method == "status":
        if set(query) - {"tab"}:
            raise _Reject(400)
        tab = query.get("tab", tabs.default_tab("/"))
        if tab not in tabs.tab_names("/"):
            raise _Reject(400)
        return _call(report, client.status), functools.partial(render.render_status, tab=tab)
    if method == "approvals":
        limit = _positive(query, "limit", maximum=200, default=20)
        return _call(report, client.approvals, limit=limit), render.render_approvals
    if method == "approval":
        if set(query) - {"tab"}:
            raise _Reject(400)
        tab = query.get("tab", tabs.default_tab(tabs.APPROVAL_DETAIL))
        if tab not in tabs.tab_names(tabs.APPROVAL_DETAIL):
            raise _Reject(400)
        reply = _call(report, client.approval, match.values["id"])
        change_data = _change_of(client, match.values["id"], reply)
        return reply, functools.partial(render.render_approval_view, change_data=change_data,
                                        tab=tab, approval_id=match.values["id"])
    if method == "log":
        n = _positive(query, "n", maximum=500, default=100)
        return _call(report, client.log, n=n), render.render_log
    if method == "activity":
        if set(query) - {"n", "category"}:
            raise _Reject(400)
        n = _positive({key: value for key, value in query.items() if key == "n"}, "n", maximum=500, default=100)
        category = query.get("category")
        if category is not None and category not in _ACTIVITY_CATEGORIES:
            raise _Reject(400)
        return (_call(report, client.activity, n=n, category=category),
                functools.partial(render.render_activity, category=category,
                                  n=n if "n" in query else None))
    if method == "plugins":
        if set(query) - {"tab", "sort", "dir", "unused"}:
            raise _Reject(400)
        if query.get("tab", tabs.default_tab("/plugins")) not in tabs.tab_names("/plugins"):
            raise _Reject(400)
        sort, direction = query.get("sort"), query.get("dir")
        if (sort is not None and sort not in plugin_pages.SORT_COLUMNS) or (
                direction is not None and (sort is None or direction not in plugin_pages.DIRECTIONS)):
            raise _Reject(400)
        if query.get("unused", "1") != "1":
            raise _Reject(400)
        return (_call(report, client.plugins),
                functools.partial(plugin_pages.render_plugins, sort=sort, direction=direction,
                                  unused="unused" in query))
    if method == "plugin":
        if set(query) - {"tab"}:
            raise _Reject(400)
        tab = query.get("tab", tabs.default_tab(tabs.PLUGIN_DETAIL))
        if tab not in tabs.tab_names(tabs.PLUGIN_DETAIL):
            raise _Reject(400)
        return (_call(report, client.plugin, match.values["name"]),
                functools.partial(plugin_pages.render_plugin, tab=tab, name=match.values["name"]))
    if method == "performance":
        if set(query) - {"tab", "range"}:
            raise _Reject(400)
        tab = query.get("tab", tabs.default_tab(tabs.PERFORMANCE))
        if tab not in tabs.tab_names(tabs.PERFORMANCE):
            raise _Reject(400)
        range_key = query.get("range", perf_pages.DEFAULT_RANGE)
        if range_key not in perf_pages.RANGES:
            raise _Reject(400)
        return (_call(report, client.performance, range=range_key),
                functools.partial(perf_pages.render_performance, tab=tab, range_key=range_key))
    if method == "improve_list":
        return _improve_list(query, client, report, writable)
    if method == "improve_detail":
        if set(query) - {"tab"}:
            raise _Reject(400)
        tab = query.get("tab", tabs.default_tab(tabs.IMPROVE_DETAIL))
        if tab not in tabs.tab_names(tabs.IMPROVE_DETAIL):
            raise _Reject(400)
        return (_call(report, client.improve_detail, match.values["id"]),
                functools.partial(improve_pages.render_improve_detail, tab=tab,
                                  run_id=match.values["id"]))
    raise _Reject(404)


def _improve_list(query: dict[str, str], client, report: _Reporter, writable: bool):
    """/improve の query の検査 (key → 値と組合せ → 書込み専用タブ) と、タブごとの振り分け。

    実行タブは form だけを描くので、daemon を呼ばない (reply は None)。
    """
    if set(query) - {"tab", "limit", "sort", "dir"}:
        raise _Reject(400)
    tab = query.get("tab", tabs.default_tab("/improve"))
    if tab not in tabs.tab_names("/improve", writable=True):
        raise _Reject(400)
    if tab == "run" and set(query) & {"limit", "sort", "dir"}:
        raise _Reject(400)
    limit = _positive({key: value for key, value in query.items() if key == "limit"}, "limit",
                      maximum=improve_pages.MAX_LIMIT, default=improve_pages.DEFAULT_LIMIT)
    sort, direction = query.get("sort"), query.get("dir")
    if (sort is not None and sort not in improve_pages.SORT_COLUMNS) or (
            direction is not None and (sort is None or direction not in improve_pages.DIRECTIONS)):
        raise _Reject(400)
    if tab not in tabs.tab_names("/improve", writable=writable):
        raise _Reject(404)
    if tab == "run":
        return None, functools.partial(improve_pages.render_improve_run,
                                       write_pages.improve_form_section())
    return (_call(report, client.improve_list, limit=limit),
            functools.partial(improve_pages.render_improve_list, limit=limit, sort=sort,
                              direction=direction, writable=writable))


def _validate_request(request: Request) -> None:
    """aiohttp 等が組み立てた Request も、parser と同じ上限へ戻す。"""
    if (type(request.method) is not str or not request.method.isascii()
            or _METHOD.fullmatch(request.method) is None or type(request.path) is not str
            or not request.path.isascii() or _TARGET.fullmatch(request.path) is None
            or "?" in request.path or type(request.query) is not dict
            or any(type(key) is not str or type(value) is not str or not key.isascii()
                   or not value.isascii() for key, value in request.query.items())
            or type(request.headers) is not tuple or type(request.body) is not bytes):
        raise _Reject(400)
    if len(request.body) > MAX_BODY_BYTES:
        raise _Reject(413)
    # wire と同じ勘定: request line + CRLF、各 `name:value` + CRLF、終端の CRLF
    header_bytes = len(request.method) + len(request.path) + len(" HTTP/1.1") + 1 + 2 + 2
    if request.query:
        header_bytes += 1 + len(request.query) - 1 + sum(
            len(key) + (1 + len(value) if value else 0) for key, value in request.query.items())
    for header in request.headers:
        if (type(header) is not tuple or len(header) != 2 or type(header[0]) is not str
                or type(header[1]) is not str or not header[0].isascii()
                or not header[1].isascii() or not header[0]):
            raise _Reject(400)
        # 空白なしの `name:value` + CRLF が最小の wire 形。これより大きく数えると、wire で上限内の要求を拒む
        header_bytes += len(header[0]) + len(header[1]) + 3
    if header_bytes > MAX_HEADER_BYTES:
        raise _Reject(413)


def _response(status: int, body: bytes, *, head: bool = False, extra: dict[str, str] | None = None,
              writable: bool = False) -> Response:
    return Response(status, response_headers(length=len(body), extra=extra, writable=writable),
                    b"" if head else body)


def _error(status: int, *, head: bool = False, extra: dict[str, str] | None = None,
           writable: bool = False) -> Response:
    return _response(status, render.render_error(status), head=head, extra=extra,
                     writable=writable)


def wire_authorization_values(head: bytes) -> list[str]:
    """header block の bytes から、Authorization の field-value を OWS の正規化前のまま取り出す。

    `:` の直後の SP 1 個だけを区切りとして外す。それ以外の空白 (tab、2 個目以降の SP、行末)
    は値に残り、認証器が拒む。header 名は大小を区別しない。
    """
    values: list[str] = []
    for line in head.split(b"\r\n")[1:]:
        name, sep, value = line.partition(b":")
        if sep and name.lower() == b"authorization":
            values.append((value[1:] if value.startswith(b" ") else value).decode("latin-1"))
    return values


def _is_head(request: Request | bytes) -> bool:
    """HEAD への応答は、error でも本文を持たない。parser が拒む前の bytes は先頭の語で見る。"""
    if isinstance(request, bytes):
        return request.startswith(b"HEAD ")
    return isinstance(request, Request) and request.method == "HEAD"


def handle_request(request: Request | bytes, client, *,
                   host_policy: HostPolicy | None = None,
                   authenticator: auth.BasicAuthenticator | None = None,
                   peer: str | None = None,
                   authorization: list[str] | None = None,
                   report_upstream: Callable[[], bool] | None = None,
                   write_context: write.WriteContext | None = None) -> Response:
    """入力から response を作る唯一の adapter。client は read-only fake でもよい。

    拒否の順は 有界 parse → Host → 認証 → route → daemon。daemon との通信の失敗と期待
    schema でない reply は 502、この adapter 自身の想定外の例外は 500。`host_policy` が None
    なら Host の値は検査しない (試験の部品。production の runtime は必ず渡す)。

    `authenticator` を渡すと Basic 認証を要求する (`peer` は accepted socket の IPv4)。
    `authorization` は OWS の正規化前の field-value で、transport が wire から取った値を渡す。
    省略すると bytes 入力はその header block から、組み立て済みの Request は header から取る。
    `report_upstream` は 502 の理由行を出す直前に呼ぶ。False を返すと行を出さない (省略は常に出す)。

    `write_context` を渡したときだけ書込みの route が生き、GET / HEAD 以外が 405 でなくなる。
    渡すには Host の照合と Basic 認証が要る (無ければ `ValueError`)。省略 (既定) は今までどおりの
    読取り専用で、POST は 405。書込みは確認の 2 段で、拒否の順は 有界 parse → Host → 認証 →
    route → method → 経路 → Origin → Content-Type・body → (2 回目) token → daemon。
    """
    if write_context is not None and (host_policy is None or authenticator is None):
        raise ValueError("write requires host and auth")
    head = _is_head(request)
    writable = write_context is not None
    # 書込み専用のタブを出せるのは、書込みが有効で、経路が書込みを許すときだけ
    writable_tabs = writable and write_context.transport_ok
    try:
        if isinstance(request, bytes):
            if authorization is None:
                authorization = wire_authorization_values(request.partition(b"\r\n\r\n")[0])
            request = parse_http_request(request)
        if not isinstance(request, Request):
            raise _Reject(400)
        _validate_request(request)
        if host_policy is not None and not host_policy.allows(
                [value for name, value in request.headers if name.lower() == "host"]):
            raise _Reject(400)
        if authenticator is not None:
            if peer is None:
                raise RuntimeError("peer")
            values = authorization if authorization is not None else [
                value for name, value in request.headers if name.lower() == "authorization"]
            decision = authenticator.authenticate(values, peer)
            if decision.outcome == auth.UNAUTHORIZED:
                return _error(401, head=head, extra={"WWW-Authenticate": auth.REALM_HEADER},
                              writable=writable)
            if decision.outcome == auth.LIMITED:
                return _error(429, head=head, extra={"Retry-After": str(decision.retry_after)},
                              writable=writable)
        if any(name.lower() == "x-afx-asserted-actor" for name, _value in request.headers):
            raise _Reject(400)
        match = resolve_route(request.path)
        if write_context is not None and match is None:
            write_match = write.resolve_write_route(request.path)
            if write_match is not None:
                return _write_response(write_context, write_match, request, head, report_upstream)
        if match is None:
            return _error(404, head=head, writable=writable)
        if request.method not in {"GET", "HEAD"}:
            return _error(405, head=head, extra={"Allow": "GET, HEAD"}, writable=writable)
        if request.body:
            raise _Reject(400)
        report = _Reporter(match.route.client_method, report_upstream)
        try:
            reply, renderer = _invoke(match, request.query, client, report, writable_tabs)
            if reply is None:
                return _response(200, renderer(), head=head, writable=writable)
            if (match.route.client_method in _NOT_FOUND_METHODS and getattr(reply, "status", None) == 404
                    and getattr(reply, "code", None) == "not_found"):
                return _error(404, head=head, writable=writable)
            if getattr(reply, "status", None) != 200 or getattr(reply, "code", None) is not None or type(getattr(reply, "data", None)) is not dict:
                _report_bad_reply(reply, report)
                raise _Upstream
            try:
                _check_reply_shape(match.route.client_method, reply.data)
            except _Upstream:
                report("shape=invalid")
                raise
        except _Upstream:
            if writable_tabs and match.route.client_method == "improve_list":
                return _response(502, improve_pages.render_improve_unavailable(), head=head,
                                 writable=writable)
            raise
        if match.route.client_method == "approval":
            body = _approval_body(renderer(reply.data), reply.data, writable_tabs)
        else:
            body = renderer(reply.data)
        return _response(200, body, head=head, writable=writable)
    except _Reject as reject:
        return _error(reject.status, head=head, writable=writable)
    except _Upstream:
        return _error(502, head=head, writable=writable)
    except Exception:
        return _error(500, head=head, writable=writable)


def _approval_body(view: render.ApprovalView, data: dict, writable: bool) -> bytes:
    """承認詳細が決定待ちの plugin の概要のときだけ、決定のブロックと承認・却下の form を足す。

    書込みが使え (有効かつ経路が許される)、ページが clip されていないことも条件。
    """
    digest = data.get("payload_sha256")
    approval_id = data.get("id")
    if (not writable or view.tab != "overview" or view.clipped or data.get("status") != "pending"
            or data.get("kind") != "plugin" or type(digest) is not str
            or write.DIGEST.fullmatch(digest) is None or type(approval_id) is not int):
        return view.page
    # 警告を読めないときは承認の form を出さない (却下は止めない)
    forms = write_pages.approval_forms(approval_id, digest, view.block,
                                       approvable=not warnings_unreadable(data))
    return write_pages.inject_forms(view.page, forms)


def _host_values(request: Request) -> list[str]:
    return [value for name, value in request.headers if name.lower() == "host"]


def _write_response(context: write.WriteContext, match: write.WriteMatch, request: Request,
                    head: bool, report_upstream: Callable[[], bool] | None = None) -> Response:
    """書込みの route 1 本。拒否は `WriteReject` の 4xx で、daemon を 1 回も呼ばずに返す。"""
    if request.method not in match.methods:
        return _error(405, head=head, extra={"Allow": ", ".join(match.methods)}, writable=True)
    try:
        if match.kind == "job_view":
            if not context.transport_ok:
                raise write.WriteReject(403)
            if request.query or request.body:
                raise write.WriteReject(400)
            status, body = _job_view(context, match.job_id, report_upstream)
            return _response(status, body, head=head, writable=True)
        status, body = _post(context, match, request)
    except write.WriteReject as reject:
        return _error(reject.status, head=head, writable=True)
    return _response(status, body, head=head, writable=True)


def _job_view(context: write.WriteContext, job_id: str,
              report_upstream: Callable[[], bool] | None = None) -> tuple[int, bytes]:
    """job の状態。actor は設定のユーザーから作り、daemon が job の持ち主と照合する。"""
    report = _Reporter("job", report_upstream)
    reply = _call(report, context.client.job, context.actor, job_id)
    refused = write_pages.job_refused_status(reply)
    if refused is not None:
        return refused, write_pages.job_refused_page(reply)
    data = getattr(reply, "data", None)
    page = None
    if getattr(reply, "status", None) == 200 and getattr(reply, "code", None) is None \
            and type(data) is dict:
        page = write_pages.job_page(job_id, data)
        if page is None:
            report("shape=invalid")
    else:
        _report_bad_reply(reply, report)
    if page is None:
        raise _Upstream
    return 200, page


def _post(context: write.WriteContext, match: write.WriteMatch,
          request: Request) -> tuple[int, bytes]:
    if not context.transport_ok:
        raise write.WriteReject(403)
    write.check_origin(context, request.headers, _host_values(request))
    form = write.parse_form(request.headers, request.body, write.FORM_FIELDS[match.kind])
    if match.kind in (write.APPROVE, write.REJECT):
        intent = write.decision_intent(match.kind, match.approval_id, form)
        return 200, write_pages.confirm_page(intent, context.store.create(context.user, intent))
    if match.kind == write.IMPROVE:
        intent = write.improve_intent(form)
        return 200, write_pages.confirm_page(intent, context.store.create(context.user, intent))
    if match.kind == write.CANCEL:
        intent = write.cancel_intent(match.job_id)
        return 200, write_pages.confirm_page(intent, context.store.create(context.user, intent))
    token = form["token"]
    if match.kind == "confirm":
        snapshot = write.execute(context, context.store.consume(token, context.user), token)
    else:
        snapshot = context.store.check(token, context.user)
        if snapshot.state == write.UNKNOWN and snapshot.intent.action == write.IMPROVE:
            snapshot = write.execute(context, snapshot, token)
    return write_pages.result_status(snapshot), write_pages.result_page(snapshot, token)
