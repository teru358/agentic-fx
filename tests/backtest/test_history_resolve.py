"""衝突記録の人による解決 (keep / replace): CAS・epoch・revision・backup・原子性 (実 sqlite)。"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentic_fx.backtest import history_resolve as hr
from agentic_fx.core.history_epoch import history_epoch
from agentic_fx.store import history_conflicts as hc
from agentic_fx.store.db import GuardedConnection, connect, init_db
from agentic_fx.plugin.switch import deploy_guard
from agentic_fx.store import plugin_deploy_ops, plugin_switch_journal
from agentic_fx.store.history_lease import (
    history_mutation_lease, history_shared_lease)

NOW = datetime(2026, 11, 14, 3, 0, tzinfo=timezone.utc)
BAR = "2026-11-03T13:45:00+00:00"
OLD = (148.0, 148.2, 147.9, 148.1, 10.0, None)
NEW = (148.0, 148.3, 147.9, 148.25, 12.0, 0.01)


def _db(tmp_path):
    path = tmp_path / "t.db"
    conn = connect(path)
    init_db(conn)
    conn.execute("INSERT INTO ohlcv_history (symbol, interval, bar_time, open, high, low, close, "
                 "volume, source, spread) VALUES ('USDJPY','15m',?,?,?,?,?,?,'mt5',?)",
                 (BAR, *OLD))
    conn.commit()
    return conn, path


def _sync_run(conn, run_id="r1", *, source="mt5", interval="15m"):
    conn.execute(
        "INSERT OR IGNORE INTO history_sync_runs (id, owner, trigger, status, source, interval, "
        "calendar_version, lookback_days, history_epoch, t_utc, b_utc, e_utc, started_at) "
        "VALUES (?, 'offline', 'manual', 'ok', ?, ?, 'v', 2, 'none', 't', 'b', 'e', 's')",
        (run_id, source, interval))
    conn.commit()


def _conflict(conn, *, incoming=NEW, origin="sync", bar=BAR, state=None, verified="r1"):
    if verified:
        _sync_run(conn, verified)
    hc.upsert(conn, source="mt5", interval="15m", symbol="USDJPY", bar_time=bar,
              history_epoch=history_epoch(conn), existing=OLD, incoming=incoming,
              origin=origin, seen_at="2026-11-13T00:00:00+00:00", run_id=verified,
              verified_run_id=verified)
    conn.commit()
    cid = conn.execute("SELECT MAX(id) FROM history_conflicts").fetchone()[0]
    if state:
        conn.execute("UPDATE history_conflicts SET state=? WHERE id=?", (state, cid))
        conn.commit()
    return cid


def _row(conn, cid):
    return dict(conn.execute("SELECT * FROM history_conflicts WHERE id=?", (cid,)).fetchone())


def _bar(conn):
    return tuple(conn.execute("SELECT open, high, low, close, volume, spread FROM ohlcv_history "
                              "WHERE bar_time=?", (BAR,)).fetchone())


def _resolve(conn, path, cid, action, reason="人が確認した", **kw):
    kw.setdefault("root", path.parent)
    return hr.resolve(conn, path, conflict_id=cid, action=action, reason=reason, now=NOW, **kw)


# ---- keep -----------------------------------------------------------------

def test_keep_existing_records_the_decision_and_changes_neither_history_nor_epoch(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    epoch = history_epoch(conn)
    done = _resolve(conn, path, cid, "keep-existing")
    assert (done.state, done.changed) == ("kept", True)
    row = _row(conn, cid)
    assert (row["state"], row["resolution_action"], row["resolved_by"], row["reason_ref"]) == (
        "kept", "keep_existing", "human:cli", "人が確認した")
    assert row["resolved_at"] == NOW.isoformat()
    assert _bar(conn) == OLD and history_epoch(conn) == epoch
    assert conn.execute("SELECT COUNT(*) FROM history_revisions").fetchone()[0] == 0


def test_keep_existing_is_idempotent_and_never_reopens(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    _resolve(conn, path, cid, "keep-existing")
    again = _resolve(conn, path, cid, "keep-existing", reason="別の理由")
    assert again.changed is False and _row(conn, cid)["reason_ref"] == "人が確認した"


@pytest.mark.parametrize("state", ["replaced", "superseded"])
def test_keep_on_a_closed_conflict_is_refused(tmp_path, state):
    conn, path = _db(tmp_path)
    cid = _conflict(conn, state=state)
    with pytest.raises(hr.ResolveError) as err:
        _resolve(conn, path, cid, "keep-existing")
    assert (err.value.code, err.value.rc) == ("conflict_closed", 1)
    assert _row(conn, cid)["state"] == state


# ---- replace --------------------------------------------------------------

def test_replace_writes_incoming_audits_and_changes_the_epoch_atomically(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    other = _conflict(conn, incoming=(148.0, 148.4, 147.9, 148.3, 11.0, None))   # 同じ足の別の異値
    before = history_epoch(conn)
    done = _resolve(conn, path, cid, "replace-with-incoming")
    assert (done.state, done.changed, done.epoch_before) == ("replaced", True, before)
    assert _bar(conn) == NEW
    row = _row(conn, cid)
    assert (row["state"], row["resolution_action"], row["revision_id"]) == (
        "replaced", "replace_with_incoming", str(done.revision_id))
    sup = _row(conn, other)
    assert (sup["state"], sup["resolution_action"], sup["revision_id"]) == (
        "superseded", "supersede", str(done.revision_id))
    rev = conn.execute("SELECT * FROM history_revisions").fetchone()
    assert (rev["id"], rev["conflict_id"], rev["history_epoch"], rev["actor"]) == (
        done.revision_id, cid, before, "human:cli")
    assert history_epoch(conn) == done.epoch_after != before
    assert done.epoch_after == f"v2;time_repair=none;revision={done.revision_id}"


def test_replace_takes_a_verified_backup_before_the_change(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    done = _resolve(conn, path, cid, "replace-with-incoming")
    backup = Path(done.backup)
    assert backup.exists() and backup.name.startswith(f"{path.name}.bak-history-replace-")
    copy = sqlite3.connect(backup)
    assert copy.execute("SELECT close FROM ohlcv_history WHERE bar_time=?", (BAR,)
                        ).fetchone()[0] == OLD[3]                # 変更前の値
    assert copy.execute("SELECT COUNT(*) FROM history_revisions").fetchone()[0] == 0
    copy.close()


def test_a_replaced_conflict_cannot_be_replaced_again(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    _resolve(conn, path, cid, "replace-with-incoming")
    with pytest.raises(hr.ResolveError) as err:
        _resolve(conn, path, cid, "replace-with-incoming")
    assert err.value.code == "conflict_closed"
    assert conn.execute("SELECT COUNT(*) FROM history_revisions").fetchone()[0] == 1


def test_a_kept_conflict_can_still_be_replaced_later(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    _resolve(conn, path, cid, "keep-existing")
    done = _resolve(conn, path, cid, "replace-with-incoming")
    assert done.state == "replaced" and _bar(conn) == NEW


@pytest.mark.parametrize("origin", ["live_compare"])
def test_a_live_compare_record_is_never_replaceable_by_origin_or_last_origin(tmp_path, origin):
    conn, path = _db(tmp_path)
    cid = _conflict(conn, origin=origin)
    with pytest.raises(hr.ResolveError) as err:
        _resolve(conn, path, cid, "replace-with-incoming")
    assert err.value.code == "replace_refused_live_compare"
    assert _bar(conn) == OLD and conn.execute("SELECT COUNT(*) FROM history_revisions").fetchone()[0] == 0
    cid2 = _conflict(conn, incoming=(1.0, 2.0, 0.5, 1.5, 1.0, None))
    conn.execute("UPDATE history_conflicts SET last_origin='live_compare' WHERE id=?", (cid2,))
    conn.commit()
    with pytest.raises(hr.ResolveError) as err:
        _resolve(conn, path, cid2, "replace-with-incoming")
    assert err.value.code == "replace_refused_live_compare"


def test_cas_refuses_when_the_existing_value_changed_after_the_record(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    conn.execute("UPDATE ohlcv_history SET close=149.0 WHERE bar_time=?", (BAR,))
    conn.commit()
    with pytest.raises(hr.ResolveError) as err:
        _resolve(conn, path, cid, "replace-with-incoming")
    assert err.value.code == "existing_changed"
    assert _bar(conn)[3] == 149.0 and _row(conn, cid)["state"] == "open"
    assert conn.execute("SELECT COUNT(*) FROM history_revisions").fetchone()[0] == 0


def test_cas_refuses_when_the_epoch_moved_after_the_record(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    conn.execute("INSERT INTO data_migrations (name, applied_at) VALUES ('time_repair_x', ?)",
                 (NOW.isoformat(),))
    conn.commit()
    with pytest.raises(hr.ResolveError) as err:
        _resolve(conn, path, cid, "replace-with-incoming")
    assert err.value.code == "epoch_changed" and _bar(conn) == OLD


def test_a_missing_history_row_is_refused(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    conn.execute("DELETE FROM ohlcv_history")
    conn.commit()
    with pytest.raises(hr.ResolveError) as err:
        _resolve(conn, path, cid, "replace-with-incoming")
    assert err.value.code == "history_row_missing"


@pytest.mark.parametrize("point", ["after_revision", "before_commit"])
def test_a_failure_before_commit_rolls_back_history_revision_and_audit_together(tmp_path, point):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    epoch = history_epoch(conn)

    def boom(name):
        if name == point:
            raise RuntimeError("injected")
    with pytest.raises(RuntimeError):
        _resolve(conn, path, cid, "replace-with-incoming", hook=boom)
    assert not conn.in_transaction
    assert _bar(conn) == OLD and history_epoch(conn) == epoch
    assert conn.execute("SELECT COUNT(*) FROM history_revisions").fetchone()[0] == 0
    row = _row(conn, cid)
    assert (row["state"], row["resolved_at"], row["revision_id"]) == ("open", None, None)


# ---- 入力・競合 -----------------------------------------------------------

@pytest.mark.parametrize("reason", [None, "", "   ", "x" * (hr.REASON_MAX + 1), "bad\x00reason"])
def test_a_missing_or_invalid_reason_is_rc_2_before_anything_is_touched(tmp_path, reason):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    with pytest.raises(hr.ResolveError) as err:
        hr.resolve(conn, path, conflict_id=cid, action="keep-existing", reason=reason)
    assert err.value.rc == 2 and _row(conn, cid)["state"] == "open"


def test_unknown_action_and_unknown_id_are_rc_2(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    for action, ident in (("delete", cid), ("keep-existing", cid + 99)):
        with pytest.raises(hr.ResolveError) as err:
            _resolve(conn, path, ident, action)
        assert err.value.rc == 2


@pytest.mark.parametrize("action", ["keep-existing", "replace-with-incoming"])
def test_a_busy_history_mutation_lease_is_database_busy_with_nothing_written(tmp_path, action):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    other = connect(path)
    with history_mutation_lease(other):
        with pytest.raises(hr.ResolveError) as err:
            _resolve(conn, path, cid, action, lease_wait_sec=0.0)
    assert (err.value.code, err.value.rc) == ("database_busy", 1)
    assert _row(conn, cid)["state"] == "open" and _bar(conn) == OLD


def test_the_reason_text_is_kept_only_in_the_human_audit_columns(tmp_path, caplog):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    secret = "reason-canary-" + "x".join(["a", "b"])
    with caplog.at_level("DEBUG"):
        done = _resolve(conn, path, cid, "replace-with-incoming", reason=secret)
    assert secret not in caplog.text and secret not in repr(done)
    assert conn.execute("SELECT reason_ref FROM history_revisions").fetchone()[0] == secret


# ---- 置換の根拠 (検証済みの MT5 取得への結び付け) ----------------------------------

def _refused(conn, path, cid):
    before = (_bar(conn), conn.execute("SELECT COUNT(*) FROM history_revisions").fetchone()[0],
              history_epoch(conn))
    with pytest.raises(hr.ResolveError) as err:
        _resolve(conn, path, cid, "replace-with-incoming")
    assert err.value.code == "replace_refused_unverified" and "afx history sync" in err.value.hint
    after = (_bar(conn), conn.execute("SELECT COUNT(*) FROM history_revisions").fetchone()[0],
             history_epoch(conn))
    assert before == after and _row(conn, cid)["state"] in ("open", "kept")
    assert not list(path.parent.glob("*.bak-history-replace-*"))      # backup も作らない


def test_a_record_without_a_bridge_proof_is_refused_for_replace_but_keep_is_allowed(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn, origin="import", verified=None)
    _refused(conn, path, cid)
    assert _resolve(conn, path, cid, "keep-existing").state == "kept"
    _refused(conn, path, cid)                                      # keep のあとも根拠は増えない


def test_a_proof_pointing_to_a_missing_or_foreign_run_is_refused(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    conn.execute("DELETE FROM history_sync_runs")
    conn.commit()
    _refused(conn, path, cid)
    _sync_run(conn, "r1", interval="1m")                            # 足幅が違う run
    _refused(conn, path, cid)
    conn.execute("DELETE FROM history_sync_runs")
    _sync_run(conn, "r1", source="dukascopy")                      # source が違う run
    _refused(conn, path, cid)


def test_a_non_sync_last_observation_is_refused_even_with_a_proof_column_value(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    conn.execute("UPDATE history_conflicts SET last_origin='import' WHERE id=?", (cid,))
    conn.commit()
    _refused(conn, path, cid)


def test_the_proof_is_rechecked_inside_the_replace_transaction(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)

    def drop_proof(point):
        if point == "after_backup":
            conn.execute("UPDATE history_conflicts SET bridge_verified_run_id=NULL WHERE id=?",
                         (cid,))
            conn.commit()
    with pytest.raises(hr.ResolveError) as err:
        _resolve(conn, path, cid, "replace-with-incoming", hook=drop_proof)
    assert err.value.code == "replace_refused_unverified"
    assert _bar(conn) == OLD
    assert conn.execute("SELECT COUNT(*) FROM history_revisions").fetchone()[0] == 0


def test_an_unverified_reobservation_returns_the_proof_to_null(tmp_path):
    conn, _path = _db(tmp_path)
    cid = _conflict(conn)
    assert _row(conn, cid)["bridge_verified_run_id"] == "r1"
    hc.upsert(conn, source="mt5", interval="15m", symbol="USDJPY", bar_time=BAR,
              history_epoch=history_epoch(conn), existing=OLD, incoming=NEW, origin="import",
              seen_at="2026-11-14T00:00:00+00:00")
    conn.commit()
    row = _row(conn, cid)
    assert row["bridge_verified_run_id"] is None and row["seen_count"] == 2


# ---- 配備 guard・lease の排他と控え -----------------------------------------------

_PROC_ROOT = Path(__file__).resolve().parents[2]
_HOLD = textwrap.dedent("""
    import sys
    from pathlib import Path
    from agentic_fx.store.db import connect
    from agentic_fx.store.history_lease import history_shared_lease
    from agentic_fx.plugin.switch import deploy_guard
    kind, root = sys.argv[1], Path(sys.argv[2])
    if kind == "guard-shared":
        cm = deploy_guard(root / "plugins", exclusive=False)
    elif kind == "lease-shared":
        cm = history_shared_lease(connect(root / "t.db"))
    else:
        cm = deploy_guard(root / "plugins", exclusive=True)
    with cm:
        print("held", flush=True)
        sys.stdin.readline()
