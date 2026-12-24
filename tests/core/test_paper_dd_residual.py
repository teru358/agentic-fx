"""rollback できず未確定の書込みが残った接続: 実 SQLite の transaction で、
その接続を使うどの経路も cut だけを確定させないことを確かめる。"""
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentic_fx.core import accounting, paper_dd
from agentic_fx.core.failure_backoff import FailureBackoff
from agentic_fx.core.paper_dd import (
    DDPolicy, HEALTH_FAILED, HEALTH_OK, REASON_TRANSACTION_RESIDUAL)
from agentic_fx.service import _scheduler_tick_body
from agentic_fx.store import cron_cursor
from agentic_fx.store.db import AUTO_DD_CUT_SOURCE, GuardedConnection
from tests.core.test_paper_dd_record_only import (
    THRESHOLD, _count, _dd_equity, _events, _set_equity, _tick)
from tests.core.test_scheduler import SAT, WED, Env

LEDGER_FAIL_TRIGGER = (
    "CREATE TRIGGER fail_ledger BEFORE INSERT ON paper_dd_trips "
    "BEGIN SELECT RAISE(ABORT, 'ledger insert failed'); END")


class FailingRollbackConn(GuardedConnection):
    """fail_rollback の間、rollback が失敗して transaction が残る接続。"""

    fail_rollback = False
    rollback_error: BaseException = sqlite3.OperationalError("disk I/O error")

    def rollback(self):
        if self.fail_rollback:
            raise self.rollback_error
        super().rollback()


def _committed(env, sql, *args):
    """別接続から見える (commit 済みの) 値。"""
    reader = sqlite3.connect(env.tmp_path / "t.db")
    try:
        return reader.execute(sql, args).fetchall()
    finally:
        reader.close()


def _committed_sources(env):
    return [r[0] for r in _committed(
        env, "SELECT source FROM account_snapshots ORDER BY id")]


def _committed_count(env, table):
    return _committed(env, f"SELECT COUNT(*) FROM {table}")[0][0]


def _make_env(tmp_path, **kwargs):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY,
              conn_factory=FailingRollbackConn, **kwargs)
    env.conn.execute(LEDGER_FAIL_TRIGGER)
    env.conn.commit()
    return env


def _leave_residual(env):
    """cut の INSERT の後に台帳の INSERT が失敗し、rollback も失敗する tick。"""
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    env.conn.fail_rollback = True
    _tick(env, 1)
    assert env.conn.in_transaction  # 実際に未確定の書込みが残っている
    assert env.conn.execute(
        "SELECT COUNT(*) FROM account_snapshots WHERE source=?",
        (AUTO_DD_CUT_SOURCE,)).fetchone()[0] == 1  # 自分の接続には cut が見える


def _assert_nothing_committed(env):
    assert _committed_sources(env) == ["paper"]
    assert _committed_count(env, "paper_dd_trips") == 0
    assert env.conn.in_transaction


def test_residual_stops_hooks_cursor_and_report_in_the_same_tick(tmp_path):
    env = _make_env(tmp_path)
    key = ("USDJPY", "1h")
    env.sched._cron_watermarks[key] = WED - timedelta(hours=1)
    env.sched._dirty_cron_cursor.add(key)
    _leave_residual(env)
    _assert_nothing_committed(env)
    assert env.news_calls == 0 and env.econ_calls == 0
    assert env.conn.execute(
        "SELECT COUNT(*) FROM alert_state WHERE key LIKE 'fetch_attempt%'"
    ).fetchone()[0] == 0
    assert _committed_count(env, "alert_state") == 0
    assert env.sched._dirty_cron_cursor == {key}
    assert env.trade_calls == 0
    snap = env.health.snapshot()
    assert snap["state"] == HEALTH_FAILED
    assert snap["last_reason"] == REASON_TRANSACTION_RESIDUAL
    assert snap["failures"] == 1  # 記録失敗は 1 回 (残存の処理は数えない)
    assert env.conn.commit_blocked


@pytest.mark.parametrize("sql", ["/* c */ COMMIT", ";COMMIT", "END"])
def test_residual_cut_is_not_committed_by_a_disguised_commit(tmp_path, sql):
    env = _make_env(tmp_path)
    _leave_residual(env)
    with pytest.raises(sqlite3.Error):
        env.conn.cursor().execute(sql)
    with pytest.raises(sqlite3.Error):
        env.conn.execute(sql)
    _assert_nothing_committed(env)
    assert _committed_count(env, "paper_dd_trips") == 0


