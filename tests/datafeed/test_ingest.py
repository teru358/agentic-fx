from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from agentic_fx.core.contracts import Bar
from agentic_fx.datafeed.ingest import Ingest
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.ohlcv import load_cache_bars


NOW = datetime(2026, 9, 16, 12, 0, tzinfo=timezone.utc)  # Wednesday


def _settings():
    return SimpleNamespace(
        pairs=["USDJPY"],
        datafeed=SimpleNamespace(primary="yfinance", intervals=["1m", "1h", "4h"],
                                 primary_intervals=["1h"], ingest_budget_sec=10,
                                 closed_bar_grace_sec=0),
    )


def test_cold_fill_is_once_per_native_key_and_commit_is_separate(tmp_path):
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    calls = []

    def fetch(pair, interval, start, end, *, timeout):
        calls.append((pair, interval, start, end, timeout))
        return [Bar(pair, interval, NOW.replace(minute=0, hour=11) if interval == "1h"
                    else NOW.replace(minute=59, hour=11), 1, 1, 1, 1, 1)]

    ingest = Ingest(_settings(), fetch=fetch)
    count, _ = ingest.prepare(NOW, conn)
    assert count == 2
    assert {call[1] for call in calls} == {"1m", "1h"}
    assert load_cache_bars(conn, "USDJPY", "1m", source="yfinance") == []
    assert ingest.commit(conn) == 2
    assert len(load_cache_bars(conn, "USDJPY", "1m", source="yfinance")) == 1
    count, _ = ingest.prepare(NOW, conn)
    assert count == 0
    conn.close()


def test_failure_retries_once_next_tick_and_empty_response_backs_off(tmp_path):
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    calls = []

    def fetch(pair, interval, start, end, *, timeout):
        calls.append((interval, timeout))
        if len(calls) == 1:
            raise OSError("offline")
        return []

    ingest = Ingest(_settings(), fetch=fetch)
    count, _ = ingest.prepare(NOW, conn)
    assert count == 2
    count, _ = ingest.prepare(NOW + timedelta(seconds=1), conn)
    assert count == 1
    count, _ = ingest.prepare(NOW + timedelta(seconds=2), conn)
    assert count == 1
    count, _ = ingest.prepare(NOW + timedelta(seconds=4), conn)
    assert count == 1
    assert all(timeout > 0 for _, timeout in calls)
    conn.close()


def test_closed_market_and_request_cap_make_no_excess_requests(tmp_path):
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    calls = []
    ingest = Ingest(_settings(), fetch=lambda *args, **kwargs: calls.append(args) or [])
    saturday = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    count, _ = ingest.prepare(saturday, conn)
    assert count == 0
    assert calls == []
    count, _ = ingest.prepare(NOW, conn)
    assert count == 2
    assert ingest.last_request_count <= len(ingest.keys)
    conn.close()


def test_prepare_timeout_is_remaining_budget_and_commit_is_separate(tmp_path):
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    elapsed = iter((0.0, 7.0, 7.0, 10.0))
    seen = []
    settings = _settings()
    settings.datafeed.ingest_budget_sec = 10

    def fetch(pair, interval, start, end, *, timeout):
        seen.append((interval, timeout))
        return []

    ingest = Ingest(settings, fetch=fetch, monotonic=lambda: next(elapsed))
    ingest.prepare(NOW, conn)
    assert seen[0] == ("1m", 3.0)
    assert ingest.budget_exhausted
    assert ingest.commit(conn) == 0
    conn.close()


def test_budget_defers_only_decision_keys_to_the_front_of_next_tick(tmp_path):
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    settings = _settings()
    settings.pairs = ["USDJPY", "EURUSD"]
    settings.datafeed.primary_intervals = ["1h"]
    settings.datafeed.ingest_budget_sec = 1
    calls = []

    def fetch(pair, interval, start, end, *, timeout):
        calls.append((pair, interval))
        return []

    ingest = Ingest(settings, fetch=fetch, monotonic=lambda: 0.0)
    ingest._deferred = [("USDJPY", "1m"), ("USDJPY", "1h"),
                         ("EURUSD", "1h")]
    assert ingest._ordered_keys() == (("USDJPY", "1h"), ("EURUSD", "1h"),
                                      ("EURUSD", "1m"), ("USDJPY", "1m"))
    conn.close()


