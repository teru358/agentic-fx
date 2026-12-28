"""1 分足の取得が予算を超える間も、どの通貨の 1 分足も取れ続けることを固定する。"""
from datetime import datetime, timedelta
from itertools import permutations

import httpx
import pytest

from agentic_fx.core.contracts import Bar
from agentic_fx.datafeed import sources
from agentic_fx.datafeed.ingest import Ingest
from agentic_fx.datafeed.outage import OutageStateMachine
from agentic_fx.store.db import connect, init_db
from tests.datafeed.test_ingest import NOW, _settings

_PAIRS = ("AUDUSD", "EURUSD", "USDJPY")
_DEAD = 99.0
_WIDTH = {"1m": 1, "15m": 15, "1h": 60}


class _Source:
    """key ごとに決めた秒数をかけて、要求された範囲の確定足を返す。"""

    def __init__(self):
        self.elapsed, self.cost, self.error, self.calls = 0.0, {}, {}, []

    def __call__(self, pair, interval, start, end, *, timeout):
        key = (pair, interval)
        self.calls.append((key, timeout))
        if key in self.error:
            raise self.error[key]
        cost = self.cost.get(key, 0.0)
        if cost > timeout:
            self.elapsed += timeout
            raise httpx.ReadTimeout("slow")
        self.elapsed += cost
        width = _WIDTH[interval]
        at = (end - timedelta(seconds=30)).replace(second=0, microsecond=0)
        at -= timedelta(minutes=(at.hour * 60 + at.minute) % width + width)
        first = max(start, NOW - timedelta(minutes=30)) if interval == "1m" else at
        bars = []
        while at >= first:
            bars.append(Bar(pair, interval, at, 1, 1, 1, 1, 1))
            at -= timedelta(minutes=width)
        return bars[::-1]


class _Run:
    def __init__(self, tmp_path, pairs, *, close_only=(), decision="1h"):
        self.conn = connect(tmp_path / "bars.db")
        init_db(self.conn)
        settings = _settings()
        settings.pairs = list(pairs)
        settings.datafeed.intervals = list(_WIDTH)
        settings.datafeed.primary_intervals = [decision]
        settings.datafeed.closed_bar_grace_sec = 30
        settings.datafeed.watch_symbols = []
        self.source = _Source()
        self.ingest = Ingest(settings, fetch=self.source, monotonic=lambda: self.source.elapsed,
                             close_only_pairs=close_only)
        self.pairs = (*pairs, *close_only)
        self.longest = 0.0

    def tick(self, minute):
        self.source.calls, before = [], self.source.elapsed
        now = NOW + timedelta(minutes=minute, seconds=40)
        _, report = self.ingest.prepare(now, self.conn)
        self.ingest.commit(self.conn)
        self.longest = max(self.longest, self.source.elapsed - before)
        return now, report

    def asked(self):
        return [key for key, _ in self.source.calls]

    def cost(self, costs, interval="1m"):
        self.source.cost.update({(p, interval): c for p, c in zip(self.pairs, costs)})

    def counts(self, minutes, each=None):
        """通貨ごとの (取れた回数, 取れなかった最長の間隔)。"""
        taken = {pair: [minutes[0] - 1] for pair in self.pairs}
        for i in minutes:
            if each:
                each(i)
            _, report = self.tick(i)
            for pair in self.pairs:
                if (pair, "1m") in report.succeeded:
                    taken[pair].append(i)
        end = minutes[-1] + 1
        return {pair: (len(at) - 1, max(b - a for a, b in zip(at, [*at[1:], end])))
                for pair, at in taken.items()}

    def missing(self, pair):
        at = [datetime.fromisoformat(r[0]) for r in self.conn.execute(
            "SELECT bar_time FROM ohlcv_cache WHERE symbol=? AND interval='1m' ORDER BY 1",
            (pair,))]
        assert len(at) > 60
        return [b for a, b in zip(at, at[1:]) if b - a != timedelta(minutes=1)]


def _orders(*costs):
    return sorted(set(permutations(costs)))


