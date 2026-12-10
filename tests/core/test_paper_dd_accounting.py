"""paper の DD 記録の会計: 2 接続の並行・実時刻の例・cashflow・非有限・事後条件・故障中の拒否理由。"""
import threading
from datetime import datetime, timedelta, timezone

import pytest

import agentic_fx.ops.rebase_accounting as rebase_accounting
from agentic_fx.core import accounting, market_hours, paper_dd
from agentic_fx.core.contracts import FixedClock, Origin, TradeIntent
from agentic_fx.core.paper_dd import (
    DDPolicy, HEALTH_FAILED, HEALTH_OK, REASON_RECORD_FAILED)
from agentic_fx.store import snapshots
from agentic_fx.store.db import AUTO_DD_CUT_SOURCE, connect, init_db
from tests.core.test_paper_dd_health import _fail_trip, _health, _open_market
from tests.core.test_paper_dd_record_only import (
    THRESHOLD, _count, _dd_equity, _events, _set_equity, _tick, _trips)
from tests.core.test_scheduler import WED, Env, _default_rate_fn
from tests.ops.test_rebase_accounting import _accepted

MIN0 = WED
MIN1 = WED + timedelta(minutes=1)
MIN2 = WED + timedelta(minutes=2)


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def _sources(conn):
    return [r["source"] for r in conn.execute(
        "SELECT source FROM account_snapshots ORDER BY id")]


def _seed_in_drawdown(conn):
    """最新の paper 行が HWM 比 10% 下 (記録専用の hook を通さず作る)。"""
    accounting.record_snapshot(conn, now=MIN0, balance=1e6, equity=1e6)
    accounting.record_snapshot(conn, now=MIN1, balance=9e5, equity=9e5)


def _rebase_eligible(conn):
    """手動 rebase の適格性のうち、source と DD だけを再現する検査。"""
    row = snapshots.latest(conn)
    if row["source"] != "paper":
        raise ValueError("account_snapshot_unavailable")
    if accounting.drawdown_pct(row["equity"], row["hwm"]) < THRESHOLD:
        raise ValueError("rebase_not_needed")


def _run(results, key, fn):
    def target():
        try:
            results[key] = fn()
        except BaseException as e:  # noqa: BLE001 — thread の結果として持ち帰る
            results[key] = e
    return threading.Thread(target=target)


def _rebase(ops_conn, audit_id, validate):
    return rebase_accounting.apply_rebase(
        ops_conn, source_snapshot_id=None, accepted_audit_id=audit_id,
        applied_at=MIN2, generation=1, latched_at=None, digest_version=1,
        preview_token="t", threshold_pct=THRESHOLD, now=MIN2, validate=validate)


# ---- 2 接続の同時 MTM と手動 rebase ----

def test_rebase_first_then_mtm_has_no_trip_and_consistent_ledger(tmp_path):
    path = tmp_path / "c.db"
    mtm_conn = connect(path)
    init_db(mtm_conn)
    ops_conn = connect(path)
    _seed_in_drawdown(mtm_conn)
    audit = _accepted(ops_conn, 1)
    inside, release = threading.Event(), threading.Event()

    def validate(db):
        inside.set()
        assert release.wait(5)
        _rebase_eligible(db)

    results = {}
    rebase = _run(results, "rebase", lambda: _rebase(ops_conn, audit, validate))
    rebase.start()
    assert inside.wait(5)
    mtm = _run(results, "mtm", lambda: accounting.record_snapshot(
        mtm_conn, now=MIN2, balance=8.9e5, equity=8.9e5,
        paper_dd_threshold_pct=THRESHOLD))
    mtm.start()
    mtm.join(0.3)
    assert mtm.is_alive()  # rebase が書込みを持つ間、MTM は待つ
    release.set()
    rebase.join(10)
    mtm.join(10)
    assert not rebase.is_alive() and not mtm.is_alive()
    assert not isinstance(results["rebase"], BaseException), results["rebase"]
    assert not isinstance(results["mtm"], BaseException), results["mtm"]

    assert _sources(mtm_conn) == ["paper", "paper", "manual_ks_rebase", "paper"]
    assert _count(mtm_conn, "kill_switch_hwm_rebases") == 1
    assert _count(mtm_conn, "paper_dd_trips") == 0
    rebased = mtm_conn.execute(
        "SELECT * FROM account_snapshots WHERE source='manual_ks_rebase'"
    ).fetchone()
    assert rebased["equity"] == rebased["hwm"] == 9e5
    assert rebased["ts"] == MIN1.isoformat()
    # MTM は rebase 後の HWM を引き継ぎ、閾値未満なので作動しない
    assert results["mtm"]["hwm"] == 9e5 and results["mtm"]["trip"] is None
    assert not mtm_conn.in_transaction and not ops_conn.in_transaction


