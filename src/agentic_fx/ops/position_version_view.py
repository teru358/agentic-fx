"""建玉と待機中の注文の、出した版と配備中の版の違いを示す語。"""
from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from agentic_fx.plugin import read_model
from agentic_fx.plugin.read_model import LiveScan
from agentic_fx.plugin.read_model_inputs import scan_live

PREVIOUS_VERSION = "前の版"
STOPPED_STRATEGY = "停止した戦略"
UNKNOWN_VERSION = "版不明"


def scan(plugins_root: Path | None) -> LiveScan:
    """例外は出さない。読めなければ「版不明」になる走査結果を返す。"""
    if plugins_root is not None:
        try:
            return scan_live(plugins_root)
        except Exception:  # noqa: BLE001 - 表示で建玉の一覧を落とさない
            pass
    return LiveScan(read_model.SOURCE_UNAVAILABLE)


def _word(live: LiveScan, name: str, content_hash: object) -> str | None:
    if live.status != read_model.SOURCE_OK:
        return UNKNOWN_VERSION
    entry = next((e for e in live.entries if e.entry_name == name), None)
    if entry is None:
        return STOPPED_STRATEGY
    if entry.meta is None or not isinstance(content_hash, str) or not content_hash:
        return UNKNOWN_VERSION
    return None if entry.meta.content_hash == content_hash else PREVIOUS_VERSION


def notes(live: LiveScan, versions: Iterable[tuple[str, object]]) -> list[dict]:
    """(戦略名, 注文を出した版) の組ごとの違い。配備中の版と同じ組は出さない。戦略名は
    人や改善 agent が決める値なので、固定の語 (`state`) と欄を分ける。"""
    out = []
    for name, content_hash in versions:
        word = _word(live, name, content_hash)
        note = {"strategy": name, "state": word}
        if word is not None and note not in out:
            out.append(note)
    return out
