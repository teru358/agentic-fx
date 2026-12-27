"""設定の変更の候補・差分・断る条件。file も DB も書かない。"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from agentic_fx._safe_error import safe_text
from agentic_fx.config import Settings
from agentic_fx.setup.settings_edit import EditResult, edit_settings

# MCP で変えてよい項目。無いものは file を直接直す
MCP_FIELDS = frozenset({
    "runner.trade.backend",
    "runner.trade.model",
    "runner.improve.backend",
    "runner.improve.model",
    "schedule.improve",
    "schedule.improve_at",
    "alert.consecutive_gate_reject",
    "notify.trade_events",
    "notify.improve_events",
})

_FINANCIAL_SECTIONS = frozenset({"risk", "pairs", "paper", "datafeed"})

# path と URL は、鍵の形の判定に必ず当たるので別に扱う
PATH_FIELDS = frozenset({
    "runner.claude.bin",
    "runner.claude.credentials_file",
    "runner.codex.bin",
    "runner.codex.auth_file",
    "runner.opencode.bin",
    "api.socket_path",
})
URL_FIELDS = frozenset({
    "llama_swap.base_url",
    "datafeed.mt5.bridge_url",
    "datafeed.mt5.history_executor_url",
    "improve.research.user_agent",
})
# モデル名は長い英数字の列になり、token の判定に当たる。知られた鍵の形だけを見る
MODEL_FIELDS = frozenset({"runner.trade.model", "runner.improve.model"})
# model_dump に出ない項目。鍵を持てる形の値は見せず、変わったことだけを出す
HIDDEN_FIELDS = frozenset({"datafeed.mt5.history_executor_url"})
HIDDEN = "(非表示)"

_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s<>\"']+")


class _Missing(Enum):
    VALUE = "missing"


MISSING = _Missing.VALUE


@dataclass(frozen=True)
class Change:
    path: str
    old: Any
    new: Any
    financial: bool
    secret: bool = False


Refusal = Literal["not_allowed", "account_currency", "starting_balance",
                  "open_pair_missing", "secret", "no_changes"]


def candidate_text(text: str, changes: dict[str, Any] | None = None) -> EditResult:
    """今の file の全文に `changes` を当てる。None なら全文そのまま。"""
    if changes is None:
        return EditResult(ok=True, text=text)
    if not MCP_FIELDS.issuperset(changes):
        return EditResult(ok=False, reason="not_allowed")
    return edit_settings(text, changes)


def _has_secret(text: str) -> bool:
    # ops の package は読み込むと ops.change_requests まで読むので、使うときに読む
    from agentic_fx.ops.redactor import has_secret

    return has_secret(text)


def _has_known_key(text: str) -> bool:
    from agentic_fx.ops.redactor import has_known_key

    # URL の %xx で書いた鍵も見る
    return has_known_key(text) or has_known_key(unquote(text))


def _url_carries_secret(url: str) -> bool:
    try:
        parts = urlsplit(url)
        parts.port  # userinfo に "/" があると port が壊れて出る
    except ValueError:
        return True
    if "@" in parts.netloc or "?" in url or "#" in url:
        return True
    # path の全体は、普通の path でも token の判定に当たる
    return any(_has_secret(segment) for segment in parts.path.split("/"))


def _is_secret(path: str, value: Any) -> bool:
    if isinstance(value, dict):
        return any(_is_secret(path, item) for pair in value.items() for item in pair)
    if isinstance(value, list):
        return any(_is_secret(path, item) for item in value)
    if not isinstance(value, str):
        return False
    # path・URL・モデル名は判定を緩めるので、知られた鍵の形は先に断る
    if path in MODEL_FIELDS | PATH_FIELDS | URL_FIELDS and _has_known_key(value):
        return True
    if path in MODEL_FIELDS:
        return safe_text(value) != value
    # "/" の無い path の値は、普通の文字列と同じに見る
    if path in URL_FIELDS or (path in PATH_FIELDS and "/" in value):
        urls = _URL.findall(value)
        if not urls:
            return path in URL_FIELDS and _has_secret(value)
        return any(map(_url_carries_secret, urls)) or _has_secret(_URL.sub("", value))
    return _has_secret(value)


def model_carries_secret(model: str) -> bool:
    return _is_secret("runner.improve.model", model)


def _change(parts: tuple[str, ...], old: Any, new: Any, *, secret_key: bool = False) -> Change:
    path = ".".join(parts)
    return Change(path, old, new, financial=parts[0] in _FINANCIAL_SECTIONS,
                  secret=secret_key or _is_secret(path, old) or _is_secret(path, new))


def _holds_containers(value: Any) -> bool:
    return isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value)


def _walk(old: Any, new: Any, parts: tuple[str, ...], secret_key: bool) -> Iterable[Change]:
    # 片側に無い dict は空とみなして葉まで開く。空の dict の増減はそれ自体を 1 件にする
    if (isinstance(old, dict) or isinstance(new, dict)) and all(
            isinstance(side, dict) or side is MISSING for side in (old, new)):
        before = {} if old is MISSING else old
        after = {} if new is MISSING else new
        keys = sorted(before.keys() | after.keys(), key=str)
        if keys:
            for key in keys:
                # 利用者が付けた key は、名前そのものも画面に出る
                yield from _walk(before.get(key, MISSING), after.get(key, MISSING),
                                 parts + (str(key),),
                                 secret_key or _has_secret(str(key)))
            return
    elif _holds_containers(old) or _holds_containers(new):
        before = old if isinstance(old, list) else []
        after = new if isinstance(new, list) else []
        for index in range(max(len(before), len(after))):
            yield from _walk(before[index] if index < len(before) else MISSING,
                             after[index] if index < len(after) else MISSING,
                             parts + (str(index),), secret_key)
        return
    # repr で比べて、1 と 1.0 や True のような型の違いも落とさない
    if repr(old) != repr(new):
        yield _change(parts, old, new, secret_key=secret_key)


def _shown_url(url: str | None) -> Any:
    """鍵を持てない形の URL を scheme・host・port・path で組み直す。ほかは出さない。"""
    if url is None:
        return MISSING
    if _url_carries_secret(url) or _has_known_key(url):
        return HIDDEN
    parts = urlsplit(url)
    if not parts.hostname:
        return HIDDEN
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    port = "" if parts.port is None else f":{parts.port}"
    return f"{parts.scheme}://{host}{port}{parts.path}"


def _history_executor_change(current: Settings, candidate: Settings) -> Iterable[Change]:
    old = current.datafeed.mt5.history_executor()
    new = candidate.datafeed.mt5.history_executor()
    if old == new:
        return
    path = "datafeed.mt5.history_executor_url"
    yield Change(path, _shown_url(old), _shown_url(new),
                 financial=True, secret=_is_secret(path, new))


def diff_settings(current: Settings, candidate: Settings) -> list[Change]:
    """稼働中の設定と候補を葉まで開いて比べる。scalar だけの list は 1 つの値として出す。"""
    changes = list(_walk(current.model_dump(mode="python"),
                         candidate.model_dump(mode="python"), (), False))
    changes.extend(_history_executor_change(current, candidate))
    return changes


def drops_open_pair(current: Settings, candidate: Settings, open_pairs: Iterable[str]) -> bool:
    """稼働中の `pairs` にあり、終わっていない注文が残る通貨を候補が外すか。

    稼働中の `pairs` に既に無い通貨は決済だけで守っているので、ほかの変更を妨げない。"""
    return bool(set(open_pairs) & set(current.pairs) - set(candidate.pairs))


def refusal(changes: list[Change], *, current: Settings, candidate: Settings,
            open_pairs: Iterable[str]) -> Refusal | None:
    """依頼を作らない理由。`open_pairs` は終わっていない注文の通貨。"""
    paths = {change.path for change in changes}
    if "account_currency" in paths:
        return "account_currency"
    if "paper.starting_balance" in paths:
        return "starting_balance"
    if drops_open_pair(current, candidate, open_pairs):
        return "open_pair_missing"
    if any(change.secret for change in changes):
        return "secret"
    if not changes:
        return "no_changes"
    return None
