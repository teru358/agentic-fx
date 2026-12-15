"""手動の同期の bridge 要求: timeout・接続失敗・503・not_ready の後は別の系列・subrun に進まない。409 は待つ。"""
from __future__ import annotations

from datetime import date

import pytest

from agentic_fx.backtest import history_sync as hs
from agentic_fx.datafeed.history_request import BridgeBusy, RequestAbort
from agentic_fx.datafeed.sources import BridgeTimeRuleMismatch, BridgeTimeUnverified
from tests.backtest.history_sync_support import REF, SYMBOL, T, FakeBridge, make_settings
from tests.backtest.history_sync_support import Clock
from tests.backtest.test_history_sync import E, _holes, _run, _seeded


def _two_symbols(tmp_path):
    return _seeded(tmp_path, symbols=(SYMBOL, REF))


class Scripted:
    """最初の `n` 回だけ失敗し、その後は通常の応答を返す偽 bridge。"""

    def __init__(self, error, n=None):
        self.inner = FakeBridge()
        self.error = error
        self.n = n
        self.calls = 0

    def __call__(self, url):
        self.calls += 1
        if self.n is None or self.calls <= self.n:
            raise self.error
        return self.inner(url)


@pytest.mark.parametrize("error, code", [
    (RequestAbort("timeout"), "timeout"),
    (RequestAbort("bridge_unreachable"), "bridge_unreachable"),
    (RequestAbort("bridge_unavailable"), "bridge_unavailable"),
    (BridgeTimeRuleMismatch(), "time_rule_mismatch"),
    (BridgeTimeUnverified(), "time_rule_unverified"),
])
@pytest.mark.parametrize("until_done", [False, True])
def test_a_failure_that_ends_the_command_requests_nothing_for_the_other_series_or_subruns(
        tmp_path, error, code, until_done):
    conn, settings = _two_symbols(tmp_path)
    bridge = Scripted(error)
    result = _run(conn, settings, bridge, until_done=until_done)
    assert bridge.calls == 1 and result.requests == 1
    assert result.aborted == code and result.rc == 1
    assert [(o.symbol, o.status, o.reason) for o in result.ops] == [(SYMBOL, "failed", code)]
    assert result.subruns == 1
    assert "stopped reason=" + code in "\n".join(hs.render(
        result, settings.backtest.dataset(), until_done=until_done))
    run = conn.execute("SELECT status, failure_code, requests FROM history_sync_runs").fetchone()
    assert (run["status"], run["failure_code"], run["requests"]) == ("failed", code, 1)
    # 別の系列の cursor には触れていない
    other = conn.execute("SELECT last_processed_e FROM history_sync_series_state WHERE symbol=?",
                         (REF,)).fetchone()
    assert other is None or other["last_processed_e"] is None


def test_an_ordinary_fetch_error_still_lets_the_next_series_run(tmp_path):
    conn, settings = _two_symbols(tmp_path)
    bridge = Scripted(ValueError("bad body"), n=1)
    result = _run(conn, settings, bridge)
    assert result.aborted is None
    assert [(o.symbol, o.status) for o in result.ops][:2] == [(SYMBOL, "failed"), (REF, "ok")]


def test_after_an_abort_the_next_run_goes_on_from_the_resume_point(tmp_path):
    conn, settings = _two_symbols(tmp_path)
    first = _run(conn, settings, Scripted(RequestAbort("timeout")))
    assert first.rc == 1
    second = _run(conn, settings, FakeBridge())
    assert (second.result, second.rc, second.aborted) == ("ok", 0, None)
    assert {o.symbol for o in second.ops} >= {SYMBOL, REF}
    statuses = [r["status"] for r in conn.execute(
        "SELECT status FROM history_sync_runs ORDER BY started_at, rowid")]
    assert statuses == ["failed", "ok"]


