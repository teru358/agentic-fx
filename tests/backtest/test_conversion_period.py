"""換算の足が要る銘柄の評価は、足がそろう期間から数え、足が無ければ名指しで断る。"""
import json
from datetime import timedelta

import pytest

from agentic_fx.backtest import excess, holdout
from agentic_fx.backtest.cli import _conversion_history_guard
from agentic_fx.backtest.runner import BacktestResult
from agentic_fx.plugin import strategy_gate
from agentic_fx.store import ohlcv
from tests.backtest.factories import DATASET_1M, H, SETTINGS, _conn, _row_at

EUR = SETTINGS.model_copy(update={"pairs": ["EURUSD"]})
FIRST = H - timedelta(days=200)
LATE = H - timedelta(days=150)
NOW = H


def _seed(conn, symbol, *times):
    ohlcv.import_history_bars(conn, [
        _row_at(t, o=1.0, h=1.1, l=0.9, c=1.0, symbol=symbol) for t in times],
        source="dukascopy")


@pytest.fixture
def replayed(monkeypatch):
    calls = []

    def fake(settings, *, symbol, dataset, start, end, intent_source,
             eval_timeframe="1h", history_conn):
        calls.append(start)
        return BacktestResult(
            orders=[], equity_curve=[(start.isoformat(), 1e6)], start=start,
            end=end, source=dataset.source, fallback_spread_used=False)

    monkeypatch.setattr(holdout, "run_replay", fake)
    return calls


def _run(fn, conn, symbol, settings=EUR):
    fn(settings, history_conn=conn, symbol=symbol, dataset=DATASET_1M,
       intent_source=lambda bar: None, eval_timeframe="1h", plugin_ref="p",
       content_hash="c", kind="strategy", now=NOW)


def test_the_period_starts_where_every_needed_symbol_has_bars(tmp_path, replayed):
    conn = _conn(tmp_path)
    _seed(conn, "EURUSD", FIRST, LATE, LATE + timedelta(minutes=1))
    _seed(conn, "USDJPY", LATE)
    _run(holdout.run_in_sample, conn, "EURUSD")
    assert replayed == [LATE]
    row = conn.execute("SELECT params_json, period_start FROM backtest_runs").fetchone()
    assert row["period_start"] == LATE.isoformat()
    params = json.loads(row["params_json"])
    assert params["raw_grid_bars_present"] == 2
    assert params["conversion_bars"]["USDJPY"]["raw_grid_bars_present"] == 1
    assert params["conversion_bars"]["USDJPY"]["raw_grid_bars_expected"] == (
        params["raw_grid_bars_expected"])


def test_a_pair_in_the_account_currency_records_no_conversion_counts(tmp_path, replayed):
    conn = _conn(tmp_path)
    _seed(conn, "USDJPY", FIRST)
    _run(holdout.run_in_sample, conn, "USDJPY", SETTINGS)
    assert replayed == [FIRST]
    params = conn.execute("SELECT params_json FROM backtest_runs").fetchone()[0]
    assert "conversion_bars" not in json.loads(params)


@pytest.mark.parametrize("fn", [holdout.run_in_sample, holdout.run_holdout_gate])
def test_no_conversion_bars_is_a_history_error_naming_the_symbol(tmp_path, replayed, fn):
    conn = _conn(tmp_path)
    _seed(conn, "EURUSD", FIRST)
    with pytest.raises(holdout.NoHistoryError, match="USDJPY"):
        _run(fn, conn, "EURUSD")
    assert replayed == []


def test_the_holdout_starts_no_earlier_than_the_conversion_bars(tmp_path, replayed):
    conn = _conn(tmp_path)
    late = NOW - timedelta(days=3)
    _seed(conn, "EURUSD", FIRST)
    _seed(conn, "USDJPY", late)
    _run(holdout.run_holdout_gate, conn, "EURUSD")
    assert replayed == [late]


def test_the_baseline_starts_with_the_candidate_replay(tmp_path, monkeypatch):
    conn = _conn(tmp_path)
    _seed(conn, "EURUSD", FIRST)
    _seed(conn, "USDJPY", LATE)
    seen = {}
    monkeypatch.setattr(excess, "measure_excess",
                        lambda proposals, **kw: seen.update(kw) or {})
    strategy_gate._measure_excess(
        [], history_conn=conn, settings=EUR, dataset=DATASET_1M, pairs=["EURUSD"],
        eval_timeframe="1h", eval_now=NOW, content_hash="c")
    assert seen["pair_starts"] == {"EURUSD": LATE}
    assert seen["start"] == LATE


class _Args:
    symbol, source, base_interval = "EURUSD", "dukascopy", "1m"

    def __init__(self, start):
        self.from_ = start


def test_an_explicit_period_is_refused_rather_than_shortened(tmp_path, capsys):
    conn = _conn(tmp_path)
    _seed(conn, "EURUSD", FIRST)
    assert not _conversion_history_guard(conn, EUR, _Args(FIRST))
    assert "USDJPY" in capsys.readouterr().err
    _seed(conn, "USDJPY", LATE)
    assert not _conversion_history_guard(conn, EUR, _Args(FIRST))
    assert "覆いません" in capsys.readouterr().err
    assert _conversion_history_guard(conn, EUR, _Args(LATE))


def test_the_gate_checks_the_history_of_the_conversion_symbol(tmp_path):
    asked = []

    def health(conn, *, pairs, **_kwargs):
        asked.append(pairs)
        raise RuntimeError("stop here")

    strategy_gate._check_history(
        _conn(tmp_path), dataset=DATASET_1M, pairs=["EURUSD"], now=NOW, settings=EUR,
        fn=health, no_bars_path=tmp_path / "none.yaml")
    assert asked == [["EURUSD", "USDJPY"]]
