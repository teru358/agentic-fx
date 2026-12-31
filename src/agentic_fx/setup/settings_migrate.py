"""Explicit, line-preserving migrations for settings schema versions."""
from __future__ import annotations

import copy
import re
from collections.abc import Callable

import yaml

from agentic_fx.config import find_duplicate_keys, load_settings_text
from agentic_fx.setup.settings_edit import EditResult


CURRENT_SCHEMA_VERSION = 11
_SCHEMA_LINE = "schema_version: 11  # [init] settings の版。`afx init` が移行する\n"
_V1_SCHEMA_LINE = "schema_version: 1  # settings の版。`afx init` が移行する\n"


def _failure(reason: str) -> EditResult:
    return EditResult(ok=False, reason=reason)


def _schema_version(text: str) -> tuple[int, str | None]:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as error:
        return -1, f"settings を読めません: {error}。手で編集してください。"
    if raw is None:
        return -1, "settings が空 (またはコメントだけ) です。config/settings.yaml.example から作り直してください。"
    if not isinstance(raw, dict):
        return -1, "settings のトップレベルが mapping ではありません。手で編集してください。"
    value = raw.get("schema_version", 0)
    if type(value) is not int or value < 0:
        return -1, "schema_version は 0 以上の整数にしてください。手で編集してください。"
    return value, None


def classify_schema_version(text: str) -> tuple[str, str | None]:
    """Classify a settings snapshot without adding version rules to Settings."""
    version, error = _schema_version(text)
    if error:
        return "unreadable", error
    if version < CURRENT_SCHEMA_VERSION:
        return "old", None
    if version > CURRENT_SCHEMA_VERSION:
        return "new", None
    return "match", None


_RETIRED_V7_PATHS = (
    ("schedule", "trade_interval_min"), ("api", "host"), ("api", "port"),
    ("datafeed", "yfinance", "bridge_url"),
    ("datafeed", "twelvedata", "bridge_url"), ("news", "cleanup_hours"),
    ("analysis", "max_gap_pct"), ("improve", "max_new_backlog_per_mission"),
    ("worker", "shutdown_join_timeout_sec"),
    ("improve", "indicator_duplicate_mode"), ("improve", "baseline_gate"),
)
_RETIRED_V8_PATHS = (("improve", "archive_max_missions"),)
_OUTAGE_PATH = ("datafeed", "outage")
_RETIRED_V9_PATHS = tuple(_OUTAGE_PATH + (name,) for name in
                          ("flat_stall_max_sec", "ready_confirm_ticks", "auto_resume_when_flat"))
_ALL_RETIRED_PATHS = _RETIRED_V7_PATHS + _RETIRED_V8_PATHS + _RETIRED_V9_PATHS


def _map_entry(node: yaml.Node | None, name: str):
    if not isinstance(node, yaml.MappingNode):
        return None
    for key, value in node.value:
        if isinstance(key, yaml.ScalarNode) and key.value == name:
            return key, value
    return None


def _walk_nodes(node: yaml.Node, seen: set[int]) -> bool:
    """Return False when the tree reuses a node (alias) or has a merge key."""
    if id(node) in seen:
        return False
    seen.add(id(node))
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            if key.tag == "tag:yaml.org,2002:merge":
                return False
            if not _walk_nodes(key, seen) or not _walk_nodes(value, seen):
                return False
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            if not _walk_nodes(item, seen):
                return False
    return True


def _line_start(text: str, index: int) -> int:
    return max(text.rfind("\n", 0, index), text.rfind("\r", 0, index)) + 1


def _line_end(text: str, index: int) -> int:
    """Index just after the line break that ends the line containing ``index``."""
    ends = [i for i in (text.find("\n", index), text.find("\r", index)) if i >= 0]
    if not ends:
        return len(text)
    end = min(ends)
    if text.startswith("\r\n", end):
        return end + 2
    return end + 1


