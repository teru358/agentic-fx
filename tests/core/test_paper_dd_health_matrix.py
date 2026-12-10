"""口座記録の故障状態の遷移表を tick 経由で全セル確かめる。"""
from datetime import timedelta

import pytest

from agentic_fx.core import paper_dd
from agentic_fx.core.paper_dd import (
    DDPolicy, HEALTH_FAILED, HEALTH_OK, HEALTH_UNVERIFIED)
from tests.core.test_paper_dd_record_only import (
    THRESHOLD, _count, _dd_equity, _events, _set_equity, _tick, _trips)
from tests.core.test_scheduler import SAT, WED, Env

STATES = [HEALTH_UNVERIFIED, HEALTH_OK, HEALTH_FAILED]
_NAN = float("nan")


def _make(tmp_path, state):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY,
              health_verified=state != HEALTH_UNVERIFIED)
    if state == HEALTH_FAILED:
        _set_equity(env, _NAN)
        _tick(env, 1)
        assert env.health.snapshot()["state"] == HEALTH_FAILED
    assert env.health.snapshot()["state"] == state
    return env


def _hit_valid(env, mp):
    _set_equity(env, _dd_equity(THRESHOLD / 4))
    _tick(env, 2)


def _hit_trip(env, mp):
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    _tick(env, 2)


def _hit_equity_nonpositive(env, mp):
    _set_equity(env, -5.0)
    _tick(env, 2)


def _hit_hwm_nonpositive(env, mp):
    env.conn.execute("UPDATE account_snapshots SET hwm=-1.0")
    env.conn.commit()
    _set_equity(env, -5.0)
    _tick(env, 2)


def _hit_record_failure(env, mp):
    def boom(*a, **k):
        raise ValueError("injected")
    mp.setattr(paper_dd, "trip_in_txn", boom)
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    _tick(env, 2)


def _hit_nan(env, mp):
    _set_equity(env, _NAN)
    _tick(env, 2)


def _hit_inf(env, mp):
    _set_equity(env, float("inf"))
    _tick(env, 2)


def _hit_stale(env, mp):
    mp.setattr(env.sched, "_evaluate_positions",
               lambda now: (1_000_000.0, 0.0, True))
    _tick(env, 2)


def _hit_evaluation_error(env, mp):
    def boom(now):
        raise RuntimeError("x")
    mp.setattr(env.sched, "_evaluate_positions", boom)
    _tick(env, 2)


def _hit_time_regression(env, mp):
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    with env.lock:
        env.sched.tick(WED - timedelta(minutes=1))


def _hit_market_closed(env, mp):
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    with env.lock:
        env.sched.tick(SAT)


_KEEP = object()
# 入力 -> (操作, 次の状態: None は変えない, 作動の件数, 失敗回数の増分, 理由)
_INPUTS = {
    "valid_mtm": (_hit_valid, HEALTH_OK, 0, 0, None),
    "trip": (_hit_trip, HEALTH_OK, 1, 0, None),
    "equity_nonpositive": (_hit_equity_nonpositive, HEALTH_OK, 0, 0, None),
    "hwm_nonpositive": (_hit_hwm_nonpositive, HEALTH_OK, 0, 0, None),
    "record_failure": (_hit_record_failure, HEALTH_FAILED, 0, 1, "record_failed"),
    "nan": (_hit_nan, HEALTH_FAILED, 0, 1, "record_failed"),
    "inf": (_hit_inf, HEALTH_FAILED, 0, 1, "record_failed"),
    "stale": (_hit_stale, None, 0, 0, "stale"),
    "evaluation_error": (_hit_evaluation_error, None, 0, 0,
                         "mark_to_market_error"),
    "time_regression": (_hit_time_regression, None, 0, 0,
                        "snapshot_out_of_order"),
    "market_closed": (_hit_market_closed, None, 0, 0, _KEEP),
}
# 状態・入力の組のうち、別の test が同じ結果を直接確かめているもの
_COVERED = {
    (HEALTH_UNVERIFIED, "valid_mtm"), (HEALTH_OK, "record_failure"),
    (HEALTH_FAILED, "evaluation_error"), (HEALTH_FAILED, "trip"),
}
_CELLS = [(s, i) for s in STATES for i in _INPUTS if (s, i) not in _COVERED]


@pytest.mark.parametrize("state,name", _CELLS,
                         ids=[f"{s}-{i}" for s, i in _CELLS])
def test_transition_table_cell(tmp_path, monkeypatch, state, name):
    env = _make(tmp_path, state)
    action, expected, trips, delta, reason = _INPUTS[name]
    snapshots_before = _count(env.conn, "account_snapshots")
    before = env.health.snapshot()
    action(env, monkeypatch)
    after = env.health.snapshot()
    assert after["state"] == (state if expected is None else expected)
    assert after["failures"] == before["failures"] + delta
    if expected == HEALTH_FAILED:
        # 落ちた tick の時刻。すでに failed なら最初の時刻のまま
        assert after["since"] == (
            before["since"] if state == HEALTH_FAILED
            else (WED + timedelta(minutes=2)).isoformat())
    elif expected == HEALTH_OK:
        assert after["since"] is None
    else:
        assert after["since"] == before["since"]
    assert after["last_reason"] == (
        before["last_reason"] if reason is _KEEP else reason)
    failed_events = _events(env).count("paper_dd_record_failed")
    restored_events = _events(env).count("paper_dd_record_restored")
    # 通知の元になる activity は上げ下げのときだけ 1 回ずつ
    went_down = expected == HEALTH_FAILED or state == HEALTH_FAILED
    assert failed_events == (1 if went_down else 0)
    assert restored_events == (
        1 if state == HEALTH_FAILED and expected == HEALTH_OK else 0)
    assert len(_trips(env)) == trips
    if expected == HEALTH_OK:
        assert _count(env.conn, "account_snapshots") == (
            snapshots_before + 1 + trips)
    else:
        assert _count(env.conn, "account_snapshots") == snapshots_before
    assert not env.conn.in_transaction
    marker = {"time_regression": "snapshot_out_of_order",
              "evaluation_error": "mark_to_market_error"}.get(name)
    if marker is not None:
        assert marker in _events(env)