def test_residual_next_tick_entry_and_closed_market_stay_blocked_then_recover(
        tmp_path, monkeypatch):
    env = _make_env(tmp_path)
    ran = []
    monkeypatch.setattr(env.sched, "_protect_held",
                        lambda now: ran.append(1) or True)
    key = ("USDJPY", "1h")
    env.sched._cron_watermarks[key] = WED
    env.sched._dirty_cron_cursor.add(key)
    _leave_residual(env)
    ran.clear()                         # 保護は記録の失敗より前に済んでいる
    since = env.health.snapshot()["since"]
    _tick(env, 2)                       # 入口で片付かない
    with env.lock:
        env.sched.tick(SAT)             # 閉場の cursor 更新も走らせない
    assert ran == [] and env.news_calls == 0
    _assert_nothing_committed(env)
    assert _committed(env, "SELECT * FROM cron_cursor") == []
    snap = env.health.snapshot()
    assert snap["failures"] == 1 and snap["since"] == since
    assert snap["last_reason"] == REASON_TRANSACTION_RESIDUAL
    with pytest.raises(sqlite3.OperationalError):
        env.conn.commit()
    with pytest.raises(sqlite3.OperationalError):
        with env.conn:
            pass
    # rollback が効くようになり、DD 作動のない有効な MTM が通れば戻る
    env.conn.fail_rollback = False
    _set_equity(env, _dd_equity(THRESHOLD / 4))
    _tick(env, 3)
    assert not env.conn.in_transaction and not env.conn.commit_blocked
    assert env.sched._dirty_txn is False
    assert env.health.snapshot()["state"] == HEALTH_OK
    assert _committed_sources(env) == ["paper", "paper"]
    assert _committed_count(env, "paper_dd_trips") == 0
    assert ran == [1]
    assert env.news_calls == 1  # 回復した tick から hooks が走る
    assert cron_cursor.load_all(env.conn)[key] == WED  # 溜まった cursor も確定


class _FakeIngest:
    def __init__(self, conn):
        self.conn = conn
        self.commits = 0

    def prepare(self, now):
        return None, SimpleNamespace()

    def commit(self, conn):
        self.commits += 1
        with conn:
            conn.execute(
                "INSERT INTO alert_state (key, value, updated_at) "
                "VALUES ('ingest_probe', '1', 'x')")


def _service_app(env, clock_now):
    return SimpleNamespace(
        clock=SimpleNamespace(now=lambda: clock_now[0]), outage=None,
        ingest=_FakeIngest(env.conn), core_lock=env.lock,
        executor=env.executor, scheduler=env.sched, activity=env.sched.activity,
        conn_core=env.conn, failure_reports=FailureBackoff())


def test_residual_stops_service_ingest_commit_before_the_scheduler_tick(
        tmp_path):
    env = _make_env(tmp_path)
    _leave_residual(env)
    clock_now = [WED + timedelta(minutes=2)]
    app = _service_app(env, clock_now)
    _scheduler_tick_body(app)
    assert app.ingest.commits == 0
    assert _committed(env, "SELECT * FROM alert_state "
                      "WHERE key='ingest_probe'") == []
    _assert_nothing_committed(env)
    env.conn.fail_rollback = False
    clock_now[0] = WED + timedelta(minutes=3)
    _scheduler_tick_body(app)
    assert app.ingest.commits == 1
    assert len(_committed(env, "SELECT * FROM alert_state "
                          "WHERE key='ingest_probe'")) == 1
    assert _committed_sources(env).count(AUTO_DD_CUT_SOURCE) == 0


def test_residual_after_out_of_order_snapshot_blocks_the_rest_of_the_tick(
        tmp_path, monkeypatch):
    env = _make_env(tmp_path)
    # tick の冒頭の検査では逆行が見えず、記録の transaction の中で初めて分かった場合
    monkeypatch.setattr(env.sched, "_clock_in_order", lambda now: True)
    accounting.record_snapshot(env.conn, now=WED + timedelta(hours=1),
                               balance=1_000_000, equity=1_000_000)
    env.conn.fail_rollback = True
    _tick(env, 1)                       # 最新 snapshot より過去 -> 逆行
    assert env.conn.in_transaction and env.conn.commit_blocked
    assert env.sched._dirty_txn is True
    assert env.news_calls == 0
    assert _committed_count(env, "alert_state") == 0
    snap = env.health.snapshot()
    assert snap["state"] == HEALTH_FAILED
    assert snap["last_reason"] == REASON_TRANSACTION_RESIDUAL
    assert "snapshot_out_of_order" in _events(env)
    env.conn.fail_rollback = False
    _tick(env, 2)
    assert not env.conn.commit_blocked


@pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(1)])
def test_rollback_base_exception_propagates_and_blocks_commits(tmp_path, error):
    env = _make_env(tmp_path)
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    env.conn.fail_rollback = True
    env.conn.rollback_error = error
    with pytest.raises(type(error)):
        _tick(env, 1)
    assert env.conn.in_transaction
    assert env.conn.commit_blocked
    assert env.news_calls == 0
    assert _committed_sources(env) == ["paper"]
    env.conn.fail_rollback = False
    _set_equity(env, _dd_equity(THRESHOLD / 4))
    _tick(env, 2)                       # 次 tick の入口で片付く
    assert not env.conn.commit_blocked
    assert env.health.snapshot()["state"] == HEALTH_OK


def test_rollback_exception_that_is_not_base_keeps_record_error(tmp_path):
    env = _make_env(tmp_path)
    env.conn.fail_rollback = True
    with pytest.raises(paper_dd.PaperDDRecordError):
        accounting.record_snapshot(
            env.conn, now=WED + timedelta(minutes=1), balance=1.0,
            equity=float("nan"), paper_dd_threshold_pct=THRESHOLD)
    assert env.conn.commit_blocked


# ---- 時刻の正規化と非有限の連鎖 ----

def test_naive_now_is_a_record_error_and_marks_health_failed(tmp_path,
                                                             monkeypatch):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    naive = datetime(2026, 12, 9, 10, 0, 0)
    with pytest.raises(paper_dd.PaperDDRecordError):
        accounting.record_snapshot(
            env.conn, now=naive, balance=1.0, equity=1.0,
            paper_dd_threshold_pct=THRESHOLD)
    monkeypatch.setattr(env.sched, "_evaluate_positions",
                        lambda now: (1_000_000.0, 0.0, False))
    with env.lock:
        assert env.sched._mark_to_market(naive) is True
    snap = env.health.snapshot()
    assert snap["state"] == HEALTH_FAILED
    assert snap["last_reason"] == "record_failed"
    assert snap["failures"] == 1


def test_record_only_skips_the_tick_only_for_a_time_regression(tmp_path,
                                                               monkeypatch):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    env.conn.execute(
        "INSERT INTO account_snapshots (ts, balance, equity, hwm, cashflow, source) "
        "VALUES ('zzzz', 1, 1, 1, 0, 'paper')")
    env.conn.commit()
    monkeypatch.setattr(env.sched, "_evaluate_positions",
                        lambda now: (1_000_000.0, 0.0, False))
    with env.lock:
        assert env.sched._mark_to_market(WED + timedelta(minutes=1)) is True
    assert "mark_to_market_error" in _events(env)
    assert "snapshot_out_of_order" not in _events(env)


def test_time_regression_without_a_residual_still_protects_positions(
        tmp_path, monkeypatch):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    accounting.record_snapshot(env.conn, now=WED + timedelta(hours=1),
                               balance=1_000_000, equity=1_000_000)
    ran = []
    monkeypatch.setattr(env.sched, "_protect_held",
                        lambda now: ran.append("exits") or True)
    monkeypatch.setattr(env.sched, "_evaluate_positions",
                        lambda now: (1_000_000.0, 0.0, False))
    before = env.health.snapshot()["state"]
    with env.lock:
        assert env.sched._mark_to_market(WED + timedelta(minutes=1)) is False
    assert "snapshot_out_of_order" in _events(env)
    assert env.health.snapshot()["state"] == before
    assert not env.conn.in_transaction
    _tick(env, 1)
    assert ran == ["exits"]


@pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(1)])
def test_an_interrupt_raised_while_recording_is_not_swallowed(
        tmp_path, monkeypatch, error):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)

    def interrupted(*a, **k):
        raise error
    monkeypatch.setattr(accounting, "record_snapshot", interrupted)
    with pytest.raises(type(error)):
        _tick(env, 1)
    assert not env.conn.in_transaction
    assert env.health.snapshot()["state"] != HEALTH_FAILED