def _content_end(node: yaml.Node) -> int:
    """End index of the node's last token (a block collection's own mark runs to the next token)."""
    if isinstance(node, (yaml.MappingNode, yaml.SequenceNode)) and not node.flow_style and node.value:
        last = node.value[-1]
        return _content_end(last[1] if isinstance(node, yaml.MappingNode) else last)
    return node.end_mark.index


def _entry_edit(text: str, parent: yaml.MappingNode, key: yaml.Node, value: yaml.Node):
    """Return (start, end) of the text span that deletes one mapping entry, or None."""
    k0, v1 = key.start_mark.index, _content_end(value)
    if parent.flow_style:
        if parent.start_mark.line != parent.end_mark.line:
            return None
        start, end = k0, v1
        tail = re.match(r"[ \t]*,[ \t]*", text[end:])
        if tail:
            return start, end + tail.end()
        head = re.search(r",[ \t]*$", text[:start])
        if head:
            return head.start(), end
        return start, end
    head_start = _line_start(text, k0)
    if text[head_start:k0].strip(" \t"):
        return None
    if not text[_line_start(text, v1):v1].strip(" \t"):
        end = _line_start(text, v1)
    else:
        line_end = _line_end(text, v1)
        rest = text[v1:line_end].strip("\r\n \t")
        if rest and not rest.startswith("#"):
            return None
        end = line_end
    return head_start, end


def _empties_outage(raw: dict, paths: tuple) -> bool:
    """``paths`` を消すと ``datafeed.outage`` が空になるか。model は空の ``outage`` も受け付けないので
    見出しごと消す。"""
    datafeed = raw.get("datafeed")
    outage = datafeed.get("outage") if isinstance(datafeed, dict) else None
    retired = {path[-1] for path in paths if path[:-1] == _OUTAGE_PATH}
    return bool(retired) and isinstance(outage, dict) and set(outage) <= retired


def _expected_projection(raw: dict, paths: tuple = _RETIRED_V7_PATHS) -> dict:
    """Apply the retired-path removal to parsed data; the meaning the text edit must keep."""
    out = copy.deepcopy(raw)
    for path in paths:
        node = out
        for part in path[:-1]:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, dict):
            node.pop(path[-1], None)
    if out.get("news") == {} and isinstance(raw.get("news"), dict) and raw["news"]:
        del out["news"]
    if _empties_outage(raw, paths):
        del out["datafeed"]["outage"]
    return out


