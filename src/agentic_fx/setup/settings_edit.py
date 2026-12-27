"""コメントや順序を保った settings.yaml の限定的な行編集。"""
from __future__ import annotations

import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from pydantic import ValidationError

from agentic_fx.config import Settings, find_duplicate_keys, format_settings_validation_error


_KEY_LINE = re.compile(r"^(?P<indent>[ ]*)(?P<key>[A-Za-z_][A-Za-z0-9_-]*):(?P<value>.*)$")


@dataclass(frozen=True)
class EditResult:
    ok: bool
    text: str | None = None
    reason: str = ""  # 値を含みうるので、端末の外へは出さない
    code: str = ""


@dataclass(frozen=True)
class _Entry:
    path: tuple[str, ...]
    line_number: int
    line_index: int
    indent: int
    value: str


def _entries(text: str) -> list[_Entry]:
    stack: list[tuple[int, str]] = []
    entries: list[_Entry] = []
    for index, line in enumerate(text.splitlines()):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _KEY_LINE.match(line)
        if match is None:
            continue
        indent = len(match.group("indent"))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        key = match.group("key")
        entries.append(_Entry(tuple(part for _, part in stack) + (key,), index + 1,
                              index, indent, match.group("value")))
        stack.append((indent, key))
    return entries


def _dump_scalar(value: Any) -> str:
    rendered = yaml.safe_dump(value, default_flow_style=True, allow_unicode=True,
                              width=10_000, sort_keys=False).strip()
    if rendered.endswith("\n..."):
        rendered = rendered[:-4]
    if "\n" in rendered:
        raise ValueError("複数行になる値")
    return rendered


def _split_comment(value: str) -> tuple[str, str]:
    quote: str | None = None
    escaped = False
    for index, char in enumerate(value):
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or value[index - 1].isspace()):
            return value[:index].rstrip(), value[index:]
    return value.rstrip(), ""


def _comment_gap(original: str, rendered: str, comment: str) -> str:
    if not comment:
        return ""
    comment_at = original.index(comment)
    return " " * max(1, comment_at - len(rendered))


def _get_path(raw: Any, dotted: str) -> Any:
    value = raw
    for part in dotted.split("."):
        if not isinstance(value, dict) or part not in value:
            raise KeyError(dotted)
        value = value[part]
    return value


def _failure(reason: str, code: str) -> EditResult:
    return EditResult(ok=False, reason=reason, code=code)


def edit_settings(text: str, changes: dict[str, Any]) -> EditResult:
    """Apply scalar changes without reformatting unrelated settings lines."""
    for line_number, line in enumerate(text.splitlines(), 1):
        if "\t" in line:
            return _failure(f"行 {line_number} に tab があります。手で編集してください。", "tab")
    try:
        duplicates = find_duplicate_keys(text)
    except Exception as error:  # noqa: BLE001 -- 解釈器は、値によって違う型の例外を出す
        return _failure(f"読めません ({type(error).__name__})。手で編集してください。", "mismatch")
    if duplicates:
        details = "; ".join(
            f"{key} (行 " + " と ".join(map(str, lines)) + ")"
            for key, lines in duplicates.items())
        return _failure(f"重複キーがあります: {details}。手で編集してください。", "duplicate_keys")

    lines = text.splitlines(keepends=True)
    entries = {".".join(entry.path): entry for entry in _entries(text)}
    replacements: dict[int, str] = {}
    flow_mappings: dict[int, dict[str, Any]] = {}
    for dotted, wanted in changes.items():
        entry = entries.get(dotted)
        if entry is not None:
            scalar, comment = _split_comment(entry.value)
            if not scalar.strip() or scalar.lstrip().startswith(("|", ">")):
                return _failure(
                    f"{dotted} (行 {entry.line_number}) は複数行または block の形です。"
                    "手で編集してください。", "unsupported_form")
            try:
                rendered = _dump_scalar(wanted)
            except ValueError as error:
                return _failure(f"{dotted} は {error} のため手で編集してください。", "unsupported_form")
            newline = "\r\n" if lines[entry.line_index].endswith("\r\n") else ("\n" if lines[entry.line_index].endswith("\n") else "")
            prefix = " " * entry.indent + entry.path[-1] + ": "
            gap = _comment_gap(entry.value, rendered, comment)
            replacements[entry.line_index] = prefix + rendered + gap + comment + newline
            continue

        parent, _, child = dotted.rpartition(".")
        parent_entry = entries.get(parent)
        if parent_entry is None:
            return _failure(f"{dotted}: 所定の block がありません。手で編集してください。", "missing_line")
        scalar, comment = _split_comment(parent_entry.value)
        if not scalar.lstrip().startswith("{"):
            return _failure(
                f"{dotted} (行 {parent_entry.line_number}) は書き換えられない形です。"
                "手で編集してください。", "unsupported_form")
        try:
            mapping = flow_mappings.get(parent_entry.line_index)
            if mapping is None:
                mapping = yaml.safe_load(scalar)
        except Exception:  # noqa: BLE001
            mapping = None
        if not isinstance(mapping, dict) or child not in mapping:
            return _failure(f"{dotted}: 所定の block がありません。手で編集してください。", "missing_line")
        mapping[child] = wanted
        flow_mappings[parent_entry.line_index] = mapping
        rendered = _dump_scalar(mapping)
        newline = "\r\n" if lines[parent_entry.line_index].endswith("\r\n") else ("\n" if lines[parent_entry.line_index].endswith("\n") else "")
        prefix = " " * parent_entry.indent + parent_entry.path[-1] + ": "
        gap = _comment_gap(parent_entry.value, rendered, comment)
        replacements[parent_entry.line_index] = prefix + rendered + gap + comment + newline

    updated = "".join(replacements.get(index, line) for index, line in enumerate(lines))
    try:
        raw = yaml.safe_load(updated) or {}
    except Exception as error:  # noqa: BLE001
        return _failure(f"意味的照合に失敗しました: {error}", "mismatch")
    for dotted, wanted in changes.items():
        try:
            if _get_path(raw, dotted) != wanted:
                return _failure(f"意味的照合に失敗しました: {dotted} が意図した値になっていません。", "mismatch")
        except KeyError:
            return _failure(f"意味的照合に失敗しました: {dotted} が見つかりません。", "mismatch")
    try:
        Settings.model_validate(raw)
    except ValidationError as error:
        return _failure(f"型検証に失敗しました: {format_settings_validation_error(error, raw)}", "invalid_value")
    except Exception as error:
        return _failure(f"型検証に失敗しました: {error}", "invalid_value")
    return EditResult(ok=True, text=updated)


def atomic_write_settings(path: Path, text: str) -> None:
    """Durably replace a regular settings file, retaining its mode or using 0644 when new."""
    parent = path.parent
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        mode = 0o644
    else:
        if stat.S_ISLNK(existing.st_mode):
            raise ValueError(f"{path}: symlink は書き換えません。手で編集してください。")
        if not stat.S_ISREG(existing.st_mode):
            raise ValueError(f"{path}: 通常の file ではないので書き換えません。手で確かめてください。")
        mode = stat.S_IMODE(existing.st_mode)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=parent)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, path)
        directory = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise
