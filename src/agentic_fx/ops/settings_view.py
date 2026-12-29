"""健康状態と設定の応答に出す、設定の反映の有無と使えるモデル。

一覧は CLI や通信で取るので、裏の thread だけが取り、応答は手元の結果を返す。
"""
from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from agentic_fx.config import day_close_before
from agentic_fx.setup import checks, last_good, settings_change, time_limit
from agentic_fx.setup.running_settings import RunningSettings
from agentic_fx.store import alert_state

from . import settings_requests as requests

_log = logging.getLogger(__name__)

LISTING_FRESH_SEC = 300.0
#: 設定の応答が、取り直しを待つ上限。health は待たない
CONFIG_WAIT_SEC = 5.0
_FETCH_LIMIT_SEC = 15.0
_MAX_SHOWN = 50
_CATALOGUE = {"local": "llama_swap", "opencode": "llama_swap", "codex": "codex"}


def _fetch(settings, catalogue: str) -> checks.CheckResult:
    # 少しずつ届く応答で、裏の thread が次の取り直しを塞がないようにする
    with time_limit.within(time_limit.Limit(_FETCH_LIMIT_SEC)):
        if catalogue == "llama_swap":
            return checks.list_llama_swap_models(settings.llama_swap.base_url,
                                                 fetch=time_limit.get)
        bin_value = settings.runner.codex.bin
        return checks.list_codex_models(
            bin_path=checks.cli_candidate(bin_value, which=shutil.which) or bin_value)


