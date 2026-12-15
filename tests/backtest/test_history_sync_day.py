"""`afx history sync --day`: 指定した日の照合の拒否・順序・再開点・不変条件・置換までの通し。"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from agentic_fx.backtest import history_resolve as hr
from agentic_fx.backtest import history_sync as hs
from agentic_fx.datafeed.history_request import RequestAbort
from agentic_fx.store import history_sync as store
from tests.backtest.history_sync_support import REF, SYMBOL, UTC, FakeBridge, count
from tests.backtest.test_history_sync import E, T, _holes, _run, _seeded
from tests.backtest.test_history_sync_resume import _partial_kw


def _dt(*a):
    return datetime(*a, tzinfo=UTC)


def _day(conn, settings, bridge, *days, symbol=None, **kw):
    return _run(conn, settings, bridge, days=list(days), symbol=symbol, **kw)


def _runs(conn):
    return conn.execute("SELECT COUNT(*) FROM history_sync_runs").fetchone()[0]


def _gaps(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT symbol, day_utc, kind, state, attempts, no_improve_count, next_retry_at, "
        "resolution FROM history_sync_gaps ORDER BY symbol, day_utc, kind")]


def _states(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT symbol, last_processed_e, attempts, next_retry_at, last_error "
        "FROM history_sync_series_state ORDER BY symbol")]


# ---- 拒否: 要求 0・書込み 0 ------------------------------------------------

REFUSALS = [
    (dict(days=["2026-13-01"]), "invalid_day"),
    (dict(days=["20261103"]), "invalid_day"),
    (dict(days=["2026-11-3"]), "invalid_day"),
    (dict(days=["2026-W45-2"]), "invalid_day"),
    (dict(days=["2026-11-03", "x"]), "invalid_day"),
    (dict(days=["2026-10-09"]), "day_before_holdout"),
    (dict(days=["2026-10-11"]), "day_before_holdout"),       # B (10-11 12:00) をまたぐ日
    (dict(days=["2026-11-11"]), "day_not_final"),            # 当日
    (dict(days=["2026-11-12"]), "day_not_final"),
    (dict(days=["2026-11-03", "2026-11-11"]), "day_not_final"),
    (dict(days=["2026-11-07"]), "day_market_closed"),        # 土曜 (予定の足が 0)
    (dict(days=["2026-11-03", "2026-11-07"]), "day_market_closed"),
    (dict(days=["2026-11-03"], symbol="EURUSD"), "symbol_not_target"),
    (dict(days=[], symbol=SYMBOL), "symbol_requires_day"),
    (dict(days=["2026-11-03"], rescan=True), "day_option_conflict"),
    (dict(days=["2026-11-03"], until_done=True), "day_option_conflict"),
]


@pytest.mark.parametrize("kw, code", REFUSALS)
def test_a_request_that_cannot_be_reconciled_is_refused_with_no_request_and_no_write(
        tmp_path, kw, code):
    conn, settings = _seeded(tmp_path)
    bridge = FakeBridge()
    before = conn.total_changes
    with pytest.raises(hs.SyncRefused) as err:
        _run(conn, settings, bridge, **kw)
    assert (err.value.code, err.value.rc) == (code, 2)
    assert bridge.calls == [] and _runs(conn) == 0 and conn.total_changes == before


def test_the_first_day_after_b_is_accepted_and_a_weekend_is_not_a_day_with_bars(tmp_path):
    conn, settings = _seeded(tmp_path)
    result = _day(conn, settings, FakeBridge(), "2026-10-12")
    assert result.rc == 0 and [o.day for o in result.ops] == ["2026-10-12"]


# ---- 順序・まとめ・銘柄 -----------------------------------------------------

def test_repeated_days_are_merged_and_run_in_date_then_configured_symbol_order(tmp_path):
    conn, settings = _seeded(tmp_path, symbols=(SYMBOL, REF))
    result = _day(conn, settings, FakeBridge(), "2026-11-04", "2026-11-03", "2026-11-04")
    assert [(o.day, o.symbol) for o in result.ops] == [
        ("2026-11-03", SYMBOL), ("2026-11-03", REF), ("2026-11-04", SYMBOL), ("2026-11-04", REF)]
    assert result.days == ["2026-11-03", "2026-11-04"] and result.rc == 0
    assert all(o.operation == "gap" and o.range_kind == "day" for o in result.ops)
    assert "days=2026-11-03,2026-11-04" in hs.render(
        result, settings.backtest.dataset(), until_done=False)


def test_symbol_limits_the_series_and_none_means_all_symbols(tmp_path):
    conn, settings = _seeded(tmp_path, symbols=(SYMBOL, REF))
    only = _day(conn, settings, FakeBridge(), "2026-11-03", symbol=REF)
    assert [o.symbol for o in only.ops] == [REF]


def test_a_day_runs_no_recent_or_gap_fetch(tmp_path):
    conn, settings = _seeded(tmp_path)
    _holes(conn, [date(2026, 10, 20)])
    bridge = FakeBridge()
    result = _day(conn, settings, bridge, "2026-11-03")
    assert bridge.calls and all(_dt(2026, 11, 2) <= c[1] and c[2] <= _dt(2026, 11, 4)
                                for c in bridge.calls)
    assert [o.operation for o in result.ops] == ["gap"] and result.subruns == 1


# ---- 不変条件 ---------------------------------------------------------------

def test_cursor_attempts_and_the_other_days_gap_state_do_not_move(tmp_path):
    conn, settings = _seeded(tmp_path)
    _holes(conn, [date(2026, 10, 20), date(2026, 10, 21)])
    first = _run(conn, settings, FakeBridge(fail=RuntimeError("down")))   # 穴を gap にし、失敗を数える
    assert first.rc == 1
    store.write_txn(conn, lambda c: store.advance_cursor(
        c, "mt5", "15m", SYMBOL, last_processed_e=_dt(2026, 11, 10), run_id="x", now=T),
        sleep=lambda _s: None)
    gaps, states = _gaps(conn), _states(conn)
    assert any(g[1] == "2026-10-20" and g[3] == "open" for g in gaps)
    failed_bridge = FakeBridge(fail=RuntimeError("down"))
    result = _day(conn, settings, failed_bridge, "2026-11-03")
    assert result.ops[0].status == "failed"                     # 失敗しても系列状態の失敗は数えない
    assert _gaps(conn) == gaps and _states(conn) == states
    ok = _day(conn, settings, FakeBridge(), "2026-11-03")
    assert ok.rc in (0, 3)
    assert _gaps(conn) == gaps and _states(conn) == states


def test_reconcile_reads_the_whole_range_not_only_the_requested_day(tmp_path):
    conn, settings = _seeded(tmp_path)
    _holes(conn, [date(2026, 10, 20)])
    assert _gaps(conn) == []
    result = _day(conn, settings, FakeBridge(), "2026-11-03")
    assert [(g[1], g[2], g[3]) for g in _gaps(conn)] == [("2026-10-20", "primary_exact", "open")]
    assert result.primary_open_gaps == 1 and result.rc == 3


def test_a_gap_of_another_day_is_not_resolved_by_a_day_that_was_fetched(tmp_path):
    conn, settings = _seeded(tmp_path)
    _holes(conn, [date(2026, 10, 20), date(2026, 11, 3)])
    _run(conn, settings, FakeBridge(fail=RuntimeError("down")))
    before = {g[1]: g for g in _gaps(conn)}
    assert before["2026-10-20"][3] == "open"
    _day(conn, settings, FakeBridge(), "2026-11-03")
    after = {g[1]: g for g in _gaps(conn)}
    assert after["2026-10-20"] == before["2026-10-20"]
    assert after["2026-11-03"][3] == "resolved"                  # 取り直した日の穴は読み直しで解決する


# ---- 再開点 ----------------------------------------------------------------

def _resume_rows(conn):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM history_sync_resume ORDER BY symbol, op_key")]


def test_a_failed_day_saves_a_day_key_and_the_same_day_completes_from_it(tmp_path):
    conn, settings = _seeded(tmp_path)
    first = _day(conn, settings, FakeBridge(), "2026-11-03", run_kw=_partial_kw(6))
    assert first.ops[0].status == "partial"
    rows = _resume_rows(conn)
    assert [r["op_key"] for r in rows] == ["day:2026-11-03:none"]
    bridge = FakeBridge()
    second = _day(conn, settings, bridge, "2026-11-03")
    assert second.ops[0].resumed and second.ops[0].status == "ok" and second.rc == 0
    assert _resume_rows(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM ohlcv_history WHERE bar_time >= ? AND bar_time < ?",
                        ("2026-11-03T00:00", "2026-11-04T00:00")).fetchone()[0] == 96


def test_day_resume_points_leave_recent_and_gap_resume_points_alone_and_are_left_alone(tmp_path):
    conn, settings = _seeded(tmp_path)
    _holes(conn, [date(2026, 10, 20)])          # gap の再開点は、open の gap がある間だけ残る
    keep = [("recent", _dt(2026, 11, 9, 11, 30), E, _dt(2026, 11, 9, 9, 30), _dt(2026, 11, 10, 23)),
            ("gap:2026-10-20:primary_exact", _dt(2026, 10, 20), _dt(2026, 10, 21),
             _dt(2026, 10, 19, 22), _dt(2026, 10, 20, 12))]

    def seed_rows(c):
        store.observe_gap(c, source="mt5", interval="15m", symbol=SYMBOL, day_utc="2026-10-20",
                          kind="primary_exact", missing_count=96, detail=None, run_id=None, now=T)
        for key, a, b, ts, pe in keep:
            store.save_resume(c, source="mt5", interval="15m", symbol=SYMBOL, op_key=key,
                              range_start=a, range_end=b, tail_start=ts, prefix_end=pe, now=T)
    store.write_txn(conn, seed_rows, sleep=lambda _s: None)
    other = {r["op_key"]: r for r in _resume_rows(conn)}
    _day(conn, settings, FakeBridge(), "2026-11-03", run_kw=_partial_kw(6))
    assert {r["op_key"]: r for r in _resume_rows(conn)
            if not r["op_key"].startswith("day:")} == other
    day_rows = _resume_rows(conn)
    normal = _run(conn, settings, FakeBridge())                    # 通常の同期は day: を使わず・消さない
    assert [r for r in _resume_rows(conn) if r["op_key"].startswith("day:")] == [
        r for r in day_rows if r["op_key"].startswith("day:")]
    assert not any(o.resumed and o.day == "2026-11-03" for o in normal.ops)


def test_a_normal_sync_never_picks_a_day_key_even_for_the_recent_range(tmp_path):
    conn, settings = _seeded(tmp_path)
    store.write_txn(conn, lambda c: store.save_resume(
        c, source="mt5", interval="15m", symbol=SYMBOL, op_key="day:2026-11-10:none",
        range_start=_dt(2026, 11, 10), range_end=_dt(2026, 11, 11), tail_start=_dt(2026, 11, 9, 22),
        prefix_end=_dt(2026, 11, 10, 12), now=T), sleep=lambda _s: None)
    result = _run(conn, settings, FakeBridge())
    assert not any(o.resumed for o in result.ops)
    assert [r["op_key"] for r in _resume_rows(conn)] == ["day:2026-11-10:none"]


# ---- 遮断・検査尾の不足・bridge の失敗 -----------------------------------------

def test_a_circuit_or_a_short_inspection_tail_writes_no_conflict_and_no_proof(tmp_path):
    conn, settings = _seeded(tmp_path)
    circuit = _day(conn, settings, FakeBridge(shift=5.0), "2026-11-03")
    assert circuit.ops[0].status == "conflict_circuit_open"
    assert count(conn, table="history_conflicts") == 0
    short = _dt(2026, 11, 4)
    conn.execute("DELETE FROM ohlcv_history WHERE bar_time < ?", (short.isoformat(),))
    conn.commit()
    bridge = FakeBridge(change={(SYMBOL, _dt(2026, 11, 4, 10)): 0.3})
    thin = _day(conn, settings, bridge, "2026-11-04")
    assert (thin.ops[0].status, thin.ops[0].reason) == ("deferred", "inspection_insufficient")
    assert thin.ops[0].requests == 0 and bridge.calls == []
    assert count(conn, table="history_conflicts") == 0 and thin.rc != 1
    lines = "\n".join(hs.render(thin, settings.backtest.dataset(), until_done=False))
    assert "reason=inspection_insufficient" in lines


def test_a_bridge_failure_stops_the_remaining_days_and_symbols(tmp_path):
    conn, settings = _seeded(tmp_path, symbols=(SYMBOL, REF))
    calls = []

    def down(url):
        calls.append(url)
        raise RequestAbort("timeout")
    result = _day(conn, settings, down, "2026-11-03", "2026-11-04")
    assert len(calls) == 1 and result.aborted == "timeout" and result.rc == 1
    assert [(o.day, o.symbol, o.status) for o in result.ops] == [
        ("2026-11-03", SYMBOL, "failed")]


# ---- 8 日以上前の食い違いを根拠つきの衝突にして置換する --------------------------

OLD = _dt(2026, 11, 2, 10)


def _replace(conn, tmp_path, cid):
    return hr.resolve(conn, tmp_path / "t.db", conflict_id=cid, action="replace-with-incoming",
                      reason="人が確認した", now=T, root=tmp_path)


def test_an_old_mismatch_becomes_a_proven_conflict_and_replace_goes_through(tmp_path):
    conn, settings = _seeded(tmp_path)
    bridge = FakeBridge(change={(SYMBOL, OLD): 0.3})
    normal = _run(conn, settings, bridge)                       # 直近 2 日しか見ない
    assert normal.conflicted == 0
    result = _day(conn, settings, bridge, "2026-11-02")
    assert result.conflicted == 1
    row = conn.execute("SELECT * FROM history_conflicts").fetchone()
    assert row["bar_time"] == OLD.isoformat() and row["state"] == "open"
    assert row["bridge_verified_run_id"] == result.run_id
    done = _replace(conn, tmp_path, row["id"])
    assert done.state == "replaced" and done.revision_id == 1


def test_a_day_that_failed_midway_completes_from_the_same_day_and_still_proves_the_conflict(
        tmp_path):
    conn, settings = _seeded(tmp_path)
    early = _dt(2026, 11, 2, 1)
    first = _day(conn, settings, FakeBridge(change={(SYMBOL, early): 0.3}), "2026-11-02",
                 run_kw=_partial_kw(6))
    assert first.ops[0].status == "partial"
    second = _day(conn, settings, FakeBridge(change={(SYMBOL, early): 0.3}), "2026-11-02")
    assert second.ops[0].status in ("ok", "completed_with_conflicts")
    rows = [dict(r) for r in conn.execute("SELECT * FROM history_conflicts")]
    assert len(rows) == 1 and rows[0]["bridge_verified_run_id"] in (first.run_id, second.run_id)
    assert _replace(conn, tmp_path, rows[0]["id"]).state == "replaced"


def test_a_replacement_between_the_failure_and_the_rerun_restarts_the_day_from_the_beginning(
        tmp_path):
    """世代が変わった後の打ち直しは確定済みの部分も照合し直し、その衝突も置換できる。"""
    conn, settings = _seeded(tmp_path)
    early = _dt(2026, 11, 2, 1)
    bridge = FakeBridge(change={(SYMBOL, early): 0.3, (SYMBOL, _dt(2026, 11, 3, 1)): 0.3})
    assert _day(conn, settings, bridge, "2026-11-02", symbol=SYMBOL,
                run_kw=_partial_kw(6)).ops[0].status == "partial"
    _day(conn, settings, bridge, "2026-11-03", symbol=SYMBOL)
    ids = {r["bar_time"]: r["id"] for r in conn.execute("SELECT id, bar_time FROM history_conflicts")}
    assert len(ids) == 2
    _replace(conn, tmp_path, ids[_dt(2026, 11, 3, 1).isoformat()])       # 世代が変わる
    with pytest.raises(hr.ResolveError) as err:
        _replace(conn, tmp_path, ids[early.isoformat()])
    assert err.value.code == "epoch_changed"
    again = _day(conn, settings, bridge, "2026-11-02", symbol=SYMBOL)
    assert not again.ops[0].resumed and _resume_rows(conn) == []
    newest = conn.execute("SELECT id FROM history_conflicts WHERE bar_time=? AND state='open' "
                          "ORDER BY id DESC LIMIT 1", (early.isoformat(),)).fetchone()[0]
    assert _replace(conn, tmp_path, newest).state == "replaced"


def test_a_gap_before_the_boundary_is_expired_not_resolved_by_a_day_run(tmp_path):
    """前回の同期の後に境界が進んだ穴は、埋まっていないので解決済みにしない。"""
    conn, settings = _seeded(tmp_path)
    store.write_txn(conn, lambda c: store.observe_gap(
        c, source="mt5", interval="15m", symbol=SYMBOL, day_utc="2026-10-05",
        kind="primary_exact", missing_count=90, run_id="x", now=T), sleep=lambda _s: None)
    result = _day(conn, settings, FakeBridge(), "2026-11-03")
    assert conn.execute("SELECT state FROM history_sync_gaps WHERE day_utc='2026-10-05'"
                        ).fetchone()[0] == "expired"
    assert result.gap_counts["expired"] == 1


def test_the_next_step_after_a_deferred_day_names_the_day_option(tmp_path):
    """通常の同期は古い日を取り直さないので、同じ `--day` を案内する。"""
    text = hs._next_text(["inspection_insufficient"], False, day_mode=True)
    assert "`--day`" in text and "`afx history sync`" not in text
    assert "`--day`" in hs._next_text(["other"], False, day_mode=True)


def test_old_day_resume_points_are_collected_after_the_retention(tmp_path):
    conn, settings = _seeded(tmp_path)
    _day(conn, settings, FakeBridge(), "2026-11-03", run_kw=_partial_kw(6))
    store.write_txn(conn, lambda c: store.collect_garbage(c, now=T + timedelta(days=89)),
                    sleep=lambda _s: None)
    assert len(_resume_rows(conn)) >= 1
    store.write_txn(conn, lambda c: store.collect_garbage(c, now=T + timedelta(days=91)),
                    sleep=lambda _s: None)
    assert _resume_rows(conn) == []
    # 通常の同期と見分ける印 (series の行) は残る
    assert conn.execute("SELECT COUNT(*) FROM history_sync_series WHERE range_kind='day'"
                        ).fetchone()[0] >= 1


# ---- CLI: 引数だけで分かる断りは lock も DB も開かない -----------------------------

CLI_REFUSALS = [
    (["--day", "2026-13-01"], "invalid_day"),
    (["--day", "2026-10-09"], "day_before_holdout"),
    (["--day", "2026-11-11"], "day_not_final"),
    (["--day", "2026-11-07"], "day_market_closed"),
    (["--day", "2026-11-03", "--symbol", "EURUSD"], "symbol_not_target"),
    (["--symbol", "USDJPY"], "symbol_requires_day"),
    (["--symbol", "USDJPY", "--until-done"], "symbol_requires_day"),
    (["--day", "2026-11-03", "--rescan-holdout"], "day_option_conflict"),
    (["--day", "2026-11-03", "--until-done"], "day_option_conflict"),
    (["--symbol", ""], "symbol_requires_day"),
    (["--day", "9999-12-31"], "day_not_final"),
    (["--day", ""], "invalid_day"),
]


@pytest.mark.parametrize("argv, code", CLI_REFUSALS)
def test_the_cli_refuses_bad_day_requests_before_any_lock_database_or_request(
        tmp_path, monkeypatch, capsys, argv, code):
    from tests.backtest import test_history_sync_cli as c
    monkeypatch.setattr(c.cli, "ensure_initialized", lambda _root: None)
    root = c._root(tmp_path)
    monkeypatch.setattr(c.history_sync_cli, "_utc_now", lambda: T)
    for name in ("acquire_instance_lock", "connect", "connect_existing_rw", "history_fetch_lock"):
        monkeypatch.setattr(c.history_sync_cli, name, c._boom)
    monkeypatch.setattr(c.history_sync, "run_sync", c._boom)
    assert c.cli.dispatch(c._args("sync", *argv), root) == 2
    err = capsys.readouterr().err
    assert err.startswith(f"{code}: ")
    assert not (root / "data" / "agentic.db").exists()
    assert not (root / "data" / "history-fetch.lock").exists()


def test_the_cli_passes_the_days_and_symbol_and_prints_them(tmp_path, monkeypatch, capsys):
    from tests.backtest import test_history_sync_cli as c
    monkeypatch.setattr(c.cli, "ensure_initialized", lambda _root: None)
    root = c._seeded_root(tmp_path)
    seen = {}
    c._patch_sync(monkeypatch, FakeBridge(), c.Clock(), seen)
    rc = c.cli.dispatch(c._args("sync", "--day", "2026-11-04", "--day", "2026-11-03",
                                "--day", "2026-11-04", "--symbol", SYMBOL), root)
    out = capsys.readouterr().out
    assert rc == 0 and "days=2026-11-03,2026-11-04" in out
    assert seen["days"] == ["2026-11-04", "2026-11-03", "2026-11-04"] and seen["symbol"] == SYMBOL
    assert "series symbol=USDJPY op=gap/day day=2026-11-03" in out


def test_without_day_the_cli_runs_the_normal_sync(tmp_path, monkeypatch, capsys):
    from tests.backtest import test_history_sync_cli as c
    monkeypatch.setattr(c.cli, "ensure_initialized", lambda _root: None)
    root = c._seeded_root(tmp_path)
    seen = {}
    c._patch_sync(monkeypatch, FakeBridge(), c.Clock(), seen)
    assert c.cli.dispatch(c._args("sync"), root) == 0
    assert seen["days"] is None and seen["symbol"] is None
    assert "days=" not in capsys.readouterr().out


def test_a_refusal_raised_after_the_pre_check_is_reported_with_its_code_and_rc(
        tmp_path, monkeypatch, capsys):
    from tests.backtest import test_history_sync_cli as c
    monkeypatch.setattr(c.cli, "ensure_initialized", lambda _root: None)
    root = c._seeded_root(tmp_path)
    monkeypatch.setattr(c.history_sync_cli, "_utc_now", lambda: T)

    def refuse(*_a, **_k):
        raise hs.SyncRefused("day_not_final", 2, "2026-11-03")
    monkeypatch.setattr(c.history_sync, "run_sync", refuse)
    assert c.cli.dispatch(c._args("sync", "--day", "2026-11-03"), root) == 2
    assert capsys.readouterr().err.startswith("day_not_final: 同期できません (2026-11-03)")