def _remove_retired_paths(text: str, paths: tuple = _RETIRED_V7_PATHS) -> EditResult:
    """Return a line-preserving projection with the given retired keys removed."""
    try:
        raw = yaml.safe_load(text) or {}
        root = yaml.compose(text)
    except yaml.YAMLError as error:
        return _failure(f"settings を読めません: {error}。手で編集してください。")
    if not isinstance(raw, dict):
        return _failure("settings のトップレベルが mapping ではありません。手で編集してください。")
    if root is None or not _walk_nodes(root, set()):
        return _failure("anchor/alias/merge を含む設定は安全に編集できません。手で編集してください。")
    if any(isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None
           for event in yaml.parse(text)):
        return _failure("anchor/alias/merge を含む設定は安全に編集できません。手で編集してください。")
    # Validate semantics before deleting trade_interval_min, matching the old validator.
    schedule = raw.get("schedule") if ("schedule", "trade_interval_min") in paths else None
    has_legacy = isinstance(schedule, dict) and "trade_interval_min" in schedule
    legacy = schedule.get("trade_interval_min") if isinstance(schedule, dict) else None
    datafeed = raw.get("datafeed")
    decision = datafeed.get("decision_timeframes", ["1h"]) if isinstance(datafeed, dict) else ["1h"]
    if has_legacy and isinstance(decision, list) and len(decision) == 1:
        from agentic_fx.datafeed.sources import INTERVAL_MIN
        interval = "1h" if decision[0] == "60m" else decision[0]
        if legacy != INTERVAL_MIN.get(interval):
            return _failure("schedule.trade_interval_min must match datafeed.decision_timeframes")
    news = raw.get("news") if ("news", "cleanup_hours") in paths else None
    if isinstance(news, dict) and "cleanup_hours" in news and len(news) > 1:
        return _failure("news.cleanup_hours を削除できません。他の news 設定があるため手で編集してください。")
    # (parent mapping, key, value, children deleted) per entry to delete.
    targets: list[tuple[yaml.MappingNode, yaml.Node, yaml.Node]] = []
    edits: list[tuple[int, int, str]] = []
    emptied: set[int] = set()
    leaf_paths = paths
    dropped_headings: list[yaml.Node] = []
    if _empties_outage(raw, paths):
        datafeed_node = _map_entry(root, "datafeed")[1]
        key, value = _map_entry(datafeed_node, "outage")
        if value.flow_style and value.start_mark.line != value.end_mark.line:
            return _failure("outage が複数行の flow 形 ({ ... }) のため削除できません。手で編集してください。")
        if value.flow_style or not value.value:
            targets.append((datafeed_node, key, value))
            leaf_paths = tuple(path for path in paths if path[:-1] != _OUTAGE_PATH)
        else:
            # 子の行は 1 つずつ消し、見出しは別に消す (中の利用者のコメント行を残すため)。
            colon = text.index(":", key.end_mark.index)
            line_end = _line_end(text, colon)
            head_start = _line_start(text, key.start_mark.index)
            rest = text[colon + 1:line_end].strip()
            if text[head_start:key.start_mark.index].strip(" \t") or (rest and not rest.startswith("#")):
                return _failure("outage の削除範囲を安全に特定できません。手で編集してください。")
            if rest:
                after = colon + 1 + len(text[colon + 1:line_end]) - len(text[colon + 1:line_end].lstrip(" \t"))
                edits.append((key.start_mark.index, after, ""))
            else:
                edits.append((head_start, line_end, ""))
            emptied.add(id(value))
            dropped_headings.append(datafeed_node)
    for path in leaf_paths:
        parent = root
        for part in path[:-1]:
            entry = _map_entry(parent, part)
            parent = entry[1] if entry else None
        entry = _map_entry(parent, path[-1])
        if entry is None:
            continue
        if path == ("news", "cleanup_hours"):
            top = _map_entry(root, "news")
            targets.append((root, top[0], top[1]))
        else:
            targets.append((parent, entry[0], entry[1]))
    removed: dict[int, int] = {}
    for parent, key, value in targets:
        if parent.flow_style and parent.start_mark.line != parent.end_mark.line:
            return _failure(f"{key.value} が複数行の flow 形 ({{ ... }}) の中にあるため削除できません。"
                            "手で編集してください。")
        span = _entry_edit(text, parent, key, value)
        if span is None:
            return _failure(f"{key.value} の削除範囲を安全に特定できません。手で編集してください。")
        edits.append((span[0], span[1], ""))
        removed[id(parent)] = removed.get(id(parent), 0) + 1
    for parent in dropped_headings:
        removed[id(parent)] = removed.get(id(parent), 0) + 1
    # A block section left with no entry stays as an empty mapping, not null.
    owners = {id(value): (k, value) for _, k, value in _all_entries(root)}
    for parent, count in removed.items():
        owner = owners.get(parent)
        node = owner[1] if owner else None
        if node is None or node.flow_style or count != len(node.value):
            continue
        if id(node) in emptied or id(node) in {id(v) for _, _, v in targets}:
            continue
        colon = text.find(":", owner[0].end_mark.index)
        edits.append((colon + 1, colon + 1, " {}"))
    merged: list[tuple[int, int, str]] = []
    for start, end, replacement in sorted(edits, key=lambda e: (e[0], e[1])):
        if merged and replacement == "" == merged[-1][2] and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]), "")
        else:
            merged.append((start, end, replacement))
    updated = text
    for start, end, replacement in reversed(merged):
        updated = updated[:start] + replacement + updated[end:]
    try:
        projected = yaml.safe_load(updated) or {}
    except yaml.YAMLError as error:
        return _failure(f"廃止キーを消した結果を読めません: {error}。手で編集してください。")
    if projected != _expected_projection(raw, paths):
        return _failure("廃止キーの削除で他の値が変わるため中止しました。手で編集してください。")
    return EditResult(ok=True, text=updated)