def test_decision_interval_is_a_health_requirement_and_ingest_priority(tmp_path):
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    settings = _settings()
    settings.datafeed.intervals = ["1m", "15m", "1h"]
    settings.datafeed.primary_intervals = ["15m"]
    ingest = Ingest(settings, fetch=lambda *args, **kwargs: [])

    assert "15m" in ingest.registry.required_intervals
    assert ingest._priority(("USDJPY", "15m")) == 1
    assert ingest._priority(("USDJPY", "1h")) == 2
    conn.close()


def test_budget_fetches_deferred_decision_within_two_ticks(tmp_path):
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    settings = _settings()
    settings.pairs = ["EURUSD"]
    settings.datafeed.ingest_budget_sec = 1
    elapsed = [0.0]
    calls = []

    def fetch(pair, interval, start, end, *, timeout):
        calls.append((pair, interval))
        elapsed[0] += 1
        raise OSError("retry next tick")

    ingest = Ingest(settings, fetch=fetch, monotonic=lambda: elapsed[0])
    ingest.prepare(NOW, conn)
    ingest.prepare(NOW + timedelta(seconds=1), conn)
    assert calls == [("EURUSD", "1m"), ("EURUSD", "1h")]
    conn.close()


def test_next_probe_is_the_next_bar_close_not_fetch_time_plus_interval(tmp_path):
    """10:22 に 09:00 の 1h 足を取ったら、次に取りに行くのは 10:00 の足が確定する
    11:00:30 であって 11:22 ではない (取得時刻 + 足幅にすると判断足が最大 1 足幅遅れる。
    2026-09-22 の実機で 22 分遅れを観測)。期待時刻を過ぎても足が無ければ backoff で再試行。"""
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    now = datetime(2026, 9, 16, 10, 22, tzinfo=timezone.utc)

    def fetch(pair, interval, start, end, *, timeout):
        if interval == "1h":
            return [Bar(pair, "1h", datetime(2026, 9, 16, 9, 0, tzinfo=timezone.utc), 1, 1, 1, 1, 1)]
        return [Bar(pair, "1m", now - timedelta(minutes=2), 1, 1, 1, 1, 1)]

    ingest = Ingest(_settings(), fetch=fetch)
    ingest.prepare(now, conn)
    ingest.commit(conn)
    grace = timedelta(seconds=_settings().datafeed.closed_bar_grace_sec)
    assert ingest.next_probe_at[("USDJPY", "1h")] == datetime(2026, 9, 16, 11, 0, tzinfo=timezone.utc) + grace
    # 11:01 の tick で取りに行き、まだ 10:00 の足が無ければ backoff (足幅が上限) で再試行
    calls = []

    def fetch_empty(pair, interval, start, end, *, timeout):
        calls.append(interval)
        return []

    ingest.fetch = fetch_empty
    later = datetime(2026, 9, 16, 11, 1, tzinfo=timezone.utc)
    ingest.prepare(later, conn)
    assert "1h" in calls
    assert later < ingest.next_probe_at[("USDJPY", "1h")] <= later + timedelta(hours=1)
    conn.close()


def test_bars_are_fetched_again_as_soon_as_the_clock_is_set_back(tmp_path):
    """先へ誤っていた時計が戻っても、保護に要る足の取得を待たせない。"""
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    asked = []

    def fetch(pair, interval, start, end, *, timeout):
        asked.append((interval, end))
        return [Bar(pair, "1m", end - timedelta(minutes=2), 1, 1, 1, 1, 1)]
    ingest = Ingest(_settings(), fetch=fetch)
    ahead = datetime(2026, 9, 17, 10, 22, tzinfo=timezone.utc)
    ingest.prepare(ahead, conn)
    asked.clear()
    ingest.prepare(ahead + timedelta(seconds=1), conn)
    assert asked == []
    back = ahead - timedelta(days=1)
    ingest.prepare(back, conn)
    assert ("1m", back) in asked
    conn.close()


