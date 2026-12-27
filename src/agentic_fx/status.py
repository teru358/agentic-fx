"""Read-only, offline instance status for the local CLI."""
from __future__ import annotations

import errno
import fcntl
import json
import os
import sqlite3
import stat
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from agentic_fx import status_history
from agentic_fx.config import load_settings_text
from agentic_fx.core.contracts import SystemClock
from agentic_fx.core.display_time import convert_or_raw, display_header
from agentic_fx.display_tz import display_timezone_from_text, region_name_warning
from agentic_fx.ops import bot_health, state_error_view
from agentic_fx.ops.contracts import Principal
from agentic_fx.ops.keys import key_dir, key_file_name
from agentic_fx.loops import econ_signal_report
from agentic_fx.ops.redactor import redact
from agentic_fx.ops.tail import tail_lines
from agentic_fx.ops_setup.stages import InvalidState, read_marker, read_stage
from agentic_fx.setup.pending_facts import collect_pending_facts
from agentic_fx.setup.pending_steps import pending_steps
from agentic_fx.setup.pending_text import render_pending_step
from agentic_fx.setup.unit import UNIT_NAME, default_unit_dir, linger_state
from agentic_fx.store import approvals, missions
from agentic_fx.store.db import connect_observer_readonly
from agentic_fx.store.history_fetch_lock import FETCH_LOCK_FILE
from agentic_fx.store.plugin_deploy_ops import count_open_readonly
from agentic_fx.store.setup_marker import setup_marker_present
from agentic_fx.store.setup_record import read_setup_record
from agentic_fx.store.state import parse_state
from agentic_fx.tools import plugin_loader

_UNIT_WORDS = frozenset(("active", "activating", "deactivating", "inactive", "failed"))
_NOTE = "note: この表示は観測時点の情報です。複数データ源の原子的 snapshot ではありません。"


def probe_instance_lock(root: Path) -> str:
    """Return the one-shot shared-lock observation without creating a file."""
    return _probe_lock(Path(root) / "data" / "instance.lock")


def probe_fetch_lock(root: Path) -> str:
    """履歴の取得 (手動の同期など) が動いているか。lock file が無ければ、まだ誰も取得していない。"""
    return _probe_lock(Path(root) / "data" / FETCH_LOCK_FILE, missing="free")


def _probe_lock(path: Path, *, missing: str = "unknown") -> str:
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return missing
    except OSError:
        return "unknown"
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return "locked"
        except OSError as error:
            if error.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return "locked"
            return "unknown"
        fcntl.flock(fd, fcntl.LOCK_UN)
        return "free"
    finally:
        os.close(fd)


def _state_path(root: Path) -> Path:
    return Path(root) / "data" / "state" / "app_state.json"


def read_state(root: Path, *, sleep: Callable[[float], None] = time.sleep,
               monotonic: Callable[[], float] = time.monotonic) -> str:
    """Read state under its shared lock without ever creating the lock file."""
    path = _state_path(root)
    if not path.parent.exists():
        return "clear"
    fd: int | None = None
    try:
        try:
            fd = os.open(str(path) + ".lock", os.O_RDONLY)
        except FileNotFoundError:
            fd = None
        except OSError:
            return "unavailable"
        if fd is not None:
            deadline = monotonic() + 1.0
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if monotonic() >= deadline:
                        return "unavailable"
                    sleep(0.05)
                except OSError:
                    return "unavailable"
        marker = Path(str(path) + ".reset-in-progress")
        try:
            os.lstat(marker)
        except FileNotFoundError:
            marker_present = False
        except OSError:
            marker_present = True
        else:
            marker_present = True
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return "latched" if marker_present else "clear"
        state = parse_state(json.loads(raw))
        return "latched" if state.kill_switch_latched or marker_present else "clear"
    except Exception:  # noqa: BLE001 - any unreadable state is one unavailable observation
        return "unavailable"
    finally:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


UNKNOWN_HOLDER = "unknown (daemon 稼働中とみられる)"


def _state_file_absent(root: Path) -> bool:
    """状態ファイルが無いと確かめられたときだけ真。親 dir ごと無いのも含む。読めない・権限不足は偽。"""
    try:
        os.lstat(_state_path(root))
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _installed_without_state(root: Path) -> bool:
    """導入の確認記録があり、導入中の印が無いのに状態ファイルが無い。

    DB の有無では分けない (導入前の `afx history sync` も DB を作る)。"""
    try:
        if read_setup_record(root).state != "ok" or setup_marker_present(root):
            return False
    except Exception:  # noqa: BLE001 - 判定できなければ今の表示のまま
        return False
    return _state_file_absent(root)