def test_trip_first_then_rebase_is_rejected_and_ledgers_agree(
        tmp_path, monkeypatch):
    path = tmp_path / "c.db"
    mtm_conn = connect(path)
    init_db(mtm_conn)
    ops_conn = connect(path)
    _seed_in_drawdown(mtm_conn)
    audit = _accepted(ops_conn, 1)
    real = paper_dd.trip_in_txn
    inside, release = threading.Event(), threading.Event()

    def held(conn, source, threshold):
        out = real(conn, source, threshold)
        inside.set()
        assert release.wait(5)
        return out

    monkeypatch.setattr(paper_dd, "trip_in_txn", held)
    results = {}
    mtm = _run(results, "mtm", lambda: accounting.record_snapshot(
        mtm_conn, now=MIN2, balance=9e5, equity=9e5,
        paper_dd_threshold_pct=THRESHOLD))
    mtm.start()
    assert inside.wait(5)
    rebase = _run(results, "rebase",
                  lambda: _rebase(ops_conn, audit, _rebase_eligible))
    rebase.start()
    rebase.join(0.3)
    assert rebase.is_alive()  # MTM + trip が確定するまで rebase は待つ
    release.set()
    mtm.join(10)
    rebase.join(10)
    assert not rebase.is_alive() and not mtm.is_alive()
    assert not isinstance(results["mtm"], BaseException), results["mtm"]
    assert results["mtm"]["trip"] is not None
    # 手動側は確定済みの cut 行を source にできず拒否される
    assert isinstance(results["rebase"], ValueError)
    assert str(results["rebase"]) == "account_snapshot_unavailable"

    assert _sources(mtm_conn) == ["paper", "paper", "paper", AUTO_DD_CUT_SOURCE]
    assert _count(mtm_conn, "kill_switch_hwm_rebases") == 0
    assert _count(mtm_conn, "paper_dd_trips") == 1
    cut = snapshots.latest(mtm_conn)
    assert cut["equity"] == cut["hwm"] == 9e5 and cut["cashflow"] == 0
    assert not mtm_conn.in_transaction and not ops_conn.in_transaction


# ---- rollover・DST をまたぐ実時刻の会計 ----

# (名前, 日初基準になる行, 作動の 1 つ前, 作動, その次, 作動の取引日の始まり,
#  次の取引日の始まり, 作動時点の日初基準, 次の時点の日初基準)
_BASE = 1_000_000.0
_TRIP_EQUITY = 970_000.0   # HWM 比 3%
_POST_EQUITY = 965_000.0   # cut 後の HWM 比 約 0.5%
_CASES = [
    ("summer-rollover", "2026-07-21T21:30", "2026-07-22T20:58",
     "2026-07-22T20:59", "2026-07-22T21:00:30", "2026-07-21T21:00",
     "2026-07-22T21:00", _BASE, _POST_EQUITY),
    ("winter-rollover", "2026-01-13T22:30", "2026-01-14T21:58",
     "2026-01-14T21:59", "2026-01-14T22:00:30", "2026-01-13T22:00",
     "2026-01-14T22:00", _BASE, _POST_EQUITY),
    ("after-fall-back", "2026-11-01T22:05", "2026-11-02T21:58",
     "2026-11-02T21:59", "2026-11-02T22:00:30", "2026-11-01T22:00",
     "2026-11-02T22:00", _BASE, _POST_EQUITY),
    ("after-spring-forward", "2026-03-08T21:05", "2026-03-09T20:58",
     "2026-03-09T20:59", "2026-03-09T21:00:30", "2026-03-08T21:00",
     "2026-03-09T21:00", _BASE, _POST_EQUITY),
    ("trip-on-the-boundary", "2026-07-21T21:30", "2026-07-22T20:59:30",
     "2026-07-22T21:00", "2026-07-22T21:00:30", "2026-07-22T21:00",
     "2026-07-22T21:00", _TRIP_EQUITY, _TRIP_EQUITY),
]