@pytest.mark.parametrize("costs, least, gap", [
    *((order, 30, 2) for order in _orders(9.0, 2.0)),
    *((order, 20, 3) for order in _orders(9.0, 9.0, 9.0)),
    *((order, 29, 3) for order in _orders(4.0, 4.0, 9.0)),
    *((order, 20, 3) for order in _orders(6.0, 6.0, 6.0)),
    *((order, 29, 3) for order in _orders(_DEAD, 9.0, 2.0)),
    *((order, 58, 3) for order in _orders(_DEAD, _DEAD, 2.0)),
    *((order, 60, 1) for order in _orders(9.0, 0.1)),
    ((0.2, 0.2, 0.2), 60, 1),
])
def test_every_healthy_pair_keeps_getting_its_one_minute_bars(tmp_path, costs, least, gap):
    run = _Run(tmp_path, _PAIRS[:len(costs)])
    run.cost(costs)
    for (pair, (count, longest)), cost in zip(run.counts(range(60)).items(), costs):
        if cost == _DEAD:
            assert count == 0
        else:
            assert count >= least and longest <= gap, pair
    assert run.longest <= (20.0 if _DEAD in costs else 10.0)
    run.source.cost.clear()
    run.tick(60)
    assert [run.missing(pair) for pair in run.pairs] == [[]] * len(costs)


@pytest.mark.parametrize("costs", _orders(9.0, 2.0))
def test_a_slow_pair_that_was_down_for_a_while_comes_back(tmp_path, costs):
    run = _Run(tmp_path, _PAIRS[:2])

    def each(i):
        run.cost([_DEAD if i < 2 and cost == 9.0 else cost for cost in costs])

    for count, longest in run.counts(range(60), each).values():
        assert count >= 25 and longest <= 7


@pytest.mark.parametrize("decisions", _orders(_DEAD, 0.1))
@pytest.mark.parametrize("costs", _orders(9.0, 2.0))
def test_a_failing_decision_bar_does_not_put_the_one_minute_bar_of_its_pair_last(
        tmp_path, costs, decisions):
    run = _Run(tmp_path, _PAIRS[:2], decision="15m")
    run.cost(costs)
    run.cost(decisions, "15m")
    for count, longest in run.counts(range(60)).values():
        assert count >= 29 and longest <= 3


@pytest.mark.parametrize("costs", _orders(9.0, 2.0))
def test_a_decision_bar_that_failed_once_is_fetched_again_while_slow(tmp_path, costs):
    run = _Run(tmp_path, _PAIRS[:2], decision="15m")
    run.counts(range(3))
    run.cost(costs)
    key = (_PAIRS[costs.index(2.0)], "15m")
    run.source.error[key] = httpx.ConnectError("refused")
    run.counts(range(3, 18))
    run.source.error.clear()
    taken = [i for i in range(18, 60) if key in run.tick(i)[1].succeeded]
    assert len(taken) >= 3 and taken[0] <= 25


def test_the_decision_bar_of_a_pair_with_a_dead_one_minute_bar_is_still_fetched(tmp_path):
    run = _Run(tmp_path, _PAIRS, decision="15m")
    run.counts(range(3))
    run.cost((_DEAD, 9.0, 2.0))
    taken = [i for i in range(3, 60) if ("AUDUSD", "15m") in run.tick(i)[1].succeeded]
    assert len(taken) >= 3


def test_every_failing_pair_gets_its_whole_budget_however_many_there_are(tmp_path):
    pairs = tuple(f"{a}{b}" for a in ("AUD", "EUR", "GBP", "USD") for b in ("CHF", "JPY"))
    run = _Run(tmp_path, pairs)
    run.cost((*[_DEAD] * 7, 2.0))
    run.counts(range(10))
    whole = set()
    for i in range(10, 40):
        run.tick(i)
        whole |= {key for key, timeout in run.source.calls if timeout == 10.0}
    assert {(pair, "1m") for pair in pairs} <= whole


def test_decision_bars_are_fetched_too_when_many_pairs_are_failing(tmp_path):
    pairs = tuple(f"{a}{b}" for a in ("AUD", "EUR", "GBP", "USD") for b in ("CHF", "JPY"))
    run = _Run(tmp_path, pairs, decision="15m")
    run.cost((*[_DEAD] * 7, 9.0))
    run.cost([2.0] * 8, "15m")
    run.counts(range(10))
    taken = set()
    for i in range(10, 60):
        taken |= run.tick(i)[1].succeeded
    assert {(pair, "15m") for pair in pairs} <= taken


