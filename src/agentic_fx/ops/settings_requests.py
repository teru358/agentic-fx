"""設定の反映の依頼: 作る前の検査、確認の材料、承認の照合。

候補の全文は行の `body` にだけ置き、一覧・応答・event・log には出さない。
検査は CLI や通信を使うので、DB の transaction と lane の外で行う。作る直前と、承認・交換の
直前には `current_mismatch` で前提をもう一度照合する。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agentic_fx.config import ConfigError, Settings, load_settings_text
from agentic_fx.core import unit_admission
from agentic_fx.core.contracts import NON_TERMINAL_STATUSES
from agentic_fx.setup import candidate_logs, settings_change, time_limit
from agentic_fx.setup import settings_exchange as exchange
from agentic_fx.setup.running_settings import RunningSettings
from agentic_fx.store import improve_waves
from agentic_fx.store import supervise_requests as store

from . import redactor

if TYPE_CHECKING:
    from agentic_fx.setup import checks, preflight

ROLES = ("trade", "improve")
#: 停止・`RestartSec` の待ち・起動を合わせた、保護が止まる見込みの秒数
PROTECTION_PAUSE_SECONDS = 40
#: 確認画面に全件を出せる差分の大きさ
MAX_CHANGES = 100
MAX_CHANGES_BYTES = 16 * 1024
_MAX_LISTED_MODELS = 50
#: 依頼を作る前の検査の全体の上限
PREPARE_LIMIT_SEC = 60.0
_POSITION_STATUSES = ("open", "protection_pending", "closing", "close_unknown")


LIMIT_MESSAGE = "検査が時間内に終わりませんでした"


class Refused(Exception):
    """依頼を作らない理由。`detail` に候補の値を入れない (頼まれたモデル名だけは返す)。"""

    def __init__(self, reason: str, detail: dict | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail or {}


@dataclass(frozen=True)
class Prepared:
    target: dict
    snapshot: dict
    body: str = field(repr=False)
    limit: time_limit.Limit


def cli_version(bin_value: str, *, run: Callable[..., Any] = time_limit.run) -> str | None:
    """CLI の `--version` の 1 行目。読めなければ None。"""
    # checks は端末の client に読ませない。client は ops の package を読む
    from agentic_fx.setup import checks

    path = checks.cli_candidate(bin_value, which=shutil.which)
    if path is None:
        return None
    try:
        done = run([path, "--version"], timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    lines = redactor.strip_controls(done.stdout.decode("utf-8", "replace")).split("\n")
    line = " ".join(lines[0].split())[:80]
    return redactor.redact_identifier(line) or None


def listing_of(settings: Settings, backend: str, model: str) -> checks.ModelAvailability:
    from agentic_fx.setup import checks

    return checks.check_model_availability(
        backend, model, base_url=settings.llama_swap.base_url,
        bin_path=(checks.cli_candidate(settings.runner.codex.bin, which=shutil.which)
                  or settings.runner.codex.bin))


def _run_check(*args: Any, **kwargs: Any) -> "preflight.CheckReport":
    # preflight は読み込む途中で ops を読むので、使うときに読む
    from agentic_fx.setup import preflight

    return preflight.run_check(*args, **kwargs)


@dataclass(frozen=True)
class Probes:
    """環境を見る部品。どれも時間の上限を持つ。"""
    check_restart: Callable[[], unit_admission.RestartCheck] = unit_admission.check_restart
    run_check: Callable[..., preflight.CheckReport] = _run_check
    availability: Callable[[Settings, str, str], checks.ModelAvailability] = listing_of
    version: Callable[[str], str | None] = cli_version
    exchange_supported: Callable[[Path], bool] = exchange.check_supported


def settings_path(root: Path) -> Path:
    return root / "config" / "settings.yaml"


def file_sha256(path: Path) -> str | None:
    """今の file の hash。読めないか、普通の file でなければ None (どの設定とも同じでない)。"""
    try:
        return exchange.digest(exchange.read_settings(path))
    except OSError:
        return None


class FileComparison:
    """設定 file が、動いている設定と違うか。

    コメントや空白だけの違いは反映するものが無いので、同じとみなす。読めない・検証に通らない
    file は違うとみなす。同じ内容は一度だけ解釈する。"""

    def __init__(self, path: Path, running: RunningSettings) -> None:
        self._path, self._running = path, running
        self._seen: tuple[str, bool] | None = None

    def differs(self) -> bool:
        return self.observe()[1]

    def observe(self) -> tuple[str | None, bool]:
        """(file の hash か None, 違うか)。どちらも同じ 1 回の読取りから決める。"""
        try:
            data = exchange.read_settings(self._path)
        except OSError:
            return None, True
        sha256 = exchange.digest(data)
        if sha256 == self._running.sha256:
            return sha256, False
        seen = self._seen
        if seen is None or seen[0] != sha256:
            self._seen = seen = (sha256, self._content_differs(data))
        return seen

    def _content_differs(self, data: bytes) -> bool:
        from agentic_fx.setup.settings_migrate import classify_schema_version

        try:
            with candidate_logs.withheld():
                text = data.decode("utf-8")
                if classify_schema_version(text)[0] != "match":
                    return True
                return bool(settings_change.diff_settings(
                    self._running.settings, load_settings_text(text)))
        except Exception:  # noqa: BLE001 -- 解釈できない file は、動いている設定と同じと言えない
            return True


def open_pairs(conn: sqlite3.Connection) -> list[str]:
    """終わっていない注文がある通貨。"""
    marks = ",".join("?" * len(NON_TERMINAL_STATUSES))
    return [row[0] for row in conn.execute(
        f"SELECT DISTINCT pair FROM orders WHERE status IN ({marks}) ORDER BY pair",
        tuple(str(status) for status in NON_TERMINAL_STATUSES))]


def open_positions(conn: sqlite3.Connection) -> int:
    marks = ",".join("?" * len(_POSITION_STATUSES))
    return conn.execute(f"SELECT COUNT(*) FROM orders WHERE status IN ({marks})",
                        _POSITION_STATUSES).fetchone()[0]


# ------------------------------------------------------------------ 作る前の検査

def _shown(value: Any) -> str | None:
    if value is settings_change.MISSING:
        return None
    if value is settings_change.HIDDEN:
        return settings_change.HIDDEN
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    # 見えない文字で別の値に見せられないように、表示できない字があれば全部を番号で出す
    return text if text.isprintable() else json.dumps(value, sort_keys=True, default=str)


def display_changes(changes: Iterable[settings_change.Change]) -> list[dict]:
    return [{"path": change.path, "old": _shown(change.old), "new": _shown(change.new),
             "financial": change.financial}
            for change in sorted(changes, key=lambda c: (not c.financial, c.path))]


def _allowed_changes(changes: dict[str, Any]) -> None:
    refused = sorted(set(changes) - settings_change.MCP_FIELDS)
    if refused:
        # 項目名は依頼した側の文。長いものや鍵の形はそのまま返さない
        raise Refused("not_allowed", {
            "paths": [redactor.redact_identifier(path)[:120] for path in refused[:20]],
            "allowed": sorted(settings_change.MCP_FIELDS)})


def unit_refusal(probes: Probes) -> tuple[str | None, bool]:
    check = probes.check_restart()
    return check.refusal, check.alerts


def _check_failed(report: preflight.CheckReport) -> Refused:
    return Refused("check_failed", {"findings": [
        {"code": code, "message": report.messages.get(code, code)} for code in report.fatal]})


def _changed_roles(changes: Iterable[settings_change.Change]) -> list[str]:
    paths = {change.path for change in changes}
    return [role for role in ROLES
            if {f"runner.{role}.backend", f"runner.{role}.model"} & paths]


def _models(candidate: Settings, roles: Iterable[str], probes: Probes,
            limit: time_limit.Limit) -> list[dict]:
    found = []
    for role in roles:
        choice = getattr(candidate.runner, role)
        backend, model = choice.backend, choice.model
        listed = probes.availability(candidate, backend, model)
        if listed.status == "unavailable":
            if listed.reason == "external_model":
                raise Refused("external_model")
            raise Refused("model_not_found", {
                "role": role, "backend": backend, "model": model,
                "models": list(listed.models[:_MAX_LISTED_MODELS]),
                "truncated": len(listed.models) > _MAX_LISTED_MODELS})
        version = (None if backend == "local"
                   else probes.version(getattr(candidate.runner, backend).bin))
        limit.check()
        found.append({"role": role, "backend": backend, "model": model, "cli_version": version,
                      "listed": listed.status, "listed_reason": listed.reason})
    return found


def prepare(root: Path, running: RunningSettings, changes: dict[str, Any] | None, *,
            pairs: Iterable[str], probes: Probes, stop: threading.Event | None = None,
            limit_sec: float = PREPARE_LIMIT_SEC) -> Prepared:
    """候補を作って検査する。作れなければ `Refused`。DB も設定 file も書かない。"""
    limit = time_limit.Limit(limit_sec, stop)
    try:
        with candidate_logs.withheld(), time_limit.within(limit):
            return _prepare(root, running, changes, tuple(pairs), probes, limit)
    except time_limit.LimitReached:
        raise _limit_reached() from None


def _limit_reached() -> Refused:
    return Refused("check_failed", {"findings": [
        {"code": "startup_check_failed", "message": LIMIT_MESSAGE}]})


def _prepare(root, running, changes, pairs, probes, limit) -> Prepared:
    if changes is not None:
        _allowed_changes(changes)
    refusal, alerts = unit_refusal(probes)
    if refusal is not None:
        raise Refused(refusal)
    path = settings_path(root)
    try:
        data = exchange.read_settings(path)
        text = data.decode("utf-8")
    except (OSError, UnicodeError):
        from agentic_fx.setup.preflight import FATAL_CODES

        first = "" if changes is None else "。先に config/settings.yaml を直してください"
        raise Refused("check_failed", {"findings": [
            {"code": "settings_invalid",
             "message": FATAL_CODES["settings_invalid"] + first}]}) from None
    if changes is not None and not probes.exchange_supported(path):
        raise Refused("exchange_unsupported")
    edited = settings_change.candidate_text(text, changes)
    if not edited.ok:
        raise Refused("edit_refused", {"code": edited.code})
    body = edited.text
    try:
        candidate = load_settings_text(body)
    except (ConfigError, ValueError, RecursionError):  # 解釈器が落ちる file もある
        raise _check_failed(probes.run_check(root, unit_env=True, settings_text=body)) from None
    diff = settings_change.diff_settings(running.settings, candidate)
    reason = settings_change.refusal(diff, current=running.settings, candidate=candidate,
                                     open_pairs=pairs)
    if reason is not None:
        raise Refused(reason)
    shown = display_changes(diff)
    if (len(shown) > MAX_CHANGES
            or len(json.dumps(shown, ensure_ascii=False).encode()) > MAX_CHANGES_BYTES):
        raise Refused("diff_too_large")
    report = probes.run_check(root, unit_env=True, settings_text=body,
                              running_bridge_url=running.settings.datafeed.mt5.bridge_url)
    limit.check()  # 打ち切られた検査は、ほかの失敗に見える
    if not report.ok:
        raise _check_failed(report)
    models = _models(candidate, _changed_roles(diff), probes, limit)
    paths = [change["path"] for change in shown]
    warnings = [] if alerts else ["no_failure_alert"]
    if changes is not None and set(paths) - set(changes):
        warnings.append("includes_direct_edits")
    schedule = None
    if {"schedule.improve", "schedule.improve_at", "display_timezone"} & set(paths):
        schedule = {"cadence": candidate.schedule.improve, "at": candidate.schedule.improve_at,
                    "display_timezone": candidate.display_timezone}
    return Prepared(
        target={"mode": "file" if changes is None else "changes", "paths": paths},
        snapshot={"candidate_sha256": exchange.digest(body),
                  "base_sha256": exchange.digest(data), "running_sha256": running.sha256,
                  "pairs": list(candidate.pairs), "changes": shown, "models": models,
                  "warnings": warnings, "schedule": schedule},
        body=body, limit=limit)


def admission_refusal(conn: sqlite3.Connection, now: datetime) -> tuple[str | None, int | None]:
    """受付と作成の両方で見る、DB だけで決まる断る理由と、既にある依頼の番号。"""
    existing = store.open_settings_apply(conn)
    if existing is not None:
        return "already_waiting", existing["id"]
    if store.waiting_count(conn) >= store.WAITING_LIMIT:
        return "too_many_waiting", None
    if store.recent_applies(conn, now) >= store.APPLY_LIMIT:
        return "too_many_applies", None
    return None, None


def create(conn: sqlite3.Connection, prepared: Prepared, reason_text: str, *,
           running: RunningSettings, root: Path, now: datetime) -> int:
    """transaction の中で呼ぶ。検査の間に前提が変わっていれば `Refused`。"""
    if prepared.limit.left() <= 0:  # 検査の後、書込みの順番を待つ間に切れることがある
        raise _limit_reached()
    reason, _existing = admission_refusal(conn, now)
    if reason is not None:
        raise Refused(reason)
    if file_sha256(settings_path(root)) != prepared.snapshot["base_sha256"]:
        raise Refused("edit_refused", {"code": "file_changed"})
    if _drops_open_pair(conn, running, prepared.snapshot):
        raise Refused("open_pair_missing")
    return store.create(conn, kind=store.KIND_SETTINGS_APPLY,
                        target_key=store.KIND_SETTINGS_APPLY, target=prepared.target,
                        snapshot=prepared.snapshot, body=prepared.body,
                        reason_text=reason_text, now=now)


# ------------------------------------------------------------------ 照合

def _drops_open_pair(conn, running: RunningSettings, snapshot: dict) -> bool:
    return bool(set(open_pairs(conn)) & set(running.settings.pairs) - set(snapshot["pairs"]))


def current_mismatch(conn: sqlite3.Connection, row: sqlite3.Row, *,
                     running: RunningSettings, root: Path) -> str | None:
    """依頼を作った時から前提が変わっていれば、無効にする理由の語。"""
    snapshot = json.loads(row["snapshot_json"])
    if (running.sha256 != snapshot["running_sha256"]
            or exchange.digest(row["body"]) != snapshot["candidate_sha256"]
            or _drops_open_pair(conn, running, snapshot)):
        return "target_changed"
    if file_sha256(settings_path(root)) != snapshot["base_sha256"]:
        return "file_changed"
    return None


# ------------------------------------------------------------------ 確認の材料

def _next_improve(conn: sqlite3.Connection, schedule: dict, now: datetime) -> str:
    """次に改善が始まる予定の時刻。

    今の期の分がまだなら、起動の直後に始まる。先の時刻を見せると誤るので、過ぎた予定を返す。"""
    from agentic_fx.core.scheduler import latest_scheduled_occurrence, period_key_of

    step = timedelta(days=1 if schedule["cadence"] == "daily" else 7)
    latest, coming = (latest_scheduled_occurrence(moment, **schedule)
                      for moment in (now, now + step))
    key = period_key_of(latest, cadence=schedule["cadence"])
    consumed = improve_waves.period_consumed(conn, period_key=key)
    return (coming if consumed else latest).astimezone(timezone.utc).isoformat()


def material_parts(conn: sqlite3.Connection, row: sqlite3.Row, *, now: datetime,
                   improve: "tuple[bool, bool] | None") -> dict:
    """`improve` は (改善が走行中か, 繰り返しか指示が続いているか)。None なら読めていない。"""
    snapshot = json.loads(row["snapshot_json"])
    effects, unreadable = ["restarts_afx"], []
    try:
        effects.append(f"open_positions={open_positions(conn)}")
    except sqlite3.Error:
        unreadable.append("orders")
    effects.append(f"protection_pause_seconds={PROTECTION_PAUSE_SECONDS}")
    if improve is None:
        unreadable.append("improve_state")
    else:
        running, repeating = improve
        effects += ["waits_for_improve"] if running else []
        effects += ["ends_improve_repeat_after_run"] if repeating else []
    if snapshot["schedule"] is not None:
        try:
            coming = _next_improve(conn, snapshot["schedule"], now)
        except (sqlite3.Error, ValueError):
            unreadable.append("next_improve")
        else:
            effects.append(f"next_improve_at={coming}")
    # 値の表示は JSON の書き方なので、同じ文の値とは取り違えない
    if any(settings_change.HIDDEN in (change["old"], change["new"])
           for change in snapshot["changes"]):
        unreadable.append("changes")
    if snapshot["models"]:
        effects.append("checks_model_before_apply")
    return {"effects": effects, "warnings": list(snapshot["warnings"]),
            "unreadable": unreadable,
            "extra": {"changes": snapshot["changes"], "models": snapshot["models"]}}
