"""OutageStateMachine (価格源不通の検出・永続化) の観測・永続化。

fake transport なし (bridge 通信は datafeed/test_ingest.py 側)。ここでは
`Ingest.prepare()` が返す `IngestTickReport` を手組みし、tmp SQLite だけで
`OutageStateMachine.observe()` の遷移・永続化を検証する。
"""
from datetime import datetime, timedelta, timezone


from agentic_fx.core.contracts import Bar
from agentic_fx.datafeed.outage import IngestTickReport, OutageStateMachine
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.ohlcv import upsert_cache_bars

PAIR = "USDJPY"
HARD_KEYS = frozenset({(PAIR, "1m"), (PAIR, "1h")})
WIDTHS = {"1m": timedelta(minutes=1), "1h": timedelta(minutes=60)}
GRACE = timedelta(seconds=30)


def _machine(conn, *, activity=None, **kw):
    return OutageStateMachine(conn, hard_keys=HARD_KEYS, interval_widths=WIDTHS,
                              grace=GRACE, storage_source="mt5-live",
                              activity=activity, **kw)


def _report(*, failed=(), succeeded=(), empty=()):
    return IngestTickReport(
        attempted=frozenset(succeeded) | frozenset(k for k, _ in failed),
        succeeded=frozenset(succeeded),
        failed=frozenset(failed),
        deferred=frozenset(),
        empty=frozenset(empty))


def _seed_bar(conn, pair, interval, bar_time, *, source="mt5-live"):
    upsert_cache_bars(conn, [Bar(pair, interval, bar_time, 1, 1, 1, 1, 1)],
                      source=source)


def _db(tmp_path):
    conn = connect(tmp_path / "outage.db")
    init_db(conn)
    return conn


def test_first_hard_failure_transitions_immediately_without_waiting_two_ticks(tmp_path):
    conn = _db(tmp_path)
    _seed_bar(conn, PAIR, "1m", datetime(2026, 9, 24, 9, 59, tzinfo=timezone.utc))
    _seed_bar(conn, PAIR, "1h", datetime(2026, 9, 24, 9, 0, tzinfo=timezone.utc))
    m = _machine(conn)
    now = datetime(2026, 9, 24, 10, 1, tzinfo=timezone.utc)
    report = _report(failed=[((PAIR, "1m"), "ConnectError")],
                     succeeded=[(PAIR, "1h")])
    state = m.observe(now, report)
    assert state == "stopped"
    row = m.status()
    assert row["epoch"] == 1
    assert row["confirmed"] == 0
    assert row["entered_degraded_at"] is not None


def test_budget_exhausted_alone_does_not_degrade(tmp_path):
    conn = _db(tmp_path)
    _seed_bar(conn, PAIR, "1m", datetime(2026, 9, 24, 9, 59, tzinfo=timezone.utc))
    _seed_bar(conn, PAIR, "1h", datetime(2026, 9, 24, 9, 0, tzinfo=timezone.utc))
    m = _machine(conn)
    now = datetime(2026, 9, 24, 10, 1, tzinfo=timezone.utc)
    # budget_exhausted な tick: 何も attempted/failed に無い (deferred のみ)
    report = IngestTickReport(attempted=frozenset(), succeeded=frozenset(),
                              failed=frozenset(), deferred=frozenset({(PAIR, "1h")}),
                              empty=frozenset())
    assert m.observe(now, report) == "ready"


def test_stall_formula_single_grace_no_double_counting_1m_and_1h(tmp_path):
    """停滞式 expected = watermark + 2*width + grace の単一式 (二重加算しない)。"""
    conn = _db(tmp_path)
    _seed_bar(conn, PAIR, "1m", datetime(2026, 9, 24, 9, 59, tzinfo=timezone.utc))
    _seed_bar(conn, PAIR, "1h", datetime(2026, 9, 24, 9, 0, tzinfo=timezone.utc))
    m = _machine(conn)
    # 10:01:00 はまだ ready (10:01:30 を過ぎていない)
    assert m.observe(datetime(2026, 9, 24, 10, 1, 0, tzinfo=timezone.utc),
                     _report(succeeded=[(PAIR, "1m"), (PAIR, "1h")])) == "ready"

    assert m.observe(datetime(2026, 9, 24, 10, 2, 0, tzinfo=timezone.utc),
                     _report(succeeded=[(PAIR, "1m"), (PAIR, "1h")])) == "stopped"


