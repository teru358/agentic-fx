"""policy/directives.md — 末尾 4000 文字注入 + サイズ警告 (設計書 §8)。追記は Phase 2。"""
from __future__ import annotations

from pathlib import Path

from agentic_fx.policy_projection import POLICY_TAIL_LIMIT, strip_managed_markers


def directives_path(root: Path) -> Path:
    """`policy add` の追記先であり Mission 注入元でもある directives.md の場所。"""
    return root / "policy" / "directives.md"


class Policy:
    def __init__(self, path: Path) -> None:
        self._path = path

    def tail(self, chars: int = POLICY_TAIL_LIMIT) -> str:
        if chars <= 0:
            return ""
        try:
            return strip_managed_markers(self._path.read_text(encoding="utf-8"))[-chars:]
        except OSError:
            return ""

    def size_warning(self, limit_chars: int = 16000) -> str | None:
        try:
            text = strip_managed_markers(self._path.read_text(encoding="utf-8"))
            if len(text) > limit_chars:
                return (f"警告: {self._path} が {limit_chars} 文字を超えています。"
                        f"注入は末尾 {POLICY_TAIL_LIMIT} 文字のみです。手動で整理してください。")
        except OSError:
            pass
        return None