def _locked_by(root: Path) -> str:
    setup = setup_marker_present(root)
    try:
        marker = read_marker(root)
    except Exception:  # noqa: BLE001 - diagnostic marker reader
        marker = {}
    if marker is None:
        return "setup" if setup else UNKNOWN_HOLDER
    feature = marker.get("feature") if isinstance(marker, dict) else None
    enroll = f"enroll:{feature}" if isinstance(feature, str) and feature else "enroll:unknown"
    return enroll + "+setup" if setup else enroll


def _has_operator_key(root: Path) -> bool:
    directory = key_dir(root)
    for principal in (Principal.OPERATOR, Principal.APPROVER):
        try:
            os.lstat(directory / key_file_name(principal))
        except OSError:
            continue
        return True
    return False


def _locked_next(root: Path | None, locked_by: str) -> str:
    if locked_by == "setup":
        return "afx init の完了を待ってから afx status"
    if locked_by.startswith("enroll:unknown"):
        return "afx ops の有効化の完了を待ってから afx status"
    if locked_by.startswith("enroll:"):
        return f"afx ops {locked_by.split(':', 1)[1].split('+', 1)[0]} status"
    if root is None or _has_operator_key(root):
        return "afx ctl status"
    return "journalctl --user -u afx.service (operator の鍵が無いため afx ctl status は使えません)"


def _root_line(root: Path | None) -> tuple[str, ...]:
    return () if root is None else (f"root: {os.path.abspath(root)}",)


def render_locked(locked_by: str, *, root: Path | None = None, history: tuple[str, ...] = (),
                  tz: str | None = None) -> str:
    """locked の固定 6 行。`history` を渡す (保持者が unknown のときだけ) と、表示 tz の行と
    評価履歴ブロックを `locked-by` と note の間に足す。"""
    header = () if tz is None else (display_header(tz),)
    return "\n".join(("agentic-fx offline status", *_root_line(root), *header, "instance: locked",
                      f"locked-by: {locked_by}", *history, _NOTE,
                      f"next: {_locked_next(root, locked_by)}")) + "\n"


def _locked_history(root: Path, now: datetime | None) -> tuple[str, tuple[str, ...]]:
    """unknown の locked 向けの評価履歴。設定を 1 度読み、now を 1 度固定し、`mode=ro` 強制の
    履歴専用接続を 1 度だけ開いて必ず閉じる。送出せず、読めなければ固定理由の行になる。"""
    state, raw = _settings_text(root)
    tz = display_timezone_from_text(raw)
    when = SystemClock().now() if now is None else now
    conn: sqlite3.Connection | None = None
    try:
        _state, settings = _parse_settings(state, raw)
        reason = None
        if settings is not None:
            db_path, kind = _observer_db_path(root)
            if kind == "file":
                try:
                    conn = connect_observer_readonly(db_path, force_ro=True)
                except Exception:  # noqa: BLE001 - not creating or repairing: report only
                    conn = None
            if conn is None:
                reason = status_history.ReasonCode.DATABASE_UNAVAILABLE
        history = status_history.collect(root, settings, conn, tz, when, unavailable_reason=reason,
                                        lock_state=probe_fetch_lock(root))
        return tz, status_history.render(history, tz)
    except Exception:  # noqa: BLE001 - history is fail-soft; locked info is always shown
        return tz, status_history.render(status_history.unavailable(
            when, status_history.ReasonCode.HISTORY_CHECK_UNAVAILABLE), tz)
    finally:
        if conn is not None:
            conn.close()


@dataclass(frozen=True)
class StatusData:
    instance: str
    setup: str
    settings: str
    unit: tuple[str, str, str]
    ops: tuple[str, str, str, str]
    state: str
    database: str
    mission: str
    approvals: str
    deploy_ops: str
    activity: str
    steps: tuple[str, ...] | None
    unavailable: bool
    display_timezone: str = "UTC"
    warnings: tuple[str, ...] = ()
    econ: tuple[str, ...] = ()
    history: status_history.HistoryStatus | None = None
    bot_health: tuple[str, ...] = ()

    @property
    def evaluation_history(self) -> tuple[str, ...]:
        return () if self.history is None else status_history.render(
            self.history, self.display_timezone)