def test_stall_formula_1h_boundary(tmp_path):
    conn = _db(tmp_path)
    # 1m 側は両方の観測時刻で健全であり続けるように 2 本用意しておく —

    _seed_bar(conn, PAIR, "1m", datetime(2026, 9, 24, 10, 58, tzinfo=timezone.utc))
    _seed_bar(conn, PAIR, "1m", datetime(2026, 9, 24, 10, 59, tzinfo=timezone.utc))
    _seed_bar(conn, PAIR, "1h", datetime(2026, 9, 24, 9, 0, tzinfo=timezone.utc))
    m = _machine(conn)
    assert m.observe(datetime(2026, 9, 24, 11, 0, 0, tzinfo=timezone.utc),
                     _report(succeeded=[(PAIR, "1m"), (PAIR, "1h")])) == "ready"
    assert m.observe(datetime(2026, 9, 24, 11, 1, 0, tzinfo=timezone.utc),
                     _report(succeeded=[(PAIR, "1m"), (PAIR, "1h")])) == "stopped"


def test_stall_formula_skips_weekend_until_next_bar_confirmation(tmp_path):
    conn = _db(tmp_path)
    machine = OutageStateMachine(
        conn, hard_keys=frozenset({(PAIR, "1m"), (PAIR, "15m")}),
        interval_widths={"1m": timedelta(minutes=1), "15m": timedelta(minutes=15)},
        grace=GRACE, storage_source="mt5-live")
    friday_15m = datetime(2026, 9, 25, 20, 45, tzinfo=timezone.utc)
    assert not machine._is_stalled(datetime(2026, 9, 27, 21, 0, 3, tzinfo=timezone.utc), "15m", friday_15m)
    assert not machine._is_stalled(datetime(2026, 9, 27, 21, 15, 29, tzinfo=timezone.utc), "15m", friday_15m)
    # 期限ちょうどはまだ停滞ではない (確定規則は `<= cutoff` で足を受け入れる側)
    assert not machine._is_stalled(datetime(2026, 9, 27, 21, 15, 30, tzinfo=timezone.utc), "15m", friday_15m)
    assert machine._is_stalled(datetime(2026, 9, 27, 21, 15, 31, tzinfo=timezone.utc), "15m", friday_15m)
    friday_1m = datetime(2026, 9, 25, 20, 59, tzinfo=timezone.utc)
    assert not machine._is_stalled(datetime(2026, 9, 27, 21, 1, 29, tzinfo=timezone.utc), "1m", friday_1m)
    assert machine._is_stalled(datetime(2026, 9, 27, 21, 1, 31, tzinfo=timezone.utc), "1m", friday_1m)


def test_recovering_hard_keys_does_not_auto_return_to_ready(tmp_path):
    conn = _db(tmp_path)
    _seed_bar(conn, PAIR, "1m", datetime(2026, 9, 24, 9, 59, tzinfo=timezone.utc))
    _seed_bar(conn, PAIR, "1h", datetime(2026, 9, 24, 9, 0, tzinfo=timezone.utc))
    m = _machine(conn)
    t1 = datetime(2026, 9, 24, 10, 1, tzinfo=timezone.utc)
    failed = _report(failed=[((PAIR, "1m"), "ConnectError")], succeeded=[(PAIR, "1h")])
    assert m.observe(t1, failed) == "stopped"
    # 復旧: 新しい 1m バーが確定し、停滞式も満たさなくなった状態を作る
    # (cutoff = now - width - grace が bar_time を追い越すのに十分な間隔をあける)
    _seed_bar(conn, PAIR, "1h", datetime(2026, 9, 24, 10, 0, tzinfo=timezone.utc))
    _seed_bar(conn, PAIR, "1m", datetime(2026, 9, 24, 10, 5, tzinfo=timezone.utc))
    t2 = datetime(2026, 9, 24, 10, 7, tzinfo=timezone.utc)
    healthy = _report(succeeded=[(PAIR, "1m"), (PAIR, "1h")])
    assert m.observe(t2, healthy) == "ready"


def test_state_persists_across_a_fresh_instance_on_the_same_connection(tmp_path):
    conn = _db(tmp_path)
    _seed_bar(conn, PAIR, "1m", datetime(2026, 9, 24, 9, 59, tzinfo=timezone.utc))
    _seed_bar(conn, PAIR, "1h", datetime(2026, 9, 24, 9, 0, tzinfo=timezone.utc))
    m1 = _machine(conn)
    t1 = datetime(2026, 9, 24, 10, 1, tzinfo=timezone.utc)
    failed = _report(failed=[((PAIR, "1m"), "ConnectError")], succeeded=[(PAIR, "1h")])
    assert m1.observe(t1, failed) == "stopped"
    epoch_before = m1.status()["epoch"]

    m2 = _machine(conn)  # プロセス再起動を模した新インスタンス
    assert m2.state == "stopped"
    assert m2.status()["epoch"] == epoch_before

    t2 = datetime(2026, 9, 24, 10, 2, tzinfo=timezone.utc)
    assert m2.observe(t2, failed) == "stopped"
    assert m2.status()["epoch"] == epoch_before


