"""最後に正常に動いた設定の控えと、起動できなかった設定 file の印。

起動に使う設定は `choose` だけが決める。DB を開く前に要るので、どちらも `data/` の file に置く。
端末の client も読むので、起動の検査に使う重い module は使うときに読む。
"""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from agentic_fx.setup.settings_exchange import digest

if TYPE_CHECKING:
    from agentic_fx.setup.running_settings import RunningSettings

_log = logging.getLogger(__name__)

RECORD_NAME = "last-good-settings.json"
MARK_NAME = "settings-start-failed.json"
#: 設定 file の上限 (1 MiB) を JSON に入れても収まる大きさ
_MAX_BYTES = 8 * 1024 * 1024
_MAX_REASONS = 8
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CODE = re.compile(r"[a-z_]{1,64}")
START_FAILED = "start_failed"
_START_FAILED_TEXT = "起動の途中で失敗しました"


@dataclass(frozen=True)
class Reason:
    """起動できなかった理由。語と項目名だけで、設定の値を入れない。"""
    code: str
    field: str = ""


@dataclass(frozen=True)
class Record:
    text: str = field(repr=False)
    sha256: str
    at: datetime


@dataclass(frozen=True)
class Mark:
    sha256: str
    reasons: tuple[Reason, ...] = ()


@dataclass(frozen=True)
class Fallback:
    """設定 file で起動できず、控えで起動したこと。

    `failed_sha256` は起動できなかった file の hash。file を読めなければ None。"""
    failed_sha256: str | None
    reasons: tuple[Reason, ...]
    recorded_at: datetime


@dataclass(frozen=True)
class Start:
    """起動に使う設定。`running` が None なら起動できず、`error` は stderr に出す文。"""
    running: RunningSettings | None
    error: str = ""


@dataclass(frozen=True)
class _File:
    sha256: str | None
    text: str = field(default="", repr=False)
    settings: object | None = field(default=None, repr=False)
    error: str = ""
    reasons: tuple[Reason, ...] = ()


def reason_text(reasons: tuple[Reason, ...]) -> str:
    """利用者に見せる理由。固定の文と項目名だけで組む。"""
    from agentic_fx.setup.preflight import FATAL_CODES

    lines: dict[str, list[str]] = {}
    for reason in reasons:
        fields = lines.setdefault(reason.code, [])
        if reason.field and reason.field not in fields:
            fields.append(reason.field)
    known = {**FATAL_CODES, START_FAILED: _START_FAILED_TEXT}
    return " / ".join(known.get(code, code) + (f": {', '.join(fields)}" if fields else "")
                      for code, fields in lines.items()) or "不明"


# ------------------------------------------------------------------ 読み書き

def _read_json(path: Path) -> dict | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            data = stream.read(_MAX_BYTES + 1)
        found = json.loads(data) if len(data) <= _MAX_BYTES else None
    except (OSError, ValueError, RecursionError):
        return None
    return found if isinstance(found, dict) else None