def _settings_text(root: Path) -> tuple[str, str | None]:
    """設定ファイルを 1 度だけ読む。(state, 本文)。読めなければ本文は None。"""
    try:
        return "ok", (Path(root) / "config" / "settings.yaml").read_text(encoding="utf-8")
    except FileNotFoundError:
        return "missing", None
    except (OSError, UnicodeDecodeError):
        return "invalid", None


def _parse_settings(state: str, raw: str | None) -> tuple[str, Any | None]:
    if raw is None:
        return state, None
    from agentic_fx.setup import candidate_logs
    from agentic_fx.setup.settings_migrate import classify_schema_version
    try:
        version_state, _ = classify_schema_version(raw)
        if version_state == "old":
            return "settings_schema_old", None
        if version_state == "new":
            return "settings_schema_new", None
        with candidate_logs.withheld():  # daemon が使っていない file かもしれない
            return "ok", load_settings_text(raw)
    except Exception:  # noqa: BLE001 - validation is display-only
        return "invalid", None


def _settings(root: Path) -> tuple[str, Any | None]:
    return _parse_settings(*_settings_text(root))


def _unit(run: Callable[..., Any], unit_path: Path) -> tuple[tuple[str, str, str], bool]:
    try:
        installed = "installed" if unit_path.is_file() else "missing"
    except OSError:
        installed = "missing"
    unavailable = False
    try:
        active_result = run(["systemctl", "--user", "is-active", UNIT_NAME], capture_output=True,
                            text=True, timeout=10)
        state = str(getattr(active_result, "stdout", "")).strip()
        active = state if state in _UNIT_WORDS else "unknown"
    except FileNotFoundError:
        active = "unknown"
    except Exception:  # noqa: BLE001 - the injected runner is an observation source
        active, unavailable = "unknown", True
    try:
        linger = {"yes": "enabled", "no": "disabled"}.get(linger_state(run), "unknown")
    except Exception:  # noqa: BLE001 - the injected runner is an observation source
        linger, unavailable = "unknown", True
    return (installed, active, linger), unavailable


def _ops(root: Path) -> tuple[tuple[str, str, str, str], bool]:
    values: list[str] = []
    bad = False
    for feature in ("bot", "web", "notify"):
        try:
            stage = read_stage(root, feature, missing_ok=True)
            values.append("missing" if stage is None else str(stage.get("stage", "invalid")))
        except InvalidState:
            values.append("invalid")
        except Exception:  # noqa: BLE001 - each stage is fail-soft
            values.append("unavailable")
            bad = True
    try:
        marker = read_marker(root)
        marker_value = "none" if marker is None else (str(marker.get("feature")) if marker else "invalid")
    except Exception:  # noqa: BLE001
        marker_value, bad = "unavailable", True
    return (values[0], values[1], values[2], marker_value), bad


def _observer_db_path(root: Path) -> tuple[Path, str]:
    """Return the database path and `missing`, `file` or `other`, following symlinks."""
    db_path = Path(root) / "data" / "agentic.db"
    try:
        mode = os.stat(db_path).st_mode
    except FileNotFoundError:
        try:
            os.lstat(db_path)
        except FileNotFoundError:
            return db_path, "missing"
        except OSError:
            return db_path, "other"
        return db_path, "other"
    except OSError:
        return db_path, "other"
    return db_path, "file" if stat.S_ISREG(mode) else "other"


def _shown_time(value: object, tz: str) -> str:
    """A stored UTC instant in the display zone; unconvertible values stay as written."""
    return convert_or_raw(value, tz)


