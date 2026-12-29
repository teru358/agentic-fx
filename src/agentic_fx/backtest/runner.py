"""BacktestRunner — in-memory 再生・synthetic Mission・先読み禁止 (プラン 6 Task 7)。

実運用と同一コード (Scheduler / Executor / PaperBroker / missions /
TradeIntent.from_llm_dict / market_hours.is_market_open) を、in-memory の
sqlite 接続と ``ReplayClock``/``BarFeed`` (Task 6) で駆動する。

実運用と同一条件での再生が忠実なので、閉場時に未約定の実指値を取り消す
処理は走らない (実運用のペーパーも同じ)。

先読み禁止 (§6) の配線契約 (レビュー裁定 2026-08-01, Task 6 fix round 1 の
設計変更を反映 — brief 本文の ``bar_at(current_ts)`` 配線は使わない):

- ``bars_fn``/``quote_fn`` は ``BarFeed.latest_completed_1m(current_ts)`` —
  ``bar_at(now)`` は ``[now, now+1m)`` のまだ形成中のバーを返すため、判断・
  約定材料に使うと先読みになる。
- バケット集約 (評価 timeframe の確定バー) だけは ``BarFeed.bar_at`` を
  直接読む — バケット終端の tick では、そのバケットに属する全ての 1 分足が
  既に完成しているため先読みではない。

equity の二重の意味 (fix round 1 F1 — codex Critical の裁定): この関数が
返す ``BacktestResult.equity_curve`` は **実現損益ベース**
(``PaperBroker.equity()`` の契約どおり、含み損益を含まない)。一方、
``Scheduler._mark_to_market`` が ``account_snapshots`` に書き込む equity
(kill switch のドローダウン判定・risk gate の総リスク評価が読む値) は
**実運用と同じく含み損益込みの mark-to-market**である。両者は別物であり、
BacktestRunner はこの違いを実運用のまま再現する (これは欠陥ではなく
実運用の保護設計の忠実な再現 — コントローラ裁定 2026-08-01)。Task 8 の
成績集計は ``equity_curve`` (実現損益ベース) を使うため、含み損益込みの
評価が必要な場合は別途 mark-to-market snapshot を参照すること。
"""
from __future__ import annotations

import math
import re
import sqlite3
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from agentic_fx.backtest.replay import BarFeed, ReplayClock, quote_from_bar
from agentic_fx.backtest.timeframes import ceil_to_bucket, floor_to_bucket
from agentic_fx.backtest.dataset import (
    HistoryDataset, require_conversion_history)
from agentic_fx.activity import Category
from agentic_fx.config import Settings, day_close_on_grid
from agentic_fx.core import market_hours, sizing
from agentic_fx.core.accounting import drawdown_pct, record_snapshot
from agentic_fx.core.contracts import Bar, ConversionRate, Origin, TradeIntent
from agentic_fx.core.fill_quotes import CONFIGURED_SPREAD_ONLY
from agentic_fx.core.executor import Executor
from agentic_fx.core.notifier import Notifier
from agentic_fx.core.paper_broker import PaperBroker
from agentic_fx.core.paper_dd import (
    HEALTH_FAILED, DDPolicy, PaperDDHealth)
from agentic_fx.core.scheduler import Scheduler
from agentic_fx.core.supervisor import SubmitResult
from agentic_fx.datafeed.health import DataUnhealthy
from agentic_fx.datafeed.price_provider import (
    _SPECS, conversion_route, history_symbols)
from agentic_fx.store import missions, snapshots as snapshot_store
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.state import StateStore

# strategy plugin アダプタはこの型に合わせる (プラン 7)。引数は確定した
# 評価 timeframe バー、返り値は LLM 出力と同形の dict / None = 提案なし。
IntentSource = Callable[[Bar], dict | None]


class ReplayAccountError(RuntimeError):
    """再生中に口座記録が確定できなかった (時価評価の例外・時刻の逆行・作動の記録の失敗)。

    後の tick で回復しても成績は残さない。
    """