@pytest.mark.parametrize(
    "seed,pre,trip,post,day_trip,day_post,base_trip,base_post",
    [c[1:] for c in _CASES], ids=[c[0] for c in _CASES])
def test_trip_across_rollover_keeps_daily_base_and_timestamps(
        tmp_path, seed, pre, trip, post, day_trip, day_post, base_trip,
        base_post):
    conn = connect(tmp_path / "d.db")
    init_db(conn)
    seed_ts, pre_ts, trip_ts, post_ts = map(_utc, (seed, pre, trip, post))
    assert market_hours.trading_day_start(trip_ts) == _utc(day_trip)
    assert market_hours.trading_day_start(post_ts) == _utc(day_post)

    def mtm(ts, equity):
        return accounting.record_snapshot(
            conn, now=ts, balance=equity, equity=equity,
            paper_dd_threshold_pct=THRESHOLD)

    mtm(seed_ts, _BASE)
    mtm(pre_ts, _BASE)
    assert accounting.daily_start_equity(conn, pre_ts) == _BASE
    r = mtm(trip_ts, _TRIP_EQUITY)
    assert r["trip"] is not None
    # cut で日初基準は動かない (同じ時刻の MTM 行がそのまま基準になる境界を含む)
    assert accounting.daily_start_equity(conn, trip_ts) == base_trip
    # trip・source・cut の時刻は MTM と同じ
    trip_row = _trips_row(conn)
    assert trip_row["tripped_at"] == trip_ts.isoformat()
    cut = snapshots.latest(conn)
    assert cut["source"] == AUTO_DD_CUT_SOURCE
    assert cut["ts"] == trip_ts.isoformat()
    source = conn.execute("SELECT * FROM account_snapshots WHERE id=?",
                          (trip_row["source_snapshot_id"],)).fetchone()
    assert source["ts"] == trip_ts.isoformat() and source["source"] == "paper"
    # 次の MTM は cut 後の HWM を継承し、日が替わっても再作動しない
    nxt = mtm(post_ts, _POST_EQUITY)
    assert nxt["hwm"] == _TRIP_EQUITY and nxt["trip"] is None
    assert accounting.daily_start_equity(conn, post_ts) == base_post
    assert _count(conn, "paper_dd_trips") == 1


def _trips_row(conn):
    rows = conn.execute("SELECT * FROM paper_dd_trips").fetchall()
    assert len(rows) == 1
    return rows[0]


# ---- cashflow ≠ 0 の行の後の trip ----

def test_trip_after_deposit_uses_hwm_plus_cashflow_and_cut_has_zero_cashflow(
        tmp_path):
    conn = connect(tmp_path / "cf.db")
    init_db(conn)
    accounting.record_snapshot(conn, now=MIN0, balance=1e6, equity=1e6,
                               paper_dd_threshold_pct=THRESHOLD)
    dep = accounting.record_snapshot(
        conn, now=MIN1, balance=1.1e6, equity=1.1e6, cashflow=1e5,
        paper_dd_threshold_pct=THRESHOLD)
    assert dep["hwm"] == 1.1e6 and dep["trip"] is None
    base = accounting.daily_start_equity(conn, MIN2)
    # 1.07e6 は入金前の HWM (1e6) より上だが、入金後の HWM 1.1e6 からは約 2.7% 下
    r = accounting.record_snapshot(
        conn, now=MIN2, balance=1.07e6, equity=1.07e6,
        paper_dd_threshold_pct=THRESHOLD)
    assert r["trip"] is not None
    assert r["trip"]["hwm_before"] == pytest.approx(1.1e6)
    assert r["trip"]["hwm_after"] == 1.07e6
    cut = snapshots.latest(conn)
    assert cut["source"] == AUTO_DD_CUT_SOURCE
    assert cut["cashflow"] == 0.0 and cut["equity"] == cut["hwm"] == 1.07e6
    assert accounting.daily_start_equity(conn, MIN2) == base
    # 入金は損益に混ざらない: 日初基準は入金を足した 1.1e6
    assert base == pytest.approx(1.1e6)