def test_a_jittering_clock_does_not_ask_the_source_every_tick(tmp_path):
    """時計が小刻みに戻っても、決めた待ち時間を守る。"""
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    asked = []

    def fetch(pair, interval, start, end, *, timeout):
        asked.append(interval)
        return [Bar(pair, "1m", end - timedelta(minutes=2), 1, 1, 1, 1, 1)]
    ingest = Ingest(_settings(), fetch=fetch)
    now = datetime(2026, 9, 17, 10, 22, tzinfo=timezone.utc)
    ingest.prepare(now, conn)
    asked.clear()
    for step in range(1, 7):
        ingest.prepare(now - timedelta(seconds=10 * step), conn)
    assert asked == []
    # 少しずつでも、合わせて 1 分を超えて戻れば取り直す
    ingest.prepare(now - timedelta(seconds=70), conn)
    assert "1m" in asked
    conn.close()


def test_next_probe_skips_weekend_to_next_bar_confirmation(tmp_path):
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    settings = _settings()
    settings.datafeed.intervals = ["1m", "15m"]
    settings.datafeed.primary_intervals = ["15m"]
    settings.datafeed.closed_bar_grace_sec = 30
    friday = datetime(2026, 9, 25, 20, 45, tzinfo=timezone.utc)
    calls = []

    def fetch(pair, interval, start, end, *, timeout):
        calls.append((pair, interval))
        return [Bar(pair, interval, friday if interval == "15m" else friday + timedelta(minutes=14), 1, 1, 1, 1, 1)]

    ingest = Ingest(settings, fetch=fetch)
    ingest.prepare(datetime(2026, 9, 27, 21, 0, 4, tzinfo=timezone.utc), conn)
    assert ingest.next_probe_at[("USDJPY", "15m")] == datetime(2026, 9, 27, 21, 15, 30, tzinfo=timezone.utc)
    assert ingest._backoff[("USDJPY", "15m")] == 0
    assert calls.count(("USDJPY", "15m")) == 1
    # 期限ちょうどに新しい足がまだ無ければ予約でなく短い再試行 (backoff 1 回目 = 2 秒)
    at_deadline = datetime(2026, 9, 27, 21, 15, 30, tzinfo=timezone.utc)
    ingest.prepare(at_deadline, conn)
    assert ingest._backoff[("USDJPY", "15m")] == 1
    assert ingest.next_probe_at[("USDJPY", "15m")] == at_deadline + timedelta(seconds=2)
    # 再試行の間隔は足幅 (15 分 = 900 秒) を上限に指数で伸びる
    now = at_deadline
    for attempt in range(2, 12):
        now = ingest.next_probe_at[("USDJPY", "15m")]
        ingest.prepare(now, conn)
        assert ingest._backoff[("USDJPY", "15m")] == attempt
        assert ingest.next_probe_at[("USDJPY", "15m")] - now == timedelta(seconds=min(900, 2 ** attempt))
    conn.close()


def test_report_marks_budget_deferred_decision_key_as_not_attempted(tmp_path):
    """budget 切れで持ち越した判断足 key は report.deferred に載り、
    report.attempted には含まれない (まだ試みていないため)。"""
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    settings = _settings()
    settings.pairs = ["USDJPY", "EURUSD"]
    settings.datafeed.primary_intervals = ["1h"]
    settings.datafeed.ingest_budget_sec = 1
    elapsed = [0.0]

    def fetch(pair, interval, start, end, *, timeout):
        elapsed[0] += 2.0  # 1 回で budget を使い切る
        return []

    ingest = Ingest(settings, fetch=fetch, monotonic=lambda: elapsed[0])
    count, report = ingest.prepare(NOW, conn)
    assert ("EURUSD", "1h") in report.deferred
    assert ("EURUSD", "1h") not in report.attempted
    assert ("EURUSD", "1h") not in report.succeeded
    assert ("EURUSD", "1h") not in report.failed
    conn.close()