def test_the_failed_state_is_set_even_when_the_activity_write_fails(
        tmp_path, monkeypatch):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)

    def broken(*a, **k):
        raise paper_dd.PaperDDRecordError("injected")
    monkeypatch.setattr(accounting, "record_snapshot", broken)

    def disk_full(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(env.sched.activity, "write", disk_full)
    monkeypatch.setattr(env.sched, "_evaluate_positions",
                        lambda now: (1_000_000.0, 0.0, False))
    try:
        with env.lock:
            env.sched._mark_to_market(WED + timedelta(minutes=1))
    except Exception:  # noqa: BLE001 - 結果ではなく故障状態だけを見る
        pass
    assert env.health.snapshot()["state"] == HEALTH_FAILED
    assert env.health.snapshot()["last_reason"] == "record_failed"


@pytest.mark.parametrize("bad", [float("-inf"), float("inf")])
def test_non_finite_previous_hwm_is_refused_not_rebased(tmp_path, bad):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    env.conn.execute("UPDATE account_snapshots SET hwm=?", (bad,))
    env.conn.commit()
    before = _count(env.conn, "account_snapshots")
    with pytest.raises(paper_dd.PaperDDRecordError):
        accounting.record_snapshot(
            env.conn, now=WED + timedelta(minutes=1), balance=90.0,
            equity=90.0, paper_dd_threshold_pct=THRESHOLD)
    assert _count(env.conn, "account_snapshots") == before
    assert not env.conn.in_transaction
    # tick 経由でも健全には戻らない
    _tick(env, 2)
    assert env.health.snapshot()["state"] == HEALTH_FAILED
    assert _count(env.conn, "account_snapshots") == before


def test_non_finite_previous_hwm_with_cashflow_is_refused(tmp_path):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    env.conn.execute("UPDATE account_snapshots SET hwm=?", (float("-inf"),))
    env.conn.commit()
    with pytest.raises(paper_dd.PaperDDRecordError):
        accounting.record_snapshot(
            env.conn, now=WED + timedelta(minutes=1), balance=90.0,
            equity=90.0, cashflow=500.0, paper_dd_threshold_pct=THRESHOLD)


def test_latch_policy_behavior_with_non_finite_hwm_is_unchanged(tmp_path):
    env = Env(tmp_path)
    env.conn.execute("UPDATE account_snapshots SET hwm=?", (float("-inf"),))
    env.conn.commit()
    result = accounting.record_snapshot(
        env.conn, now=WED + timedelta(minutes=1), balance=90.0, equity=90.0)
    assert result["hwm"] == 90.0


# ---- 台帳の制約 ----

def _insert_trip(conn, source_id, cut_id):
    conn.execute(
        "INSERT INTO paper_dd_trips (tripped_at, source_snapshot_id, "
        "cut_snapshot_id, hwm_before, hwm_after, equity, balance, "
        "drawdown_pct, threshold_pct, cut, cut_pct) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (WED.isoformat(), source_id, cut_id, 100.0, 90.0, 90.0, 90.0,
         10.0, 10.0, 10.0, 10.0))


def _snapshot_ids(conn, n):
    ids = []
    for i in range(n):
        cur = conn.execute(
            "INSERT INTO account_snapshots (ts, balance, equity, hwm, "
            "cashflow, source) VALUES (?,?,?,?,?,?)",
            ((WED + timedelta(days=1, minutes=i)).isoformat(), 1.0, 1.0, 1.0,
             0.0, "paper"))
        ids.append(cur.lastrowid)
    conn.commit()
    return ids


def test_ledger_unique_source_cut_and_foreign_keys(tmp_path):
    env = Env(tmp_path)
    a, b, c = _snapshot_ids(env.conn, 3)
    _insert_trip(env.conn, a, b)
    env.conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _insert_trip(env.conn, a, c)       # source の重複
    env.conn.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _insert_trip(env.conn, c, b)       # cut の重複
    env.conn.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        _insert_trip(env.conn, 999_001, c)  # 無い source
    env.conn.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        _insert_trip(env.conn, c, 999_002)  # 無い cut
    env.conn.rollback()
    assert _count(env.conn, "paper_dd_trips") == 1


def test_duplicate_trip_in_tick_is_rolled_back_whole(tmp_path):
    """台帳の制約違反は故障として全体 rollback (cut も MTM も残らない)。"""
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    # 次に採番される snapshot id を source にした台帳を先に作っておく
    nxt = env.conn.execute(
        "SELECT seq FROM sqlite_sequence WHERE name='account_snapshots'"
    ).fetchone()[0] + 1
    env.conn.execute("PRAGMA foreign_keys=OFF")
    _insert_trip(env.conn, nxt, 999_003)
    env.conn.commit()
    env.conn.execute("PRAGMA foreign_keys=ON")
    _tick(env, 1)
    assert env.health.snapshot()["state"] == HEALTH_FAILED
    assert _count(env.conn, "paper_dd_trips") == 1
    assert _count(env.conn, "account_snapshots") == 1
    assert not env.conn.in_transaction


def test_status_words_the_residual_as_history_after_the_residual_is_cleared_and_the_failure_continues(
        tmp_path):
    from agentic_fx.ops import paper_dd_view
    env = _make_env(tmp_path)
    _leave_residual(env)
    assert env.health.snapshot()["cause"] == "residual"
    env.conn.fail_rollback = False
    _tick(env, 2)  # rollback できて残存は解消、台帳 INSERT の失敗 (通常の記録故障) は続く
    assert not env.conn.in_transaction
    snap = env.health.snapshot()
    assert snap["state"] == "failed" and snap["cause"] == "residual"
    lines = paper_dd_view.status_lines({"account_record": snap}, str)
    text = "\n".join(lines)
    assert "残ったことがあります" in text and "止まっていた可能性" in text
    assert "残っている" not in text
