"""重なりの数え方。"""
from __future__ import annotations

from agentic_fx.core import strategy_overlap as core

H = 3600
W = 4 * H          # 1h どうしの幅
ALL = (0.0, 100_000 * H)


def series(proposals, *, bar=H, periods=None):
    pairs = {p for p, _, _ in proposals} or {"USDJPY"}
    return core.Series(bar, periods or {p: (ALL,) for p in pairs}, proposals)


def at(hours, *, side=1, pair="USDJPY"):
    return (pair, int(hours * H), side)


def test_each_side_is_counted_from_its_own_proposals():
    # 相手は 100 時間おきに 40 件、こちらはその半分の時刻にだけ 20 件
    few = [at(i * 100) for i in range(20)]
    many = [at(i * 100) for i in range(40)]
    result = core.overlap(series(few), series(many))
    assert (result.a.count, result.a.hits, result.b.count, result.b.hits) == (20, 20, 40, 20)
    assert result.rate(result.a) == 1.0 and result.rate(result.b) == 0.5


def test_the_other_direction_does_not_count():
    a = [at(i * 100) for i in range(20)]
    b = [at(i * 100, side=-1) for i in range(20)]
    result = core.overlap(series(a), series(b))
    assert result.a.hits == 0 and result.b.hits == 0
    assert (result.a.long, result.a.short, result.b.long, result.b.short) == (20, 0, 0, 20)


def test_the_window_is_four_bars_of_the_longer_frame_and_inclusive():
    a = [at(i * 1000) for i in range(20)]
    edge = [at(i * 1000 + 4) for i in range(20)]
    beyond = [("USDJPY", i * 1000 * H + W + 1, 1) for i in range(20)]
    assert core.overlap(series(a), series(edge)).a.hits == 20
    assert core.overlap(series(a), series(beyond)).a.hits == 0
    daily = core.overlap(series(a), series(beyond, bar=24 * H))
    assert daily.window_seconds == 4 * 24 * H and daily.a.hits == 20


def test_other_pairs_are_not_compared():
    a = [at(i * 100) for i in range(20)]
    b = [at(i * 100, pair="EURUSD") for i in range(20)]
    assert core.overlap(series(a), series(b)) is None


def test_under_twenty_on_either_side_gives_no_rate():
    a = [at(i * 100) for i in range(19)]
    b = [at(i * 100) for i in range(40)]
    result = core.overlap(series(a), series(b))
    assert result.rate(result.a) is None and result.rate(result.b) is None
    assert (result.a.count, result.b.count) == (19, 40)


def test_only_the_time_both_were_evaluated_is_counted():
    everything = [at(i * 10) for i in range(100)]
    # 相手は 200-400 時間を止まっていた。提案の無い 600 時間以降は評価した期間に入る
    stopped = ((0.0, 200 * H), (400 * H, 1000 * H))
    b = series([at(i * 10) for i in range(20)], periods={"USDJPY": stopped})
    result = core.overlap(series(everything), b)
    assert result.a.count == 21 + 60
    assert result.periods == stopped


def test_periods_that_do_not_meet_give_nothing():
    a = series([at(1)], periods={"USDJPY": ((0.0, 10 * H),)})
    b = series([at(20)], periods={"USDJPY": ((15 * H, 30 * H),)})
    assert core.overlap(a, b) is None


def test_rank_puts_pairs_without_a_rate_last():
    a = [at(i * 100) for i in range(20)]
    none = core.overlap(series(a), series(a[:3]))
    low = core.overlap(series(a), series([at(i * 100 + 50) for i in range(20)]))
    assert sorted([none, low], key=lambda r: r.rank, reverse=True) == [low, none]