def test_report_excludes_backoff_waiting_key_from_every_set(tmp_path):
    """backoff 待ち (next_probe_at がまだ先) の key はどの集合にも現れない
    (「not-attempted」の契約)。"""
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    settings = _settings()

    def fetch(pair, interval, start, end, *, timeout):
        return [Bar(pair, interval, NOW.replace(minute=0, hour=11) if interval == "1h"
                    else NOW.replace(minute=59, hour=11), 1, 1, 1, 1, 1)]

    ingest = Ingest(settings, fetch=fetch)
    ingest.prepare(NOW, conn)
    ingest.commit(conn)
    # 直後 (next_probe_at がまだ先) にもう一度 prepare すると、両方の key が
    # backoff 待ちで probe されない
    count, report = ingest.prepare(NOW + timedelta(seconds=1), conn)
    assert count == 0
    for key in (("USDJPY", "1m"), ("USDJPY", "1h")):
        assert key not in report.attempted
        assert key not in report.succeeded
        assert key not in report.failed
        assert key not in report.deferred
        assert key not in report.empty
    conn.close()


def test_ingest_never_requests_a_key_nobody_asked_for(tmp_path):
    from agentic_fx.core.contracts import Bar  # noqa: F401

    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    settings = SimpleNamespace(
        pairs=["USDJPY", "EURUSD"],
        datafeed=SimpleNamespace(primary="yfinance", intervals=["1m", "1h", "15m"],
                                 primary_intervals=["1h"], ingest_budget_sec=10,
                                 closed_bar_grace_sec=0))
    strategy = SimpleNamespace(name="fast", kind="strategy", timeframe="15m",
                               pairs=("USDJPY",), max_bars=50, indicators=())
    calls = []

    def fetch(pair, interval, start, end, *, timeout):
        calls.append((pair, interval))
        return []

    ingest = Ingest(settings, [strategy], fetch=fetch)
    ingest.prepare(NOW, conn)
    assert ("EURUSD", "15m") not in ingest.keys
    assert ("EURUSD", "15m") not in calls
    assert ("USDJPY", "15m") in calls
    conn.close()


def test_api_key_in_a_failed_request_url_is_not_logged_or_kept(tmp_path, caplog):
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    request = httpx.Request("GET", "https://example.invalid/bars?apikey=FAKEKEY123")

    def fetch(pair, interval, start, end, *, timeout):
        httpx.Response(429, request=request).raise_for_status()

    ingest = Ingest(_settings(), fetch=fetch)
    with caplog.at_level("DEBUG"):
        _, report = ingest.prepare(NOW, conn)
    conn.close()
    assert report.failed and ingest.last_errors
    for text in (caplog.text, str(ingest.last_errors), str(report.failed)):
        assert "FAKEKEY123" not in text
        assert "429" in text


class _SlowSource:
    """`down` の key は、渡された時間切れまで待ってから失敗する。"""

    def __init__(self, down):
        self.down, self.elapsed, self.calls = set(down), 0.0, []

    def __call__(self, pair, interval, start, end, *, timeout):
        self.calls.append((pair, interval))
        if (pair, interval) in self.down:
            self.elapsed += timeout
            raise TimeoutError("slow")
        width = timedelta(minutes=1 if interval == "1m" else 60)
        at = end.replace(second=0, microsecond=0)
        if interval == "1h":
            at = at.replace(minute=0)
        return [Bar(pair, interval, at - width, 1, 1, 1, 1, 1)]


def _slow_ingest(tmp_path, down, *, pairs, close_only=()):
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    settings = _settings()
    settings.pairs = list(pairs)
    source = _SlowSource(down)
    ingest = Ingest(settings, fetch=source, monotonic=lambda: source.elapsed,
                    close_only_pairs=close_only)
    return conn, source, ingest