def _database(db_path: Path, kind: str, conn: sqlite3.Connection | None,
              tz: str = "UTC") -> tuple[tuple[str, str, str, str], bool]:
    if kind == "missing":
        return ("missing", "none", "0", "none"), False
    unavailable = ("unavailable", "unavailable", "unavailable", "unavailable")
    if conn is None:
        return unavailable, True
    try:
        rows = missions.recent(conn, 1)
        mission = (f"#{rows[0]['id']} "
                   f"{econ_signal_report.display_mission_status(rows[0].get('state', rows[0].get('status', 'unknown')))} at "
                   f"{_shown_time(rows[0].get('started_at', rows[0].get('created_at', 'unknown')), tz)}"
                   if rows else "none")
    except Exception:  # noqa: BLE001
        mission = "unavailable"
    try:
        approval_count = str(len(approvals.pending(conn)))
    except Exception:  # noqa: BLE001
        approval_count = "unavailable"
    try:
        deploy_count = count_open_readonly(db_path, opener=connect_observer_readonly)
    except Exception:  # noqa: BLE001
        deploy_count = None
    deploy = "unavailable" if deploy_count is None else ("none" if deploy_count == 0 else str(deploy_count))
    lines = (mission, approval_count, deploy)
    if all(line == "unavailable" for line in lines):
        return unavailable, True
    return ("ok", *lines), "unavailable" in lines


def _econ(conn: sqlite3.Connection | None, tz: str = "UTC") -> tuple[str, ...]:
    """signal 採否・abandoned の集計行。daemon の容量算定と worker は持たないので出さない。
    読めなければ 1 行 unavailable で、他の source の判定には影響させない。"""
    if conn is None:
        return ()
    try:
        econ = econ_signal_report.econ_signal_status(
            conn, now=SystemClock().now(), capacity=None, worker=None)
        econ.pop("slice_capacity", None)
        econ.pop("slice_worker", None)
        if all(econ[key] is None for key in ("abandoned", "decisions")):
            return ("econ signal: unavailable",)
        return tuple(econ_signal_report.format_econ_lines(econ, tz))
    except Exception:  # noqa: BLE001 - optional detail must not suppress status
        return ("econ signal: unavailable",)


def _activity(root: Path, tz: str = "UTC") -> tuple[str, bool]:
    try:
        result = tail_lines(Path(root) / "logs" / "activity.log", 1)
        if not result.lines:
            return "none", False
        fields = result.lines[-1].split("\t")
        if len(fields) < 3:
            return "unavailable", True
        head = [redact(field) for field in fields[:3]]
        head[0] = _shown_time(head[0], tz)
        return " ".join(head)[:200], False
    except Exception:  # noqa: BLE001 - log is a separate source
        return "unavailable", True


def _pending(root: Path, instance: str, settings: Any | None,
             conn: sqlite3.Connection | None) -> tuple[tuple[str, ...] | None, bool]:
    try:
        deployed: tuple[Any, ...] = ()
        plugins_dir = Path(root) / "plugins"
        if settings is not None and conn is not None and plugins_dir.is_dir():
            deployed = tuple(plugin_loader.approved_plugins(
                conn, plugins_dir, settings=settings).inventory.metas)
        facts = collect_pending_facts(root, settings, conn, deployed_plugins=deployed,
                                      clock=SystemClock(), service_active=False if instance == "free" else None)
        return tuple(render_pending_step(step) for step in pending_steps(facts, for_status=True)), False
    except Exception:  # noqa: BLE001 - optional facts must not suppress status
        return None, True