def _sync(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_json(path: Path, value: dict) -> None:
    # mkstemp は 0600 で作る
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(json.dumps(value, ensure_ascii=False).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    _sync(path.parent)


def _remove(path: Path) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    _sync(path.parent)


def read_record(root: Path) -> Record | None:
    """控え。無い・読めない・hash が合わなければ None。今の版で使えるかは見ない。"""
    raw = _read_json(Path(root) / "data" / RECORD_NAME)
    if raw is None:
        return None
    text, sha256, at = raw.get("text"), raw.get("sha256"), raw.get("at")
    try:
        if not isinstance(text, str) or digest(text) != sha256:
            return None
        moment = datetime.fromisoformat(at)
    except (TypeError, ValueError):
        return None
    return None if moment.tzinfo is None else Record(text, sha256, moment)


def write_record(root: Path, text: str, at: datetime) -> None:
    _write_json(Path(root) / "data" / RECORD_NAME, {
        "text": text, "sha256": digest(text), "at": at.astimezone(timezone.utc).isoformat()})


def read_mark(root: Path) -> Mark | None:
    raw = _read_json(Path(root) / "data" / MARK_NAME)
    if raw is None:
        return None
    sha256, reasons = raw.get("sha256"), raw.get("reasons")
    if not isinstance(sha256, str) or _SHA256.fullmatch(sha256) is None:
        return None
    # 理由が読めなくても、どの file で落ちたかは使える
    return Mark(sha256, tuple(
        Reason(row["code"], row["field"][:200])
        for row in (reasons if isinstance(reasons, list) else [])[:_MAX_REASONS]
        if isinstance(row, dict) and isinstance(row.get("field"), str)
        and isinstance(row.get("code"), str) and _CODE.fullmatch(row["code"])))


def write_mark(root: Path, sha256: str, reasons: tuple[Reason, ...]) -> None:
    _write_json(Path(root) / "data" / MARK_NAME, {
        "sha256": sha256,
        "reasons": [{"code": r.code, "field": r.field} for r in reasons[:_MAX_REASONS]]})


def clear_mark(root: Path, *, only: str | None = None) -> None:
    """印を消す。`only` を渡すと、その内容の印だけを消す。"""
    if only is not None:
        mark = read_mark(root)
        if mark is None or mark.sha256 != only:
            return
    _remove(Path(root) / "data" / MARK_NAME)


# ------------------------------------------------------------------ どの設定で起動するか

def _unusable(sha256: str | None, error: str, *reasons: Reason) -> _File:
    return _File(sha256, error=f"afx: {error}", reasons=reasons)


def _location(mark) -> str:
    return f"行 {mark.line + 1}, 列 {mark.column + 1}"


def _yaml_location(text: str) -> str:
    import yaml

    try:
        yaml.safe_load(text)
    except Exception as exc:  # noqa: BLE001 -- 例外の文や入力値は表示しない
        start, mark = getattr(exc, "context_mark", None), getattr(exc, "problem_mark", None)
        if mark is not None:
            began = start is not None and start.line != mark.line
            return _location(mark) + (f"。始まり: {_location(start)}" if began else "")
        # YAML の誤りでない例外は位置を持たないので、解釈中だった値の位置を取る
        tb = exc.__traceback__
        while tb is not None:
            node = tb.tb_frame.f_locals.get("node")
            if isinstance(node, yaml.Node):
                start = node.start_mark
            tb = tb.tb_next
        return _location(start) if start is not None else ""
    return ""


def _item_location(root, loc) -> str:
    """項目の位置。項目が無ければ、辿れた一番深い親の位置。項目を特定しない誤りは空。"""
    import yaml

    found = None
    node = root
    for part in loc:
        if isinstance(node, yaml.MappingNode):
            node = next((value for key, value in node.value
                         if isinstance(key, yaml.ScalarNode) and key.value == str(part)), None)
        elif isinstance(node, yaml.SequenceNode) and isinstance(part, int):
            node = node.value[part] if 0 <= part < len(node.value) else None
        else:
            node = None
        if node is None:
            break
        found = node
    return _location(found.start_mark) if found is not None else ""


def _config_location(text: str, locs) -> str:
    import yaml
    from agentic_fx.config import find_duplicate_keys

    try:
        duplicates = find_duplicate_keys(text)
        if duplicates:
            lines = sorted({line for group in duplicates.values() for line in group})
            return ", ".join(f"行 {line}" for line in lines)
        root = yaml.compose(text)
        return ", ".join(dict.fromkeys(filter(None, (_item_location(root, loc) for loc in locs))))
    except Exception:  # noqa: BLE001 -- 位置を特定できなくても失敗として返す
        return ""


def _diagnostic(kind: str, location: str = "", reasons: tuple[Reason, ...] = ()) -> str:
    fields = ", ".join(dict.fromkeys(r.field for r in reasons if r.field))
    return kind + (f": {fields}" if fields else "") + (f" ({location})" if location else "")


def _read_file(root: Path) -> _File:
    from agentic_fx import service
    from agentic_fx.config import ConfigError, load_settings_text
    from agentic_fx.setup import preflight
    from agentic_fx.setup.settings_migrate import classify_schema_version

    sha256 = None
    try:
        # 改行を変えずに読む (反映の照合は file の bytes の hash で行う)
        data = (root / "config" / "settings.yaml").read_bytes()
        sha256 = digest(data)
        text = data.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        why = ("設定 file がありません" if isinstance(exc, FileNotFoundError) else
               "設定 file を読めません" if isinstance(exc, OSError) else "UTF-8 ではありません")
        location = ""
        if isinstance(exc, UnicodeDecodeError):
            prefix = data[:exc.start].decode("utf-8")
            location = f"行 {prefix.count(chr(10)) + 1}, 列 {len(prefix.rsplit(chr(10), 1)[-1]) + 1}"
        return _unusable(sha256, f"settings_invalid: {_diagnostic(why, location)}", Reason("settings_invalid", why))
    try:
        version, _error = classify_schema_version(text)
    except Exception as exc:  # noqa: BLE001 -- 解釈器が落ちる file も、起動できない設定として扱う
        return _unusable(sha256, f"settings_invalid: {_diagnostic('YAML を読めません', _yaml_location(text))}",
                         Reason("settings_invalid", type(exc).__name__))
    if version == "old":
        return _unusable(sha256, "settings_schema_old: settings を afx init で移行してください",
                         Reason("settings_schema_old"))
    if version == "new":
        return _unusable(sha256, "settings_schema_new: afx を更新してください",
                         Reason("settings_schema_new"))
    if version == "unreadable":
        return _unusable(sha256, f"settings_invalid: {_diagnostic(preflight._unreadable_field(text), _yaml_location(text))}",
                         Reason("settings_invalid", preflight._unreadable_field(text)))
    try:
        settings = load_settings_text(text)
    except ConfigError as exc:
        reasons = tuple(Reason(f.code, f.field) for f in preflight._redacted_config_findings(exc))
        shown = _diagnostic("設定の検証に失敗しました", _config_location(
            text, [loc for loc, _message, _type in exc.validation_errors or ()]), reasons)
        return _unusable(sha256, f"settings_invalid: {shown}", *reasons)
    except Exception as exc:  # noqa: BLE001 -- 読めない設定は起動できない設定として扱う
        return _unusable(sha256, f"settings_invalid: {_diagnostic('設定を読めません', _yaml_location(text))}",
                         Reason("settings_invalid", type(exc).__name__))
    try:
        service._check_settings_only(settings)
    except preflight.PreflightFailure as exc:
        reason = Reason(exc.code, exc.field)
        shown = _diagnostic("設定の検査に失敗しました",
                            _config_location(text, [exc.field.split(".")]), (reason,))
        return _unusable(sha256, f"{exc.code}: {shown}", reason)
    return _File(sha256, text, settings)


def usable_record(root: Path) -> tuple[Record, object] | None:
    """今の版の検査に通る控えと、その設定。"""
    from agentic_fx import service
    from agentic_fx.config import load_settings_text
    from agentic_fx.setup import candidate_logs
    from agentic_fx.setup.settings_migrate import classify_schema_version

    record = read_record(root)
    if record is None:
        return None
    try:
        with candidate_logs.withheld():
            if classify_schema_version(record.text)[0] != "match":
                return None
            settings = load_settings_text(record.text)
            service._check_settings_only(settings)
            return record, settings
    except Exception as exc:  # noqa: BLE001 -- 使えない控えは、無いのと同じ
        _log.warning("last good settings are unusable: %s", type(exc).__name__)
        return None


def _helps(found: tuple[Record, object] | None, sha256: str | None, settings) -> bool:
    """控えに替えると、file と違う設定で起動できるか。コメントだけの違いは同じとみなす。"""
    from agentic_fx.setup.settings_change import diff_settings

    return (found is not None and found[0].sha256 != sha256
            and (settings is None or bool(diff_settings(settings, found[1]))))


def choose(root: Path) -> Start:
    """設定 file・控え・印から、起動に使う設定を決める。

    使わないと決まるまで、file の検証の警告は伏せる (設定の値を含む)。

    控えを使うのは、file が使えないか、前にその内容で起動に失敗した印があるとき。
    控えが無いか file と同じ内容なら、替えても救えないので file のとおりにする。"""
    from agentic_fx.config import load_settings_text
    from agentic_fx.setup import candidate_logs
    from agentic_fx.setup.running_settings import RunningSettings

    root = Path(root)
    with candidate_logs.withheld():
        file, mark = _read_file(root), read_mark(root)
    usable = file.settings is not None
    failed_before = mark is not None and mark.sha256 == file.sha256
    found = None if usable and not failed_before else usable_record(root)
    if not _helps(found, file.sha256, file.settings):
        # 使う設定の警告は出す
        return Start(RunningSettings(file.text, load_settings_text(file.text)) if usable else None,
                     file.error)
    record = found[0]
    return Start(RunningSettings(record.text, load_settings_text(record.text), Fallback(
        file.sha256, mark.reasons if usable else file.reasons, record.at)))


# ------------------------------------------------------------------ 起動の失敗と成功

def _unrelated(exc: Exception) -> bool:
    """設定を替えても変わらない失敗か。"""
    from agentic_fx.core import time_cutover
    from agentic_fx.store.enroll_marker import EnrollInProgress
    from agentic_fx.store.instance_lock import InstanceAlreadyRunning
    from agentic_fx.store.setup_marker import SetupInProgress
    from agentic_fx.store.state import StateError

    return (isinstance(exc, (InstanceAlreadyRunning, EnrollInProgress, SetupInProgress, StateError))
            or getattr(exc, "code", None) == time_cutover.MARKER_MISSING)


def note_failed_start(root: Path, running: RunningSettings, exc: Exception,
                      check_restart: Callable) -> None:
    """設定 file での起動の失敗を印に残す。次の起動が控えを使う。

    起こし直されないときは残さない。書けなくても、元の失敗を隠さない。"""
    try:
        if running.fallback is not None or _unrelated(exc):
            return
        found = usable_record(root)
        if (not _helps(found, running.sha256, running.settings)
                or check_restart().refusal is not None):
            return
        code = getattr(exc, "code", None)
        known = isinstance(code, str) and _CODE.fullmatch(code)
        write_mark(root, running.sha256, (
            Reason(code, str(getattr(exc, "field", ""))) if known
            else Reason(START_FAILED, type(exc).__name__),))
    except Exception as error:  # noqa: BLE001
        _log.warning("failed start was not marked: %s", type(error).__name__)


def note_fallback(root: Path, fallback: Fallback) -> None:
    """使えなかった file の印を残す。単一起動の lock を取った後に呼ぶ。"""
    if fallback.failed_sha256 is None:
        return
    try:
        mark = read_mark(root)
        if mark is None or mark.sha256 != fallback.failed_sha256:
            write_mark(root, fallback.failed_sha256, fallback.reasons)
    except Exception as exc:  # noqa: BLE001 -- 印が無くても、控えでの保護は続ける
        _log.warning("failed settings file was not marked: %s", type(exc).__name__)


def note_good(root: Path, text: str, at: datetime) -> bool:
    """正常に動いた設定を控え、印を消す。どちらかに失敗したら False。"""
    try:
        write_record(root, text, at)
        clear_mark(root)
        return True
    except Exception as exc:  # noqa: BLE001 -- 控えの失敗で取引を止めない
        _log.warning("last good settings were not recorded: %s", type(exc).__name__)
        return False


def discard_if_account_differs(root: Path, settings) -> None:
    """初期設定が口座の通貨か元手を変えるとき、前の口座の控えを消す。

    比べられない控えも消す。後で読めるようになっても、別の口座の設定では起動しない。"""
    if read_record(root) is None:
        return
    found = usable_record(root)
    old = None if found is None else found[1]
    if (old is None or old.account_currency != settings.account_currency
            or old.paper.starting_balance != settings.paper.starting_balance):
        _remove(Path(root) / "data" / RECORD_NAME)