def test_every_failing_bar_gets_a_whole_budget_when_whole_pairs_are_dead(tmp_path):
    pairs = tuple(f"{a}{b}" for a in ("AUD", "EUR", "GBP", "USD") for b in ("CHF", "JPY"))
    run = _Run(tmp_path, pairs, decision="15m")
    run.cost((*[_DEAD] * 7, 9.0))
    run.cost((*[_DEAD] * 7, 0.0), "15m")
    run.counts(range(20))
    whole = set()
    for i in range(20, 80):
        run.tick(i)
        # 最初の要求は、普段の枠でも予算と同じ長さになる
        whole |= {key for key, timeout in run.source.calls[1:] if timeout == 10.0}
    assert {(pair, interval) for pair in pairs[:7] for interval in ("1m", "15m")} <= whole


def test_a_decision_bar_that_was_never_tried_gets_its_turn_among_many_dead_pairs(tmp_path):
    pairs = tuple(f"{a}{b}" for a in ("AUD", "EUR", "GBP", "USD") for b in ("CHF", "JPY"))
    run = _Run(tmp_path, pairs, decision="15m")
    run.counts(range(3))
    run.cost((*[_DEAD] * 6, 6.0, 6.0))
    taken = set()
    for i in range(3, 80):
        taken |= run.tick(i)[1].succeeded
    assert {(pair, "15m") for pair in pairs} <= taken


def test_a_late_decision_bar_of_a_failing_pair_uses_a_whole_budget_only_every_five_minutes(tmp_path):
    run = _Run(tmp_path, _PAIRS[:2], decision="15m")
    run.cost((_DEAD, 1.0))
    run.counts(range(10))
    tried = {}
    for i in range(10, 40):
        run.tick(i)
        run.ingest.next_probe_at.pop(("AUDUSD", "15m"), None)   # 足がまだ届かず、続けて試す状態
        for key, timeout in run.source.calls[1:]:
            if timeout == 10.0:
                tried.setdefault(key, []).append(i)
    for key, at in tried.items():
        assert all(b - a >= 5 for a, b in zip(at, at[1:])), (key, at)
    assert ("AUDUSD", "15m") in tried


def test_slow_decision_bars_do_not_keep_the_one_minute_bars_waiting(tmp_path):
    run = _Run(tmp_path, _PAIRS, decision="15m")
    run.cost((9.0, 9.0, 9.0))
    run.cost((5.0, 5.0, 5.0), "15m")
    for count, longest in run.counts(range(60)).values():
        assert count >= 17 and longest <= 5


def test_a_close_only_pair_takes_its_turn_as_well(tmp_path):
    run = _Run(tmp_path, ("USDJPY",), close_only=("EURUSD",))
    run.cost((9.0, 2.0))
    for count, longest in run.counts(range(60)).values():
        assert count >= 30 and longest <= 2


@pytest.mark.parametrize("error", [
    httpx.ConnectError("refused"),
    httpx.HTTPStatusError("500", request=httpx.Request("GET", "http://x"),
                          response=httpx.Response(500)),
    ValueError("broken answer"),
])
def test_a_failure_other_than_running_out_of_time_puts_the_pair_last(tmp_path, error):
    run = _Run(tmp_path, _PAIRS[:2])
    run.cost((9.0, 0.0))
    run.source.error[("EURUSD", "1m")] = error
    run.tick(0)
    run.source.cost.clear()
    run.tick(1)
    assert run.asked() == [("AUDUSD", "1m"), ("EURUSD", "1m")]


def test_a_failing_pair_gets_the_whole_budget_only_once_in_five_minutes(tmp_path):
    run = _Run(tmp_path, _PAIRS)
    run.cost((_DEAD, _DEAD, 2.0))
    full = {"AUDUSD": [], "EURUSD": []}
    for i in range(40):
        run.tick(i)
        dead = [(key[0], timeout) for key, timeout in run.source.calls
                if key in (("AUDUSD", "1m"), ("EURUSD", "1m"))]
        whole = [pair for pair, timeout in dead if timeout == 10.0]
        assert len(whole) <= 1
        for pair in whole:
            full[pair].append(i)
        if i > 2:                                   # 満額で試す tick でも、正常な通貨が先
            assert run.asked()[0] == ("USDJPY", "1m")
    for at in full.values():
        assert len(at) >= 6
        assert all(5 <= b - a <= 7 for a, b in zip(at, at[1:]))