def _minutes(ingest, conn, source, count, start=0):
    """1 分ごとに tick を進め、tick ごとの (成功, 試した順) を返す。"""
    out = []
    for i in range(start, start + count):
        source.calls.clear()
        _, report = ingest.prepare(NOW + timedelta(minutes=i, seconds=40), conn)
        ingest.commit(conn)
        out.append((report.succeeded, list(source.calls)))
    return out


@pytest.mark.parametrize("pairs, close_only", [
    (["USDJPY"], ["AUDUSD", "EURUSD"]),          # 決済だけの通貨が失敗する
    (["AUDUSD", "EURUSD", "USDJPY"], []),        # 設定の通貨が失敗する
])
@pytest.mark.parametrize("intervals", [("1m",), ("1m", "1h")])
def test_pairs_that_keep_timing_out_do_not_starve_a_healthy_pair(
        tmp_path, pairs, close_only, intervals):
    down = [(p, i) for p in ("AUDUSD", "EURUSD") for i in intervals]
    conn, source, ingest = _slow_ingest(tmp_path, down, pairs=pairs, close_only=close_only)
    _minutes(ingest, conn, source, 2)            # 初めての失敗は 1 回ずつ予算を使い切る
    for succeeded, _calls in _minutes(ingest, conn, source, 8, start=2):
        assert ("USDJPY", "1m") in succeeded
    assert conn.execute("SELECT COUNT(*) FROM ohlcv_cache WHERE symbol='USDJPY' "
                        "AND interval='1h'").fetchone()[0] > 0
    conn.close()


def test_failing_pairs_take_turns_and_a_recovered_one_returns_to_the_normal_order(tmp_path):
    conn, source, ingest = _slow_ingest(
        tmp_path, [("AUDUSD", "1m"), ("EURUSD", "1m")], pairs=["USDJPY"],
        close_only=["AUDUSD", "EURUSD"])
    _minutes(ingest, conn, source, 3)
    ticks = [[pair for pair, _ in calls if pair != "USDJPY"]
             for _, calls in _minutes(ingest, conn, source, 12, start=3)]
    assert all({*a, *b} == {"AUDUSD", "EURUSD"} for a, b in zip(ticks, ticks[1:]))

    source.down.clear()
    _minutes(ingest, conn, source, 1, start=15)
    [(succeeded, calls)] = _minutes(ingest, conn, source, 1, start=16)
    assert calls == [("AUDUSD", "1m"), ("EURUSD", "1m"), ("USDJPY", "1m")]
    assert ("AUDUSD", "1m") in ingest.last_errors    # 残る記録を順番に使っていない
    conn.close()


_REFERENCE = ("USDJPY", "15m")
_WIDTH = {"1m": 1, "15m": 15, "1h": 60}


class _TimedSource:
    """key ごとに決めた秒数をかけて答える。`down` の key は時間切れまで待って失敗する。"""

    def __init__(self):
        self.elapsed, self.cost, self.down, self.calls = 0.0, {}, set(), []

    def __call__(self, pair, interval, start, end, *, timeout):
        self.calls.append(((pair, interval), timeout))
        cost = self.cost.get((pair, interval), 0.0)
        if (pair, interval) in self.down or cost > timeout:
            self.elapsed += timeout
            raise TimeoutError("slow")
        self.elapsed += cost
        width = _WIDTH[interval]
        at = (end - timedelta(seconds=30)).replace(second=0, microsecond=0)
        at -= timedelta(minutes=(at.hour * 60 + at.minute) % width + width)
        return [Bar(pair, interval, at, 1, 1, 1, 1, 1)]