def _all_entries(node: yaml.Node):
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            yield node, key, value
            yield from _all_entries(value)
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            yield from _all_entries(item)


def _validate_projected(text: str, validate: Callable[[str], object] = load_settings_text) -> None:
    """Validate with every retired key removed: the model rejects keys retired in any version."""
    projection = _remove_retired_paths(text, _ALL_RETIRED_PATHS)
    if not projection.ok or projection.text is None:
        raise ValueError(projection.reason)
    validate(projection.text)


def _migrate_zero_to_one(text: str, validate: Callable[[str], object] = load_settings_text) -> EditResult:
    """Introduce v1's explicit marker while accepting unmarked v0 settings.

    Version 0 predates schema tracking, so the marker establishes a stable
    migration starting point without changing existing settings semantics.
    Future migrations remain explicit and preserve untouched lines.
    """
    lines = text.splitlines(keepends=True)
    insertion = 0
    while insertion < len(lines) and (not lines[insertion].strip() or lines[insertion].lstrip().startswith("#")):
        insertion += 1
    if insertion == len(lines) or not lines[insertion].startswith("display_timezone:"):
        return _failure(
            "schema_version を入れる位置を決められません。"
            "先頭の display_timezone の前に `schema_version: 1` を足して手で編集してください。")
    updated = "".join(lines[:insertion] + [_V1_SCHEMA_LINE] + lines[insertion:])
    try:
        _validate_projected(updated, validate)
    except Exception as error:
        return _failure(f"移行後の型検証に失敗しました: {error}。手で編集してください。")
    return EditResult(ok=True, text=updated)


def _migrate_one_to_two(text: str) -> EditResult:
    """Update only the v1 marker to v2, preserving explicit API choices.

    The example default for ``api.enabled`` changed from false to true. Existing
    settings retain their chosen value; only step 8 of ``afx init`` changes it.
    """
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.startswith("schema_version: 1"):
            lines[index] = line.replace("schema_version: 1", "schema_version: 2", 1)
            return EditResult(ok=True, text="".join(lines))
    return _failure("schema_version: 1 の行を見つけられません。手で編集してください。")


_PLUGIN_LOCK_LINE = ("plugin_lock_timeout_sec: 2      "
                     "# signal producer / OPEN の plugin name lock 待機上限 (秒)\n")
_RECONCILE_LOCK_LINE = ("reconcile_lock_timeout_sec: 30  "
                        "# 起動時 deploy reconcile 全体の plugin name lock 待機上限 (秒)\n")


_VERSION_TWO_LINE = re.compile(r"(schema_version:[ \t]*)2(([ \t]+#.*)?\r?\n?)")


def _migrate_two_to_three(text: str, validate: Callable[[str], object] = load_settings_text) -> EditResult:
    """Bump the marker to v3 and add the worker lock timeouts that are absent.

    ``worker.plugin_lock_timeout_sec`` and ``worker.reconcile_lock_timeout_sec`` are
    each appended only when missing; an existing value is never touched. When
    ``worker`` is absent or not a block mapping the model defaults apply, so only
    the marker changes.
    """
    lines = text.splitlines(keepends=True)
    marker = next((i for i, line in enumerate(lines) if _VERSION_TWO_LINE.fullmatch(line)), None)
    if marker is None:
        return _failure("schema_version: 2 の行を見つけられません。手で編集してください。")
    lines[marker], replaced = _VERSION_TWO_LINE.subn(r"\g<1>3\g<2>", lines[marker], count=1)
    if replaced != 1:
        return _failure("schema_version: 2 の行を書き換えられませんでした。手で編集してください。")
    raw = yaml.safe_load(text) or {}
    worker = raw.get("worker")
    if isinstance(worker, dict) and ("plugin_lock_timeout_sec" not in worker
                                     or "reconcile_lock_timeout_sec" not in worker):
        head = next((i for i, line in enumerate(lines) if line.startswith("worker:")), None)
        child = None
        if head is not None:
            for i in range(head + 1, len(lines)):
                stripped = lines[i].strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if lines[i][0] in " \t":
                    child = i
                break
        if child is not None:
            indent = lines[child][:len(lines[child]) - len(lines[child].lstrip())]
            last = child
            for i in range(child, len(lines)):
                if lines[i].strip() and not lines[i].startswith(indent):
                    break
                if lines[i].strip() and not lines[i].strip().startswith("#"):
                    last = i
            if not lines[last].endswith("\n"):
                lines[last] += "\n"
            additions = []
            if "plugin_lock_timeout_sec" not in worker:
                additions.append(indent + _PLUGIN_LOCK_LINE)
            if "reconcile_lock_timeout_sec" not in worker:
                additions.append(indent + _RECONCILE_LOCK_LINE)
            lines[last + 1:last + 1] = additions
    updated = "".join(lines)
    try:
        _validate_projected(updated, validate)
    except Exception as error:
        return _failure(f"移行後の型検証に失敗しました: {error}。手で編集してください。")
    return EditResult(ok=True, text=updated)