def test_setting_the_clock_back_does_not_keep_a_failing_pair_waiting(tmp_path):
    run = _Run(tmp_path, _PAIRS[:2])
    run.cost((_DEAD, 2.0))
    run.counts(range(4))
    run.tick(-120)
    assert (("AUDUSD", "1m"), 10.0) in run.source.calls


def test_only_one_failing_pair_gets_the_whole_budget_in_a_tick(tmp_path):
    run = _Run(tmp_path, _PAIRS)
    run.cost((_DEAD, _DEAD, 2.0))
    run.counts(range(5))
    run.longest = 0.0
    run.tick(-120)                                  # 時計が戻り、2 つとも試せる時刻になる
    dead = [timeout for (pair, _), timeout in run.source.calls if pair != "USDJPY"]
    assert dead.count(10.0) == 1 and run.longest <= 20.0


def test_a_bar_whose_time_is_not_verified_yet_keeps_its_place(tmp_path):
    run = _Run(tmp_path, _PAIRS)
    run.cost((9.0, 9.0, 9.0))
    run.tick(0)                                     # EURUSD と USDJPY が待つ
    run.source.error[("EURUSD", "1m")] = sources.BridgeTimeUnverified("not yet")
    run.tick(1)
    run.source.error.clear()
    run.tick(2)
    assert run.asked()[0] == ("EURUSD", "1m")       # AUDUSD は後から待ち始めた


def test_a_failing_pair_whose_time_is_not_verified_does_not_keep_the_whole_budget(tmp_path):
    run = _Run(tmp_path, _PAIRS)
    run.cost((_DEAD, _DEAD, 2.0))
    run.counts(range(4))
    run.source.error[("AUDUSD", "1m")] = sources.BridgeTimeUnverified("not yet")
    whole = []
    for i in range(4, 24):
        run.tick(i)
        whole += [pair for (pair, _), timeout in run.source.calls
                  if timeout == 10.0 and pair != "USDJPY"]
    assert whole.count("EURUSD") >= 3 and whole.count("AUDUSD") <= 4


@pytest.mark.parametrize("costs", _orders(0.05, 9.98))
def test_a_pair_cut_off_just_short_of_its_time_is_taken_first_next_time(tmp_path, costs):
    run = _Run(tmp_path, _PAIRS[:2])
    run.cost(costs)
    for count, longest in run.counts(range(60)).values():
        assert count >= 30 and longest <= 2


@pytest.mark.parametrize("costs", _orders(_DEAD, 2.0))
def test_a_dead_pair_is_put_last_although_reading_the_clock_takes_time(tmp_path, costs):
    run = _Run(tmp_path, _PAIRS[:2])
    run.cost(costs)

    def clock():
        run.source.elapsed += 0.0001
        return run.source.elapsed

    run.ingest.monotonic = clock
    count, longest = run.counts(range(60))[_PAIRS[costs.index(2.0)]]
    assert count >= 57 and longest <= 4


def test_new_orders_stay_stopped_while_slow_and_resume_by_themselves(tmp_path):
    run = _Run(tmp_path, _PAIRS[:2])
    outage = OutageStateMachine(
        run.conn, hard_keys={key for key in run.ingest.registry.hard_keys() if key[1] == "1m"},
        interval_widths={"1m": timedelta(minutes=1)}, grace=timedelta(seconds=30),
        storage_source=run.ingest.storage_source)
    for i in range(3):
        outage.observe(*run.tick(i))
    assert outage.state == "ready"
    run.cost((9.0, 2.0))
    states = []
    for i in range(3, 40):
        outage.observe(*run.tick(i))
        states.append(outage.state)
    assert set(states[1:]) == {"stopped"}
    run.source.cost.clear()
    for i in range(40, 45):
        outage.observe(*run.tick(i))
    assert outage.state == "ready"