class UnsupportedPairError(ValueError):
    """仕様か口座通貨への換算が無く、注文を再生できない銘柄。"""


class _ReplayDDHealth(PaperDDHealth):
    """本体と同じ状態機械に、再生向けの観測 (見送りの種類) を足す。"""

    def __init__(self, lock) -> None:
        super().__init__(lock)
        self.fatal_skip: str | None = None
        self.stale_skips = 0

    def note_skipped(self, reason: str) -> None:
        super().note_skipped(reason)
        if reason == "stale":
            self.stale_skips += 1
        elif self.fatal_skip is None:
            self.fatal_skip = reason

_TF_RE = re.compile(r"^(\d+)(m|h)$")
# バケット境界の錨。実運用の datafeed.bars.BAR_ANCHOR="epoch" と揃える
# (start 相対だと start が tf 格子に乗らない再生で境界がずれる)。
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class _RecordingActivity:
    """Backtest 専用の in-memory ActivityLog 代替。

    実物と同じ ``write`` 境界だけを提供し、ファイル出力はしない。時刻は
    ``datetime.now()`` ではなく replay clock から採るため、golden を決定的に
    保てる。
    """

    def __init__(self, clock: ReplayClock) -> None:
        self._clock = clock
        self.entries: list[dict] = []

    def write(self, category, event: str, summary: str,
              ref_id: str | None = None) -> None:
        """Mirror ``ActivityLog.write`` and never interrupt replay."""
        try:
            self.entries.append({
                "ts": self._clock.now().astimezone(timezone.utc).isoformat(),
                "category": getattr(category, "value", str(category)),
                "kind": event,
                "text": summary,
                "ref_id": ref_id,
            })
        except Exception:
            # Activity is observability only; scheduler protection must proceed.
            return


@dataclass
class BacktestResult:
    orders: list[dict]
    equity_curve: list[tuple[str, float]]
    start: datetime
    end: datetime
    source: str
    fallback_spread_used: bool
    snapshots: list[dict] = field(default_factory=list)
    # DD の作動回数 (記録のみ。止めない)。replay_rules が 2 以上の結果だけが持つ。
    dd_trips: int = 0
    # 価格が古くて時価評価を見送った回数
    stale_skips: int = 0
    first_decision_at: datetime | None = None
    # intent_source を評価した回数 (確定バーがあり市場オープンの境界だけ)。
    eval_bars: int = 0
    spread_metrics: dict = field(default_factory=dict)


def parse_timeframe(tf: str) -> timedelta:
    m = _TF_RE.match(tf)
    if not m:
        raise ValueError(f"unsupported eval_timeframe: {tf!r}")
    n, unit = int(m.group(1)), m.group(2)
    if n == 0:
        # fix round 1 F7: "0m"/"0h" は正規表現には通るが tf=timedelta(0) と
        # なり、後段の `(now - _EPOCH) % tf` が ZeroDivisionError になる。
        raise ValueError(f"eval_timeframe must be > 0: {tf!r}")
    return timedelta(hours=n) if unit == "h" else timedelta(minutes=n)


def _require_base_grid(dt: datetime, label: str, width: timedelta) -> None:
    """``ReplayClock``/``BarFeed`` と同じ正時格子契約 (second==microsecond==0)
    を ``end`` にも適用する (fix round 1 F3 — codex Important)。格子外の
    ``end`` は宣言した ``[start, end)`` を最大 1 分近く超過して処理して
    しまう (``while now < end`` が格子未満の余りぶん余計に 1 回多く回る)。
    """
    if dt.tzinfo is None:
        raise ValueError(f"{label} must be timezone-aware")
    dt_utc = dt.astimezone(timezone.utc)
    if (dt_utc - _EPOCH) % width:
        raise ValueError(f"{label} must be on minute boundary / base interval grid")