def test_not_ready_ends_the_sync_before_the_first_request(tmp_path):
    conn, settings = _two_symbols(tmp_path)
    bridge = FakeBridge()
    result = _run(conn, settings, bridge, ready_check=lambda: False)
    assert bridge.calls == [] and result.requests == 0
    assert (result.aborted, result.rc) == ("not_ready", 1)
    assert [(o.symbol, o.reason) for o in result.ops] == [(SYMBOL, "not_ready")]


def test_a_feed_that_stops_being_ready_midway_ends_the_sync_at_that_request(tmp_path):
    conn, settings = _two_symbols(tmp_path)
    bridge = FakeBridge()
    state = {"checks": 0}

    def ready():
        state["checks"] += 1
        return state["checks"] <= 2
    result = _run(conn, settings, bridge, ready_check=ready, until_done=True)
    assert len(bridge.calls) == 2 and result.requests == 2
    assert result.aborted == "not_ready" and result.rc == 1
    assert result.subruns == 1


def test_409_waits_five_seconds_counts_the_waiting_requests_and_continues(tmp_path):
    conn, settings = _seeded(tmp_path)
    bridge = Scripted(BridgeBusy(), n=2)
    result = _run(conn, settings, bridge)
    assert (result.result, result.rc, result.aborted) == ("ok", 0, None)
    assert result.requests == bridge.calls                 # 待ちの要求も数える
    assert result.clock.sleeps[:2] == [5.0, 5.0]


def test_a_feed_busy_for_a_minute_ends_the_sync_with_bridge_busy(tmp_path):
    conn, settings = _two_symbols(tmp_path)
    bridge = Scripted(BridgeBusy())
    result = _run(conn, settings, bridge, until_done=True)
    assert result.aborted == "bridge_busy" and result.rc == 1
    assert bridge.calls == 13 and result.requests == 13
    assert [o.symbol for o in result.ops] == [SYMBOL]
    assert sum(result.clock.sleeps) == pytest.approx(60.0)


def test_the_reasons_the_sync_stores_are_in_the_fixed_word_list():
    for word in ("timeout", "bridge_unreachable", "bridge_busy", "not_ready", "lease_budget",
                 "bridge_unavailable", "database_busy"):
        assert word in hs.REASON_CODES


def test_a_failure_during_the_old_gap_phase_requests_no_further_gap(tmp_path):
    conn, settings = _seeded(tmp_path)
    days = [date(2026, 10, 20), date(2026, 10, 22)]
    _holes(conn, days)
    inner = FakeBridge()
    gap_calls = []

    def fetch(url):
        if any(f"2026-10-{d}" in url for d in ("19", "20", "21", "22")):
            gap_calls.append(url)
            raise RequestAbort("timeout")
        return inner(url)
    result = _run(conn, settings, fetch, until_done=True)
    assert result.aborted == "timeout" and result.rc == 1 and result.subruns == 1
    assert len(gap_calls) == 1                                   # 2 つ目の gap の日は要求しない
    gap_ops = [o for o in result.ops if o.operation == "gap"]
    assert [(o.day, o.status, o.reason) for o in gap_ops] == [("2026-10-20", "failed", "timeout")]


def test_a_second_read_waits_five_seconds_even_when_the_spacing_floor_is_lower(tmp_path):
    conn, settings = _seeded(tmp_path)
    clock, inner, spans = Clock(), FakeBridge(), []

    def short(url):
        began = clock.now
        clock.now += 0.2
        spans.append((url, began, clock.now))
        payload = inner(url)
        from datetime import datetime
        return {**payload, "bars": [b for b in payload["bars"]
                                    if datetime.fromisoformat(b["time"]) < E]}

    assert _run(conn, settings, short, clock=clock, spacing=1.0).ops[0].status == "ok"
    gaps = [b[1] - a[2] for a, b in zip(spans, spans[1:]) if a[0] == b[0]]
    assert gaps and all(gap == pytest.approx(5.0) for gap in gaps)
