"""再生の状態を置く一時 dir は、どの終わり方でも残らない。"""
import tempfile
from datetime import timedelta

import pytest

from agentic_fx.backtest.runner import ReplayAbandoned, run_replay

from tests.backtest.factories import WED, SETTINGS, _conn, DATASET_1M
from tests.backtest.test_runner import _seed_history


@pytest.fixture
def tmp_root(tmp_path, monkeypatch):
    root = tmp_path / "tmproot"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def _replay(hist, source):
    return run_replay(SETTINGS, symbol="USDJPY", dataset=DATASET_1M, start=WED,
                      end=WED + timedelta(hours=2), intent_source=source,
                      eval_timeframe="1h", history_conn=hist)


def test_no_state_dir_remains_after_a_replay(tmp_path, tmp_root):
    hist = _conn(tmp_path)
    _seed_history(hist)
    seen = []

    def source(bar):
        seen.extend(p.name for p in tmp_root.iterdir())
        return None

    _replay(hist, source)
    assert any(name.startswith("afx-replay-") for name in seen)
    assert list(tmp_root.iterdir()) == []


def test_no_state_dir_remains_when_the_replay_raises(tmp_path, tmp_root):
    hist = _conn(tmp_path)
    _seed_history(hist)

    def source(bar):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        _replay(hist, source)
    assert list(tmp_root.iterdir()) == []


def test_no_state_dir_remains_when_the_replay_is_abandoned(tmp_path, tmp_root):
    hist = _conn(tmp_path)
    _seed_history(hist)
    seen = []

    def should_stop():
        seen.append(len(list(tmp_root.iterdir())))
        return len(seen) > 3

    with pytest.raises(ReplayAbandoned):
        run_replay(SETTINGS, symbol="USDJPY", dataset=DATASET_1M, start=WED,
                   end=WED + timedelta(hours=2), intent_source=lambda bar: None,
                   eval_timeframe="1h", history_conn=hist,
                   should_stop=should_stop)
    assert seen[0] == 1
    assert list(tmp_root.iterdir()) == []