class SettingsView:
    def __init__(self, root: Path, running: RunningSettings, *,
                 connect: Callable[[], sqlite3.Connection], clock: Callable[[], datetime],
                 fetch=None, version=requests.cli_version,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._running = running
        self._file = requests.FileComparison(requests.settings_path(Path(root)), running)
        self._connect, self._clock = connect, clock
        self._fetch, self._version, self._monotonic = fetch or _fetch, version, monotonic
        self._lock = threading.Lock()
        self._listings: dict[str, checks.CheckResult] = {}
        self._read_at: float | None = None
        self._refreshing: threading.Thread | None = None
        self._missing: dict[str, bool] = {}

    # ---------------------------------------------------------------- 応答

    def faults(self) -> list[dict]:
        found = self._file_faults()
        with self._lock:
            missing = [role for role in requests.ROLES if self._missing.get(role)]
        for role in missing:
            choice = getattr(self._running.settings.runner, role)
            found.append({"code": "model_unavailable", "role": role, "backend": choice.backend,
                          "model": choice.model})
        return found

    def _file_faults(self) -> list[dict]:
        (current, differs), fallback = self._file.observe(), self._running.fallback
        if not differs:
            return []
        if fallback is None:
            return [{"code": "settings_not_applied"}]
        if current != fallback.failed_sha256:
            return [{"code": "settings_not_applied", "new_trades_stopped": True}]
        return [{"code": "settings_fallback", "new_trades_stopped": True,
                 "reason": last_good.reason_text(fallback.reasons),
                 "recorded_at": fallback.recorded_at.isoformat()}]

    def refresh(self, wait_sec: float = CONFIG_WAIT_SEC) -> None:
        """古い一覧を裏で取り直し、上限まで待つ。"""
        thread = self._refresh_if_old()
        if thread is not None:
            thread.join(max(0.0, min(wait_sec, CONFIG_WAIT_SEC)))

    def model_availability(self, backend: str, model: str, *,
                           wait_sec: float = CONFIG_WAIT_SEC) -> checks.ModelAvailability:
        """`afx_config` と同じ一覧で、モデルが使えるかを見る。"""
        self.refresh(wait_sec)
        with self._lock:
            listing = self._listings.get(_CATALOGUE.get(backend))
        return checks.model_availability(backend, model, listing=listing)

    def config(self) -> dict:
        with self._lock:
            listings = dict(self._listings)
        return {"applied": self._applied(), "values": self._values(),
                "day_close_before_min": self._day_close_minutes(),
                "models": {backend: self._shown(listings.get(_CATALOGUE.get(backend)),
                                                backend in _CATALOGUE)
                           for backend in ("local", "codex", "opencode", "claude")}}

    def _applied(self) -> bool:
        return not self._file.differs()

    def _day_close_minutes(self) -> dict:
        """銘柄ごとの精算の時刻 (区切りの何分前か)。MCP からは変えられないので values と分ける。"""
        settings = self._running.settings
        return {pair: int(day_close_before(settings.risk.pair_rules.get(pair)).total_seconds() // 60)
                for pair in sorted({*settings.pairs, *settings.risk.pair_rules})}

    def _values(self) -> dict:
        values = {}
        for path in sorted(settings_change.MCP_FIELDS):
            value = self._running.settings
            for part in path.split("."):
                value = getattr(value, part)
            values[path] = value
        return values

    @staticmethod
    def _shown(listing, listed_backend: bool) -> dict:
        if not listed_backend:
            return {"status": "not_listed", "models": [], "truncated": False}
        if listing is None or listing.result != "ok":
            return {"status": "unavailable", "models": [], "truncated": False}
        models = list(listing.params.get("models", ()))
        return {"status": "listed", "models": models[:_MAX_SHOWN],
                "truncated": len(models) > _MAX_SHOWN or bool(listing.params.get("truncated"))}

    # ---------------------------------------------------------------- 一覧

    def _refresh_if_old(self) -> threading.Thread | None:
        with self._lock:
            if self._refreshing is not None and self._refreshing.is_alive():
                return self._refreshing
            if (self._read_at is not None
                    and self._monotonic() - self._read_at < LISTING_FRESH_SEC):
                return None
            thread = threading.Thread(target=self._refresh, daemon=True,
                                      name="afx-model-listing")
            try:
                thread.start()
            except RuntimeError:
                return None
            self._refreshing = thread
            return thread

    def _refresh(self) -> None:
        for catalogue in ("llama_swap", "codex"):
            self._read(catalogue)
        with self._lock:
            self._read_at = self._monotonic()

    def _read(self, catalogue: str) -> None:
        try:
            listing = self._fetch(self._running.settings, catalogue)
        except Exception as exc:  # noqa: BLE001 -- 一覧が取れなくても応答と起動は続ける
            _log.warning("model listing failed catalogue=%s error=%s", catalogue,
                         type(exc).__name__)
            return
        with self._lock:
            self._listings[catalogue] = listing
            for role in requests.ROLES:
                choice = getattr(self._running.settings.runner, role)
                if _CATALOGUE.get(choice.backend) != catalogue:
                    continue
                status = checks.model_availability(choice.backend, choice.model,
                                                   listing=listing).status
                # 「不明」は、前に分かったことを消さない
                if status != "unknown":
                    self._missing[role] = status == "unavailable"

    # ---------------------------------------------------------------- 起動の後

    def check_after_start(self) -> None:
        """CLI の版かモデルの選択が前の起動と違えば、選んであるモデルが残っているかを見る。

        裏の thread で呼ぶ。使えると分かった組だけを覚えるので、無い間は起動のたびに見る。"""
        try:
            conn = self._connect()
            try:
                self._check(conn)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 -- 知らせのための確認で daemon を止めない
            _log.warning("model check after start failed error=%s", type(exc).__name__)

    def _check(self, conn: sqlite3.Connection) -> None:
        try:
            known = json.loads(alert_state.get(conn, alert_state.MODEL_CHECK_KEY) or "{}")
        except ValueError:
            known = {}
        known = known if isinstance(known, dict) else {}
        current, read = {}, set()
        for role in requests.ROLES:
            choice = getattr(self._running.settings.runner, role)
            version = (None if choice.backend == "local" else
                       self._version(getattr(self._running.settings.runner, choice.backend).bin))
            current[role] = [choice.backend, choice.model, version]
            catalogue = _CATALOGUE.get(choice.backend)
            if known.get(role) == current[role] or catalogue is None or catalogue in read:
                continue
            read.add(catalogue)
            self._read(catalogue)
        with self._lock:
            kept = {role: value for role, value in current.items()
                    if known.get(role) == value or self._missing.get(role) is False}
        if kept != known:
            alert_state.set(conn, alert_state.MODEL_CHECK_KEY, json.dumps(kept),
                            now=self._clock())
