"""取り込み済みの 1 分足を評価用の履歴へ写す: 照合・保留・既存の不変・停止・再試行。"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentic_fx.backtest import history_resolve
from agentic_fx.backtest.dataset import HistoryDataset
from agentic_fx.backtest.replay import BarFeed
from agentic_fx.core import history_promote as hp
from agentic_fx.core.writer_admission import WriterAdmission
from agentic_fx.datafeed import sources
from agentic_fx.store import alert_state, history_conflicts, history_lease, ohlcv
from agentic_fx.store.db import connect, init_db

UTC = timezone.utc
T0 = datetime(2026, 12, 7, 1, 0, tzinfo=UTC)          # 15 分・5 分の境界
NOW = T0 + timedelta(days=1)
LIVE, HIST = "mt5-live", "mt5"
PAIR = "USDJPY"


class Rig:
    def __init__(self, tmp_path):
        self.path = tmp_path / "agentic.db"
        self.conn = connect(self.path)
        init_db(self.conn)
        self.now = NOW
        self.activity: list = []
        self.stop = threading.Event()

    def minute(self, t, i=0):
        base = 150.0 + (t - T0).total_seconds() / 60 * 0.001 + i * 0.0001
        return (base, base + 0.02, base - 0.02, base + 0.01, 10 + (t.minute % 7))

    def add_minutes(self, start, count, *, pair=PAIR, skip=(), tweak=None):
        rows = []
        for n in range(count):
            t = start + timedelta(minutes=n)
            if n in skip:
                continue
            o, h, l, c, v = self.minute(t)
            if tweak and n in tweak:
                l = l - 1.0  # noqa: E741
            rows.append((pair, "1m", t.isoformat(), o, h, l, c, v, LIVE))
        self.conn.executemany(
            "INSERT OR REPLACE INTO ohlcv_cache (symbol,interval,bar_time,open,high,low,close,"
            "volume,source) VALUES (?,?,?,?,?,?,?,?,?)", rows)
        self.conn.commit()

    def add_reference(self, start, blocks, width=15, *, pair=PAIR, interval="15m",
                      skip=(), shift=0.0):
        """1 分足の実際の値から作った上位足 (照合の足)。"""
        rows = []
        for b in range(blocks):
            if b in skip:
                continue
            t = start + timedelta(minutes=width * b)
            got = self.conn.execute(
                "SELECT open,high,low,close,volume FROM ohlcv_cache WHERE symbol=? AND "
                "interval='1m' AND source=? AND bar_time>=? AND bar_time<? ORDER BY bar_time",
                (pair, LIVE, t.isoformat(), (t + timedelta(minutes=width)).isoformat())).fetchall()
            agg = (got[0][0], max(r[1] for r in got), min(r[2] for r in got), got[-1][3],
                   sum(r[4] for r in got))
            rows.append((pair, interval, t.isoformat(), agg[0], agg[1], agg[2], agg[3] + shift,
                         agg[4], LIVE))
        self.conn.executemany(
            "INSERT OR REPLACE INTO ohlcv_cache (symbol,interval,bar_time,open,high,low,close,"
            "volume,source) VALUES (?,?,?,?,?,?,?,?,?)", rows)
        self.conn.commit()

    def tick(self, *, reconcile="15m", pairs=(PAIR,), admission=None, base="5m",
             write_scope=None):
        return hp.HistoryPromoteTick(
            open_conn=lambda: connect(self.path), pairs=list(pairs), base_interval=base,
            reconcile=reconcile, admission=admission or WriterAdmission(),
            write_scope=write_scope,
            activity=SimpleNamespace(write=lambda *a: self.activity.append(a)),
            stop_event=self.stop, clock=lambda: self.now)

    def history(self, pair=PAIR, interval="5m"):
        return [tuple(r) for r in self.conn.execute(
            "SELECT bar_time,open,high,low,close,volume,spread FROM ohlcv_history WHERE "
            "symbol=? AND interval=? AND source=? ORDER BY bar_time", (pair, interval, HIST))]

    def state(self):
        raw = alert_state.get(self.conn, alert_state.HISTORY_PROMOTE_STATE_KEY)
        return json.loads(raw) if raw else None

    def snapshot(self):
        tables = ("history_conflicts", "history_sync_series_state", "history_sync_gaps",
                  "history_sync_resume", "history_revisions", "history_sync_runs")
        return {t: [tuple(r) for r in self.conn.execute(f"SELECT * FROM {t}")] for t in tables}


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def _full_day(rig, blocks=8):
    rig.add_minutes(T0, blocks * 15)
    rig.add_reference(T0, blocks)


# ---- 値と照合 ----------------------------------------------------------------


def test_matching_blocks_are_written_as_aggregated_base_bars(rig):
    _full_day(rig, 2)
    assert rig.tick().run_once() is True
    rows = rig.history()
    assert [r[0] for r in rows] == [(T0 + timedelta(minutes=5 * i)).isoformat() for i in range(6)]
    first = rig.minute(T0)
    last = rig.minute(T0 + timedelta(minutes=4))
    assert rows[0][1] == first[0] and rows[0][4] == last[3]
    assert rows[0][2] == max(rig.minute(T0 + timedelta(minutes=i))[1] for i in range(5))
    assert rows[0][3] == min(rig.minute(T0 + timedelta(minutes=i))[2] for i in range(5))
    assert rows[0][5] == sum(rig.minute(T0 + timedelta(minutes=i))[4] for i in range(5))
    assert rows[0][6] is None


def test_a_block_with_a_missing_minute_is_held_but_others_are_written(rig):
    rig.add_minutes(T0, 45, skip={7})
    rig.add_reference(T0, 3)
    # 照合の足は欠けた 1 分足を含む実際の合計ではなく、MT5 の値 (欠けなし) とする
    rig.conn.execute("UPDATE ohlcv_cache SET volume=volume+? WHERE interval='15m' AND bar_time=?",
                     (rig.minute(T0 + timedelta(minutes=7))[4], (T0 + timedelta(minutes=0)).isoformat()))
    rig.conn.commit()
    assert rig.tick().run_once() is True
    times = {r[0] for r in rig.history()}
    assert not times & {(T0 + timedelta(minutes=m)).isoformat() for m in (0, 5, 10)}
    assert (T0 + timedelta(minutes=15)).isoformat() in times and len(times) == 6
    assert rig.state()["pairs"][PAIR]["held_blocks"] == 1


def test_a_changed_minute_value_holds_the_block(rig):
    rig.add_minutes(T0, 45)
    rig.add_reference(T0, 3)
    rig.add_minutes(T0, 45, tweak={3})
    rig.tick().run_once()
    assert (T0 + timedelta(minutes=5)).isoformat() not in {r[0] for r in rig.history()}
    assert len(rig.history()) == 6


def test_a_block_without_a_reference_bar_is_held(rig):
    rig.add_minutes(T0, 45)
    rig.add_reference(T0, 3, skip={1})
    rig.tick().run_once()
    assert len(rig.history()) == 6
    assert rig.state()["pairs"][PAIR]["held_blocks"] == 1


def test_the_stale_reference_keeps_the_block_held_and_a_later_match_writes_it(rig):
    """上位足が古い値のままの block は保留。揃えば次の回で写る。"""
    rig.add_minutes(T0, 30)
    rig.add_reference(T0, 2, shift=0.5)
    rig.tick().run_once()
    assert rig.history() == []
    rig.add_reference(T0, 2)
    rig.tick().run_once()
    assert len(rig.history()) == 6


def test_a_block_cut_by_the_retention_boundary_is_held(rig):
    rig.add_minutes(T0, 45)
    rig.add_reference(T0, 3)
    rig.conn.execute("DELETE FROM ohlcv_cache WHERE interval='1m' AND bar_time<?",
                     ((T0 + timedelta(minutes=3)).isoformat(),))
    rig.conn.commit()
    rig.tick().run_once()
    assert len(rig.history()) == 6
    assert T0.isoformat() not in {r[0] for r in rig.history()}


def test_a_block_ending_within_thirty_minutes_waits_then_is_written(rig):
    rig.add_minutes(T0, 15)
    rig.add_reference(T0, 1)
    rig.now = T0 + timedelta(minutes=15 + 29)
    rig.tick().run_once()
    assert rig.history() == []
    rig.now = T0 + timedelta(minutes=15 + 30)
    rig.tick().run_once()
    assert len(rig.history()) == 3
    rig.add_minutes(T0 + timedelta(days=3), 15)
    rig.add_reference(T0 + timedelta(days=3), 1)
    rig.now = T0 + timedelta(days=3, hours=2)
    rig.tick().run_once()
    assert len(rig.history()) == 6


def test_without_a_reference_interval_only_complete_base_bars_are_written(rig):
    rig.add_minutes(T0, 20, skip={7})
    assert rig.tick(reconcile=None).run_once() is True
    got = [r[0] for r in rig.history()]
    assert got == [T0.isoformat(), (T0 + timedelta(minutes=10)).isoformat(),
                   (T0 + timedelta(minutes=15)).isoformat()]


def test_the_reference_interval_is_the_smallest_multiple_among_primary_intervals():
    assert hp.reconcile_interval("5m", ["1h", "15m"]) == "15m"
    assert hp.reconcile_interval("5m", ["1m", "1h"]) == "1h"
    assert hp.reconcile_interval("5m", ["1m"]) is None
    assert hp.reconcile_interval("15m", ["5m"]) is None
    assert hp.reconcile_interval("1m", ["5m"]) == "5m"
    assert hp.reconcile_interval("5m", []) is None


# ---- 既にある行・他の表の不変 ----------------------------------------------------


def test_existing_rows_conflicts_and_sync_state_do_not_change(rig):
    _full_day(rig, 4)
    t = rig.tick()
    t.run_once()
    before_rows, before_other = rig.history(), rig.snapshot()
    epoch = rig.conn.execute("SELECT * FROM history_revisions").fetchall()
    rig.add_minutes(T0 + timedelta(minutes=60), 60)
    rig.add_reference(T0 + timedelta(minutes=60), 4)
    rig.now += timedelta(hours=1)
    t.run_once()
    after = rig.history()
    assert after[:len(before_rows)] == before_rows and len(after) > len(before_rows)
    assert rig.snapshot() == before_other
    assert [tuple(r) for r in rig.conn.execute("SELECT * FROM history_revisions")] == [
        tuple(r) for r in epoch]


def test_a_different_existing_row_stays_and_is_counted_not_recorded(rig):
    _full_day(rig, 2)
    rig.conn.execute(
        "INSERT INTO ohlcv_history (symbol,interval,bar_time,open,high,low,close,volume,source,"
        "spread) VALUES (?,?,?,?,?,?,?,?,?,NULL)",
        (PAIR, "5m", T0.isoformat(), 1.0, 2.0, 0.5, 1.5, 3.0, HIST))
    rig.conn.commit()
    before = rig.snapshot()
    rig.tick().run_once()
    rows = {r[0]: r for r in rig.history()}
    assert rows[T0.isoformat()][1:5] == (1.0, 2.0, 0.5, 1.5)
    assert len(rows) == 6
    assert rig.snapshot() == before
    assert rig.state()["pairs"][PAIR]["mismatched"] == 1
    assert [a[2] for a in rig.activity] == ["既にある足と違う: 1 本"]


def test_the_mismatch_line_is_written_only_when_the_count_changes(rig):
    _full_day(rig, 2)
    rig.conn.execute(
        "INSERT INTO ohlcv_history (symbol,interval,bar_time,open,high,low,close,volume,source,"
        "spread) VALUES (?,?,?,?,?,?,?,?,?,NULL)",
        (PAIR, "5m", T0.isoformat(), 1.0, 2.0, 0.5, 1.5, 3.0, HIST))
    rig.conn.commit()
    t = rig.tick()
    t.run_once()
    rig.now += timedelta(hours=1)
    t.run_once()
    assert len(rig.activity) == 1


def test_a_row_added_by_another_writer_after_the_read_never_reaches_the_conflict_table(rig):
    """読んだ後・分類の前に別の writer が違う値を足した行は、衝突として記録しない。"""
    _full_day(rig, 2)
    t = rig.tick()
    real = hp.run_series

    def racing(conn, spec, **kw):
        conn.execute(
            "INSERT INTO ohlcv_history (symbol,interval,bar_time,open,high,low,close,volume,"
            "source,spread) VALUES (?,?,?,?,?,?,?,?,?,NULL)",
            (PAIR, "5m", T0.isoformat(), 9.0, 9.5, 8.5, 9.1, 1.0, HIST))
        conn.commit()
        return real(conn, spec, **kw)

    hp.run_series = racing
    try:
        t.run_once()
    finally:
        hp.run_series = real
    assert rig.conn.execute("SELECT COUNT(*) FROM history_conflicts").fetchone()[0] == 0
    assert len(rig.history()) == 6


def test_a_second_run_adds_nothing(rig):
    _full_day(rig, 2)
    t = rig.tick()
    t.run_once()
    rows = rig.history()
    t.run_once()
    assert rig.history() == rows
    assert rig.state()["pairs"][PAIR]["inserted"] == 0


# ---- 状態の記録 ----------------------------------------------------------------


def test_the_state_record_has_the_agreed_shape(rig):
    _full_day(rig, 2)
    rig.tick().run_once()
    state = rig.state()
    assert state["version"] == 1 and state["last_run_at"] == NOW.isoformat()
    assert state["last_ok_at"] == NOW.isoformat()
    pair = state["pairs"][PAIR]
    assert pair == {"result": "ok", "reason": None, "inserted": 6, "held_blocks": 0,
                    "mismatched": 0, "last_bar": (T0 + timedelta(minutes=25)).isoformat()}


# ---- 失敗・再試行 --------------------------------------------------------------


def test_a_busy_lease_is_a_failed_pair_retried_in_ten_minutes_and_ok_in_an_hour(rig, monkeypatch):
    _full_day(rig, 2)
    t = rig.tick()
    busy = {"on": True}
    real = history_lease.history_mutation_lease

    def lease(conn):
        if busy["on"]:
            raise history_lease.HistoryLeaseBusy("held")
        return real(conn)

    monkeypatch.setattr("agentic_fx.store.history_import.history_mutation_lease", lease)
    t.poll(NOW)
    assert t.join(10)
    assert rig.history() == []
    state = rig.state()
    assert state["pairs"][PAIR]["result"] == "failed" and state["last_ok_at"] is None
    assert state["pairs"][PAIR]["reason"] == "database_busy"
    t.poll(NOW + timedelta(minutes=9, seconds=59))
    assert t.join(10) and rig.history() == []
    busy["on"] = False
    rig.now = NOW + timedelta(minutes=10)
    t.poll(NOW + timedelta(minutes=10))
    assert t.join(10)
    assert len(rig.history()) == 6 and rig.state()["pairs"][PAIR]["result"] == "ok"
    rig.add_minutes(T0 + timedelta(minutes=30), 15)
    rig.add_reference(T0 + timedelta(minutes=30), 1)
    t.poll(NOW + timedelta(minutes=10, seconds=1 + 59 * 60 - 1))
    assert t.join(10)
    assert len(rig.history()) == 6
    rig.now = NOW + timedelta(minutes=70)
    t.poll(NOW + timedelta(minutes=70))
    assert t.join(10)
    assert len(rig.history()) == 9


def test_a_non_ok_series_outcome_is_not_counted_as_success(rig, monkeypatch):
    _full_day(rig, 2)
    t = rig.tick()
    real = hp.run_series

    def partial(conn, spec, **kw):
        out = real(conn, spec, **kw)
        from dataclasses import replace
        return replace(out, status="partial", failure="database_busy", inserted=2)

    monkeypatch.setattr(hp, "run_series", partial)
    assert t.run_once() is False
    pair = rig.state()["pairs"][PAIR]
    assert pair["result"] == "partial" and pair["reason"] == "database_busy"
    assert rig.state()["last_ok_at"] is None


def test_one_pair_failing_does_not_stop_the_others(rig, monkeypatch):
    _full_day(rig, 2)
    rig.add_minutes(T0, 30, pair="EURUSD")
    rig.add_reference(T0, 2, pair="EURUSD")
    real = hp.plan_pair

    def plan(conn, pair, **kw):
        if pair == PAIR:
            raise RuntimeError("boom")
        return real(conn, pair, **kw)

    monkeypatch.setattr(hp, "plan_pair", plan)
    assert rig.tick(pairs=(PAIR, "EURUSD")).run_once() is False
    state = rig.state()["pairs"]
    assert state[PAIR]["result"] == "failed" and state[PAIR]["reason"] == "exception"
    assert state["EURUSD"]["result"] == "ok" and len(rig.history("EURUSD")) == 6


def test_an_exception_does_not_escape_the_poll_thread(rig, monkeypatch):
    t = rig.tick()
    monkeypatch.setattr(hp.HistoryPromoteTick, "run_once",
                        lambda self: (_ for _ in ()).throw(RuntimeError("x")))
    t.poll(NOW)
    assert t.join(10)
    t.poll(NOW + timedelta(minutes=5))
    assert t.join(10)


def test_the_first_poll_runs_at_once_and_the_thread_is_separate(rig):
    _full_day(rig, 2)
    t = rig.tick()
    t.poll(NOW)
    assert t.join(10)
    assert len(rig.history()) == 6
    assert rig.state()["last_run_at"] == NOW.isoformat()


# ---- 停止 ----------------------------------------------------------------------


def test_nothing_starts_after_the_stop_signal(rig):
    _full_day(rig, 2)
    t = rig.tick()
    rig.stop.set()
    t.poll(NOW)
    assert t.join(10)
    assert t.run_once() is False
    assert rig.history() == [] and rig.state() is None


def test_no_new_batch_starts_after_the_stop_signal(rig):
    blocks = 2200                                           # 5m 6600 本 > 1 batch の上限
    rig.add_minutes(T0, blocks * 15)
    rig.add_reference(T0, blocks)
    admissions = []

    class Spy(WriterAdmission):
        def admit(self, begin):
            ok = super().admit(begin)
            admissions.append(ok)
            rig.stop.set()
            return ok

    t = rig.tick(admission=Spy())
    rig.now = T0 + timedelta(days=40)
    assert t.run_once() is False
    assert len(admissions) == 1
    assert 0 < len(rig.history()) < blocks * 3
    state = rig.state()["pairs"][PAIR]
    assert state["result"] == "partial"


# ---- 配線の条件 ----------------------------------------------------------------


def _settings(primary="mt5", eval_source="mt5", auto=True):
    return SimpleNamespace(
        datafeed=SimpleNamespace(primary=primary),
        backtest=SimpleNamespace(eval_source=eval_source,
                                 history_sync=SimpleNamespace(auto_enabled=auto)))


@pytest.mark.parametrize("kw,expected", [
    ({}, True), ({"auto": False}, False), ({"primary": "yfinance"}, False),
    ({"eval_source": "dukascopy"}, False), ({"eval_source": "none"}, False)])
def test_eligibility(kw, expected):
    assert hp.eligible(_settings(**kw)) is expected


# ---- 実データの形 --------------------------------------------------------------


def test_minutes_absent_from_both_sides_still_write_the_bars_that_exist(rig):
    """値動きの無い分が 1 分足と上位足の両方に無い block は、残りの足で写る。空の区間に行は作らない。"""
    rig.add_minutes(T0, 30, skip={7, 10, 11, 12, 13, 14})
    rig.add_reference(T0, 2)
    rig.tick().run_once()
    got = {r[0]: r for r in rig.history()}
    assert (T0 + timedelta(minutes=10)).isoformat() not in got
    assert set(got) == {(T0 + timedelta(minutes=m)).isoformat() for m in (0, 5, 15, 20, 25)}
    expected = sum(rig.minute(T0 + timedelta(minutes=i))[4] for i in (5, 6, 8, 9))
    assert got[(T0 + timedelta(minutes=5)).isoformat()][5] == expected


# ---- scheduler の起動 hook と、取込の新規のみの指定 ----------------------------------


def test_the_scheduler_calls_the_promote_poll_on_every_tick_and_survives_a_failure(tmp_path):
    from tests.core.test_scheduler import WED, Env
    env = Env(tmp_path)
    seen: list[datetime] = []
    env.sched.register_history_promote(seen.append)
    env.sched.tick(WED)
    env.sched.tick(WED + timedelta(seconds=30))
    assert seen == [WED, WED + timedelta(seconds=30)]

    def broken(now):
        raise RuntimeError("poll exploded")
    env.sched.register_history_promote(broken)
    env.sched.tick(WED + timedelta(seconds=60))


def test_run_series_with_new_only_adds_missing_keys_and_never_records_a_conflict(rig):
    from agentic_fx.store.history_import import SeriesSpec, run_series
    rig.conn.execute(
        "INSERT INTO ohlcv_history (symbol,interval,bar_time,open,high,low,close,volume,source,"
        "spread) VALUES (?,?,?,?,?,?,?,?,?,NULL)",
        (PAIR, "5m", T0.isoformat(), 1.0, 2.0, 0.5, 1.5, 3.0, HIST))
    rig.conn.commit()
    rows = [(PAIR, "5m", (T0 + timedelta(minutes=5 * i)).isoformat(), 9.0, 9.5, 8.5, 9.1, 1.0,
             None) for i in range(3)]
    end = T0 + timedelta(minutes=15)
    spec = SeriesSpec(source=HIST, interval="5m", symbol=PAIR, requested_start=T0,
                      requested_end=end, effective_end=end, fetch=lambda: rows)
    out = run_series(rig.conn, spec, origin="live_compare", new_only=True)
    assert out.status == "ok" and out.inserted == 2 and out.conflicted == 0
    assert rig.conn.execute("SELECT COUNT(*) FROM history_conflicts").fetchone()[0] == 0
    assert rig.history()[0][1:5] == (1.0, 2.0, 0.5, 1.5)


# ---- 記録できなかった回 ----------------------------------------------------------------


def test_a_run_whose_record_was_deferred_is_retried_in_ten_minutes(rig):
    import contextlib
    from agentic_fx.core.writer_admission import WriteDeferred
    _full_day(rig, 2)
    deferred = {"on": True}

    @contextlib.contextmanager
    def scope():
        if deferred["on"]:
            raise WriteDeferred()
        yield

    t = rig.tick(write_scope=scope)
    assert t.run_once() is False
    assert len(rig.history()) == 6 and rig.state() is None
    t.poll(NOW)
    assert t.join(10) and rig.state() is None
    deferred["on"] = False
    t.poll(NOW + timedelta(minutes=9, seconds=59))
    assert t.join(10) and rig.state() is None
    rig.now = NOW + timedelta(minutes=10)
    t.poll(NOW + timedelta(minutes=10))
    assert t.join(10)
    assert rig.state()["pairs"][PAIR]["result"] == "ok"


# ---- 既にある足と違う数 ------------------------------------------------------------------

OTHER = "EURUSD"


def _differing_row(rig, pair):
    rig.conn.execute(
        "INSERT INTO ohlcv_history (symbol,interval,bar_time,open,high,low,close,volume,source,"
        "spread) VALUES (?,?,?,?,?,?,?,?,?,NULL)",
        (pair, "5m", T0.isoformat(), 1.0, 2.0, 0.5, 1.5, 3.0, HIST))
    rig.conn.commit()


def _two_pairs_with_one_mismatch(rig):
    _full_day(rig, 2)
    rig.add_minutes(T0, 30, pair=OTHER)
    rig.add_reference(T0, 2, pair=OTHER)
    _differing_row(rig, OTHER)


def _fail_plan_for(monkeypatch, pair):
    real = hp.plan_pair

    def plan(conn, name, **kw):
        if name == pair:
            raise RuntimeError("boom")
        return real(conn, name, **kw)

    monkeypatch.setattr(hp, "plan_pair", plan)
    return real


def test_a_pair_whose_comparison_could_not_finish_keeps_its_previous_count(rig, monkeypatch):
    _two_pairs_with_one_mismatch(rig)
    t = rig.tick(pairs=(PAIR, OTHER))
    t.run_once()
    assert [a[2] for a in rig.activity] == ["既にある足と違う: 1 本"]
    real = _fail_plan_for(monkeypatch, OTHER)
    rig.now += timedelta(hours=1)
    assert t.run_once() is False
    assert rig.state()["pairs"][OTHER]["result"] == "failed"
    assert rig.state()["pairs"][OTHER]["mismatched"] == 1
    assert len(rig.activity) == 1
    monkeypatch.setattr(hp, "plan_pair", real)
    rig.now += timedelta(hours=1)
    t.run_once()
    assert len(rig.activity) == 1


def test_a_pair_not_reached_because_of_the_stop_keeps_its_row_and_makes_no_noise(
        rig, monkeypatch):
    _two_pairs_with_one_mismatch(rig)
    t = rig.tick(pairs=(OTHER, PAIR))
    t.run_once()
    before = rig.state()["pairs"][PAIR]
    real = hp.plan_pair

    def plan(conn, name, **kw):
        out = real(conn, name, **kw)
        rig.stop.set()
        return out

    monkeypatch.setattr(hp, "plan_pair", plan)
    rig.now += timedelta(hours=1)
    t.run_once()
    state = rig.state()["pairs"]
    assert state[PAIR] == before and OTHER in state
    assert len(rig.activity) == 1


def test_a_count_moving_between_pairs_is_still_a_change(rig):
    _two_pairs_with_one_mismatch(rig)
    t = rig.tick(pairs=(PAIR, OTHER))
    t.run_once()
    rig.conn.execute("DELETE FROM ohlcv_history WHERE symbol=? AND interval='5m'", (OTHER,))
    rig.conn.execute(
        "UPDATE ohlcv_history SET open=1.0, high=2.0, low=0.5, close=1.5 WHERE symbol=? "
        "AND interval='5m' AND bar_time=?", (PAIR, T0.isoformat()))
    rig.conn.commit()
    rig.now += timedelta(hours=1)
    t.run_once()
    assert len(rig.activity) == 2


# ---- 照合の足の選び方 ----------------------------------------------------------------------


def test_the_reference_comes_from_the_intervals_actually_ingested():
    assert hp.reconcile_interval("5m", ["4h"]) == "1h"
    assert hp.reconcile_interval("5m", ["1d"]) == "1h"
    assert hp.reconcile_interval("5m", ["4h", "15m"]) == "15m"
    assert hp.reconcile_interval("5m", ["1h", "4h"]) == "1h"


def test_a_4h_decision_timeframe_ingests_the_1h_bars_of_the_pairs():
    from agentic_fx.config import load_settings
    from agentic_fx.datafeed.requirements import build_registry
    from pathlib import Path
    settings = load_settings(Path(__file__).resolve().parents[2] / "config"
                             / "settings.yaml.example")
    datafeed = settings.datafeed.model_copy(update={
        "decision_timeframes": ["4h"], "primary_intervals": ["4h"],
        "intervals": ["1m", "4h"]})
    settings = settings.model_copy(update={"datafeed": datafeed})
    keys = set(build_registry(settings, []).keys())
    assert (PAIR, "1h") in keys and (PAIR, "4h") not in keys
    assert hp.reconcile_interval(settings.backtest.base_interval,
                                 settings.datafeed.primary_intervals) == "1h"


def test_a_4h_configuration_reconciles_against_the_1h_bar_and_keeps_flat_minutes(rig):
    rig.add_minutes(T0 - timedelta(minutes=60), 120, skip={7})
    rig.add_reference(T0 - timedelta(minutes=60), 2, width=60, interval="1h")
    reconcile = hp.reconcile_interval("5m", ["4h"])
    assert rig.tick(reconcile=reconcile).run_once() is True
    times = {r[0] for r in rig.history()}
    assert (T0 - timedelta(minutes=60)).isoformat() in times
    assert len(times) == 24 and rig.state()["pairs"][PAIR]["held_blocks"] == 0


# ---- 取込側の行検査に落ちる足 ----------------------------------------------------------------


def _break_a_minute(rig, minute):
    """束ねた足の close がその足の high を超える 1 分足 (区間の最後の 1 分で起こす)。"""
    rig.conn.execute(
        "UPDATE ohlcv_cache SET close=999.0 WHERE symbol=? AND interval='1m' AND source=? "
        "AND bar_time=?", (PAIR, LIVE, (T0 + timedelta(minutes=minute)).isoformat()))
    rig.conn.commit()


def test_a_bar_failing_the_import_checks_holds_its_block_and_the_rest_is_written(rig):
    _full_day(rig, 3)
    _break_a_minute(rig, 19)            # 2 つ目の 15 分の block の中の、5 分の最後の 1 分
    rig.add_reference(T0, 3)            # 照合の足は壊れた 1 分足の値から作り直す
    assert rig.tick().run_once() is True
    times = {r[0] for r in rig.history()}
    held = {(T0 + timedelta(minutes=m)).isoformat() for m in (15, 20, 25)}
    assert not times & held and len(times) == 6
    pair = rig.state()["pairs"][PAIR]
    assert pair["result"] == "ok" and pair["held_blocks"] == 1 and pair["reason"] is None


def test_without_a_reference_a_failing_base_bar_is_held_alone(rig):
    rig.add_minutes(T0, 30)
    _break_a_minute(rig, 9)
    assert rig.tick(reconcile=None).run_once() is True
    times = {r[0] for r in rig.history()}
    assert (T0 + timedelta(minutes=5)).isoformat() not in times and len(times) == 5
    assert rig.state()["pairs"][PAIR]["held_blocks"] == 1


def test_the_import_side_check_is_the_one_used_not_a_copy():
    from agentic_fx.store import ohlcv
    assert hp._validate_row is ohlcv._validate_and_normalize_row


# ---- 状態に書く理由の語 --------------------------------------------------------------------


def _words_the_writers_can_produce():
    import ast
    import inspect
    from agentic_fx.store import history_import, ohlcv

    def const(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}
        if isinstance(node, ast.IfExp):
            return const(node.body) | const(node.orelse)
        return set()

    words: set[str] = set()
    for module in (history_import, ohlcv):
        tree = ast.parse(inspect.getsource(module))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "id", getattr(node.func, "attr", ""))
                if name == "_failed" and len(node.args) >= 3:
                    words |= const(node.args[2])
                if name in ("SeriesOutcome", "ApplyResult") or name.endswith("Result"):
                    for kw in node.keywords:
                        if kw.arg in ("status", "failure"):
                            words |= const(kw.value)
                if name == "_StopBeforeCommit":
                    words |= const(node.args[0]) if node.args else set()
            if isinstance(node, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id in ("failure", "status", "stop")
                       for t in node.targets):
                    words |= const(node.value)
            if isinstance(node, ast.FunctionDef) and node.name in (
                    "_failure_code", "before_batch"):
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Return) and inner.value is not None:
                        words |= const(inner.value)
    return words - {"ok", "ok_with_conflicts", ""}


def test_every_word_the_writers_can_produce_is_in_the_reason_set():
    words = _words_the_writers_can_produce()
    assert {"database_busy", "stage_expired", "write_failed", "partial", "failed"} <= words
    assert words <= hp.REASONS, sorted(words - hp.REASONS)
    assert hp.EXCEPTION_REASON in hp.REASONS


# ---- 残すと決着した食い違い ----------------------------------------------------


def _kept_difference(rig):
    """1 本だけ履歴と違う足を作り、食い違いを記録して「残す」で決着させる。"""
    _full_day(rig, 2)
    _differing_row(rig, PAIR)
    rig.tick().run_once()
    assert rig.state()["pairs"][PAIR]["mismatched"] == 1
    bars = [rig.minute(T0 + timedelta(minutes=m)) for m in range(5)]
    incoming = (bars[0][0], max(b[1] for b in bars), min(b[2] for b in bars), bars[-1][3],
                sum(b[4] for b in bars) + 7.0, 2.0)          # 出来高と spread は比べない
    history_conflicts.upsert(
        rig.conn, source=HIST, interval="5m", symbol=PAIR, bar_time=T0.isoformat(),
        history_epoch="an-older-epoch", existing=(1.0, 2.0, 0.5, 1.5, 9.0, 1.0),
        incoming=incoming, origin="sync", seen_at=NOW.isoformat())
    rig.conn.commit()
    return rig.conn.execute("SELECT id FROM history_conflicts").fetchone()[0]


def _keep(rig, conflict_id):
    history_resolve.resolve(rig.conn, rig.path, conflict_id=conflict_id,
                            action="keep-existing", reason="keep")


def _count(rig):
    rig.tick().run_once()
    return rig.state()["pairs"][PAIR]["mismatched"]


def test_a_kept_difference_is_not_counted(rig):
    conflict_id = _kept_difference(rig)
    assert _count(rig) == 1                                  # 未決のうちは数える
    _keep(rig, conflict_id)
    assert _count(rig) == 0


@pytest.mark.parametrize("state", ["replaced", "superseded"])
def test_only_the_kept_state_hides_a_difference(rig, state):
    conflict_id = _kept_difference(rig)
    rig.conn.execute("UPDATE history_conflicts SET state=? WHERE id=?", (state, conflict_id))
    rig.conn.commit()
    assert _count(rig) == 1


def test_a_kept_difference_is_counted_again_when_the_history_value_changes(rig):
    _keep(rig, _kept_difference(rig))
    rig.conn.execute("UPDATE ohlcv_history SET high=2.5 WHERE bar_time=?", (T0.isoformat(),))
    rig.conn.commit()
    assert _count(rig) == 1


def test_a_kept_difference_is_counted_again_when_the_live_value_changes(rig):
    _keep(rig, _kept_difference(rig))
    rig.conn.execute("UPDATE ohlcv_cache SET high=200 WHERE bar_time=? AND interval IN "
                     "('1m','15m')", (T0.isoformat(),))          # 1 分足と照合の足の両方
    rig.conn.commit()
    assert _count(rig) == 1


def test_a_pruned_cache_leaves_no_half_block_at_the_old_edge(rig):
    now = T0 + timedelta(days=2, minutes=37)          # 保持の境目が 1 時間の途中に来る時刻
    rig.add_minutes(T0 - timedelta(hours=1), 180)
    rig.add_reference(T0 - timedelta(hours=1), 3, 60, interval="1h")
    rig.add_minutes(now - timedelta(minutes=5), 1)
    plan = ohlcv.build_retention_plan(None, legacy_days=2, required_intervals={"1m", "1h"},
                                      now=now)
    ohlcv.prune_cache_anchored(rig.conn, plan=plan, now=now)
    got = hp.plan_pair(rig.conn, PAIR, live_source=LIVE, history_source=HIST,
                       base_interval="5m", reconcile="1h", now=now)
    assert got.held == 0 and got.rows


def test_promote_spread_is_minimum_only_if_every_minute_has_one(rig):
    _full_day(rig, 1)
    rig.conn.execute("UPDATE ohlcv_cache SET spread=0.004 WHERE interval='1m'")
    rig.conn.execute("UPDATE ohlcv_cache SET spread=0.002 WHERE bar_time=? AND interval='1m'", ((T0 + timedelta(minutes=1)).isoformat(),))
    rig.conn.execute("UPDATE ohlcv_cache SET spread=NULL WHERE bar_time=? AND interval='1m'", ((T0 + timedelta(minutes=6)).isoformat(),))
    rig.conn.commit()
    assert rig.tick().run_once()
    assert [row[-1] for row in rig.history()] == [0.002, None, 0.004]


def test_a_spread_from_the_bridge_answer_reaches_the_replay_feed(rig, monkeypatch):
    """bridge の JSON → 足 → cache → 履歴への写し → 再生の足。"""
    spreads = [0.006, 0.004, 0.005, None, 0.009]
    rows = {"1m": [], "5m": []}
    for block in range(2):
        for i in range(5):
            t = T0 + timedelta(minutes=5 * block + i)
            o, h, low, c, v = rig.minute(t)
            spread = spreads[i] if block == 0 else 0.007 - i * 0.001
            rows["1m"].append(dict(time=t.isoformat(), open=o, high=h, low=low, close=c,
                                   volume=v, spread=spread))
        part = rows["1m"][-5:]
        rows["5m"].append(dict(
            time=part[0]["time"], open=part[0]["open"], high=max(r["high"] for r in part),
            low=min(r["low"] for r in part), close=part[-1]["close"],
            volume=sum(r["volume"] for r in part), spread=None))

    def answer(url, *, params, **kw):
        body = {"symbol": PAIR, "interval": params["interval"], "bars": rows[params["interval"]]}
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                               json=lambda: json.loads(json.dumps(body)))

    monkeypatch.setattr(sources.bridge_observe, "bridge_get", answer)
    for interval in ("1m", "5m"):
        bars = sources.mt5_bars_range("http://bridge", PAIR, interval, T0,
                                      T0 + timedelta(minutes=10))
        ohlcv.upsert_cache_bars(rig.conn, bars, source=LIVE)
    assert rig.tick(reconcile="5m", base="5m").run_once() is True

    feed = BarFeed(rig.conn, PAIR, dataset=HistoryDataset(HIST, "5m"), start=T0,
                   end=T0 + timedelta(minutes=5))
    assert [feed.bar_at(T0 + timedelta(minutes=5 * i)).spread for i in range(2)] == [None, 0.003]
