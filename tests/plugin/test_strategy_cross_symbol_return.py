"""価格をそのまま返す参照指標と主系列から、2 銘柄のリターンの差を戦略の中で計算する。

disk の plugin を loader と resolver に通し、本物の worker で backtest の経路と
本番の signal の経路を動かす。期待値は下の終値から手で決めた値。
保存される signal に残る数は価格だけなので、戦略は差を `stop_loss = 1 + 差` で出す。
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from agentic_fx.backtest.dataset import HistoryDataset
from agentic_fx.core.contracts import Bar
from agentic_fx.plugin import loader, strategy_adapter
from agentic_fx.plugin.resolve import (
    ApprovedInventory, IndicatorResolutionError, is_relock_transition,
    resolve_indicator_deps,
)
from agentic_fx.plugin.signal_producer import SignalProducer
from agentic_fx.store import ohlcv as ohlcv_store
from agentic_fx.tools import improve_staging_tools
from tests.backtest.factories import SETTINGS
from tests.plugin.test_signal_producer_reference import (
    SOURCE, _Activity, _conn, _settings,
)

OHLCV = Path(__file__).resolve().parents[2] / "docs" / "examples" / "plugins" / "ohlcv"
WATCH = SETTINGS.model_copy(update={
    "datafeed": SETTINGS.datafeed.model_copy(update={"watch_symbols": ["JP225"]})})
T0 = datetime(2026, 7, 22, 0, tzinfo=timezone.utc)   # Wednesday
HOUR = timedelta(hours=1)

#          h0     h1     h2     h3     h4     h5     h6
MAIN = [100.0, 100.0, 110.0, 120.0, 121.0, 132.0, 145.2]
REF = [200.0, 200.0, 210.0, 220.0, 252.0, 220.0, 277.2]
# 2 本分のリターンの差 (主 - 参照)。h2 は 10% - 5%、h4 は 10% - 20%。
FULL = {2: 0.05, 3: 0.1, 4: -0.1, 5: 0.1, 6: 0.1}

CROSS_PY = """
def evaluate(df, indicators, signals, params):
    n = params["n"]
    main = df["close"].iloc[-(n + 1):]
    ref = indicators["ref"]["close"].iloc[-(n + 1):]
    if len(main) < n + 1 or main.isna().any() or ref.isna().any():
        return {"action": "hold", "rationale": "gap"}
    spread = (main.pct_change(n, fill_method=None).iloc[-1]
              - ref.pct_change(n, fill_method=None).iloc[-1])
    return {"action": "open", "rationale": "spread", "direction": "long",
            "entry_type": "market", "limit_price": None,
            "stop_loss": float(1.0 + spread), "take_profit": None}
"""

MAIN_ONLY_PY = """
def evaluate(df, indicators, signals, params):
    return {"action": "hold", "rationale": "x"}
