"""稼働中の daemon が状態ファイルを読めているかの観測結果。

読めない間は新規発注・指値約定・判断の起動を止める側に倒す (`state_fn` へ合流する)。
最後に正常に動いた設定の控えで起動し、設定 file がそれと違う間も、同じ所で止める。
建玉の保護・決済・期限切れ・取消は state を読まないので止めない。
"""
from __future__ import annotations

import logging
import threading
from typing import Callable

from agentic_fx._safe_error import safe_error_text
from agentic_fx.store.state import (
    StateLockCancelled, StateLockTimeout, StateMissing, StateStore)

_log = logging.getLogger("agentic_fx.app_state_health")

UNOBSERVED = "unobserved"
OK = "ok"
MISSING = "missing"
UNREADABLE = "unreadable"

# `state_fn` が ok 以外のときに返す値。データ停止の語彙とは分ける。
UNAVAILABLE_STATE = "app_state_unavailable"
SETTINGS_HOLD_STATE = "settings_fallback"


def classify_state_failure(exc: Exception, previous: str) -> str:
    """読取の例外から観測値を決める。status もこの関数を使う。

    順序が意味を持つ。lock の期限・中止は「読めなかった」ではなく「待たなかった」
    なので前回の値のまま。`LockUnavailable` は `StateError` の子だが lock を開けない
    故障なので unreadable。消失の判定は読取そのものの `FileNotFoundError` だけ。
    """
    if isinstance(exc, (StateLockTimeout, StateLockCancelled)):
        return previous
    if isinstance(exc, StateMissing):
        return MISSING
    return UNREADABLE


class AppStateHealth:
    """状態ファイルの観測値。tick が書き、sweep・status 等の別 thread が読む。"""

    def __init__(self, store: StateStore, *,
                 note: Callable[[str, str, str], None] | None = None,
                 settings_differ: Callable[[], bool] | None = None) -> None:
        self._store = store
        self._note = note
        #: 控えで起動したときだけ渡す。設定 file が動いている設定と違うか
        self._settings_differ = settings_differ
        self._settings_hold = settings_differ is not None
        self._lock = threading.Lock()
        self._value = UNOBSERVED

    @property
    def value(self) -> str:
        with self._lock:
            return self._value

    @property
    def ok(self) -> bool:
        return self.value == OK

    def gate(self, data_state: Callable[[], str]) -> Callable[[], str]:
        """`ok` なら `data_state()`、それ以外 (観測前を含む) は停止を返す関数。"""
        def fn() -> str:
            if not self.ok:
                return UNAVAILABLE_STATE
            # 止まる理由が両方あれば、データの停止を伝える
            state = data_state()
            return SETTINGS_HOLD_STATE if state == "ready" and self._settings_hold else state
        return fn

    def _observe_settings(self) -> None:
        if self._settings_differ is None:
            return
        try:
            self._settings_hold = bool(self._settings_differ())
        except Exception as e:  # noqa: BLE001 — 比べられなければ止めたままにする
            self._settings_hold = True
            _log.warning("settings comparison failed: %s", type(e).__name__)

    def observe(self) -> str:
        """lock を待たずに 1 回読み、観測値を更新して返す。例外は外へ出さない。"""
        self._observe_settings()
        try:
            self._store.load(deadline=self._store._monotonic())
            new = OK
            detail = ""
        except Exception as e:  # noqa: BLE001 — 漏れると建玉の保護まで飛ぶ
            with self._lock:
                previous = self._value
            new = classify_state_failure(e, previous)
            try:
                detail = safe_error_text(e)
            except Exception:  # noqa: BLE001 — 文面の組立の失敗で観測を落とさない
                detail = type(e).__name__
        with self._lock:
            old = self._value
            self._value = new
        if new != old:
            self._record(old, new, detail)
        return new

    def _record(self, old: str, new: str, detail: str) -> None:
        # 起動直後の最初の ok は遷移として残さない (故障でも回復でもない)。
        if self._note is None or (old == UNOBSERVED and new == OK):
            return
        try:
            self._note(old, new, detail)
        except Exception as e:  # noqa: BLE001 — 観測は best effort
            _log.warning("app state health note failed: %s", safe_error_text(e))
