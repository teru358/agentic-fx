"""`pairs` に無い換算の銘柄も、自動の取得・手動の同期・status の対象になる。"""
from datetime import datetime, timezone

from agentic_fx import status_history
from agentic_fx.backtest import history_sync
from agentic_fx.core.history_reference import reference_symbols
from tests.backtest.factories import SETTINGS, _conn


def _settings(pairs, watch=()):
    return SETTINGS.model_copy(update={
        "pairs": pairs,
        "datafeed": SETTINGS.datafeed.model_copy(update={"watch_symbols": list(watch)})})


def test_the_conversion_symbol_is_fetched_from_the_bridge():
    assert reference_symbols(_settings(["EURUSD"])) == ["USDJPY"]
    assert reference_symbols(_settings(["EURUSD"], ["JP225", "USDJPY"])) == ["JP225", "USDJPY"]
    assert reference_symbols(_settings(["EURUSD", "USDJPY"], ["JP225"])) == ["JP225"]
    assert reference_symbols(_settings(["USDJPY"], ["JP225"])) == ["JP225"]


def test_manual_sync_treats_the_conversion_symbol_as_primary():
    assert history_sync.split_targets(_settings(["EURUSD"], ["JP225", "USDJPY"])) == (
        ["EURUSD", "USDJPY"], ["JP225"])
    assert history_sync.split_targets(_settings(["USDJPY"], ["JP225"])) == (
        ["USDJPY"], ["JP225"])


def test_status_diagnoses_the_conversion_symbol_like_the_gate(tmp_path):
    conn = _conn(tmp_path)
    settings = _settings(["EURUSD"])
    settings = settings.model_copy(update={
        "backtest": settings.backtest.model_copy(update={"eval_source": "mt5"})})
    status = status_history.collect(
        tmp_path, settings, conn, "UTC", datetime(2026, 7, 22, 12, tzinfo=timezone.utc))
    assert [p.symbol for p in status.evaluation_history.pairs] == ["EURUSD", "USDJPY"]