""")


def _hold(root: Path, kind: str):
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLD, kind, str(root)], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, text=True, cwd=_PROC_ROOT,
        env={**os.environ, "PYTHONPATH": str(_PROC_ROOT / "src")})
    assert proc.stdout.readline().strip() == "held"
    return proc


def _release(proc):
    proc.stdin.write("\n")
    proc.stdin.flush()
    proc.wait(timeout=20)


def _backups(path):
    return list(path.parent.glob(f"{path.name}.bak-history-replace-*"))


def _resolve_in_thread(conn, path, cid, **kw):
    box = {}

    def run():
        try:
            box["done"] = _resolve(conn, path, cid, "replace-with-incoming", **kw)
        except hr.ResolveError as exc:
            box["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    return thread, box


@pytest.mark.parametrize("kind", ["guard-shared", "guard-exclusive"])
def test_replace_waits_for_another_process_holding_the_deploy_guard_then_proceeds(tmp_path, kind):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    holder = _hold(tmp_path, kind)
    try:
        thread, box = _resolve_in_thread(conn, path, cid, guard_wait_sec=60.0)
        thread.join(0.8)
        assert thread.is_alive() and _bar(conn) == OLD
        _release(holder)
        thread.join(30)
    finally:
        holder.kill()
    assert "done" in box and box["done"].state == "replaced"
    assert _bar(conn) == NEW


def test_replace_gives_up_with_deploy_busy_at_the_guard_deadline_and_writes_nothing(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    holder = _hold(tmp_path, "guard-shared")
    try:
        with pytest.raises(hr.ResolveError) as err:
            _resolve(conn, path, cid, "replace-with-incoming", guard_wait_sec=0.3)
    finally:
        _release(holder)
    assert (err.value.code, err.value.rc) == ("deploy_busy", 1)
    assert _bar(conn) == OLD and _row(conn, cid)["state"] == "open"
    assert conn.execute("SELECT COUNT(*) FROM history_revisions").fetchone()[0] == 0
    assert _backups(path) == []


def test_a_failed_replace_never_removes_the_backup_of_a_concurrent_one(tmp_path, monkeypatch):
    """同じ秒・同じ衝突の 2 つ: 先に確定した側の控えは、期限で諦めた側に消されない。"""
    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is None else NOW.astimezone(tz)
    monkeypatch.setattr(hr, "datetime", Fixed)
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    other = connect(path)
    seen = {}

    def hook(name):
        if name == "after_backup":
            seen["won"] = _resolve(other, path, cid, "replace-with-incoming",
                                   guard_wait_sec=5.0, lease_wait_sec=5.0)
            seen["holder"] = _hold(tmp_path, "guard-shared")
    try:
        with pytest.raises(hr.ResolveError) as err:
            _resolve(conn, path, cid, "replace-with-incoming", hook=hook, guard_wait_sec=0.3)
    finally:
        if "holder" in seen:
            _release(seen["holder"])
    assert err.value.code == "deploy_busy" and "won" in seen
    won = Path(seen["won"].backup)
    assert _backups(path) == [won]
    with sqlite3.connect(won) as copy:
        assert _bar(copy) == OLD


@pytest.mark.parametrize("error", [KeyboardInterrupt(), sqlite3.OperationalError("locked")])
@pytest.mark.parametrize("point", ["after_backup", "after_guard", "after_revision", "before_commit"])
def test_a_replace_that_did_not_happen_leaves_no_backup_behind(tmp_path, point, error):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)

    def hook(name):
        if name == point:
            raise error
    with pytest.raises(type(error)):
        _resolve(conn, path, cid, "replace-with-incoming", hook=hook)
    assert _bar(conn) == OLD and _backups(path) == []


def test_a_retry_after_the_lease_deadline_gives_up_instead_of_replacing(tmp_path, monkeypatch):
    """guard を取り直した時に期限を過ぎていれば、lease が空いていても置換しない。"""
    monkeypatch.setattr(hr, "LEASE_SLICE_SEC", 0.1)
    monkeypatch.setattr(hr, "LEASE_RETRY_SEC", 0.1)
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    holder = _hold(tmp_path, "lease-shared")
    entries = []

    def hook(name):
        if name == "after_guard":
            entries.append(name)
            if len(entries) == 2:
                _release(holder)
                time.sleep(1.2)
    try:
        with pytest.raises(hr.ResolveError) as err:
            _resolve(conn, path, cid, "replace-with-incoming", hook=hook, lease_wait_sec=1.0)
    finally:
        holder.kill()
    assert err.value.code == "database_busy" and len(entries) == 2
    assert _bar(conn) == OLD and _backups(path) == []


def test_retaking_the_guard_never_waits_past_the_lease_deadline(tmp_path, monkeypatch):
    """lease を待つ途中で配備の操作が guard を持ち続けても、guard の待ちを始めから数え直さない。"""
    from contextlib import contextmanager

    from agentic_fx.plugin import switch
    monkeypatch.setattr(hr, "LEASE_SLICE_SEC", 0.1)
    monkeypatch.setattr(hr, "LEASE_RETRY_SEC", 0.1)
    real, seen = switch.deploy_guard, []

    @contextmanager
    def recording(plugins, *, exclusive, deadline):
        seen.append(deadline - time.monotonic())
        with real(plugins, exclusive=exclusive, deadline=deadline):
            yield
    monkeypatch.setattr(switch, "deploy_guard", recording)
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    holder = _hold(tmp_path, "lease-shared")
    try:
        with pytest.raises(hr.ResolveError) as err:
            _resolve(conn, path, cid, "replace-with-incoming", guard_wait_sec=50.0,
                     lease_wait_sec=1.0)
    finally:
        _release(holder)
    assert err.value.code == "database_busy"
    assert seen[0] > 40 and len(seen) > 1 and max(seen[1:]) <= 1.0


def test_a_failure_after_the_replacement_was_committed_keeps_the_backup(tmp_path, monkeypatch):
    from contextlib import contextmanager
    conn, path = _db(tmp_path)
    cid = _conflict(conn)

    @contextmanager
    def failing_release(_conn, *, wait_sec=0.0):
        yield
        raise OSError("release")
    monkeypatch.setattr(hr, "history_mutation_lease", failing_release)
    with pytest.raises(OSError):
        _resolve(conn, path, cid, "replace-with-incoming")
    assert _bar(conn) == NEW and len(_backups(path)) == 1


def test_waiting_for_a_long_review_lets_deploy_operations_through_in_between(tmp_path, monkeypatch):
    """審査が lease を持ち続けても、配備 guard を握ったまま待たない。"""
    monkeypatch.setattr(hr, "LEASE_SLICE_SEC", 0.2)
    monkeypatch.setattr(hr, "LEASE_RETRY_SEC", 0.5)
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    holder = _hold(tmp_path, "lease-shared")
    entered = threading.Event()
    try:
        thread, box = _resolve_in_thread(
            conn, path, cid, lease_wait_sec=60.0,
            hook=lambda name: entered.set() if name == "after_guard" else None)
        assert entered.wait(30)
        with deploy_guard(tmp_path / "plugins", exclusive=False,
                          deadline=time.monotonic() + 10.0):
            assert thread.is_alive() and _bar(connect(path)) == OLD
        _release(holder)
        thread.join(30)
    finally:
        holder.kill()
    assert "done" in box and _bar(connect(path)) == NEW


def test_a_backup_name_already_taken_is_refused_and_the_file_is_left_alone(tmp_path, monkeypatch):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    taken = path.with_name(f"{path.name}.bak-history-replace-taken")
    taken.write_bytes(b"keep me")
    monkeypatch.setattr(hr, "_backup_path", lambda *_: taken)
    with pytest.raises(hr.ResolveError) as err:
        _resolve(conn, path, cid, "replace-with-incoming")
    assert err.value.code == "backup_failed"
    assert taken.read_bytes() == b"keep me" and _bar(conn) == OLD


def test_replace_waits_for_a_review_in_another_process_holding_the_lease_then_proceeds(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    holder = _hold(tmp_path, "lease-shared")
    try:
        thread, box = _resolve_in_thread(conn, path, cid, lease_wait_sec=60.0)
        thread.join(0.8)
        assert thread.is_alive() and _bar(conn) == OLD
        _release(holder)
        thread.join(30)
    finally:
        holder.kill()
    assert "done" in box and _bar(conn) == NEW


def test_replace_gives_up_with_database_busy_at_the_lease_deadline_and_removes_the_backup(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    holder = _hold(tmp_path, "lease-shared")
    try:
        with pytest.raises(hr.ResolveError) as err:
            _resolve(conn, path, cid, "replace-with-incoming", lease_wait_sec=0.3)
    finally:
        _release(holder)
    assert (err.value.code, err.value.rc) == ("database_busy", 1)
    assert _bar(conn) == OLD and _backups(path) == []


def test_the_backup_is_taken_before_the_guard_and_lease_and_the_guard_comes_first(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    other = connect(path)
    seen = {}

    def hook(name):
        if name == "after_backup":
            with history_shared_lease(other, wait_sec=0.0):      # 控えの後も lease は空いている
                seen["lease_free"] = True
            with deploy_guard(path.parent / "plugins", exclusive=True,
                              deadline=time.monotonic() + 0.2):  # guard も持っていない
                seen["guard_free"] = True
        if name == "after_guard":
            with history_shared_lease(other, wait_sec=0.0):
                seen["lease_free_in_guard"] = True
    _resolve(conn, path, cid, "replace-with-incoming", hook=hook)
    assert seen == {"lease_free": True, "guard_free": True, "lease_free_in_guard": True}


class _WritingBackupConn(GuardedConnection):
    """複製の直前に別の接続から足を書き込む (動いている DB の再現)。"""
    writer_path = None

    def backup(self, target, **kw):
        other = sqlite3.connect(self.writer_path)
        other.execute("INSERT INTO ohlcv_history (symbol, interval, bar_time, open, high, low, "
                      "close, volume, source) VALUES ('EURUSD','15m',?,1,1,1,1,1,'mt5')",
                      (BAR,))
        other.commit()
        other.close()
        return super().backup(target, **kw)


def test_the_backup_count_matches_while_another_connection_keeps_writing(tmp_path):
    path = tmp_path / "t.db"
    _WritingBackupConn.writer_path = path
    conn = connect(path, factory=_WritingBackupConn)
    init_db(conn)
    conn.execute("INSERT INTO ohlcv_history (symbol, interval, bar_time, open, high, low, close, "
                 "volume, source, spread) VALUES ('USDJPY','15m',?,?,?,?,?,?,'mt5',?)", (BAR, *OLD))
    conn.commit()
    cid = _conflict(conn)
    done = _resolve(conn, path, cid, "replace-with-incoming")
    assert done.state == "replaced" and not conn.in_transaction


def test_the_backup_while_writing_across_processes_never_disagrees_on_counts(tmp_path):
    conn, path = _db(tmp_path)
    writer = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent("""
            import sqlite3, sys
            db = sqlite3.connect(sys.argv[1], timeout=30)
            i = 0
            print("go", flush=True)
            while True:
                i += 1
                db.execute("INSERT OR IGNORE INTO ohlcv_history (symbol, interval, bar_time, open, "
                           "high, low, close, volume, source) VALUES ('EURUSD','15m',?,1,1,1,1,1,"
                           "'mt5')", (f"2026-01-01T00:00:{i % 60:02d}+00:00-{i}",))
                db.commit()
        """), str(path)], stdout=subprocess.PIPE, text=True)
    try:
        assert writer.stdout.readline().strip() == "go"
        cid = _conflict(conn)
        done = _resolve(conn, path, cid, "replace-with-incoming")
        assert done.state == "replaced"
    finally:
        writer.kill()
        writer.wait()


@pytest.mark.parametrize("kind", ["journal", "deploy_op"])
def test_replace_is_refused_while_an_unfinished_switch_or_deploy_op_remains(tmp_path, kind):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    if kind == "journal":
        op = plugin_switch_journal.insert(
            conn, kind="approve", approval_id=7, name="stuck", old_kind="absent",
            old_target=None, temp_path="t1", new_target="n1", switch_required=True,
            actor="test", now=NOW)
    else:
        op = plugin_deploy_ops.insert_intent(
            conn, op_kind="retire_plain", name="stuck", from_kind="plain", to_kind="retired",
            from_target=None, to_target=None, retired_path="r1", subject_content_hash=None,
            subject_artifact_hash=None, target_content_hash=None, target_artifact_hash=None,
            approval_id=None, revoke=False, revoke_row_id=None, force=False, actor="test",
            now=NOW)
    with pytest.raises(hr.ResolveError) as err:
        _resolve(conn, path, cid, "replace-with-incoming")
    assert (err.value.code, err.value.rc) == ("deploy_unfinished", 1)
    assert _bar(conn) == OLD and _row(conn, cid)["state"] == "open" and _backups(path) == []
    # 再開が完走して終端に入れば通る
    if kind == "journal":
        plugin_switch_journal.set_phase(conn, op, "decided", now=NOW)
    else:
        plugin_deploy_ops.set_phase(conn, op, "done", now=NOW)
    assert _resolve(conn, path, cid, "replace-with-incoming").state == "replaced"
    assert _bar(conn) == NEW


def test_keep_existing_waits_for_the_lease_but_needs_no_guard_or_backup(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    holder = _hold(tmp_path, "guard-exclusive")
    try:
        done = _resolve(conn, path, cid, "keep-existing", guard_wait_sec=0.0)
    finally:
        _release(holder)
    assert done.state == "kept" and _backups(path) == []
    other = _conflict(conn, bar="2026-11-03T14:00:00+00:00")
    holder = _hold(tmp_path, "lease-shared")
    try:
        with pytest.raises(hr.ResolveError) as err:
            _resolve(conn, path, other, "keep-existing", lease_wait_sec=0.3)
    finally:
        _release(holder)
    assert err.value.code == "database_busy"


def test_keep_existing_waits_for_a_review_holding_the_lease_then_proceeds(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    holder = _hold(tmp_path, "lease-shared")
    try:
        thread, box = _resolve_in_thread_keep(conn, path, cid)
        thread.join(0.8)
        assert thread.is_alive()
        _release(holder)
        thread.join(30)
    finally:
        holder.kill()
    assert box["done"].state == "kept"


def _resolve_in_thread_keep(conn, path, cid):
    box = {}

    def run():
        box["done"] = _resolve(conn, path, cid, "keep-existing", lease_wait_sec=60.0)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, box


def test_an_approval_requested_before_a_replacement_is_refused_at_approval_time(tmp_path):
    from agentic_fx.plugin import switch
    from agentic_fx.store import approvals
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    before = history_epoch(conn)
    approval_id = approvals.create(conn, "plugin", {
        "kind": "strategy", "eval_source": "mt5", "name": "strat", "history_epoch": before,
        "candidate_origin": "human", "candidate_path": "plugins/_human/strat"}, NOW)
    _resolve(conn, path, cid, "replace-with-incoming")
    outcome = switch.approve_candidate(conn, approval_id, decided_by="test", now=NOW,
                                       plugins_root=tmp_path / "plugins", settings=None)
    assert outcome.outcome == "history_epoch_changed"
    assert conn.execute("SELECT status FROM approval_requests WHERE id=?",
                        (approval_id,)).fetchone()[0] == "pending"


@pytest.mark.parametrize('incoming_spread,expected', [(None, 0.008), (0.003, 0.003)])
def test_replace_preserves_missing_spread_or_uses_observed(tmp_path, incoming_spread, expected):
    conn, path = _db(tmp_path)
    cid = _conflict(conn, incoming=NEW[:5] + (incoming_spread,))
    conn.execute('UPDATE ohlcv_history SET spread=0.008')
    conn.commit()
    _resolve(conn, path, cid, 'replace-with-incoming')
    assert _bar(conn)[-1] == expected


def test_replace_uses_latest_reobserved_spread(tmp_path):
    conn, path = _db(tmp_path)
    cid = _conflict(conn)
    _conflict(conn, incoming=NEW[:5] + (0.02,))
    assert conn.execute('SELECT count(*) FROM history_conflicts').fetchone()[0] == 1
    _resolve(conn, path, cid, 'replace-with-incoming')
    assert _bar(conn)[-1] == 0.02