_VERSION_THREE_LINE = re.compile(r"(schema_version:[ \t]*)3(([ \t]+#.*)?\r?\n?)")
_VERSION_FOUR_LINE = re.compile(r"(schema_version:[ \t]*)4(([ \t]+#.*)?\r?\n?)")


def _migrate_three_to_four(text: str, validate: Callable[[str], object] = load_settings_text) -> EditResult:
    """Bump the marker to v4 only.

    ``notify.trade_events`` is optional and defaults to true, so an older file keeps its
    meaning without a new section; only the marker line changes.
    """
    lines = text.splitlines(keepends=True)
    marker = next((i for i, line in enumerate(lines) if _VERSION_THREE_LINE.fullmatch(line)), None)
    if marker is None:
        return _failure("schema_version: 3 の行を見つけられません。手で編集してください。")
    lines[marker], replaced = _VERSION_THREE_LINE.subn(r"\g<1>4\g<2>", lines[marker], count=1)
    if replaced != 1:
        return _failure("schema_version: 3 の行を書き換えられませんでした。手で編集してください。")
    updated = "".join(lines)
    try:
        _validate_projected(updated, validate)
    except Exception as error:
        return _failure(f"移行後の型検証に失敗しました: {error}。手で編集してください。")
    return EditResult(ok=True, text=updated)


def _migrate_four_to_five(text: str, validate: Callable[[str], object] = load_settings_text) -> EditResult:
    """Refuse ambiguous reference symbols before marking the v5 contract."""
    try:
        raw = yaml.safe_load(text) or {}
        datafeed = raw.get("datafeed") if isinstance(raw, dict) else None
        watch = datafeed.get("watch_symbols", []) if isinstance(datafeed, dict) else []
        pairs = raw.get("pairs", []) if isinstance(raw, dict) else []
    except yaml.YAMLError as error:
        return _failure(f"settings を読めません: {error}。手で編集してください。")
    if isinstance(watch, list):
        if len(set(watch)) != len(watch):
            return _failure("watch_symbols_duplicate")
        if set(watch) & set(pairs if isinstance(pairs, list) else []):
            return _failure("watch_symbols_overlap")
        if watch and datafeed.get("primary") != "mt5":
            return _failure(
                "watch_symbols_require_mt5_primary: datafeed.primary を mt5 にしてから "
                "afx init を再実行してください。")
    lines = text.splitlines(keepends=True)
    marker = next((i for i, line in enumerate(lines) if _VERSION_FOUR_LINE.fullmatch(line)), None)
    if marker is None:
        return _failure("schema_version: 4 の行を見つけられません。手で編集してください。")
    lines[marker], replaced = _VERSION_FOUR_LINE.subn(r"\g<1>5\g<2>", lines[marker], count=1)
    if replaced != 1:
        return _failure("schema_version: 4 の行を書き換えられませんでした。手で編集してください。")
    updated = "".join(lines)
    try:
        _validate_projected(updated, validate)
    except Exception as error:
        return _failure(f"移行後の型検証に失敗しました: {error}。手で編集してください。")
    return EditResult(ok=True, text=updated)


