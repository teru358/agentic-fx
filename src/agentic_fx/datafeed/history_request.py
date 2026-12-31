"""手動の履歴取得 (`afx history sync`・`afx history import --source mt5`) が bridge へ出す要求。

daemon の参照銘柄の自動取得と同じ履歴用の枠 (`X-Bridge-History-Request-Id`) と caller=`history`
に載せ、bridge の占有を抑える。

- 間隔は応答が終わってから測り、下限と「その応答にかかった時間の 10 倍」の大きい方を空ける。
- timeout は 10 秒。timeout・接続失敗・503・`not_ready` は、そのコマンド全体を終える
  (`RequestGate.aborted` に固定語が残り、以降の要求は出さない)。native の呼出しは外から
  止められないので、重ねない。
- 409 は 5 秒おき (応答が遅ければ上の間隔) に最長 1 分待ち、次の要求が期限を過ぎるなら
  コマンドを終える。待ちの要求も回数に数える。
- `ready_check` があれば、各要求の前に呼ぶ。偽 (読めない場合を含む) なら要求せずに終える。
"""
from __future__ import annotations

import time
import uuid
from typing import Callable

import httpx

from agentic_fx.datafeed import bridge_observe
from agentic_fx.datafeed.sources import (
    BridgeTimeRuleMismatch, BridgeTimeUnverified, _mt5_headers, _raise_mt5_time_rule_error)
from agentic_fx.store.history_import import SeriesFetchError

HISTORY_ID_HEADER = "X-Bridge-History-Request-Id"
ERROR_CODE_HEADER = "X-Bridge-Error-Code"

TIMEOUT_SEC = 10.0
SPACING_FACTOR = 10.0
BUSY_WAIT_SEC = 5.0
BUSY_LIMIT_SEC = 60.0
#: 要求の間隔の下限 (応答の終わりから)
SYNC_SPACING_SEC = 5.0
IMPORT_SPACING_SEC = 1.0
#: 終端まで届かない応答を読み直す前に空ける時間
REREAD_WAIT_SEC = 5.0


class BridgeBusy(Exception):
    """bridge が履歴用の枠を別の要求に使っている (409)。"""


class RequestAbort(Exception):
    """この要求は失敗で、コマンド全体も終える。code は固定語。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def history_fetch(url: str, *, request: Callable | None = None,
                  timeout: float = TIMEOUT_SEC, history_id: bool = True) -> dict:
    """履歴用の枠・caller=history で 1 回要求し、応答の本文を返す。`history_id` を偽にすると枠の
    header を付けない (枠の無い口に使う)。

    409 は `BridgeBusy`、timeout・接続失敗・503 は `RequestAbort`、bridge の時刻規則の 503 は
    `BridgeTimeRuleMismatch` / `BridgeTimeUnverified`。それ以外の失敗の status は
    `httpx.HTTPStatusError` のまま上げる。URL・ヘッダは出さない。"""
    send = request or bridge_observe.bridge_get
    headers = _mt5_headers()
    if history_id:
        headers = {**headers, HISTORY_ID_HEADER: uuid.uuid4().hex}
    try:
        with bridge_observe.caller_scope("history"):
            response = send(url, headers=headers, timeout=timeout)
    except httpx.TimeoutException:
        raise RequestAbort("timeout") from None
    except (httpx.HTTPError, OSError):
        raise RequestAbort("bridge_unreachable") from None
    if response.status_code == 409:
        raise BridgeBusy()
    try:
        _raise_mt5_time_rule_error(response)
    except (BridgeTimeRuleMismatch, BridgeTimeUnverified):
        raise
    except httpx.HTTPStatusError:
        if response.status_code == 503:
            raise RequestAbort("bridge_unavailable") from None
        raise
    return response.json()


class RequestGate:
    """要求を単一 in-flight に絞り、間隔・409 の待ち・コマンドの終了を管理し、回数を数える。

    失敗した要求も、409 の待ちの要求も数える。`aborted` が立つと、以降は要求を出さずに同じ
    固定語の `SeriesFetchError` を上げる。"""

    def __init__(self, fetch: Callable[[str], dict], *, spacing: float = SYNC_SPACING_SEC,
                 monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 ready_check: Callable[[], bool] | None = None,
                 busy_wait: float = BUSY_WAIT_SEC, busy_limit: float = BUSY_LIMIT_SEC,
                 factor: float = SPACING_FACTOR):
        self._fetch = fetch
        self._spacing = spacing
        self._monotonic = monotonic
        self._sleep = sleep
        self._ready_check = ready_check
        self._busy_wait = busy_wait
        self._busy_limit = busy_limit
        self._factor = factor
        self._next_at: float | None = None
        self._last_end: float | None = None
        self.count = 0
        self.urls: set[str] = set()      # 1 操作で要求した窓 (読み直しは同じ URL なので 1 つ)
        self.aborted: str | None = None

    def _gap(self, elapsed: float) -> float:
        return max(self._spacing, self._factor * elapsed)

    def _abort(self, code: str) -> None:
        self.aborted = code
        raise SeriesFetchError(code)

    def _is_ready(self) -> bool:
        try:
            return bool(self._ready_check())
        except Exception:  # noqa: BLE001 - 読めなければ要求しない
            return False

    def reread_wait(self) -> None:
        """終端まで届かない応答を読み直す前の待ち。次の要求を、直前の応答の終わりから
        `REREAD_WAIT_SEC` 以上空ける (実際に待つのは次の要求の直前)。"""
        if self._last_end is not None:
            floor = self._last_end + REREAD_WAIT_SEC
            self._next_at = floor if self._next_at is None else max(self._next_at, floor)

    def __call__(self, url: str) -> dict:
        busy_until: float | None = None
        while True:
            if self.aborted is not None:
                raise SeriesFetchError(self.aborted)
            if self._next_at is not None:
                wait = self._next_at - self._monotonic()
                if wait > 0:
                    self._sleep(wait)
            if self._ready_check is not None and not self._is_ready():
                self._abort("not_ready")
            began = self._monotonic()
            self.count += 1
            self.urls.add(url)
            try:
                payload = self._fetch(url)
            except BridgeBusy:
                end = self._monotonic()
                self._last_end = end
                if busy_until is None:
                    busy_until = end + self._busy_limit
                self._next_at = end + max(self._busy_wait, self._gap(end - began))
                if self._next_at > busy_until:      # 待っても期限の後になる: 待たずに終える
                    self._abort("bridge_busy")
                continue
            except RequestAbort as exc:
                self._last_end = self._monotonic()
                self._abort(exc.code)
            except (BridgeTimeRuleMismatch, BridgeTimeUnverified) as exc:
                self._last_end = self._monotonic()
                self.aborted = ("time_rule_mismatch" if isinstance(exc, BridgeTimeRuleMismatch)
                                else "time_rule_unverified")
                raise
            except BaseException:
                end = self._monotonic()
                self._last_end = end
                self._next_at = end + self._gap(end - began)
                raise
            end = self._monotonic()
            self._last_end = end
            self._next_at = end + self._gap(end - began)
            return payload