def collect_status(root: Path, *, run: Callable[..., Any] = subprocess.run,
                   unit_path: Path | None = None, instance: str | None = None,
                   now: datetime | None = None) -> StatusData:
    """Collect independent local observations for a non-locked instance."""
    instance = probe_instance_lock(root) if instance is None else instance
    try:
        setup_state, setup_bad = read_setup_record(root).state, False
    except Exception:  # noqa: BLE001 - each source is independent
        setup_state, setup_bad = "unavailable", True
    settings_text_state, settings_raw = _settings_text(root)
    settings_state, settings_value = _parse_settings(settings_text_state, settings_raw)
    tz = display_timezone_from_text(settings_raw)
    warnings: list[str] = []
    if settings_value is not None:
        note = region_name_warning(getattr(settings_value, "display_timezone", None))
        if note is not None:
            warnings.append(note)
    try:
        unit, unit_bad = _unit(run, unit_path or default_unit_dir() / UNIT_NAME)
    except Exception:  # noqa: BLE001
        unit, unit_bad = ("missing", "unknown", "unknown"), True
    try:
        ops, ops_bad = _ops(root)
    except Exception:  # noqa: BLE001
        ops, ops_bad = ("unavailable",) * 4, True
    try:
        health = tuple(bot_health.lines(bot_health.collect(Path(root), time.time())))
    except Exception:  # noqa: BLE001 - display-only
        health = ()
    if instance == "unknown":
        state = "unavailable"
    else:
        try:
            state = read_state(root)
        except Exception:  # noqa: BLE001
            state = "unavailable"
        # 解除途中の印だけが残って "latched" と読めるときも、ファイルの消失を優先する。
        if state != "unavailable" and _installed_without_state(root):
            state = "unavailable"
            warnings.append(state_error_view.OFFLINE_MISSING_WARNING)
    db_path, db_kind = _observer_db_path(root)
    conn: sqlite3.Connection | None = None
    if db_kind == "file":
        try:
            conn = connect_observer_readonly(db_path)
        except Exception:  # noqa: BLE001 - readonly DB can be corrupt or unreadable
            conn = None
    try:
        try:
            db, db_bad = _database(db_path, db_kind, conn, tz)
        except Exception:  # noqa: BLE001
            db, db_bad = ("unavailable",) * 4, True
        steps, pending_bad = _pending(root, instance, settings_value, conn)
        econ = _econ(conn, tz)
        history = status_history.collect(
            root, settings_value, conn, tz, SystemClock().now() if now is None else now,
            lock_state=probe_fetch_lock(root))
    finally:
        if conn is not None:
            conn.close()
    activity, activity_bad = _activity(root, tz)
    state_bad = state == "unavailable" and instance != "unknown"
    return StatusData(instance, setup_state, settings_state, unit, ops, state, *db,
                      activity, steps, any((setup_bad, unit_bad, ops_bad, state_bad, db_bad,
                                            activity_bad, pending_bad)),
                      tz, tuple(warnings), econ, history, health)


def render_status(data: StatusData, *, root: Path | None = None) -> str:
    lines = ["agentic-fx offline status", *_root_line(root), display_header(data.display_timezone),
             f"instance: {data.instance}",
             f"setup: {data.setup}",
             ("settings: settings_schema_old (afx init で移行)"
              if data.settings == "settings_schema_old" else
              "settings: settings_schema_new (afx を更新)"
              if data.settings == "settings_schema_new" else f"settings: {data.settings}"),
             f"unit: afx.service={data.unit[0]} active={data.unit[1]} linger={data.unit[2]}"]
    lines.append("ops: bot=%s web=%s notify=%s marker=%s" % data.ops)
    lines.extend(line for line in data.bot_health if not line.startswith("warning: "))
    lines.append("state: kill_switch=%s" % data.state)
    lines.extend((f"database: {data.database}", f"recent mission: {data.mission}",
                  f"pending approvals: {data.approvals}", f"plugin deploy ops: {data.deploy_ops}",
                  f"recent activity: {data.activity}",
                  f"pending steps: {'unavailable' if data.steps is None else len(data.steps)}"))
    lines.extend(f"  - {step}" for step in data.steps or ())
    lines.extend(f"warning: {note}" for note in data.warnings)
    lines.extend(line for line in data.bot_health if line.startswith("warning: "))
    lines.extend(data.econ)
    lines.extend(data.evaluation_history)
    lines.append(_NOTE)
    if data.setup in {"missing", "corrupt"}:
        next_step = "afx init"
    elif data.settings == "settings_schema_old":
        next_step = "afx init"
    elif data.settings == "settings_schema_new":
        next_step = "afx を更新する"
    elif data.settings in {"missing", "invalid"}:
        next_step = "afx check"
    elif (data.instance == "free" and data.unit[0] == "installed"
          and data.unit[1] in {"inactive", "failed", "unknown"}):
        next_step = "systemctl --user start afx.service"
    else:
        next_step = "afx ctl status"
    lines.append(f"next: {next_step}")
    return "\n".join(lines) + "\n"


def main(root: Path, *, run: Callable[..., Any] = subprocess.run,
         now: datetime | None = None) -> int:
    """Print offline state and return a diagnostic exit status."""
    instance = probe_instance_lock(root)
    if instance == "locked":
        holder = _locked_by(root)
        if holder == UNKNOWN_HOLDER:
            tz, history = _locked_history(root, now)
            print(render_locked(holder, root=root, history=history, tz=tz), end="")
        else:
            print(render_locked(holder, root=root), end="")
        return 0
    data = collect_status(root, run=run, instance=instance)
    print(render_status(data, root=root), end="")
    return 1 if data.unavailable else 0