def _reference_ingest(tmp_path, pairs=("EURUSD", "USDJPY"), references=(_REFERENCE,),
                      close_only=(), timeframe="1h"):
    """1h の戦略が、取引通貨を名指しして別の足を読む構成。その足は必須になる。"""
    conn = connect(tmp_path / "bars.db")
    init_db(conn)
    settings = _settings()
    settings.pairs = list(pairs)
    settings.datafeed.intervals = list(_WIDTH)
    settings.datafeed.closed_bar_grace_sec = 30
    settings.datafeed.watch_symbols = []
    strategy = SimpleNamespace(
        kind="strategy", name="s", pairs=(pairs[-1],), timeframe=timeframe, max_bars=5,
        indicators=tuple(SimpleNamespace(plugin="x", params={}, symbol=symbol, timeframe=interval,
                                         max_age=None, alias=f"a{i}", pin=None)
                         for i, (symbol, interval) in enumerate(references)))
    source = _TimedSource()
    ingest = Ingest(settings, (strategy,), fetch=source, monotonic=lambda: source.elapsed,
                    close_only_pairs=close_only)
    assert set(references) <= ingest.registry.hard_keys()
    return conn, source, ingest


def _run_minutes(ingest, conn, source, minutes):
    """tick ごとの [(key, 渡された時間切れ), …] を返す。"""
    out = []
    for i in minutes:
        source.calls = []
        ingest.prepare(NOW + timedelta(minutes=i, seconds=40), conn)
        ingest.commit(conn)
        out.append(source.calls)
    return out


_THREE = ("AUDUSD", "EURUSD", "USDJPY")


@pytest.mark.parametrize("pairs, down", [
    (("EURUSD", "USDJPY"), set()),                    # 遅いまま成功し続ける
    (("EURUSD", "USDJPY"), {("EURUSD", "1m")}),       # 失敗し続ける
    (("EURUSD", "USDJPY"), {("USDJPY", "1m")}),       # 同じ通貨の 1 分足が失敗し続ける
    (_THREE, set()),                                  # 毎回どれかの 1 分足が取れずに残る
])
def test_a_required_reference_bar_is_fetched_although_the_one_minute_bars_use_the_budget(
        tmp_path, pairs, down):
    conn, source, ingest = _reference_ingest(tmp_path, pairs=pairs)
    _run_minutes(ingest, conn, source, range(5))
    source.cost = {(pair, "1m"): 5.0 for pair in pairs}
    source.down = down
    ticks = _run_minutes(ingest, conn, source, range(5, 50))
    # 足が確定した tick (15・30・45 分) のうちに取る
    assert [i for i, calls in enumerate(ticks, 5) if _REFERENCE in dict(calls)] == [15, 30, 45]
    conn.close()


@pytest.mark.parametrize("cost", [{"AUDUSD": 4.0, "EURUSD": 6.0, "USDJPY": 2.0},
                                  {"AUDUSD": 5.0, "EURUSD": 5.0, "USDJPY": 5.0}])
@pytest.mark.parametrize("reference_down", [False, True])
@pytest.mark.parametrize("close_only", [False, True])
def test_a_reference_bar_never_changes_how_the_protective_bars_are_fetched(
        tmp_path, cost, reference_down, close_only):
    """必須の参照足の有無で、1 分足と判断足の順番・時間切れ・成否が変わらない。"""
    pairs, extra = (_THREE[:2], _THREE[2:]) if close_only else (_THREE, ())
    reference = (pairs[-1], "15m")
    history = []
    for name, references in (("with", (reference,)), ("without", ())):
        (tmp_path / name).mkdir()
        conn, source, ingest = _reference_ingest(
            tmp_path / name, pairs=pairs, references=references, close_only=extra)
        _run_minutes(ingest, conn, source, range(5))
        source.cost = {**{(pair, "1m"): sec for pair, sec in cost.items()}, reference: 5.0}
        source.down = {reference} if reference_down else set()
        ticks = []
        for i in range(5, 130):
            source.calls = []
            _, report = ingest.prepare(NOW + timedelta(minutes=i, seconds=40), conn)
            ingest.commit(conn)
            ticks.append(([c for c in source.calls if c[0] != reference],
                          report.succeeded - {reference}))
        history.append(ticks)
        conn.close()
    assert history[0] == history[1]