_VERSION_FIVE_LINE = re.compile(r"(schema_version:[ \t]*)5(([ \t]+#.*)?\r?\n?)")
_VERSION_SIX_LINE = re.compile(r"(schema_version:[ \t]*)6(([ \t]+#.*)?\r?\n?)")


def _migrate_five_to_six(text: str, validate: Callable[[str], object] = load_settings_text) -> EditResult:
    """Bump the marker to v6 only.

    ``backtest.history_sync`` is optional and its model defaults apply when it is
    absent, so an older file keeps its meaning without a new line; only the marker
    line changes.
    """
    lines = text.splitlines(keepends=True)
    marker = next((i for i, line in enumerate(lines) if _VERSION_FIVE_LINE.fullmatch(line)), None)
    if marker is None:
        return _failure("schema_version: 5 の行を見つけられません。手で編集してください。")
    lines[marker], replaced = _VERSION_FIVE_LINE.subn(r"\g<1>6\g<2>", lines[marker], count=1)
    if replaced != 1:
        return _failure("schema_version: 5 の行を書き換えられませんでした。手で編集してください。")
    updated = "".join(lines)
    try:
        _validate_projected(updated, validate)
    except Exception as error:
        return _failure(f"移行後の型検証に失敗しました: {error}。手で編集してください。")
    return EditResult(ok=True, text=updated)


def _migrate_six_to_seven(text: str, validate: Callable[[str], object] = load_settings_text) -> EditResult:
    projected = _remove_retired_paths(text)
    if not projected.ok or projected.text is None:
        return projected
    lines = projected.text.splitlines(keepends=True)
    marker = next((i for i, line in enumerate(lines) if _VERSION_SIX_LINE.fullmatch(line)), None)
    if marker is None:
        return _failure("schema_version: 6 の行を見つけられません。手で編集してください。")
    lines[marker], count = _VERSION_SIX_LINE.subn(r"\g<1>7\g<2>", lines[marker], count=1)
    if count != 1:
        return _failure("schema_version: 6 の行を書き換えられませんでした。手で編集してください。")
    updated = "".join(lines)
    expected = _expected_projection(yaml.safe_load(text) or {})
    expected["schema_version"] = 7
    if yaml.safe_load(updated) != expected:
        return _failure("移行で廃止キー以外の値が変わるため中止しました。手で編集してください。")
    # 型検証は最後の版の文書に対して migrate() が 1 回だけ行う。この段の結果は
    # 版 7 の文書で、次の段が廃止キーを外す前の現行 model では検証できない。
    return EditResult(ok=True, text=updated)


_VERSION_SEVEN_LINE = re.compile(r"(schema_version:[ \t]*)7(([ \t]+#.*)?\r?\n?)")
_OLD_ARCHIVE_BYTES_COMMENT = "# plugins/_archive の保持上限 (bytes、既定 200MB)"
_NEW_ARCHIVE_BYTES_COMMENT = (
    "# plugins/_archive の総量の警告の目安 (bytes、既定 200MB)。"
    "起動時に数え、超えたら警告するだけで写しは消さない")
_ARCHIVE_BYTES_LINE = re.compile(
    r"^([ \t]+archive_max_bytes:[ \t]*[^#\r\n]*?[ \t]+)" + re.escape(_OLD_ARCHIVE_BYTES_COMMENT)
    + r"(\r?\n?)$")


def _archive_bytes_line_index(text: str) -> int | None:
    """0-based line of the real ``improve.archive_max_bytes`` key, found by YAML node position
    so a same-shaped line inside a string value is never matched."""
    try:
        root = yaml.compose(text)
    except yaml.YAMLError:
        return None
    if not isinstance(root, yaml.MappingNode):
        return None
    for key, value in root.value:
        if getattr(key, "value", None) == "improve" and isinstance(value, yaml.MappingNode):
            for inner_key, _ in value.value:
                if getattr(inner_key, "value", None) == "archive_max_bytes":
                    return inner_key.start_mark.line
    return None