def test_withdrawal_row_does_not_trip_and_later_drop_does(tmp_path):
    conn = connect(tmp_path / "wd.db")
    init_db(conn)
    accounting.record_snapshot(conn, now=MIN0, balance=1e6, equity=1e6,
                               paper_dd_threshold_pct=THRESHOLD)
    wd = accounting.record_snapshot(
        conn, now=MIN1, balance=9e5, equity=9e5, cashflow=-1e5,
        paper_dd_threshold_pct=THRESHOLD)
    assert wd["hwm"] == 9e5 and wd["trip"] is None
    assert _count(conn, "paper_dd_trips") == 0
    r = accounting.record_snapshot(
        conn, now=MIN2, balance=8.8e5, equity=8.8e5,
        paper_dd_threshold_pct=THRESHOLD)
    assert r["trip"] is not None and r["trip"]["hwm_before"] == 9e5
    assert snapshots.latest(conn)["cashflow"] == 0.0


# ---- 既存の最新 HWM が非有限 ----

def test_existing_nonfinite_hwm_keeps_rejecting_finite_mtm(
        tmp_path, monkeypatch):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    env.conn.execute("UPDATE account_snapshots SET hwm=?", (float("inf"),))
    env.conn.commit()
    ran = []
    monkeypatch.setattr(env.sched, "_process_exits",
                        lambda now, ids: ran.append(1))
    for minute in (1, 2, 3):
        _set_equity(env, 1_000_000.0)  # 有限で閾値未満の MTM
        _tick(env, minute)
        assert _health(env)["state"] == HEALTH_FAILED
        assert _health(env)["failures"] == minute
        assert _count(env.conn, "account_snapshots") == 1
    assert len(ran) == 3  # exits は止まらない
    r = _open_market(env)
    assert r["result"] == "rejected"
    assert any(REASON_RECORD_FAILED in x for x in r["reasons"])
    assert _events(env).count("paper_dd_record_failed") == 1
    assert "paper_dd_record_restored" not in _events(env)


# ---- trip_in_txn の事後条件 ----

_TRIGGER = "CREATE TRIGGER brk AFTER INSERT ON paper_dd_trips BEGIN {} END"
_BREAKS = {
    "not-latest-row": (
        "INSERT INTO account_snapshots(ts,balance,equity,hwm,cashflow,source)"
        " SELECT '9999-12-31T00:00:00+00:00', balance, equity, hwm, 0, source"
        " FROM account_snapshots WHERE id = NEW.cut_snapshot_id;"),
    "equity-differs-from-hwm": (
        "UPDATE account_snapshots SET hwm = hwm + 1 "
        "WHERE id = NEW.cut_snapshot_id;"),
    "balance-differs": (
        "UPDATE account_snapshots SET balance = balance + 1 "
        "WHERE id = NEW.cut_snapshot_id;"),
    "daily-base-changes": (
        "UPDATE account_snapshots SET cashflow = 500 "
        "WHERE id = NEW.cut_snapshot_id;"),
    "daily-base-lowers": (
        "UPDATE account_snapshots SET cashflow = -500 "
        "WHERE id = NEW.cut_snapshot_id;"),
}


def _assert_rolled_back_and_failed(env, ran):
    assert _count(env.conn, "account_snapshots") == 1  # MTM ごと rollback
    assert _trips(env) == []
    assert not env.conn.in_transaction
    assert _health(env)["state"] == HEALTH_FAILED
    assert "paper_dd_record_failed" in _events(env)
    assert ran == [1]  # exits は走る


def _assert_recovers(env):
    _tick(env, 2)
    assert _health(env)["state"] == HEALTH_OK
    assert len(_trips(env)) == 1
    assert _count(env.conn, "account_snapshots") == 3


@pytest.mark.parametrize("name", sorted(_BREAKS))
def test_trip_postcondition_violation_rolls_back_whole_mtm(
        tmp_path, monkeypatch, name):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    ran = []
    monkeypatch.setattr(env.sched, "_process_exits",
                        lambda now, ids: ran.append(1))
    env.conn.execute(_TRIGGER.format(_BREAKS[name]))
    env.conn.commit()
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    _tick(env, 1)
    _assert_rolled_back_and_failed(env, ran)
    env.conn.execute("DROP TRIGGER brk")
    env.conn.commit()
    ran.clear()
    _assert_recovers(env)


