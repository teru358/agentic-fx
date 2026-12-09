"""paper の DD 記録 (MTM と作動の確定) と手動の HWM 付け直しの競合。

付け直しは本番の入口 (OpsService.rebase_kill_switch) と実 evaluate_rebase を通し、
core lock の取得が競合の境界になる。MTM は本物の record_snapshot を core lock の中で
走らせる最小の書き手で表す。"""
from __future__ import annotations

import threading
from datetime import timedelta

from agentic_fx.core import accounting, paper_dd
from agentic_fx.ops.contracts import ErrorCode, OpsError

from .test_rebase_barriers import _paused_rebase, _start
from .test_rebase_service import (APPROVER, LOSS, NOW, START, _gen, _ledger,
                                  _preview, _snapshot, rig)  # noqa: F401

MTM_AT = NOW - timedelta(seconds=30)
EQUITY = START - LOSS


def _mtm(rig, conn_core):
    with rig.core_lock:
        return accounting.record_snapshot(
            conn_core, now=MTM_AT, balance=EQUITY, equity=EQUITY,
            paper_dd_threshold_pct=rig.env.settings.risk.drawdown_kill_pct)


def _sources(conn):
    return [r["source"] for r in conn.execute(
        "SELECT source FROM account_snapshots ORDER BY ts, id")]


def _trips(conn):
    return conn.execute("SELECT * FROM paper_dd_trips").fetchall()


def test_trip_first_then_production_rebase_is_refused(rig, monkeypatch):
    rig.state.reset_kill_switch(_gen(rig))
    token = _preview(rig)["preview_token"]
    generation = _gen(rig)
    conn_core = rig.env.connect()
    real = paper_dd.trip_in_txn
    inside, go = threading.Event(), threading.Event()

    def held(conn, source, threshold):
        out = real(conn, source, threshold)
        inside.set()
        assert go.wait(30)
        return out

    monkeypatch.setattr(paper_dd, "trip_in_txn", held)
    mtm_results: list = []
    mtm = _start(lambda: _mtm(rig, conn_core), mtm_results)
    assert inside.wait(10)             # MTM は core lock の中で trip を作りかけ
    post_results: list = []

    def post():
        try:
            return rig.service.rebase_kill_switch(APPROVER, generation, token)
        except OpsError as exc:
            return exc.code

    rebase = _start(post, post_results)
    rebase.join(0.5)
    assert rebase.is_alive()           # core lock の取得待ち
    go.set()
    mtm.join(10)
    rebase.join(10)
    assert mtm_results[0]["trip"] is not None
    # 最新行は作動の cut なので、本番の再検査が拒否する (付け直しは書かれない)
    assert post_results == [ErrorCode.PREVIEW_CHANGED]
    assert _ledger(rig.conn) == []
    assert len(_trips(rig.conn)) == 1
    assert _sources(rig.conn).count("manual_ks_rebase") == 0
    assert _sources(rig.conn)[-1] == "auto_dd_cut"
    conn_core.close()


def test_production_rebase_first_then_mtm_continues_from_the_new_hwm(rig):
    rig.state.reset_kill_switch(_gen(rig))
    store, rebase_thread, rebase_results = _paused_rebase(rig)
    conn_core = rig.env.connect()
    mtm_results: list = []
    mtm = _start(lambda: _mtm(rig, conn_core), mtm_results)
    mtm.join(0.5)
    assert mtm.is_alive() and mtm_results == []   # rebase が core lock を保持
    store.proceed.set()
    rebase_thread.join(10)
    mtm.join(10)
    assert isinstance(rebase_results[0], dict)
    assert mtm_results[0]["hwm"] == EQUITY and mtm_results[0]["trip"] is None
    assert len(_ledger(rig.conn)) == 1
    assert _trips(rig.conn) == []
    assert _sources(rig.conn) == ["paper", "paper", "manual_ks_rebase", "paper"]
    conn_core.close()