def test_the_extension_ends_at_half_the_budget_however_many_bars_wait(tmp_path):
    references = (_REFERENCE, ("EURUSD", "15m"))
    conn, source, ingest = _reference_ingest(tmp_path, references=references)
    _run_minutes(ingest, conn, source, range(5))
    source.cost = {("EURUSD", "1m"): 5.0, ("USDJPY", "1m"): 5.0,
                   **{key: 99.0 for key in references}}
    extended = 0
    for i in range(5, 50):
        before = source.elapsed
        [calls] = _run_minutes(ingest, conn, source, [i])
        taken = [timeout for key, timeout in calls if key in references]
        assert taken in ([], [5.0]) and source.elapsed - before <= 15.0
        extended += len(taken)
    assert extended >= 2
    conn.close()


def test_a_reference_bar_that_failed_in_the_extension_is_tried_again_after_a_while(tmp_path):
    conn, source, ingest = _reference_ingest(tmp_path)
    _run_minutes(ingest, conn, source, range(5))
    source.cost = {("EURUSD", "1m"): 5.0, ("USDJPY", "1m"): 5.0}
    source.down = {_REFERENCE}
    ticks = _run_minutes(ingest, conn, source, range(5, 29))
    assert [i for i, calls in enumerate(ticks, 5) if _REFERENCE in dict(calls)] == [15, 20, 25]
    source.down = set()
    ticks = _run_minutes(ingest, conn, source, range(29, 33))
    assert [i for i, calls in enumerate(ticks, 29) if _REFERENCE in dict(calls)] == [30]
    conn.close()


def test_setting_the_clock_back_does_not_keep_a_failed_reference_bar_waiting(tmp_path):
    conn, source, ingest = _reference_ingest(tmp_path)
    _run_minutes(ingest, conn, source, range(5))
    source.cost = {("EURUSD", "1m"): 5.0, ("USDJPY", "1m"): 5.0}
    source.down = {_REFERENCE}
    _run_minutes(ingest, conn, source, range(5, 18))
    [calls] = _run_minutes(ingest, conn, source, [-120])
    assert _REFERENCE in dict(calls)
    conn.close()


def test_waiting_reference_bars_are_taken_in_the_order_they_started_waiting(tmp_path):
    """1 度に 1 本しか取れない遅さでも、確定し直した足が、待っている足を追い越さない。"""
    pairs = tuple(sorted(f"{a}{b}" for a in ("AUD", "EUR", "GBP", "NZD", "USD")
                         for b in ("CAD", "CHF", "JPY", "SGD")))
    references = tuple((pair, "15m") for pair in pairs)
    conn, source, ingest = _reference_ingest(tmp_path, pairs=pairs, references=references)
    _run_minutes(ingest, conn, source, range(5))
    source.cost = {**{(pair, "1m"): 11.0 for pair in pairs}, **{key: 5.0 for key in references}}
    ticks = _run_minutes(ingest, conn, source, range(5, 65))
    taken = [key for calls in ticks for key, _ in calls if key in references]
    assert taken[:len(references)] == list(references)
    assert all(taken.count(key) >= 2 for key in references)
    conn.close()


@pytest.mark.parametrize("each", [2.6, 4.9])
def test_a_reference_bar_is_not_asked_with_too_little_time_left(tmp_path, each):
    """1 分足が予算をほぼ使い切っても、残りわずかの時間で要求して失敗させない。"""
    conn, source, ingest = _reference_ingest(tmp_path)
    _run_minutes(ingest, conn, source, range(5))
    source.cost = {("EURUSD", "1m"): each, ("USDJPY", "1m"): each, _REFERENCE: 4.95}
    for i in range(5, 50):
        source.calls = []
        _, report = ingest.prepare(NOW + timedelta(minutes=i, seconds=40), conn)
        ingest.commit(conn)
        assert not report.failed
        assert (_REFERENCE in report.succeeded) == (i % 15 == 0)
        assert dict(source.calls).get(_REFERENCE, 5.0) == 5.0
    conn.close()


