"""observe が失敗した tick の扱い: fail-closed の印、transaction の範囲、
プロセス内の記録は commit 後にだけ進むこと、activity は commit の後に出ること。"""
import sqlite3
from datetime import timedelta

import pytest

from agentic_fx.store import orders
from tests.datafeed.test_outage_transitions import NOW, PAIR, _fresh, _put_state, _report, _rig, _seed_bar


def _crash_on_save(machine, monkeypatch):
    def crash(**kwargs):
        raise sqlite3.OperationalError("injected crash")
    monkeypatch.setattr(machine, "_save_state", crash)


# ---- 失敗した tick は non-ready として読まれる -------------------------------


def test_a_failed_observe_makes_the_state_read_degraded_until_the_next_one_completes(
        tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    _fresh(conn, NOW)
    assert machine.observe(NOW, _report()) == "ready"

    _crash_on_save(machine, monkeypatch)
    with pytest.raises(sqlite3.OperationalError):
        machine.observe(NOW + timedelta(minutes=1), _report())

    # DB の行は書けなかったので ready のまま、読み口だけが止める側に倒れる
    assert conn.execute("SELECT state FROM datafeed_outage_state").fetchone()[0] == "ready"
    assert machine.state == "stopped"
    assert machine.guidance_snapshot(NOW)["observe_failed"] is True

    monkeypatch.undo()
    later = NOW + timedelta(minutes=2)
    _fresh(conn, later)
    assert machine.observe(later, _report()) == "ready"
    assert machine.state == "ready"
    assert machine.guidance_snapshot(later)["observe_failed"] is False


def test_unreadable_watermarks_persist_stop_and_retry(tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    _fresh(conn, NOW)
    original = machine._read_watermarks
    monkeypatch.setattr(machine, "_read_watermarks", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError()))
    assert machine.observe(NOW, _report()) == "stopped"
    assert machine.state == "stopped"
    monkeypatch.setattr(machine, "_read_watermarks", original)
    assert machine.observe(NOW, _report()) == "ready"


def test_a_closed_market_tick_that_completes_clears_the_mark(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    conn, machine = _rig(tmp_path)
    _fresh(conn, NOW)
    machine.observe(NOW, _report())
    _crash_on_save(machine, monkeypatch)
    with pytest.raises(sqlite3.OperationalError):
        machine.observe(NOW + timedelta(minutes=1), _report())
    monkeypatch.undo()

    saturday = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
    machine.observe(saturday, _report())

    assert machine.state == "ready"


# ---- exposure の読み取りと state の書き込みは同じ transaction -------------------


def test_another_connection_cannot_write_an_order_between_the_exposure_read_and_the_state_write(
        tmp_path, monkeypatch):
    from agentic_fx.datafeed import outage as outage_module
    from agentic_fx.store.db import connect

    conn, machine = _rig(tmp_path)
    _seed_bar(conn, NOW - timedelta(minutes=10))
    original = outage_module.orders.list_by_status
    attempts: list[str] = []

    def read_then_race(c, *statuses):
        result = original(c, *statuses)
        if not attempts:
            other = connect(tmp_path / "outage.db")
            other.execute("PRAGMA busy_timeout=0")
            try:
                orders.insert(other, pair=PAIR, direction="buy", entry_type="market",
                              horizon="swing", status="open", now=NOW)
                other.commit()
                attempts.append("written")
            except sqlite3.OperationalError:
                attempts.append("blocked")
            finally:
                other.close()
        return result

    monkeypatch.setattr(outage_module.orders, "list_by_status", read_then_race)
    machine.observe(NOW, _report())

    assert attempts == ["blocked"]


def test_another_connection_cannot_write_an_order_between_the_exposure_read_and_the_state_write_when_the_row_already_exists(
        tmp_path, monkeypatch):
    from agentic_fx.datafeed import outage as outage_module
    from agentic_fx.store.db import connect

    conn, machine = _rig(tmp_path)

    _put_state(conn, machine, "ready")
    _seed_bar(conn, NOW - timedelta(minutes=10))
    original = outage_module.orders.list_by_status
    attempts: list[str] = []

    def read_then_race(c, *statuses):
        result = original(c, *statuses)
        if not attempts:
            other = connect(tmp_path / "outage.db")
            other.execute("PRAGMA busy_timeout=0")
            try:
                orders.insert(other, pair=PAIR, direction="buy", entry_type="market",
                              horizon="swing", status="open", now=NOW)
                other.commit()
                attempts.append("written")
            except sqlite3.OperationalError:
                attempts.append("blocked")
            finally:
                other.close()
        return result

    monkeypatch.setattr(outage_module.orders, "list_by_status", read_then_race)
    machine.observe(NOW, _report())

    assert attempts == ["blocked"]


# ---- プロセス内の記録は commit が成功した後にだけ進む --------------------------


def test_a_failed_save_leaves_the_in_process_records_as_they_were(tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    _seed_bar(conn, NOW - timedelta(minutes=10))
    assert machine._last_attempt_ok == {}

    _crash_on_save(machine, monkeypatch)
    with pytest.raises(sqlite3.OperationalError):
        machine.observe(NOW, _report())

    assert machine._last_attempt_ok == {}


# ---- 呼び出し元の未確定の書き込みを黙って確定しない ---------------------------


def _write_without_commit(conn):
    conn.execute("INSERT INTO alert_state (key, value, updated_at) VALUES ('k', 'v', 'now')")


def _count_caller_rows(conn):
    return conn.execute("SELECT count(*) FROM alert_state").fetchone()[0]


def test_observe_refuses_to_run_inside_the_callers_transaction_and_does_not_commit_it(
        tmp_path):
    conn, machine = _rig(tmp_path)
    _fresh(conn, NOW)
    machine.observe(NOW, _report())

    with pytest.raises(RuntimeError):
        with conn:
            _write_without_commit(conn)
            machine.observe(NOW + timedelta(minutes=1), _report())

    # 外側の rollback で、先行の書き込みも消えている (黙って確定されていない)
    assert _count_caller_rows(conn) == 0
    assert machine.state == "stopped"
    assert machine.guidance_snapshot(NOW)["observe_failed"] is True


def test_observe_completes_and_clears_the_mark_when_called_again_outside_a_transaction(
        tmp_path):
    conn, machine = _rig(tmp_path)
    _fresh(conn, NOW)
    machine.observe(NOW, _report())
    with pytest.raises(RuntimeError):
        with conn:
            _write_without_commit(conn)
            machine.observe(NOW + timedelta(minutes=1), _report())
    assert machine.state == "stopped"

    later = NOW + timedelta(minutes=2)
    _fresh(conn, later)
    assert machine.observe(later, _report()) == "ready"
    assert machine.state == "ready"
    assert machine.guidance_snapshot(later)["observe_failed"] is False


def test_a_failure_mid_tick_rolls_back_the_row_creation_and_the_streak_reset_too(
        tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    _seed_bar(conn, NOW - timedelta(minutes=10))

    assert conn.execute("SELECT count(*) FROM datafeed_outage_state").fetchone()[0] == 0

    original = machine._save_state

    def save_then_crash(**kwargs):
        original(**kwargs)
        raise sqlite3.OperationalError("injected crash")

    monkeypatch.setattr(machine, "_save_state", save_then_crash)
    with pytest.raises(sqlite3.OperationalError):
        machine.observe(NOW, _report())

    assert conn.execute("SELECT count(*) FROM datafeed_outage_state").fetchone()[0] == 0
    assert not conn.in_transaction


# ---- rollback 自体が失敗しても自己回復する -----------------------------------


class _RollbackFailsTimes:
    """conn の薄い wrapper。rollback を指定回数だけ失敗させる。"""

    def __init__(self, conn, failures):
        self._conn = conn
        self.failures = failures

    def rollback(self):
        if self.failures > 0:
            self.failures -= 1
            raise sqlite3.OperationalError("database is locked")
        self._conn.rollback()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_a_leftover_transaction_of_a_failed_rollback_is_cleaned_up_by_the_next_observe(
        tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    later = NOW + timedelta(minutes=1)
    _fresh(conn, NOW)
    _fresh(conn, later)  # 残骸を commit で片付けてしまわないよう先に用意する
    machine.conn = _RollbackFailsTimes(conn, 1)
    with monkeypatch.context() as m:
        _crash_on_save(machine, m)
        with pytest.raises(sqlite3.OperationalError, match="injected crash"):
            machine.observe(NOW, _report())
    assert conn.in_transaction
    assert machine.state == "stopped"

    assert machine.observe(later, _report()) == "ready"
    assert not conn.in_transaction
    assert machine._own_transaction_left_open is False
    assert machine.state == "ready"
    assert conn.execute("SELECT state FROM datafeed_outage_state").fetchone()[0] == "ready"


def test_the_state_stays_degraded_every_tick_while_the_rollback_keeps_failing(
        tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    for i in range(0, 6):
        _fresh(conn, NOW + timedelta(minutes=i))
    machine.conn = _RollbackFailsTimes(conn, 100)
    with monkeypatch.context() as m:
        _crash_on_save(machine, m)
        with pytest.raises(sqlite3.OperationalError, match="injected crash"):
            machine.observe(NOW, _report())

    for i in range(1, 4):
        later = NOW + timedelta(minutes=i)
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            machine.observe(later, _report())
        assert machine.state == "stopped"
        assert machine._own_transaction_left_open is True

    machine.conn.failures = 0
    later = NOW + timedelta(minutes=5)
    assert machine.observe(later, _report()) == "ready"


def test_the_callers_uncommitted_writes_are_neither_committed_nor_rolled_back_by_the_refusal(
        tmp_path):
    conn, machine = _rig(tmp_path)
    _fresh(conn, NOW)
    machine.observe(NOW, _report())

    _write_without_commit(conn)
    with pytest.raises(RuntimeError):
        machine.observe(NOW + timedelta(minutes=1), _report())

    assert conn.in_transaction
    assert _count_caller_rows(conn) == 1
    assert machine._own_transaction_left_open is False
    conn.rollback()
    assert _count_caller_rows(conn) == 0


def test_a_failed_rollback_blocks_commits_by_the_other_users_of_the_connection(tmp_path, monkeypatch):
    from agentic_fx.store.db import connect, init_db
    from tests.core.test_paper_dd_residual import FailingRollbackConn
    path = tmp_path / "guarded.db"
    init_db(connect(path))
    conn = sqlite3.connect(path, factory=FailingRollbackConn)
    conn.row_factory = sqlite3.Row
    _, machine = _rig(tmp_path)
    machine.conn = conn
    _fresh(conn, NOW)

    def broken(*_a, **_kw):
        conn.execute("UPDATE datafeed_outage_state SET epoch=epoch+1")
        raise RuntimeError("write failed")

    conn.fail_rollback = True
    monkeypatch.setattr(machine, "_save_state", broken)
    with pytest.raises(RuntimeError, match="write failed"):
        machine.observe(NOW, _report())
    assert conn.in_transaction and conn.commit_blocked
    with pytest.raises(sqlite3.OperationalError):
        conn.commit()
    conn.fail_rollback = False
    conn.rollback()
    conn.close()