def _refresh_archive_bytes_comment(lines: list[str]) -> list[str]:
    """Replace the comment on ``archive_max_bytes`` only when it is exactly the old default
    one; a comment the user wrote stays. Values never change."""
    index = _archive_bytes_line_index("".join(lines))
    if index is None or index >= len(lines):
        return lines
    out = list(lines)
    out[index] = _ARCHIVE_BYTES_LINE.sub(
        lambda m: m.group(1) + _NEW_ARCHIVE_BYTES_COMMENT + m.group(2), out[index])
    return out


def _migrate_seven_to_eight(text: str, validate: Callable[[str], object] = load_settings_text) -> EditResult:
    """Remove ``improve.archive_max_missions`` and bump the marker to v8.

    Archives with a ledger row are no longer deleted by count, so the key has no meaning;
    ``improve.archive_max_bytes`` stays and now means a warning guide. Only the retired line,
    the marker and the old default comment on that key change."""
    projected = _remove_retired_paths(text, _RETIRED_V8_PATHS)
    if not projected.ok or projected.text is None:
        return projected
    lines = projected.text.splitlines(keepends=True)
    marker = next((i for i, line in enumerate(lines) if _VERSION_SEVEN_LINE.fullmatch(line)), None)
    if marker is None:
        return _failure("schema_version: 7 の行を見つけられません。手で編集してください。")
    lines[marker], count = _VERSION_SEVEN_LINE.subn(r"\g<1>8\g<2>", lines[marker], count=1)
    if count != 1:
        return _failure("schema_version: 7 の行を書き換えられませんでした。手で編集してください。")
    updated = "".join(_refresh_archive_bytes_comment(lines))
    expected = _expected_projection(yaml.safe_load(text) or {}, _RETIRED_V8_PATHS)
    expected["schema_version"] = 8
    if yaml.safe_load(updated) != expected:
        return _failure("移行で廃止キー以外の値が変わるため中止しました。手で編集してください。")
    # 版 8 の文書は、次の段が廃止キーを外す前の現行 model では検証できない。
    return EditResult(ok=True, text=updated)


_VERSION_EIGHT_LINE = re.compile(r"(schema_version:[ \t]*)8(([ \t]+#.*)?\r?\n?)")


def _migrate_eight_to_nine(text: str, validate: Callable[[str], object] = load_settings_text) -> EditResult:
    """``datafeed.outage`` を消して版 9 にする (停止からの再開に設定が要らなくなった)。
    変えるのは消す行・空になった見出し・版の行だけ。"""
    projected = _remove_retired_paths(text, _RETIRED_V9_PATHS)
    if not projected.ok or projected.text is None:
        return projected
    lines = projected.text.splitlines(keepends=True)
    marker = next((i for i, line in enumerate(lines) if _VERSION_EIGHT_LINE.fullmatch(line)), None)
    if marker is None:
        return _failure("schema_version: 8 の行を見つけられません。手で編集してください。")
    lines[marker], count = _VERSION_EIGHT_LINE.subn(r"\g<1>9\g<2>", lines[marker], count=1)
    if count != 1:
        return _failure("schema_version: 8 の行を書き換えられませんでした。手で編集してください。")
    updated = "".join(lines)
    expected = _expected_projection(yaml.safe_load(text) or {}, _RETIRED_V9_PATHS)
    expected["schema_version"] = 9
    if yaml.safe_load(updated) != expected:
        return _failure("移行で廃止キー以外の値が変わるため中止しました。手で編集してください。")
    return EditResult(ok=True, text=updated)


_VERSION_NINE_LINE = re.compile(r"(schema_version:[ \t]*)9(([ \t]+#.*)?\r?\n?)")


