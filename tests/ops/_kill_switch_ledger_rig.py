"""手動台帳 1 行の履歴を持つ、ラッチ中の OpsService の土台。

手動の付け直しの入口は無い。台帳の行は会計部品 (apply_rebase) が書いた形で直接作り、
reset・reconcile・自動の再ラッチ・起動時の回復がその履歴を変えないことを測る test が使う。
OpsService は paper_dd_health を持たない (= LATCH の経路)。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentic_fx.ops.rebase_accounting import apply_rebase

UTC = timezone.utc
NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)  # 月曜の開場中
START = 1_000_000.0
LOSS = 30_000.0
LEDGER_TOKEN = "a" * 64


def _snapshot(conn, ts, *, balance, equity, hwm, cashflow=0.0, source="paper"):
    cur = conn.execute(
        "INSERT INTO account_snapshots(ts,balance,equity,hwm,cashflow,source) "
        "VALUES (?,?,?,?,?,?)", (ts.isoformat(), balance, equity, hwm, cashflow, source))
    conn.commit()
    return cur.lastrowid


def _order(conn, status, pnl=0.0, fees=0.0):
    conn.execute(
        "INSERT INTO orders(pair,direction,entry_type,horizon,status,created_at,updated_at,"
        "realized_pnl,fees_swap) VALUES ('USDJPY','long','market','day',?,?,?,?,?)",
        (status, NOW.isoformat(), NOW.isoformat(), pnl, fees))
    conn.commit()


@pytest.fixture
def rig(ops_env):
    env = ops_env
    env.wall.now = NOW
    conn = env.conn
    _snapshot(conn, NOW - timedelta(hours=12), balance=START, equity=START, hwm=START)
    _order(conn, "closed", pnl=-LOSS)
    source_id = _snapshot(conn, NOW - timedelta(minutes=1), balance=START - LOSS,
                          equity=START - LOSS, hwm=START)
    env.state.update(kill_switch_latched=True)  # generation 1、ラッチ中
    service = env.service()
    return SimpleNamespace(env=env, conn=conn, service=service, state=env.state,
                           source_id=source_id)


def _gen(rig):
    return rig.state.load().kill_switch_generation


def _ledger(conn):
    return conn.execute("SELECT * FROM kill_switch_hwm_rebases ORDER BY id").fetchall()


def _snapshots(conn):
    return conn.execute("SELECT * FROM account_snapshots ORDER BY id").fetchall()


def add_ledger_row(rig):
    """受付だけの監査行を 1 行足し、apply_rebase で snapshot と台帳 1 行を書く。"""
    conn = rig.conn
    audit_id = conn.execute(
        "INSERT INTO ops_requests "
        "(request_id,endpoint,authenticated_principal,body_sha256,phase,created_at) "
        "VALUES (?,?,?,?,?,?)",
        ("request-ledger", "killswitch_rebase", "approver", "digest",
         "accepted", NOW.isoformat())).lastrowid
    conn.commit()
    state = rig.state.load()
    apply_rebase(
        conn, accepted_audit_id=audit_id, applied_at=NOW,
        generation=state.kill_switch_generation, latched_at=state.kill_switch_latched_at,
        digest_version=1, preview_token=LEDGER_TOKEN,
        threshold_pct=rig.env.settings.risk.drawdown_kill_pct, now=NOW,
        validate=lambda db: None)
