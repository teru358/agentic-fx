"""Side-effect boundaries for first-run environment checks."""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import select
import selectors
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType

from typing import Any, Callable, Literal, Mapping

from urllib.parse import urlsplit

import httpx

from agentic_fx.core import market_hours
from agentic_fx.core.cli_bin import resolve_cli_bin
from agentic_fx.setup import time_limit


class CheckReason(StrEnum):
    AUTH_REQUIRED = "auth_required"
    AUTH_UNSUPPORTED = "auth_unsupported"
    BIN_NOT_FOUND = "bin_not_found"
    BRIDGE_NOT_CONNECTED = "bridge_not_connected"
    CONNECT_ERROR = "connect_error"
    CREDENTIALS_MISSING = "credentials_missing"
    DEFERRED_BY_USER = "deferred_by_user"
    ENV_KEY_MISSING = "env_key_missing"
    INVALID_RESPONSE = "invalid_response"
    LANDLOCK_UNAVAILABLE = "landlock_unavailable"
    MODEL_LIST_UNAVAILABLE = "model_list_unavailable"
    MODEL_NOT_FOUND = "model_not_found"
    OPS_EXEC_NOT_FOUND = "ops_exec_not_found"
    PYTEST_UNAVAILABLE = "pytest_unavailable"
    SERVER_TIME_UNKNOWN = "server_time_unknown"
    TERMINAL_DISCONNECTED = "terminal_disconnected"
    TIME_RULE_UNCHECKED = "time_rule_unchecked"
    USER_SESSION_MISSING = "user_session_missing"
    USER_DECLINED_PROBE = "user_declined_probe"
    VERIFY_FAILED = "verify_failed"
    KEY_WITHHELD_PLAIN_HTTP = "key_withheld_plain_http"
    VERSION_CHECK_FAILED = "version_check_failed"


CheckState = Literal["ok", "failed", "unverified", "planned"]

_CHECK_STATES = frozenset({"ok", "failed", "unverified", "planned"})
_ENV_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]*")
_CLI_BACKENDS = frozenset({"claude", "codex", "opencode"})
# params のキーは検査の種類ごとに固定。値の型も固定で、自由文は入らない。
_MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}")
_MAX_LISTED_MODELS = 200
_MAX_LISTED_SYMBOLS = 20_000
_MAX_SYMBOL_BYTES = 32
_PARAM_OWNER = {
    "model_count": ("llama_swap",),
    "models": ("llama_swap", "codex_models", "opencode_models"),
    "truncated": ("llama_swap", "codex_models"),
    "server_time": ("bridge",),
    "symbols": ("bridge_symbols",),
    "backend": ("cli_backend",),
    "missing_keys": ("env",),
}