"""


def _strategy(base: Path, *, max_age: str | None = "1m", max_bars: int = 3,
              reference: bool = True, plugin_py: str = CROSS_PY):
    d = base / "cross"
    d.mkdir(parents=True)
    config = {"kind": "strategy", "timeframe": "1h", "pairs": ["USDJPY"],
              "exit_mode": "levels", "max_bars": max_bars, "params": {"n": 2}}
    if reference:
        ref = {"plugin": "ohlcv", "symbol": "JP225", "timeframe": "1h"}
        if max_age is not None:
            ref["max_age"] = max_age
        config["indicators"] = {"ref": ref}
    (d / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
    (d / "plugin.py").write_text(plugin_py)
    (d / "test_plugin.py").write_text("def test_x():\n    pass\n")
    return _discover(d)


def _discover(d: Path):
    meta, reason = loader.discover_one_with_reason(d, d.name)
    assert reason is None, reason
    return meta


def _inventory(root: Path) -> ApprovedInventory:
    target = root / "ohlcv"
    if not target.exists():
        shutil.copytree(OHLCV, target, ignore=shutil.ignore_patterns("__pycache__"))
    return ApprovedInventory(root=root.resolve(), metas=(_discover(target),))


def _resolve(meta, inventory, pin_mode="ignore"):
    return resolve_indicator_deps(meta, inventory, settings=WATCH, pin_mode=pin_mode)


def _world(tmp_path, *, main_hours=range(7), ref_hours=range(7), conn=None):
    """各時刻を、本番の cache の 1h 足と、再生用の 1m 足の両方に入れる。"""
    conn = conn or _conn(tmp_path)
    for symbol, closes, hours in (("USDJPY", MAIN, main_hours),
                                  ("JP225", REF, ref_hours)):
        for h in hours:
            t, price = T0 + h * HOUR, closes[h]
            ohlcv_store.import_history_bars(conn, [
                (symbol, "1m", (t + timedelta(minutes=m)).isoformat(),
                 price, price, price, price, 1.0, 0.01) for m in range(60)],
                source="dukascopy")
            ohlcv_store.upsert_cache_bars(
                conn, [Bar(symbol, "1h", t, price, price, price, price, 60.0, 0.01)],
                source=SOURCE)
    return conn


def _difference(intent: dict) -> float:
    return round(intent["stop_loss"] - 1.0, 4)


def _backtest(conn, meta, resolved, hours):
    """(足の時刻 -> 出た差, skip の理由の件数)。"""
    opened = {}
    source = strategy_adapter.build_intent_source(
        meta, conn=conn, pair="USDJPY", dataset=HistoryDataset("dukascopy", "1m"),
        settings=WATCH, resolved=resolved)
    try:
        for h in hours:
            intent = source(
                Bar("USDJPY", "1h", T0 + h * HOUR, 1.0, 1.0, 1.0, 1.0, 1.0))
            if intent is not None:
                opened[h] = _difference(intent)
    finally:
        source.close()
    return opened, source.skip_counts


def _live(conn, meta, resolved, hours):
    producer, activity = SignalProducer(), _Activity()
    for h in hours:
        producer.evaluate_due_plugins(
            conn, plugins=[meta], now=T0 + (h + 1) * HOUR + timedelta(seconds=30),
            source=SOURCE, settings=_settings(), activity=activity,
            resolved_by_identity={(meta.name, meta.content_hash): resolved})
    assert not activity.events("plugin_eval_failed")
    opened = {}
    for row in conn.execute("SELECT bar_ts, payload_json FROM signals"):
        h = int((datetime.fromisoformat(row["bar_ts"]) - T0) / HOUR)
        opened[h] = _difference(json.loads(row["payload_json"]))
    return opened, activity


def _both(tmp_path, *, ref_hours=range(7), max_age="1m"):
    """2 経路の判断が同じであることを確かめて返す。"""
    conn = _world(tmp_path, ref_hours=ref_hours)
    meta = _strategy(tmp_path / "candidate", max_age=max_age)
    resolved = _resolve(meta, _inventory(tmp_path / "plugins"))
    hours = range(2, 7)
    replayed, skips = _backtest(conn, meta, resolved, hours)
    live, activity = _live(conn, meta, resolved, hours)
    conn.close()
    assert replayed == live
    return replayed, skips, activity


def test_every_bar_present_gives_the_hand_computed_return_difference(tmp_path):
    decisions, skips, _ = _both(tmp_path)

    assert decisions == FULL
    assert skips == {}


def test_a_hole_in_the_reference_skips_every_window_that_contains_it(tmp_path):
    decisions, skips, _ = _both(tmp_path, ref_hours=(0, 1, 2, 4, 5, 6))

    # afx が除くのは末尾が欠ける h3 だけで、h4 と h5 は戦略が見送る。
    assert skips == {"age_exceeded": 1}
    # h3 は末尾が欠け、h4 は途中、h5 は窓の先頭が欠ける。h6 の窓は穴の後だけ。
    assert decisions == {2: FULL[2], 6: FULL[6]}


def test_the_default_max_age_fills_the_hole_with_the_previous_value(tmp_path):
    decisions, _, _ = _both(tmp_path, ref_hours=(0, 1, 2, 4, 5, 6), max_age=None)

    # h3 の参照は h2 の 210 になる: h3 は 20% - 5%、h5 は 10% - (220/210 - 1)。
    assert decisions == {**FULL, 3: 0.15, 5: 0.0524}


def test_a_missing_reference_tail_skips_the_bar_before_the_strategy(tmp_path):
    decisions, skips, activity = _both(tmp_path, ref_hours=range(5))

    assert decisions == {h: FULL[h] for h in (2, 3, 4)}
    assert skips == {"age_exceeded": 2}
    assert any("reason=age_exceeded" in e
               for e in activity.events("reference_stale"))


def test_bars_added_later_do_not_change_earlier_decisions(tmp_path):
    conn = _world(tmp_path, main_hours=range(5), ref_hours=range(5))
    meta = _strategy(tmp_path / "candidate")
    resolved = _resolve(meta, _inventory(tmp_path / "plugins"))
    before, _ = _backtest(conn, meta, resolved, range(2, 5))

    _world(tmp_path, main_hours=(5, 6), ref_hours=(5, 6), conn=conn)
    after, _ = _backtest(conn, meta, resolved, range(2, 7))
    live, _ = _live(conn, meta, resolved, range(2, 5))
    conn.close()

    assert before == live == {h: FULL[h] for h in (2, 3, 4)}
    assert after == FULL


def test_the_window_cannot_exceed_the_reference_indicators_max_bars(tmp_path):
    inventory = _inventory(tmp_path / "plugins")
    limit = inventory.by_name("ohlcv").max_bars

    _resolve(_strategy(tmp_path / "at", max_bars=limit), inventory)
    with pytest.raises(IndicatorResolutionError) as error:
        _resolve(_strategy(tmp_path / "over", max_bars=limit + 1), inventory)
    assert error.value.reason == "reference_window_exceeds_max_bars"


def _lock(candidate: Path, inventory: ApprovedInventory) -> dict:
    view = {"plugins": [
        {"name": m.name, "kind": m.kind, "pairs": [], "params": m.params,
         "outputs": list(m.outputs), "content_hash": m.content_hash}
        for m in inventory.metas], "pin_broken_strategies": []}
    tools = improve_staging_tools.build_improve_staging_tooldefs(
        staging_dir=candidate.parent, settings=WATCH,
        source_snapshot_dir=candidate.parent / "snapshot", inventory_view=view)
    out = {t.name: t.func for t in tools}["lock_staging_deps"](candidate.name)
    assert out["ok"] is True, out
    return out


def test_lock_and_relock_keep_the_reference_declaration(tmp_path):
    root = tmp_path / "plugins"
    inventory = _inventory(root)
    candidate = _strategy(tmp_path / "candidate").path

    _lock(candidate, inventory)
    (item,) = _resolve(_discover(candidate), inventory, "require").items
    assert (item.literal_symbol, item.timeframe, item.max_age_seconds) == ("JP225", "1h", 60)

    deployed = tmp_path / "deployed" / "cross"
    shutil.copytree(candidate, deployed)
    source = root / "ohlcv" / "plugin.py"
    source.write_text(source.read_text() + "\n# next version\n")
    updated = _inventory(root)
    with pytest.raises(IndicatorResolutionError) as error:
        _resolve(_discover(candidate), updated, "require")
    assert error.value.reason == "pin_mismatch"

    assert _lock(candidate, updated)["changed"] is True
    (item,) = _resolve(_discover(candidate), updated, "require").items
    assert item.max_age_seconds == 60
    assert is_relock_transition(candidate, deployed, updated) is True


def test_lock_and_relock_without_dependencies_change_nothing(tmp_path):
    inventory = _inventory(tmp_path / "plugins")
    candidate = _strategy(tmp_path / "candidate", reference=False,
                          plugin_py=MAIN_ONLY_PY).path

    before = _discover(candidate).content_hash

    first = _lock(candidate, inventory)
    second = _lock(candidate, inventory)

    assert first["pins"] == second["pins"] == {}
    assert first["changed"] is second["changed"] is False
    assert first["content_hash"] == second["content_hash"] == before
    assert _resolve(_discover(candidate), inventory, "require").items == ()