def _migrate_nine_to_ten(text: str, validate: Callable[[str], object] = load_settings_text) -> EditResult:
    """版の行だけを 10 にする。``pair_rules`` の ``day_close_before_min`` は省ければ既定が
    効くので書き足さない。"""
    lines = text.splitlines(keepends=True)
    marker = next((i for i, line in enumerate(lines) if _VERSION_NINE_LINE.fullmatch(line)), None)
    if marker is None:
        return _failure("schema_version: 9 の行を見つけられません。手で編集してください。")
    lines[marker], count = _VERSION_NINE_LINE.subn(r"\g<1>10\g<2>", lines[marker], count=1)
    if count != 1:
        return _failure("schema_version: 9 の行を書き換えられませんでした。手で編集してください。")
    updated = "".join(lines)
    try:
        _validate_projected(updated, validate)
    except Exception as error:
        return _failure(f"移行後の型検証に失敗しました: {error}。手で編集してください。")
    return EditResult(ok=True, text=updated)


_VERSION_TEN_LINE = re.compile(r"(schema_version:[ \t]*)10(([ \t]+#.*)?\r?\n?)")


def _migrate_ten_to_eleven(text: str, validate: Callable[[str], object] = load_settings_text) -> EditResult:
    """版の行だけを 11 にする。``market_map`` は省けば空 (取得しない) なので書き足さない。"""
    lines = text.splitlines(keepends=True)
    marker = next((i for i, line in enumerate(lines) if _VERSION_TEN_LINE.fullmatch(line)), None)
    if marker is None:
        return _failure("schema_version: 10 の行を見つけられません。手で編集してください。")
    lines[marker], count = _VERSION_TEN_LINE.subn(r"\g<1>11\g<2>", lines[marker], count=1)
    if count != 1:
        return _failure("schema_version: 10 の行を書き換えられませんでした。手で編集してください。")
    updated = "".join(lines)
    try:
        _validate_projected(updated, validate)
    except Exception as error:
        return _failure(f"移行後の型検証に失敗しました: {error}。手で編集してください。")
    return EditResult(ok=True, text=updated)


def migrate(text: str, validate: Callable[[str], object] = load_settings_text) -> EditResult:
    """Migrate a settings document only through the explicitly listed versions.

    ``validate`` is the final type check; callers that cannot see the environment
    (secrets live in .env) pass a validator that does not depend on it."""
    duplicates = find_duplicate_keys(text)
    if duplicates:
        details = "; ".join(f"{key} (行 " + " と ".join(map(str, lines)) + ")"
                            for key, lines in duplicates.items())
        return _failure(f"重複キーがあります: {details}。手で編集してください。")
    version, reason = _schema_version(text)
    if reason:
        return _failure(reason)
    if version > CURRENT_SCHEMA_VERSION:
        return _failure("settings がこの afx より新しい版です。afx を更新してから再実行してください。")
    while version < CURRENT_SCHEMA_VERSION:
        if version == 0:
            result = _migrate_zero_to_one(text, validate)
        elif version == 1:
            result = _migrate_one_to_two(text)
        elif version == 2:
            result = _migrate_two_to_three(text, validate)
        elif version == 3:
            result = _migrate_three_to_four(text, validate)
        elif version == 4:
            result = _migrate_four_to_five(text, validate)
        elif version == 5:
            result = _migrate_five_to_six(text, validate)
        elif version == 6:
            result = _migrate_six_to_seven(text, validate)
        elif version == 7:
            result = _migrate_seven_to_eight(text, validate)
        elif version == 8:
            result = _migrate_eight_to_nine(text, validate)
        elif version == 9:
            result = _migrate_nine_to_ten(text, validate)
        elif version == 10:
            result = _migrate_ten_to_eleven(text, validate)
        else:
            return _failure("この settings の移行経路がありません。手で編集してください。")
        if not result.ok or result.text is None:
            return result
        text = result.text
        version += 1
    if version == CURRENT_SCHEMA_VERSION:
        try:
            validate(text)
        except Exception as error:
            return _failure(f"移行後の型検証に失敗しました: {error}。手で編集してください。")
        return EditResult(ok=True, text=text)
    return _failure("この settings の移行経路がありません。手で編集してください。")