@pytest.mark.parametrize("each", [0.0, 2.6, 5.0])
def test_fast_reference_bars_are_all_fetched_when_they_close(tmp_path, each):
    pairs = tuple(sorted(f"{a}{b}" for a in ("AUD", "EUR", "GBP", "NZD", "USD")
                         for b in ("CAD", "CHF", "JPY", "SGD")))
    references = tuple((pair, "15m") for pair in pairs)
    conn, source, ingest = _reference_ingest(tmp_path, pairs=pairs, references=references)
    _run_minutes(ingest, conn, source, range(5))
    source.cost = {**{(pair, "1m"): each for pair in pairs[:2]}, **{key: 0.1 for key in references}}
    ticks = _run_minutes(ingest, conn, source, range(5, 50))
    for i, calls in enumerate(ticks, 5):
        assert {key for key, _ in calls if key in references} == (
            set(references) if i % 15 == 0 else set())
    conn.close()


def test_a_reference_bar_may_use_the_whole_budget_when_the_others_are_fast(tmp_path):
    conn, source, ingest = _reference_ingest(tmp_path)
    source.cost = {_REFERENCE: 9.0}
    [calls] = _run_minutes(ingest, conn, source, [0])
    assert dict(calls)[_REFERENCE] == 10.0
    assert conn.execute("SELECT COUNT(*) FROM ohlcv_cache WHERE interval='15m'").fetchone()[0] == 1
    conn.close()


def test_the_next_reference_bar_waits_when_the_time_left_is_short(tmp_path):
    references = (("EURUSD", "15m"), _REFERENCE)
    conn, source, ingest = _reference_ingest(tmp_path, references=references)
    _run_minutes(ingest, conn, source, range(5))
    source.cost = {("EURUSD", "1m"): 5.0, ("USDJPY", "1m"): 5.0, **{key: 3.0 for key in references}}
    taken = []
    for i in range(5, 35):
        source.calls = []
        _, report = ingest.prepare(NOW + timedelta(minutes=i, seconds=40), conn)
        ingest.commit(conn)
        assert not report.failed
        taken += [(i, key) for key, _ in source.calls if key in references]
    assert taken == [(15, references[0]), (16, references[1]), (30, references[0]), (31, references[1])]
    conn.close()


def test_a_reference_bar_fetched_normally_no_longer_waits_for_the_extension(tmp_path):
    conn, source, ingest = _reference_ingest(tmp_path)
    slow = {("EURUSD", "1m"): 5.0, ("USDJPY", "1m"): 5.0}
    _run_minutes(ingest, conn, source, range(5))
    source.down = {_REFERENCE}
    _run_minutes(ingest, conn, source, range(5, 17))
    source.cost = dict(slow)
    ticks = _run_minutes(ingest, conn, source, range(17, 28))
    assert _REFERENCE in dict(ticks[-1])         # 27 分に延長で失敗し、次は 32 分
    source.cost, source.down = {}, set()
    _run_minutes(ingest, conn, source, [28])     # 予算が余り、通常の順で取れた
    source.cost = dict(slow)
    [calls] = _run_minutes(ingest, conn, source, [30])
    assert _REFERENCE in dict(calls)
    conn.close()


def test_the_bar_a_strategy_runs_on_is_also_fetched_in_the_extension(tmp_path):
    conn, source, ingest = _reference_ingest(tmp_path, references=(), timeframe="15m")
    _run_minutes(ingest, conn, source, range(5))
    source.cost = {("EURUSD", "1m"): 5.0, ("USDJPY", "1m"): 5.0}
    ticks = _run_minutes(ingest, conn, source, range(5, 50))
    assert [i for i, calls in enumerate(ticks, 5) if _REFERENCE in dict(calls)] == [15, 30, 45]
    conn.close()