def _aggregate_bucket(feed: BarFeed, symbol: str, interval: str,
                      bucket_start: datetime, tf: timedelta) -> Bar | None:
    """[bucket_start, bucket_start+tf) の 1m バーを集約する。

    レビュー裁定 codex I3: bucket は UTC 半開区間、部分欠損はある分だけで
    集約 (実運用の get_ohlcv も欠損込みで返すため忠実)、全欠損はスキップ。
    このループは全て「その時点で完成済み」の 1 分足を読むだけ (バケット
    終端の tick で呼ばれる = バケット内の全 1 分足は既に過去) なので
    ``feed.bar_at`` の直接使用は先読みにならない。
    """
    bars: list[Bar] = []
    t = bucket_start
    while t < bucket_start + tf:
        bar = feed.bar_at(t)
        if bar is not None:
            bars.append(bar)
        t += feed._width
    if not bars:
        return None
    return Bar(
        symbol=symbol, interval=interval, ts=bucket_start,
        open=bars[0].open, high=max(b.high for b in bars),
        low=min(b.low for b in bars), close=bars[-1].close,
        volume=sum(b.volume for b in bars),
        spread=None if any(b.spread is None for b in bars) else min(b.spread for b in bars))


class ReplayAbandoned(Exception):
    """呼び出し側が結果を待つのをやめたので、再生を途中で打ち切った。"""


def raise_if_abandoned(should_stop: "Callable[[], bool] | None") -> None:
    if should_stop is not None and should_stop():
        raise ReplayAbandoned("replay abandoned")


def _convertible(spec, account_ccy: str) -> bool:
    """損益 (決済通貨) と建玉の大きさ (基軸通貨) の両方を口座通貨にする経路があるか。"""
    try:
        for ccy in (spec.quote_currency, spec.base_currency):
            conversion_route(ccy, account_ccy)
    except DataUnhealthy:
        return False
    return True


def _usable_price(value: object) -> bool:
    return (isinstance(value, (int, float)) and math.isfinite(value) and value > 0)


def run_replay(settings: Settings, *, symbol: str, dataset: HistoryDataset,
               start: datetime, end: datetime,
               intent_source: IntentSource,
               eval_timeframe: str = "1h",
               history_conn: sqlite3.Connection,
               should_stop: "Callable[[], bool] | None" = None) -> BacktestResult:
    """``[start, end)`` を 1 分刻みで再生し、``BacktestResult`` を返す。

    実運用のコア (Scheduler/Executor/PaperBroker/missions/TradeIntent) を
    そのまま使い、in-memory の sqlite 接続と一時ファイルの ``StateStore``
    で駆動する — 実 DB (``data/``) には一切触れない。``history_conn`` は
    OHLCV 履歴の読み取り専用接続で、実行時状態を持つ in-memory 接続とは
    別物 (``BarFeed`` にのみ渡す)。
    """
    # 状態の dir は再生の終わり方 (正常・例外・中断) に関係なく残さない
    with tempfile.TemporaryDirectory(prefix="afx-replay-") as state_dir:
        return _replay(
            settings, state_path=Path(state_dir) / "state.json", symbol=symbol,
            dataset=dataset, start=start, end=end, intent_source=intent_source,
            eval_timeframe=eval_timeframe, history_conn=history_conn,
            should_stop=should_stop)


