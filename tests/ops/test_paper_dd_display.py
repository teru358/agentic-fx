"""paper の DD 記録専用の表示: status・performance・累積警告。LATCH の表示は変わらない。"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentic_fx.core.paper_dd import PaperDDHealth
from agentic_fx.ops import client as ops_client
from agentic_fx.ops import paper_dd_view
from agentic_fx.ops import performance_view as pv
from agentic_fx.ops.contracts import Principal
from agentic_fx.ops.kill_switch_marker_view import MARKER_PENDING_NOTICE
from agentic_fx.store import db

NOW = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
FREE = {"latched": False, "generation": 0, "latched_at": None, "reconcile_required": False}


def at(minutes: float = 0.0) -> datetime:
    return NOW + timedelta(minutes=minutes)


def snap(conn, ts, equity, hwm=None, *, cashflow=0.0, source="paper") -> int:
    cur = conn.execute(
        "INSERT INTO account_snapshots (ts,balance,equity,hwm,cashflow,source) "
        "VALUES (?,?,?,?,?,?)",
        (ts.isoformat(), equity, equity, equity if hwm is None else hwm, cashflow, source))
    conn.commit()
    return cur.lastrowid


def trip(conn, source_id, cut_id, *, when=None, cut_pct=10.0, cut=100.0):
    conn.execute(
        "INSERT INTO paper_dd_trips (tripped_at, source_snapshot_id, cut_snapshot_id, "
        "hwm_before, hwm_after, equity, balance, drawdown_pct, threshold_pct, cut, cut_pct) "
        "VALUES (?,?,?,1000,900,900,900,10,10,?,?)",
        ((when or NOW).isoformat(), source_id, cut_id, cut, cut_pct))
    conn.commit()


def add_trip(conn, minutes, *, cut_pct=10.0):
    t = at(minutes)
    source = snap(conn, t, 900.0, 1000.0)
    cut = snap(conn, t, 900.0, 900.0, source="auto_dd_cut")
    trip(conn, source, cut, when=t, cut_pct=cut_pct)


def add_manual(conn, cut_pct):
    """手動の付け直しの台帳の 1 行 (率だけが意味を持つ)。"""
    a = snap(conn, at(-5000 - cut_pct), 900.0, 1000.0)
    b = snap(conn, at(-5000 - cut_pct), 900.0, 900.0, source="manual_ks_rebase")
    audit = conn.execute(
        "INSERT INTO ops_requests(request_id,endpoint,authenticated_principal,body_sha256,"
        "phase,created_at) VALUES (?,?,?,?,?,?)",
        (f"r{a}-{b}", "killswitch_rebase", "approver", "h", "accepted",
         "2026-11-18T00:00:00+00:00")).lastrowid
    conn.execute(
        "INSERT INTO kill_switch_hwm_rebases (applied_at,generation,latched_at,"
        "source_snapshot_id,rebase_snapshot_id,accepted_audit_id,digest_version,preview_token,"
        "hwm_before,hwm_after,equity,balance,drawdown_pct,threshold_pct,cut,cut_pct,"
        "additional_headroom) VALUES (?,1,NULL,?,?,?,1,'t',1,1,1,1,1,1,?,?,1)",
        (NOW.isoformat(), a, b, audit, cut_pct, cut_pct))
    conn.commit()


def read(env, *, account_record=None, kill_switch=FREE, range_key="7d", kill_pct=10.0):
    return pv.read_performance(
        env.db_path, range_key=range_key, now=NOW, kill_pct=kill_pct, account_currency="JPY",
        kill_switch=kill_switch, state_fetched_at=NOW, account_record=account_record)


OK_RECORD = {"state": "ok", "since": None, "failures": 0, "last_reason": None}


@pytest.fixture
def record_only(ops_env):
    health = PaperDDHealth(threading.RLock())
    return SimpleNamespace(env=ops_env, health=health, conn=ops_env.conn,
                           service=ops_env.service(paper_dd_health=health))


# --- 累積 cut の警告の境界 -----------------------------------------------------------------

@pytest.mark.parametrize("total, expected", [(29.99, False), (30.0, False), (30.01, True)])
def test_the_cumulative_warning_fires_only_strictly_above_three_times_the_threshold(total,
                                                                                    expected):
    assert db.cumulative_cut_warning(total, 10.0) is expected


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_a_non_finite_cumulative_total_warns(bad):
    assert db.cumulative_cut_warning(bad, 10.0) is True


def test_the_warning_adds_the_automatic_and_the_manual_ledger(ops_env):
    conn = ops_env.conn
    add_trip(conn, -30)
    add_trip(conn, -20)
    add_manual(conn, 10.0)
    block = paper_dd_view.cuts_block(conn, 10.0)
    assert block["cumulative"] == {"rate_sum": 30.0, "limit_pct": 30.0, "warning": False,
                                   "invalid_rows": 0}
    assert block["trips"]["count"] == 2 and block["manual_rebases"]["count"] == 1
    add_trip(conn, -10, cut_pct=0.5)
    assert paper_dd_view.cuts_block(conn, 10.0)["cumulative"]["warning"] is True


def test_the_limit_follows_the_current_threshold(ops_env):
    conn = ops_env.conn
    for minutes in (-30, -20, -10):
        add_trip(conn, minutes)
    assert paper_dd_view.cuts_block(conn, 10.0)["cumulative"]["warning"] is False
    assert paper_dd_view.cuts_block(conn, 9.0)["cumulative"]["warning"] is True


def test_the_scheduler_warns_in_activity_only_above_the_limit(ops_env):
    from agentic_fx.core.scheduler import Scheduler
    written = []
    fake = SimpleNamespace(
        conn=ops_env.conn, settings=SimpleNamespace(risk=SimpleNamespace(drawdown_kill_pct=10.0)),
        activity=SimpleNamespace(write=lambda *a, **k: written.append(a)))
    for minutes in (-30, -20, -10):
        add_trip(ops_env.conn, minutes)
    Scheduler._warn_cumulative_cut(fake, {"id": 3})
    assert written == []
    add_trip(ops_env.conn, -5, cut_pct=0.5)
    Scheduler._warn_cumulative_cut(fake, {"id": 4})
    assert [w[1] for w in written] == ["paper_dd_cumulative_cut_warning"]


# --- status ---------------------------------------------------------------------------------

def test_status_shows_record_only_with_the_account_record_and_no_cuts_yet(record_only):
    data = record_only.service.status(Principal.OPS_WEB)
    assert data["kill_switch"]["record_only"] is True and data["kill_switch"]["latched"] is False
    block = data["paper_dd"]
    assert block["account_record"]["state"] == "unverified"
    assert block["trips"]["count"] == 0 and block["trips"]["last_id"] is None
    assert block["cumulative"]["warning"] is False


def test_status_lists_the_latest_trip_and_both_ledgers_separately(record_only):
    add_trip(record_only.conn, -10)
    add_manual(record_only.conn, 5.0)
    block = record_only.service.status(Principal.OPS_WEB)["paper_dd"]
    assert block["trips"]["count"] == 1 and block["trips"]["rate_sum"] == 10.0
    assert block["trips"]["tripped_at"] == at(-10).isoformat()
    assert block["manual_rebases"] == {"count": 1, "rate_sum": 5.0}
    assert block["cumulative"]["rate_sum"] == 15.0


def test_status_without_a_health_object_is_the_live_shape(ops_env):
    data = ops_env.service().status(Principal.OPS_WEB)
    assert "paper_dd" not in data and "record_only" not in data["kill_switch"]


def test_the_status_text_says_record_only_and_never_points_at_reset(record_only):
    add_trip(record_only.conn, -10)
    text = ops_client.format_status(record_only.service.status(Principal.OPS_WEB))
    assert "kill switch: 記録のみ (paper)" in text
    assert "killswitch reset" not in text
    assert "直近 #1" in text and "累積 cut 率: 自動 10.00% (1 回)" in text
    assert "口座記録: 確認待ち" in text


def test_the_status_text_shows_a_failed_account_record_with_start_and_count(record_only):
    with record_only.health._lock:
        record_only.health.record_failure(at(-3), "x")
    text = ops_client.format_status(record_only.service.status(Principal.OPS_WEB))
    assert "口座記録: 故障" in text and "回数 1" in text and "開始 " in text


def test_the_status_text_warns_on_the_cumulative_cut(record_only):
    for minutes in (-40, -30, -20, -10):
        add_trip(record_only.conn, minutes)
    text = ops_client.format_status(record_only.service.status(Principal.OPS_WEB))
    assert "警告: 累積 cut 率" in text


def test_the_live_status_text_is_unchanged():
    assert ops_client.format_status({"kill_switch": FREE}).splitlines()[0] == "kill switch: ok"
    latched = {"latched": True, "generation": 2, "latched_at": "2026-11-18T01:00:00+00:00",
               "reconcile_required": False}
    first = ops_client.format_status({"kill_switch": latched}).splitlines()[0]
    assert first.startswith("kill switch: LATCHED gen=2") and "killswitch reset" in first


def test_a_leftover_latch_under_record_only_is_a_diagnostic_not_a_stop():
    data = {"kill_switch": {"latched": True, "generation": 1, "latched_at": None,
                            "reconcile_required": True, "record_only": True}}
    out = ops_client.format_status(data)
    assert out.splitlines()[0] == "kill switch: 記録のみ (paper)"
    assert "旧ラッチの残り" in out and "取引には効いていません" in out
    assert "旧い解除途中の印の残り" in out
    assert "LATCHED" not in out and "killswitch reset" not in out
    assert "killswitch reconcile" not in out


def test_a_live_latch_and_marker_show_the_restart_notice():
    data = {"kill_switch": {"latched": False, "generation": 1, "latched_at": None,
                            "reconcile_required": True}}
    out = ops_client.format_status(data)
    assert MARKER_PENDING_NOTICE in out
    assert "reconcile" not in out


# --- performance: 今の状態 ------------------------------------------------------------------

def _drawn_down(conn):
    snap(conn, at(-1), 700.0, 1000.0)  # DD 30% (閾値 10%)


def test_live_keeps_drawdown_and_kill_switch_holds(ops_env):
    _drawn_down(ops_env.conn)
    current = read(ops_env)["current"]
    assert current["fill_hold"] == "drawdown" and "record_only" not in current
    latched = {**FREE, "latched": True, "generation": 1, "latched_at": at(-9).isoformat()}
    assert read(ops_env, kill_switch=latched)["current"]["fill_hold"] == "kill_switch"


def test_record_only_does_not_report_drawdown_or_kill_switch_as_the_hold(ops_env):
    _drawn_down(ops_env.conn)
    current = read(ops_env, account_record=OK_RECORD)["current"]
    assert current["record_only"] is True and current["fill_hold"] == "none"
    latched = {**FREE, "latched": True, "generation": 1, "latched_at": at(-9).isoformat()}
    held = read(ops_env, account_record=OK_RECORD, kill_switch=latched)["current"]["fill_hold"]
    assert held == "none"


def test_record_only_still_reports_unreadable_state_stale_and_a_failed_account_record(ops_env):
    _drawn_down(ops_env.conn)
    assert read(ops_env, account_record=OK_RECORD, kill_switch=None)["current"]["fill_hold"] \
        == "unknown"
    failed = {**OK_RECORD, "state": "failed"}
    assert read(ops_env, account_record=failed)["current"]["fill_hold"] == "account_record"
    unverified = {**OK_RECORD, "state": "unverified"}
    assert read(ops_env, account_record=unverified)["current"]["fill_hold"] == "account_unverified"
    ops_env.conn.execute("DELETE FROM account_snapshots")
    ops_env.conn.commit()
    snap(ops_env.conn, at(-60), 700.0, 1000.0)  # 古い記録は従来どおり stale
    assert read(ops_env, account_record=OK_RECORD)["current"]["fill_hold"] == "stale"


def test_record_only_keeps_the_level_and_the_headroom_values(ops_env):
    snap(ops_env.conn, at(-1), 950.0, 1000.0)
    current = read(ops_env, account_record=OK_RECORD)["current"]
    assert current["kill_level"] == pytest.approx(900.0)
    assert current["headroom"] == pytest.approx(50.0)


# --- performance: 印・最大 DD・累積 --------------------------------------------------------------

def test_a_trip_is_marked_separately_from_the_kill_switch_marks(ops_env):
    add_trip(ops_env.conn, -10)
    data = read(ops_env, account_record=OK_RECORD)
    marks = [m for m in data["marks"] if m["kind"] == "paper_dd"]
    assert len(marks) == 1 and marks[0]["time_source"] == "trip_ledger"
    assert marks[0]["plot_at"] == at(-10).astimezone(timezone.utc).isoformat()
    assert data["quality"]["unknown_hwm_drops"] == 0


def test_trip_marks_have_their_own_cap_and_do_not_crowd_out_other_marks(ops_env):
    conn = ops_env.conn
    for i in range(pv.MAX_PAPER_DD_MARKS + 5):
        add_trip(conn, -100 - i)
    for i in range(3):
        snap(conn, at(-50 - i), 100.0 + i, 100.0 + i, cashflow=1.0)  # 入出金の印
    data = read(ops_env, account_record=OK_RECORD)
    kinds = [m["kind"] for m in data["marks"]]
    assert kinds.count("paper_dd") == pv.MAX_PAPER_DD_MARKS
    assert kinds.count("cashflow") == 3
    assert data["marks_omitted"] == 5


def test_the_maximum_drawdown_from_the_real_equity_peak_ignores_hwm_cuts(ops_env):
    conn = ops_env.conn
    snap(conn, at(-50), 1000.0, 1000.0)
    source = snap(conn, at(-40), 700.0, 1000.0)
    cut = snap(conn, at(-40), 700.0, 700.0, source="auto_dd_cut")
    trip(conn, source, cut, when=at(-40))
    snap(conn, at(-30), 650.0, 700.0)
    stats = read(ops_env, account_record=OK_RECORD)["stats"]
    assert stats["equity_dd_max"] == pytest.approx(35.0)
    assert stats["dd_max"] == pytest.approx(30.0)  # 記録上の HWM 基準は小さく出る
    assert stats["equity_dd_max_at"] == at(-30).astimezone(timezone.utc).isoformat()


def test_the_equity_peak_drawdown_does_not_count_a_deposit_as_a_gain_or_a_withdrawal_as_a_loss(
        ops_env):
    conn = ops_env.conn
    snap(conn, at(-50), 1000.0, 1000.0)
    snap(conn, at(-40), 2000.0, 2000.0, cashflow=1000.0)   # 入金
    snap(conn, at(-30), 1900.0, 2000.0)                    # 実質 -100 (10%)
    snap(conn, at(-20), 900.0, 1000.0, cashflow=-1000.0)   # 出金。実質の変化なし
    assert read(ops_env)["stats"]["equity_dd_max"] == pytest.approx(10.0)


def test_cuts_are_reported_per_ledger_and_never_beside_the_replay_latch_count(ops_env):
    add_trip(ops_env.conn, -10)
    add_manual(ops_env.conn, 5.0)
    data = read(ops_env, account_record=OK_RECORD)
    assert set(data["cuts"]) == {"trips", "manual_rebases", "cumulative"}
    assert data["cuts"]["trips"]["count"] == 1 and data["cuts"]["manual_rebases"]["count"] == 1
    assert "kill_switch_latches" not in str(data["cuts"])
    assert [m for m in data["marks"] if m["kind"] == "rebase"], "手動の付け直しの印は残る"


def test_a_cut_without_a_ledger_row_is_still_an_unknown_drop_under_record_only(ops_env):
    snap(ops_env.conn, at(-10), 1000.0, 1000.0)
    snap(ops_env.conn, at(-9), 700.0, 700.0, source="auto_dd_cut")
    data = read(ops_env, account_record=OK_RECORD)
    assert data["quality"]["unknown_hwm_drops"] == 1


# --- 台帳に非有限の行があるとき -------------------------------------------------------------

def _insert_raw_trip(conn, cut_pct):
    """SQLite は NaN を NOT NULL の列に入れられない。±inf は入る。"""
    a = snap(conn, at(-100 - abs(len(str(cut_pct)))), 900.0, 1000.0)
    b = snap(conn, at(-100 - abs(len(str(cut_pct)))), 900.0, 900.0, source="auto_dd_cut")
    trip(conn, a, b, cut_pct=cut_pct, cut=cut_pct)


def test_an_empty_ledger_has_no_warning_and_no_invalid_rows(ops_env):
    block = paper_dd_view.cuts_block(ops_env.conn, 10.0)
    assert block["cumulative"]["warning"] is False and block["cumulative"]["invalid_rows"] == 0


def test_opposite_infinities_in_the_real_ledger_do_not_cancel_into_a_zero_total(ops_env):
    conn = ops_env.conn
    _insert_raw_trip(conn, float("inf"))
    _insert_raw_trip(conn, float("-inf"))
    # 集約の SUM は両方が入ると NULL になり、0 に化ける形
    assert conn.execute("SELECT SUM(cut_pct) FROM paper_dd_trips").fetchone()[0] is None
    totals = db.read_cut_totals(conn)
    assert totals["auto"]["count"] == 2 and totals["auto"]["invalid"] == 2
    block = paper_dd_view.cuts_block(conn, 10.0)
    assert block["cumulative"]["warning"] is True and block["cumulative"]["invalid_rows"] == 2
    assert "信用できません" in paper_dd_view.warning_line(block)
    json_text = __import__("json").dumps(block, allow_nan=False)  # 応答に載せられる
    assert "Infinity" not in json_text


def test_a_single_non_finite_row_among_finite_ones_warns(ops_env):
    add_trip(ops_env.conn, -30)
    _insert_raw_trip(ops_env.conn, float("inf"))
    cumulative = paper_dd_view.cuts_block(ops_env.conn, 10.0)["cumulative"]
    assert cumulative["warning"] is True and cumulative["rate_sum"] == 10.0


def test_the_scheduler_warns_in_activity_for_a_non_finite_ledger_row(ops_env):
    from agentic_fx.core.scheduler import Scheduler
    written = []
    fake = SimpleNamespace(
        conn=ops_env.conn, settings=SimpleNamespace(risk=SimpleNamespace(drawdown_kill_pct=10.0)),
        activity=SimpleNamespace(write=lambda *a, **k: written.append(a)))
    _insert_raw_trip(ops_env.conn, float("inf"))
    Scheduler._warn_cumulative_cut(fake, {"id": 1})
    assert [w[1] for w in written] == ["paper_dd_cumulative_cut_warning"]
    assert "信用できない" in written[0][2]


def test_a_shell_status_for_record_only_hides_a_leftover_latch_behind_a_diagnostic():
    lines = paper_dd_view.leftover_lines(True, False)
    assert lines == ["診断: 旧ラッチの残りあり (取引には効いていません)"]
    assert paper_dd_view.leftover_lines(False, False) == []


def test_the_peak_drawdown_after_a_large_deposit_is_measured_from_the_carried_peak(ops_env):
    conn = ops_env.conn
    snap(conn, at(-50), 100_000.0, 100_000.0)
    snap(conn, at(-40), 1_000_000.0, 1_000_000.0, cashflow=900_000.0)
    snap(conn, at(-30), 900_000.0, 1_000_000.0)
    stats = read(ops_env)["stats"]
    assert stats["equity_dd_max"] == pytest.approx(10.0)
    assert stats["equity_dd_max_at"] == at(-30).astimezone(timezone.utc).isoformat()


def test_the_peak_drawdown_after_a_withdrawal_carries_the_peak_down_by_the_withdrawal(ops_env):
    conn = ops_env.conn
    snap(conn, at(-50), 1000.0, 1000.0)
    snap(conn, at(-40), 500.0, 1000.0, cashflow=-500.0)
    assert read(ops_env)["stats"]["equity_dd_max"] == pytest.approx(0.0)
    snap(conn, at(-30), 450.0, 500.0)
    assert read(ops_env)["stats"]["equity_dd_max"] == pytest.approx(10.0)


def test_a_bounded_status_read_limits_the_drawdown_connection_too(record_only, monkeypatch):
    from agentic_fx.store import db as db_mod

    statements: list[str] = []
    real = db_mod.connect_readonly

    class Recording:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            statements.append(sql)
            return self._conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    monkeypatch.setattr(db_mod, "connect_readonly", lambda path: Recording(real(path)))
    env = record_only.env
    record_only.service.status(Principal.OPERATOR, deadline=env.mono() + 2, bounded=True)
    busy = [int(s.split("=")[1]) for s in statements if "busy_timeout" in s]
    assert len(busy) == 1 and 0 < busy[0] <= 2000
    del statements[:]
    record_only.service.status(Principal.OPERATOR)
    assert not [s for s in statements if "busy_timeout" in s]