@pytest.mark.parametrize("which", ["before", "after"])
def test_trip_postcondition_none_daily_base_rolls_back_whole_mtm(
        tmp_path, monkeypatch, which):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    ran = []
    monkeypatch.setattr(env.sched, "_process_exits",
                        lambda now, ids: ran.append(1))
    real = accounting.daily_start_equity
    calls = []

    def base(conn, now, **kw):
        if not conn.in_transaction:  # trip の transaction の外は本物
            return real(conn, now, **kw)
        calls.append(1)
        if which == "before" or len(calls) >= 2:
            return None
        return real(conn, now, **kw)

    monkeypatch.setattr(accounting, "daily_start_equity", base)
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    _tick(env, 1)
    _assert_rolled_back_and_failed(env, ran)
    assert len(calls) == (1 if which == "before" else 2)
    monkeypatch.setattr(accounting, "daily_start_equity", real)
    _assert_recovers(env)


# ---- 故障が 10 分以上続いても拒否理由は「口座記録の故障」 ----

def _snapshot_open(env, intent_dict):
    from agentic_fx.core.executor import intent_payload
    from agentic_fx.store import intents as intents_store, missions
    intent = TradeIntent.from_llm_dict(intent_dict, origin=Origin.SCHEDULER)
    mid = missions.start(env.conn, "trade", "local", "m", env.base)
    iid = intents_store.insert(env.conn, mid, intent_payload(intent),
                               env.base, action=intent.action.value)
    with env.lock:
        snap = env.executor.gather_open_snapshot(intent, exposure_pairs=[])
        return env.executor.open_from_snapshot(
            intent, iid, snap, max_snapshot_age_sec=5.0)


def test_failure_reason_survives_snapshot_staleness(tmp_path, monkeypatch):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY,
              rate_fn=lambda ccy, account_ccy, now, **_kw: _default_rate_fn(
                  ccy, account_ccy, now))
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    with monkeypatch.context() as m:
        _fail_trip(m)
        for minute in range(1, 13):
            _tick(env, minute)
    assert _health(env)["state"] == HEALTH_FAILED
    late = WED + timedelta(minutes=12)
    # 最後の snapshot は 12 分前: 陳腐化で current_account は None になっている
    assert accounting.current_account(env.conn, late) is None
    env.executor.clock = FixedClock(late)
    r = _open_market(env)
    assert r["result"] == "rejected"
    assert all(REASON_RECORD_FAILED in x for x in r["reasons"]), r["reasons"]
    assert not any("snapshot" in x.lower() or "stale" in x.lower()
                   for x in r["reasons"])
    out = _snapshot_open(env, {
        "action": "open", "pair": "USDJPY", "direction": "long",
        "entry_type": "market", "horizon": "day", "stop_loss": 147.80,
        "take_profit": 150.50, "reasoning": "t"})
    assert out["result"] == "rejected"
    assert all(REASON_RECORD_FAILED in x for x in out["reasons"]), out["reasons"]


def test_a_stale_snapshot_does_not_hide_the_record_failure_reason(
        tmp_path, monkeypatch):
    from agentic_fx.core.executor import intent_payload
    from agentic_fx.store import intents as intents_store, missions
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY,
              rate_fn=lambda ccy, account_ccy, now, **_kw: _default_rate_fn(
                  ccy, account_ccy, now))
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    with monkeypatch.context() as m:
        _fail_trip(m)
        _tick(env, 1)
    assert _health(env)["state"] == HEALTH_FAILED
    intent = TradeIntent.from_llm_dict({
        "action": "open", "pair": "USDJPY", "direction": "long",
        "entry_type": "market", "horizon": "day", "stop_loss": 147.80,
        "take_profit": 150.50, "reasoning": "t"}, origin=Origin.SCHEDULER)
    mid = missions.start(env.conn, "trade", "local", "m", env.base)
    iid = intents_store.insert(env.conn, mid, intent_payload(intent),
                               env.base, action=intent.action.value)
    with env.lock:
        snap = env.executor.gather_open_snapshot(intent, exposure_pairs=[])
        env.executor.clock = FixedClock(
            env.executor.clock.now() + timedelta(seconds=60))
        out = env.executor.open_from_snapshot(
            intent, iid, snap, max_snapshot_age_sec=5.0)
    assert out["result"] == "rejected"
    assert all(REASON_RECORD_FAILED in x for x in out["reasons"]), out["reasons"]
