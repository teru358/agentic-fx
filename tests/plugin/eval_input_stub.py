"""再生を差し替えるゲートの test 用。履歴を写さず、渡された接続をそのまま読ませる。

写しと復元そのものは `tests/backtest/test_eval_input.py` が本物で確かめる。"""
from __future__ import annotations

from pathlib import Path


class _Borrowed:
    def __init__(self, conn):
        self._conn = conn

    def close(self):
        pass

    def __getattr__(self, name):
        return getattr(self._conn, name)


class _StubInput:
    snapshot_id = 0
    repair_generation = "none"

    def __init__(self, conn, eval_now, no_bars_path):
        self._conn, self.eval_now = conn, eval_now
        self.no_bars_path = no_bars_path if no_bars_path is None else Path(no_bars_path)

    def connect(self):
        return _Borrowed(self._conn)

    def release(self):
        pass


def stub_capture(monkeypatch) -> None:
    monkeypatch.setattr(
        "agentic_fx.backtest.eval_input.capture",
        lambda conn, *, eval_now, no_bars_path=None, **_kw: _StubInput(
            conn, eval_now, no_bars_path))
