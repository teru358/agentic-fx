"""`plugin try` の test 用の作業 root。設定・DB・合成履歴・候補はすべて tmp の下に置く。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from agentic_fx.config import load_settings
from agentic_fx.plugin import candidate_try, loader
from agentic_fx.store import db as db_store
from agentic_fx.store import ohlcv
from tests.fixtures import indicator_wiring as fx
from tests.plugin.reevaluation_world import (
    BARS_START, CONFIG, EXAMPLE, SOURCE, STARTED, TEST_PY, strategy_py, synthetic_rows,
)

NOW = STARTED
PAIRS = ("USDJPY", "EURUSD")
TWO_PAIR_CONFIG = CONFIG.replace("[USDJPY]", "[USDJPY, EURUSD]")



def scaled_py(note: str = "") -> str:
    """値幅を価格に比例させた版。USDJPY の水準では `strategy_py` と同じ幅になる。"""
    return (strategy_py(note=note)
            .replace("close - 0.3", "close * (1 - 0.002)")
            .replace("close + 0.6", "close * (1 + 0.004)"))


PINNED_CONFIG = CONFIG + "indicators:\n  sma: {plugin: sma}\n"


def _write_settings(root: Path) -> None:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["pairs"] = list(PAIRS)
    data["backtest"].update(eval_source=SOURCE, base_interval="5m", holdout_months=1)
    data["improve"]["gate"]["max_trades_per_eval_bar"] = None
    (root / "config").mkdir()
    (root / "config" / "settings.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


class TryWorld:
    def __init__(self, root: Path):
        self.root = root
        self.plugins = root / "plugins"
        (self.plugins / "_human").mkdir(parents=True)
        (self.plugins / ".locks").mkdir()
        (root / "data").mkdir()
        (root / "logs").mkdir()
        _write_settings(root)
        self.settings = load_settings(root / "config" / "settings.yaml")
        self.db_path = root / "data" / "agentic.db"
        self.conn = db_store.connect(self.db_path)
        db_store.init_db(self.conn)
        rows = synthetic_rows()
        ohlcv.import_history_bars(self.conn, rows, source=SOURCE)
        # EURUSD は同じ形の波を 1/100 の水準に置く
        ohlcv.import_history_bars(
            self.conn,
            [("EURUSD", row[1], row[2], *(value / 100 for value in row[3:7]),
              row[7], row[8] / 100) for row in rows],
            source=SOURCE)

    def candidate(self, name: str = "cand", *, py: str | None = None,
                  config: str = CONFIG) -> Path:
        directory = self.plugins / "_human" / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "plugin.py").write_text(py or strategy_py())
        (directory / "config.yaml").write_text(config)
        (directory / "test_plugin.py").write_text(TEST_PY)
        return directory

    def deploy_indicator(self, name: str = "sma") -> str:
        fx.write_indicator(self.plugins, name)
        return fx.deploy_approved(self.conn, self.plugins, [name], now=NOW)[name]

    def try_(self, name: str = "cand", **overrides) -> dict:
        kwargs = dict(root=self.root, name=name, settings=self.settings, now=NOW,
                      deadline=float("inf"))
        kwargs.update(overrides)
        return candidate_try.run_try(self.conn, **kwargs)

    def rows(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM backtest_runs ORDER BY id")]

    def content_hash(self, name: str = "cand") -> str:
        return loader.content_hash(self.plugins / "_human" / name)

    def leftover_inputs(self) -> list[Path]:
        base = self.root / "data" / "eval-tmp"
        return [p for p in base.iterdir() if p.is_dir()] if base.is_dir() else []

    def rewrite_bars_from(self, start: str, change) -> None:
        """`start` 以降の足を `change(open, high, low, close)` で書き換える。"""
        self.conn.execute("BEGIN IMMEDIATE")
        for row in self.conn.execute(
                "SELECT rowid, open, high, low, close FROM ohlcv_history "
                "WHERE bar_time >= ?", (start,)).fetchall():
            self.conn.execute(
                "UPDATE ohlcv_history SET open=?, high=?, low=?, close=? WHERE rowid=?",
                (*change(*tuple(row)[1:]), row[0]))
        self.conn.commit()


def child_pids() -> set[int]:
    found: set[int] = set()
    for task in Path("/proc/self/task").iterdir():
        try:
            found.update(int(p) for p in (task / "children").read_text().split())
        except OSError:
            continue
    return found


__all__ = ["BARS_START", "CONFIG", "NOW", "PINNED_CONFIG", "TWO_PAIR_CONFIG",
           "TryWorld", "child_pids", "strategy_py", "timedelta", "datetime", "timezone"]