def _replay(settings: Settings, *, state_path: Path, symbol: str,
            dataset: HistoryDataset, start: datetime, end: datetime,
            intent_source: IntentSource, eval_timeframe: str,
            history_conn: sqlite3.Connection,
            should_stop: "Callable[[], bool] | None") -> BacktestResult:
    tf = parse_timeframe(eval_timeframe)
    if tf < dataset.width or tf % dataset.width:
        raise ValueError("eval_timeframe must be an integer multiple of base_interval")
    _require_base_grid(start, "start", dataset.width)
    _require_base_grid(end, "end", dataset.width)
    # 足の幅は設定と別に渡せるので、設定の検証だけでは足りない
    if not day_close_on_grid(settings.risk.pair_rules.get(symbol), dataset.width):
        raise ValueError(f"{symbol} の day_close_before_min が base_interval "
                         f"({dataset.base_interval}) の幅で割り切れません")
    first_decision_at = ceil_to_bucket(start, eval_timeframe) + tf
    # 換算できない組は注文のたびに拒否され、取引 0 件の成績と見分けがつかなくなる
    spec = _SPECS.get(symbol)
    if spec is None or not _convertible(spec, settings.account_currency):
        raise UnsupportedPairError(
            f"{symbol} は再生できません (銘柄の仕様が無いか、口座通貨に換算する経路がありません)")
    conversion_symbols = [
        s for s in history_symbols([symbol], settings.account_currency) if s != symbol]
    require_conversion_history(history_conn, dataset, conversion_symbols)

    conn = connect(Path(":memory:"))
    init_db(conn)
    clock = ReplayClock(first_decision_at, dataset.width)
    state = StateStore(state_path, clock=clock)
    core_lock = threading.RLock()
    health = _ReplayDDHealth(core_lock)

    # レビュー裁定 sonnet C1: PaperBroker.equity() は settings.paper.
    # starting_balance 基準のため、backtest.initial_balance と二重基準に
    # ならないよう bt_settings を作り、broker/executor/scheduler には
    # これを渡す。record_snapshot の初期投入と一致させる (kill switch が
    # 初回 tick で誤ラッチしないため)。
    initial_balance = settings.backtest.initial_balance
    bt_settings = settings.model_copy(update={
        "paper": settings.paper.model_copy(
            update={"starting_balance": initial_balance})})
    record_snapshot(conn, now=start, balance=initial_balance,
                    equity=initial_balance)

    preload_start = floor_to_bucket(start, eval_timeframe) - tf * 200
    raise_if_abandoned(should_stop)
    feed = BarFeed(history_conn, symbol, dataset=dataset, start=preload_start, end=end)
    raise_if_abandoned(should_stop)
    rate_feeds = {symbol: feed}
    for name in conversion_symbols:
        rate_feeds[name] = BarFeed(
            history_conn, name, dataset=dataset, start=preload_start, end=end)
        raise_if_abandoned(should_stop)
    current_ts = start
    rule = bt_settings.risk.pair_rules.get(symbol)
    spread_metrics = {
        "spread_fallback_bars": 0, "spread_configured_bars": 0,
        "spread_observed_bars": 0, "spread_fallback_runs": 0,
        "spread_fallback_first_at": None, "spread_fallback_last_at": None,
        "spread_configured_pips": None if rule is None else rule.assumed_spread_pips,
    }
    previous_fallback = None
    for bar in feed._ordered:
        if not start <= bar.ts < end:
            continue
        _, selected = sizing.bar_spread(bar, rule, spec)
        if bar.spread is None:
            spread_metrics["spread_fallback_bars"] += 1
            if previous_fallback is None or not market_hours.continues_run(
                    previous_fallback, bar.ts, dataset.width):
                spread_metrics["spread_fallback_runs"] += 1
            spread_metrics["spread_fallback_first_at"] = (
                spread_metrics["spread_fallback_first_at"] or bar.ts.isoformat())
            spread_metrics["spread_fallback_last_at"] = bar.ts.isoformat()
            previous_fallback = bar.ts
        else:
            key = ("spread_observed_bars" if selected == sizing.SPREAD_MEASURED
                   else "spread_configured_bars")
            spread_metrics[key] += 1
            previous_fallback = None

    def bars_fn(pair: str) -> Bar | None:
        if pair != symbol:
            return None
        return feed.latest_completed(current_ts)

    def bars_from(pair: str, start: datetime, now: datetime, limit: int) -> list[Bar]:
        return feed.completed_from(start, now, limit) if pair == symbol else []

    def quote_fn(pair: str):
        # bar が None なら例外を投げてよい (executor 側の既存例外処理に
        # 任せる — 無 quote で発注が通る方が危険。レビュー裁定 上書き A)。
        bar = feed.latest_completed(current_ts)
        if bar is None:
            raise ValueError(
                f"no completed {dataset.base_interval} bar for {pair} at "
                f"{current_ts.isoformat()} (no-lookahead quote source)")
        spread, _ = sizing.bar_spread(bar, rule, spec)
        return quote_from_bar(bar, spread, source=dataset.source)

    def spec_fn(pair: str):
        return _SPECS[pair]  # 表に無い pair は KeyError で fail closed

    def rate_fn(ccy: str, account_ccy: str, now: datetime, *,
                deadline_check: Callable[[str], None] | None = None
                ) -> ConversionRate:
        # `Executor` の `RateFn` 契約 (keyword-only `deadline_check` を受理
        # 必須) に適合させる。backtest は `handle_intent` 直呼びで gather を
        # 通らないため実際には常に `None` で、挙動は従前と完全に同一 —
        # 受けるだけで使わない (束B レビュー: 契約の宣言/実態一致)。
        if ccy == account_ccy:
            return ConversionRate(1.0, ccy, account_ccy, (now,))
        rate = 1.0
        leg_ts: list[datetime] = []
        # 本番と同じ経路を、判断の時刻に終わっている直前の 1 本で引く。古い足へは
        # さかのぼらない。率の時刻は足の終わり。
        for name, invert in conversion_route(ccy, account_ccy):
            source_feed = rate_feeds.get(name)
            bar = None if source_feed is None else source_feed.latest_completed(current_ts)
            if bar is None:
                raise DataUnhealthy(
                    f"no completed {dataset.base_interval} bar of {name} for rate "
                    f"conversion at {current_ts.isoformat()}")
            if not _usable_price(bar.close):
                raise DataUnhealthy(f"invalid price for {name}: {bar.close}")
            rate *= 1.0 / bar.close if invert else bar.close
            leg_ts.append(bar.ts + dataset.width)
        if not _usable_price(rate):
            raise DataUnhealthy(f"invalid conversion rate {ccy}->{account_ccy}: {rate}")
        return ConversionRate(rate, ccy, account_ccy, tuple(leg_ts))

    broker = PaperBroker(conn, bt_settings, clock)
    activity = _RecordingActivity(clock)
    executor = Executor(
        conn=conn, broker=broker, settings=bt_settings, state_store=state,
        activity=activity, notifier=Notifier(False, None), clock=clock,
        dd_policy=DDPolicy.RECORD_ONLY, paper_dd_health=health,
        quote_fn=quote_fn, spec_fn=spec_fn, rate_fn=rate_fn)
    scheduler = Scheduler(
        conn=conn, executor=executor, settings=bt_settings, state_store=state,
        activity=activity, dd_policy=DDPolicy.RECORD_ONLY,
        paper_dd_health=health, bars_fn=bars_fn,
        # 指値の約定前は足の spread を渡し、気配を取らない。
        fill_quotes=CONFIGURED_SPREAD_ONLY,
        # バックテストは判断 mission を起こさない (in-memory DB の ohlcv_cache
        # は空で cron は due にならない)。呼ばれても受理しない。
        on_trade_mission=lambda reason, **_: SubmitResult.rejected(
            "shutdown", checked_at=0.0),
        on_news_cycle=None, on_econ_cycle=None,
        bar_freshness=dataset.width + timedelta(minutes=1),
        bars_from_fn=bars_from, bar_width=dataset.width, live_quote_close=False,
        bar_source=dataset.source)

    equity_curve: list[tuple[str, float]] = [
        (start.isoformat(), initial_balance)]
    pending_proposal: dict | None = None
    eval_bars = 0
    now = first_decision_at
    while now < end:
        raise_if_abandoned(should_stop)
        current_ts = now
        with core_lock:
            scheduler.tick(now)        # 市場クローズ判定は tick 内部 — 無条件に毎分呼ぶ
            # 3 種の失敗は後の tick の回復で隠さず、その場で再生の失敗にする
            if health.fatal_skip is not None or health.snapshot()["state"] == HEALTH_FAILED:
                raise ReplayAccountError(
                    "replay account record failed at "
                    f"{now.isoformat()}: "
                    f"{health.fatal_skip or health.snapshot()['last_reason']}")
        assert conn.in_transaction is False
        if pending_proposal is not None:
            # fix round 1 F2 (codex Important + sonnet Important): 評価時は
            # 市場オープンでも、1 tick 遅れの執行時にクローズしている場合が
            # ある (例: 金曜クローズ直前バケットの提案)。執行直前に再確認し、
            # クローズ中なら発注せず破棄する (週明けの執行は stale で不可)。
            if (market_hours.is_market_open(now)
                    and feed.latest_completed(now) is not None):
                mid = missions.start(conn, "trade", "backtest",
                                     "intent-source", now)
                missions.finish(conn, mid, "completed", pending_proposal, [],
                                now)
                intent = TradeIntent.from_llm_dict(pending_proposal,
                                                   origin=Origin.SCHEDULER)
                with core_lock:
                    executor.handle_intent(intent, mid)
            elif market_hours.is_market_open(now):
                activity.write(
                    Category.TRADE, "proposal_dropped_no_bar",
                    f"proposal dropped: no completed bar at {now.isoformat()}")
            pending_proposal = None
        # バケット境界の錨は UTC epoch (実運用の datafeed.bars.resample /
        # BAR_ANCHOR="epoch" と同じ規律) — `start` 相対にすると、start が
        # tf の格子に乗っていない再生 (例: start=12:30, tf="1h") で
        # [12:30,13:30) のような実運用に存在しない境界のバケットを作って
        # しまう。epoch 錨なら常に実運用と同じ [12:00,13:00) 等の境界になる。
        if (now - _EPOCH) % tf == timedelta(0):
            bucket_start = now - tf
            closed_bar = _aggregate_bucket(feed, symbol, eval_timeframe,
                                           bucket_start, tf)
            if closed_bar is not None and market_hours.is_market_open(now):
                eval_bars += 1
                pending_proposal = intent_source(closed_bar)
        # fix round 1 F7 (sonnet M1): 先頭の seed 点 (start, initial_balance)
        # と初回ループの tail 追記が同一 ts になり二重記録されるため、その
        # 場合だけ tail 追記をスキップする (seed 点はそのまま維持)。
        # 段階 3 是正: 先頭足規則 (A2) 導入後は first_decision_at != start
        # が通常になった。旧比較 (`now != first_decision_at`) のままだと
        # ループの最初の tick (now == first_decision_at) の equity 点が
        # 常に (start と重複していないのに) 誤って欠落する — 比較対象を
        # 重複が実際に起き得る `start` に修正する (収束テストで発見)。
        if now != start:
            equity_curve.append((now.isoformat(), broker.equity()[1]))
        now = clock.advance()

    order_rows = [dict(r) for r in
                 conn.execute("SELECT * FROM orders ORDER BY id").fetchall()]
    snapshots = [dict(r) for r in conn.execute(
        "SELECT * FROM account_snapshots ORDER BY ts, id").fetchall()]

    dd_trips = conn.execute("SELECT COUNT(*) FROM paper_dd_trips").fetchone()[0]
    return BacktestResult(
        orders=order_rows, equity_curve=equity_curve, start=start, end=end,
        source=dataset.source, fallback_spread_used=spread_metrics["spread_fallback_bars"] > 0,
        spread_metrics=spread_metrics,
        snapshots=snapshots, dd_trips=dd_trips,
        stale_skips=health.stale_skips,
        first_decision_at=first_decision_at, eval_bars=eval_bars)