def test_flap_does_not_bump_epoch_or_gap_start(tmp_path):
    conn = _db(tmp_path)
    _seed_bar(conn, PAIR, "1m", datetime(2026, 9, 24, 9, 59, tzinfo=timezone.utc))
    _seed_bar(conn, PAIR, "1h", datetime(2026, 9, 24, 9, 0, tzinfo=timezone.utc))
    m = _machine(conn)
    t1 = datetime(2026, 9, 24, 10, 1, tzinfo=timezone.utc)
    failed = _report(failed=[((PAIR, "1m"), "ConnectError")], succeeded=[(PAIR, "1h")])
    m.observe(t1, failed)
    origin = m.status()["entered_degraded_at"]
    _seed_bar(conn, PAIR, "1m", datetime(2026, 9, 24, 10, 1, tzinfo=timezone.utc))
    t2 = datetime(2026, 9, 24, 10, 2, tzinfo=timezone.utc)
    m.observe(t2, _report(succeeded=[(PAIR, "1m"), (PAIR, "1h")]))
    t3 = datetime(2026, 9, 24, 10, 3, tzinfo=timezone.utc)
    m.observe(t3, failed)  # flap: 再び失敗
    row = m.status()
    assert row["epoch"] == 1
    assert row["entered_degraded_at"] == origin


def test_watermark_reads_are_scoped_by_storage_source(tmp_path):
    """primary が不通でも別 source の残存行を健全の根拠にしない。"""
    conn = _db(tmp_path)
    # mt5-live (primary) は古いまま、yfinance だけ新しい行が残っている
    _seed_bar(conn, PAIR, "1m", datetime(2026, 9, 24, 9, 59, tzinfo=timezone.utc),
             source="mt5-live")
    _seed_bar(conn, PAIR, "1m", datetime(2026, 9, 24, 10, 0, tzinfo=timezone.utc),
             source="yfinance")
    _seed_bar(conn, PAIR, "1h", datetime(2026, 9, 24, 9, 0, tzinfo=timezone.utc),
             source="mt5-live")
    m = _machine(conn)
    now = datetime(2026, 9, 24, 10, 2, tzinfo=timezone.utc)
    # 1m の ingest 自体は succeeded だったことにしても (例えば「別 source から
    # 取ってしまった」誤設定を模す)、mt5-live 側の watermark 停滞は検出される
    state = m.observe(now, _report(succeeded=[(PAIR, "1m"), (PAIR, "1h")]))
    assert state == "stopped"


def test_ingest_tick_report_is_not_affected_by_last_errors_residue(tmp_path):
    """last_errors の残留に影響されず、成功すれば report.succeeded に載り
    report.failed は空になる。"""
    from agentic_fx.datafeed.ingest import Ingest
    from types import SimpleNamespace

    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    calls = {"n": 0}

    def fetch(pair, interval, start, end, *, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("offline")
        return []

    settings = SimpleNamespace(
        pairs=["USDJPY"],
        datafeed=SimpleNamespace(primary="yfinance", intervals=["1m", "1h"],
                                 primary_intervals=["1h"], ingest_budget_sec=10,
                                 closed_bar_grace_sec=0))
    ingest = Ingest(settings, fetch=fetch)
    now = datetime(2026, 9, 16, 12, 0, tzinfo=timezone.utc)
    count, report = ingest.prepare(now, conn)
    assert any(key == ("USDJPY", "1m") for key, _ in report.failed)
    # last_errors は残留する (既存挙動)
    assert ("USDJPY", "1m") in ingest.last_errors
    count2, report2 = ingest.prepare(now + timedelta(seconds=1), conn)
    assert report2.failed == frozenset()
    assert ("USDJPY", "1m") in report2.succeeded


def test_migration_is_idempotent_for_outage_tables(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    init_db(conn)  # 2 回目 (再起動相当) — 例外が出たら red
    cols_state = {r["name"] for r in conn.execute(
        "PRAGMA table_info(datafeed_outage_state)")}
    cols_gap = {r["name"] for r in conn.execute(
        "PRAGMA table_info(datafeed_outage_gap)")}
    assert "state" in cols_state and "epoch" in cols_state
    assert "gap_start" in cols_gap and "replay_through" in cols_gap


EUR = "EURUSD"


def test_prior_success_does_not_hide_a_later_empty_tick(tmp_path):
    conn = _db(tmp_path)
    now = datetime(2026, 9, 24, 10, 1, tzinfo=timezone.utc)
    _seed_bar(conn, PAIR, "1m", now - timedelta(minutes=2))
    _seed_bar(conn, PAIR, "1h", now - timedelta(hours=1))
    m = _machine(conn)
    assert m.observe(now, _report(succeeded=HARD_KEYS)) == "ready"
    assert m.observe(now, _report(succeeded=HARD_KEYS, empty=[(PAIR, "1m")])) == "stopped"
    assert m._last_attempt_ok[(PAIR, "1m")] is False
