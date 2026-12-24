"""`afx plugin bless` の端末確認の代わり。表示を覚え、求められた plugin 名を答える。"""
from __future__ import annotations

import re

import pytest


class FakeTerminal:
    def __init__(self, answer=None) -> None:
        # None なら求められた名前をそのまま返す
        self.answer = answer
        self.shown: list[str] = []
        self.prompts: list[str] = []
        self.closed = False

    def show(self, text: str) -> None:
        self.shown.append(text)

    def discard_input(self) -> None:
        pass

    def ask(self, prompt: str, *, exact: bool = False, timeout=None):
        self.prompts.append(prompt)
        if callable(self.answer):
            return self.answer()
        if self.answer is not None:
            return self.answer
        return re.search(r"plugin 名 \((\w+)\)", prompt).group(1)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def bless_terminal(monkeypatch):
    from agentic_fx.backtest import cli
    terminal = FakeTerminal()
    monkeypatch.setattr(cli, "_open_terminal", lambda: terminal)
    return terminal