def _normalise_server_time(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("server_time must be an ISO 8601 string")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("server_time must carry a timezone")
    return parsed.astimezone(timezone.utc).isoformat()


def _is_raw_symbol(value: object) -> bool:
    """A broker symbol name that can be kept in settings: non-empty, printable, at most 32 bytes."""
    return (isinstance(value, str) and bool(value) and value.isprintable()
            and not value[0].isspace() and not value[-1].isspace()
            and len(value.encode("utf-8")) <= _MAX_SYMBOL_BYTES)


@dataclass(frozen=True)
class CheckResult:
    kind: str
    result: CheckState
    reason_code: CheckReason | None
    at: datetime
    params: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.result not in _CHECK_STATES:
            raise ValueError("unknown check state")
        if self.reason_code is not None and not isinstance(self.reason_code, CheckReason):
            raise ValueError("reason_code must be a CheckReason")
        if not isinstance(self.params, Mapping):
            raise ValueError("params must be a mapping")
        clean: dict[str, Any] = {}
        for key, value in self.params.items():
            if self.kind not in _PARAM_OWNER.get(key, ()):
                raise ValueError("unsupported check parameter")
            if key == "model_count":
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ValueError("model_count must be a non-negative int")
                clean[key] = value
            elif key == "truncated":
                if not isinstance(value, bool):
                    raise ValueError("truncated must be a bool")
                clean[key] = value
            elif key == "models":
                if (not isinstance(value, (list, tuple)) or len(value) > _MAX_LISTED_MODELS
                        or not all(isinstance(m, str) and _MODEL_ID_RE.fullmatch(m) for m in value)):
                    raise ValueError("models must be model identifiers")
                clean[key] = tuple(value)
            elif key == "symbols":
                if (not isinstance(value, (list, tuple)) or len(value) > _MAX_LISTED_SYMBOLS
                        or not all(_is_raw_symbol(v) for v in value)):
                    raise ValueError("symbols must be raw symbol names")
                clean[key] = tuple(value)
            elif key == "server_time":
                clean[key] = _normalise_server_time(value)
            elif key == "backend":
                if value not in _CLI_BACKENDS:
                    raise ValueError("unknown backend")
                clean[key] = value
            else:
                if (not isinstance(value, list)
                        or not all(isinstance(k, str) and _ENV_KEY_RE.fullmatch(k)
                                   for k in value)):
                    raise ValueError("missing_keys must be env key names")
                clean[key] = tuple(value)
        # 検査済みの値は生成後に書き換えられない (固定 schema を保つ)。
        object.__setattr__(self, "params", MappingProxyType(clean))


def _now(now: Callable[[], datetime] | None) -> datetime:
    return (now or (lambda: datetime.now(timezone.utc)))().astimezone(timezone.utc)


def _result(kind: str, result: CheckState, reason: CheckReason | None = None,
            *, params: dict[str, Any] | None = None,
            now: Callable[[], datetime] | None = None) -> CheckResult:
    return CheckResult(kind, result, reason, _now(now), params or {})


def _is_auth_status(response: Any) -> bool:
    return getattr(response, "status_code", None) in (401, 403)


def check_llama_swap(base_url: str, model: str, *, fetch: Callable[..., Any],
                     timeout: float = 5, now: Callable[[], datetime] | None = None) -> CheckResult:
    """Check the model catalogue without retaining its URL or model names.

    Only transport, status and decode failures become ``connect_error``; any
    other exception from the caller's fetch propagates unchanged.
    """
    try:
        response = fetch(f"{base_url.rstrip('/')}/models", timeout=timeout)
        if _is_auth_status(response):
            return _result("llama_swap", "failed", CheckReason.AUTH_UNSUPPORTED, now=now)
        response.raise_for_status()
        items = response.json().get("data", [])
        ids = [item.get("id") for item in items if isinstance(item, dict)]
    except (httpx.RequestError, httpx.HTTPStatusError, ValueError, TypeError):
        return _result("llama_swap", "unverified", CheckReason.CONNECT_ERROR, now=now)
    if model not in ids:
        return _result("llama_swap", "unverified", CheckReason.MODEL_NOT_FOUND,
                       params={"model_count": len(ids)}, now=now)
    return _result("llama_swap", "ok", params={"model_count": len(ids)}, now=now)


def list_llama_swap_models(base_url: str, *, fetch: Callable[..., Any], timeout: float = 5,
                           now: Callable[[], datetime] | None = None) -> CheckResult:
    """List model identifiers from the catalogue; identifiers that are not plain names are dropped.

    The catalogue is read-only (``/models`` never loads a model). Authentication
    requests are ``auth_unsupported``; an empty list is ``model_not_found``.
    """
    try:
        response = fetch(f"{base_url.rstrip('/')}/models", timeout=timeout)
        if _is_auth_status(response):
            return _result("llama_swap", "failed", CheckReason.AUTH_UNSUPPORTED, now=now)
        response.raise_for_status()
        items = response.json().get("data", [])
        ids = [item.get("id") for item in items if isinstance(item, dict)]
    except (httpx.RequestError, httpx.HTTPStatusError, ValueError, TypeError, AttributeError):
        return _result("llama_swap", "unverified", CheckReason.CONNECT_ERROR, now=now)
    valid = [m for m in ids if isinstance(m, str) and _MODEL_ID_RE.fullmatch(m)]
    names = valid[:_MAX_LISTED_MODELS]
    truncated = len(names) != len(items)  # 落とした項目があれば「無い」と言えない
    if items and not names:  # 読めない項目だけの一覧は「無い」と言えない
        return _result("llama_swap", "unverified", CheckReason.MODEL_LIST_UNAVAILABLE, now=now)
    if not names:
        return _result("llama_swap", "unverified", CheckReason.MODEL_NOT_FOUND,
                       params={"model_count": 0}, now=now)
    return _result("llama_swap", "ok", params={"model_count": len(names), "models": names,
                                               "truncated": truncated}, now=now)


class _BridgeFailure(Exception):
    def __init__(self, reason: CheckReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


def _bridge_payload(response: Any, expected: type) -> Any:
    """Read a bridge response body that must be of type ``expected``; failures carry a fixed reason."""
    if _is_auth_status(response):
        raise _BridgeFailure(CheckReason.AUTH_REQUIRED)
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        if error.response.status_code in (401, 403):
            raise _BridgeFailure(CheckReason.AUTH_REQUIRED) from None
        raise _BridgeFailure(CheckReason.CONNECT_ERROR) from None
    try:
        payload = response.json()
    except ValueError:
        raise _BridgeFailure(CheckReason.INVALID_RESPONSE) from None
    if not isinstance(payload, expected):
        raise _BridgeFailure(CheckReason.INVALID_RESPONSE)
    return payload


def _bridge_json(response: Any) -> dict[str, Any]:
    return _bridge_payload(response, dict)


def _time_rule_unchecked_while_closed(response: Any, now: datetime) -> bool:
    """bridge が閉場中に返す 503 `time_rule_unverified` か。

    閉場中の bridge は時刻規則を測らないので、この応答は接続の失敗ではない。
    開場中の `time_rule_unverified` と `time_rule_mismatch` はここでは偽 (失敗のまま)。
    """
    if getattr(response, "status_code", None) != 503 or market_hours.is_market_open(now):
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("detail") == "time_rule_unverified"


def check_bridge(base_url: str, pair: str, *, fetch: Callable[..., Any],
                 timeout: float = 10, headers: dict[str, str] | None = None,
                 now: Callable[[], datetime] | None = None) -> CheckResult:
    """Check bridge health and one quote while retaining only server time."""
    base = base_url.rstrip("/")
    try:
        health = _bridge_json(fetch(f"{base}/health", timeout=timeout, headers=headers or {}))
        connected = health.get("mt5_connected")
        if not isinstance(connected, bool):
            return _result("bridge", "unverified", CheckReason.INVALID_RESPONSE, now=now)
        if not connected:
            return _result("bridge", "unverified", CheckReason.BRIDGE_NOT_CONNECTED, now=now)
        quote_response = fetch(f"{base}/quote/{pair}", timeout=timeout, headers=headers or {})
        if _time_rule_unchecked_while_closed(quote_response, _now(now)):
            return _result("bridge", "unverified", CheckReason.TIME_RULE_UNCHECKED, now=now)
        quote = _bridge_json(quote_response)
    except _BridgeFailure as failure:
        return _result("bridge", "unverified", failure.reason, now=now)
    except httpx.HTTPStatusError as error:
        reason = (CheckReason.AUTH_REQUIRED if error.response.status_code in (401, 403)
                  else CheckReason.CONNECT_ERROR)
        return _result("bridge", "unverified", reason, now=now)
    except httpx.HTTPError:
        return _result("bridge", "unverified", CheckReason.CONNECT_ERROR, now=now)
    try:
        server_time = _normalise_server_time(quote.get("time"))
    except ValueError:
        return _result("bridge", "unverified", CheckReason.SERVER_TIME_UNKNOWN, now=now)
    return _result("bridge", "ok", params={"server_time": server_time}, now=now)


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
BRIDGE_KEY_ENV = "MT5_BRIDGE_API_KEY"


def may_send_bridge_key(url: str) -> bool:
    """Whether the API key header may go to this destination (https, or http on this machine)."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and host in _LOOPBACK_HOSTS)


def env_secret(root: Path, environ: Mapping[str, str], key: str) -> str | None:
    """A secret from the environment, else from ``root/.env`` (the environment is not modified)."""
    if environ.get(key):
        return environ[key]
    try:
        from dotenv import dotenv_values
        value = dotenv_values(root / ".env").get(key)
    except Exception:  # noqa: BLE001 - an unreadable .env means no key
        return None
    return value or None


def bridge_key_headers(url: str, root: Path, environ: Mapping[str, str], *,
                       check_destination: bool = True) -> dict[str, str]:
    """The bridge API key header, or nothing.

    With ``check_destination`` the key is withheld from a destination that is not https or
    this machine; without it the configured destination is trusted (the daemon already uses it).
    """
    if check_destination and not may_send_bridge_key(url):
        return {}
    key = env_secret(root, environ, BRIDGE_KEY_ENV)
    return {"X-Bridge-Api-Key": key} if key else {}


def list_bridge_symbols(base_url: str, *, fetch: Callable[..., Any], timeout: float = 10,
                        headers: dict[str, str] | None = None,
                        now: Callable[[], datetime] | None = None) -> CheckResult:
    """List the broker's raw symbol names from the bridge (`GET /symbols`).

    Names that cannot be kept in settings are dropped. Transport, authentication and
    shape failures map to the same fixed reasons as ``check_bridge``.
    """
    try:
        payload = _bridge_payload(
            fetch(f"{base_url.rstrip('/')}/symbols", timeout=timeout, headers=headers or {}), list)
    except _BridgeFailure as failure:
        return _result("bridge_symbols", "unverified", failure.reason, now=now)
    except httpx.HTTPStatusError as error:
        reason = (CheckReason.AUTH_REQUIRED if error.response.status_code in (401, 403)
                  else CheckReason.CONNECT_ERROR)
        return _result("bridge_symbols", "unverified", reason, now=now)
    except httpx.HTTPError:
        return _result("bridge_symbols", "unverified", CheckReason.CONNECT_ERROR, now=now)
    names = list(dict.fromkeys(item for item in payload if _is_raw_symbol(item)))[:_MAX_LISTED_SYMBOLS]
    return _result("bridge_symbols", "ok", params={"symbols": names}, now=now)


def cli_candidate(bin_value: str, *, which: Callable[[str], str | None]) -> str | None:
    """Resolve a configured CLI name to a candidate path (PATH lookup or absolute)."""
    resolved = resolve_cli_bin(bin_value, which=which)
    return str(resolved) if resolved is not None else None


def is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def check_cli_backend(backend: str, bin_value: str, credentials_file: Path | str | None,
                      *, which: Callable[[str], str | None] = shutil.which,
                      run: Callable[..., Any] = subprocess.run,
                      require_elf: bool = False,
                      now: Callable[[], datetime] | None = None) -> CheckResult:
    """Resolve a CLI, invoke its version command, and only stat its credential file."""
    not_found = lambda: _result("cli_backend", "unverified", CheckReason.BIN_NOT_FOUND,  # noqa: E731
                                params={"backend": backend}, now=now)
    resolved = cli_candidate(bin_value, which=which)
    if resolved is None:
        return not_found()
    path = Path(resolved).resolve()
    if not is_executable_file(path):
        return not_found()
    if require_elf:
        try:
            with open(path, "rb") as handle:
                is_elf = handle.read(4) == b"\x7fELF"
        except OSError:
            is_elf = False
        if not is_elf:
            return not_found()
    try:
        completed = run([str(path), "--version"], capture_output=True, timeout=15,
                        stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return _result("cli_backend", "unverified", CheckReason.VERSION_CHECK_FAILED,
                       params={"backend": backend}, now=now)
    if getattr(completed, "returncode", 1) != 0:
        return _result("cli_backend", "unverified", CheckReason.VERSION_CHECK_FAILED,
                       params={"backend": backend}, now=now)
    if credentials_file is not None and not Path(credentials_file).expanduser().is_file():
        return _result("cli_backend", "unverified", CheckReason.CREDENTIALS_MISSING,
                       params={"backend": backend}, now=now)
    return _result("cli_backend", "ok", params={"backend": backend}, now=now)


def probe_claude_trade(bin_path: str | Path, *, run: Callable[..., Any] = subprocess.run,
                       now: Callable[[], datetime] | None = None) -> CheckResult:
    """Perform the explicitly approved single-turn Claude trade probe."""
    try:
        completed = run([str(bin_path), "-p", "ok だけ答えて", "--max-turns", "1"],
                        capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
    except Exception:
        return _result("llm_trade", "failed", CheckReason.CONNECT_ERROR, now=now)
    if getattr(completed, "returncode", 1) != 0:
        return _result("llm_trade", "failed", CheckReason.CONNECT_ERROR, now=now)
    return _result("llm_trade", "ok", now=now)


def _env_file_keys(lines: list[str]) -> set[str]:
    """Names of keys with a non-empty value; values are never retained."""
    names: set[str] = set()
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export") and line[6:7].isspace():
            line = line[6:].lstrip()
        key, marker, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if value in ('""', "''"):
            value = ""
        if marker and value and _ENV_KEY_RE.fullmatch(key):
            names.add(key)
    return names


def present_env_keys(env_file: Path, *, environ: Mapping[str, str] | None = None) -> set[str]:
    """Read only environment-variable names from the process and optional dotenv file."""
    names = {k for k, v in (environ or {}).items() if v}
    try:
        lines = env_file.read_text().splitlines()
    except FileNotFoundError:
        lines = []
    names |= _env_file_keys(lines)
    return names


def check_env_keys(env_file: Path, keys: list[str], *, environ: dict[str, str] | None = None,
                   now: Callable[[], datetime] | None = None) -> CheckResult:
    """Determine required key presence without returning their values."""
    names = present_env_keys(env_file, environ=environ)
    missing = [key for key in keys if key not in names]
    if missing:
        return _result("env", "unverified", CheckReason.ENV_KEY_MISSING,
                       params={"missing_keys": missing}, now=now)
    return _result("env", "ok", now=now)


def check_landlock(*, is_available: Callable[[], bool],
                   now: Callable[[], datetime] | None = None) -> CheckResult:
    """An injected probe that raises is treated as unavailable, with no detail kept."""
    try:
        available = bool(is_available())
    except Exception:
        available = False
    return _result("landlock", "ok" if available else "unverified",
                   None if available else CheckReason.LANDLOCK_UNAVAILABLE, now=now)


def check_pytest(*, find_spec: Callable[[str], Any] = importlib.util.find_spec,
                 now: Callable[[], datetime] | None = None) -> CheckResult:
    """An injected lookup that raises is treated as unavailable, with no detail kept."""
    try:
        available = find_spec("pytest") is not None
    except Exception:
        available = False
    return _result("pytest", "ok" if available else "unverified",
                   None if available else CheckReason.PYTEST_UNAVAILABLE, now=now)


def check_afx_ops(*, resolve: Callable[[], Any],
                  now: Callable[[], datetime] | None = None) -> CheckResult:
    try:
        resolve()
    except Exception:
        return _result("afx_ops", "unverified", CheckReason.OPS_EXEC_NOT_FOUND, now=now)
    return _result("afx_ops", "ok", now=now)


_CODEX_MAX_LINE_BYTES = 1 << 20
_CODEX_MAX_PAGES = 200
_CODEX_POLL_SEC = 0.2


def _output_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else ""


def _model_ids(candidates: list[Any]) -> list[str]:
    seen: list[str] = []
    for item in candidates:
        if isinstance(item, str) and _MODEL_ID_RE.fullmatch(item) and item not in seen:
            seen.append(item)
    return seen[:_MAX_LISTED_MODELS]


def _listing(kind: str, ids: list[str], now: Callable[[], datetime] | None) -> CheckResult:
    if not ids:
        return _result(kind, "unverified", CheckReason.MODEL_LIST_UNAVAILABLE, now=now)
    return _result(kind, "ok", params={"models": ids}, now=now)


def _codex_requests(proc: subprocess.Popen, selector: selectors.BaseSelector,
                    deadline: float) -> Callable[[int, str, dict], dict]:
    """要求を 1 つ送り、同じ id の応答の `result` を返す関数を作る。"""
    buffer = bytearray()

    def check_deadline() -> float:
        remaining = min(deadline - time.monotonic(), time_limit.left())
        if remaining <= 0:
            raise TimeoutError
        return min(remaining, _CODEX_POLL_SEC)  # 待つ間にも停止を見る

    def write(data: bytes) -> None:
        # 子が読まなくなっても期限で抜けられるよう、書けるのを待ちながら送る
        view = memoryview(data)
        fd = proc.stdin.fileno()
        # 長く動くプロセスは fd が 1024 を超えるので select は使わない
        ready = select.poll()
        ready.register(fd, select.POLLOUT)
        while view:
            if not ready.poll(check_deadline() * 1000):
                continue
            view = view[os.write(fd, view):]

    def read_line() -> bytes:
        check_deadline()  # 受け取り済みの行を読み進める間も見る
        while (end := buffer.find(b"\n")) < 0:
            if not selector.select(check_deadline()):
                continue
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk or len(buffer) + len(chunk) > _CODEX_MAX_LINE_BYTES:
                raise ValueError("invalid output")
            buffer.extend(chunk)
        line = bytes(buffer[:end])
        del buffer[:end + 1]
        return line

    def request(number: int, method: str, params: dict) -> dict:
        message = {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
        write((json.dumps(message) + "\n").encode())
        while True:
            try:
                reply = json.loads(read_line())
            except (json.JSONDecodeError, UnicodeError):
                continue
            if isinstance(reply, dict) and reply.get("id") == number:
                if "error" in reply or not isinstance(reply.get("result"), dict):
                    raise ValueError("invalid response")
                return reply["result"]

    return request


def _reap(proc: subprocess.Popen) -> None:
    """応答の後も app-server は終わらないので、止めて回収する。"""
    try:
        with contextlib.suppress(OSError):
            proc.stdin.close()
        proc.terminate()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            # kill が効かない子を待ち続けない
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
    finally:
        proc.stdout.close()


# plugin 機能が有効だと、起動しただけで github.com などへ接続する。一覧には要らない
_CODEX_LIST_ARGS = ("app-server", "-c", "features.plugins=false")


def list_codex_models(*, bin_path: str | Path, popen: Callable[..., Any] = subprocess.Popen,
                      timeout: float = 10, now: Callable[[], datetime] | None = None) -> CheckResult:
    """``codex app-server`` のモデル一覧を読む (``initialize`` の応答を受けてから ``model/list``)。

    stdin を閉じると応答の前に終わるので、読み終えるまで開けておく。隠しモデルは落とし、
    名前だけを残す。途中の page で失敗したら、そこまでを ``truncated`` として返す。
    """
    kind = "codex_models"
    ids: list[str] = []
    complete = False
    skipped = False
    try:
        proc = popen([str(bin_path), *_CODEX_LIST_ARGS], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL, bufsize=0)
    except (OSError, subprocess.SubprocessError):
        return _result(kind, "unverified", CheckReason.MODEL_LIST_UNAVAILABLE, now=now)
    try:
        os.set_blocking(proc.stdin.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            request = _codex_requests(proc, selector, time.monotonic() + timeout)
            request(1, "initialize", {"clientInfo": {"name": "agentic-fx", "version": "1.0"}})
            cursor = None
            seen: set[str] = set()
            for number in range(2, 2 + _CODEX_MAX_PAGES):
                page = request(number, "model/list", {"cursor": cursor} if cursor else {})
                data = page.get("data")
                if not isinstance(data, list):
                    raise ValueError("invalid data")
                for entry in data:
                    if isinstance(entry, dict) and entry.get("hidden") is True:
                        continue
                    name = entry.get("id") if isinstance(entry, dict) else None
                    if not isinstance(name, str) or not _MODEL_ID_RE.fullmatch(name):
                        skipped = True
                    elif name not in ids:
                        ids.append(name)
                cursor = page.get("nextCursor")
                if cursor is None:
                    complete = True
                    break
                if not isinstance(cursor, str) or cursor in seen or len(ids) >= _MAX_LISTED_MODELS:
                    break
                seen.add(cursor)
    except (OSError, ValueError, RecursionError):
        pass  # 時間切れ (TimeoutError) は OSError
    finally:
        _reap(proc)
    if not ids:
        return _result(kind, "unverified", CheckReason.MODEL_LIST_UNAVAILABLE, now=now)
    truncated = not complete or skipped or len(ids) > _MAX_LISTED_MODELS
    return _result(kind, "ok", params={"models": ids[:_MAX_LISTED_MODELS], "truncated": truncated},
                   now=now)


@dataclass(frozen=True)
class ModelAvailability:
    """モデルが使えるか。`unavailable` は一覧を全部読めたときだけ。"""
    status: Literal["available", "unavailable", "unknown"]
    models: tuple[str, ...] = ()
    reason: str = ""


_CATALOGUES = {"local": "llama_swap", "opencode": "llama_swap", "codex": "codex_models"}


def is_model_name(value: object) -> bool:
    return isinstance(value, str) and _MODEL_ID_RE.fullmatch(value) is not None


def _is_external_model(backend: str, model: str) -> bool:
    # opencode の外部モデルは内容が外へ送られる
    return backend == "opencode" and model.startswith("opencode/")


def model_availability(backend: str, model: str, *, listing: CheckResult | None) -> ModelAvailability:
    if _is_external_model(backend, model):
        return ModelAvailability("unavailable", reason="external_model")
    if backend == "claude":
        return ModelAvailability("unknown", reason="no_catalogue")
    if listing is None or listing.kind != _CATALOGUES.get(backend) or listing.result != "ok":
        code = listing.reason_code if listing is not None else None
        return ModelAvailability("unknown", reason=code.value if code else "model_list_unavailable")
    models = tuple(listing.params.get("models", ()))
    if model in models:
        return ModelAvailability("available", models)
    if listing.params.get("truncated", False):
        return ModelAvailability("unknown", models, "truncated")
    return ModelAvailability("unavailable", models, "model_not_found")


def check_model_availability(backend: str, model: str, *, base_url: str = "",
                             bin_path: str | Path = "codex", fetch: Callable[..., Any] = time_limit.get,
                             timeout: float = 10) -> ModelAvailability:
    """backend の一覧を取り、`model_availability` で判定する。"""
    listing = None
    if not _is_external_model(backend, model):
        if _CATALOGUES.get(backend) == "llama_swap":
            listing = list_llama_swap_models(base_url, fetch=fetch, timeout=timeout)
        elif _CATALOGUES.get(backend) == "codex_models":
            listing = list_codex_models(bin_path=bin_path, timeout=timeout)
    return model_availability(backend, model, listing=listing)


def list_opencode_models(*, bin_path: str | Path, run: Callable[..., Any] = subprocess.run,
                         timeout: float = 10, now: Callable[[], datetime] | None = None) -> CheckResult:
    """Read ``provider/model`` identifiers, one per line, from ``opencode models``."""
    kind = "opencode_models"
    try:
        completed = run([str(bin_path), "models"], capture_output=True, text=True, timeout=timeout,
                        stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return _result(kind, "unverified", CheckReason.MODEL_LIST_UNAVAILABLE, now=now)
    if getattr(completed, "returncode", 1) != 0:
        return _result(kind, "unverified", CheckReason.MODEL_LIST_UNAVAILABLE, now=now)
    lines = [line.strip() for line in _output_text(getattr(completed, "stdout", "")).splitlines()]
    return _listing(kind, _model_ids(lines), now)
