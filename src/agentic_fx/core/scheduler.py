"""Scheduler — クロック駆動 tick。mark-to-market・reconcile・予約維持・約定・毎時 Mission。"""
from __future__ import annotations

import collections
import json
import logging
import re
import sqlite3
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from types import MappingProxyType
from typing import Callable, Collection, Mapping, Sequence
from zoneinfo import ZoneInfo

from agentic_fx.core.failure_backoff import FailureBackoff
from agentic_fx.activity import ActivityLog, Category
from agentic_fx._safe_error import safe_error_text, safe_text
from agentic_fx.config import Settings, day_close_before
from agentic_fx.core import (
    accounting, band_notice, market_hours, risk_gate, sizing, time_cutover, transitions)
from agentic_fx.core import display_time
from agentic_fx.core.display_time import bar_label
from agentic_fx.core.app_state_health import AppStateHealth
from agentic_fx.core.background_fetch import FetchCycle, FetchOutcome
from agentic_fx.core.contracts import (
    Bar, ConversionRate, Direction, Horizon, OrderStatus as S, Quote)
from agentic_fx.datafeed.health import validate_quote, validate_rate_snapshot
from agentic_fx.core.late_bars import KIND_LIMIT
from agentic_fx.core.executor import (
    Executor, has_unresolved_unknown, open_risk_and_notional, order_risk,
    protection_spread)
from agentic_fx.core.fill_quotes import ConfiguredSpreadOnly, PrefetchedQuotes
from agentic_fx.core.econ_window import WindowSettings
from agentic_fx.core.order_protection import (
    BASIS_BAR, BASIS_DEADLINE, BASIS_QUOTE, REASON_DAY, Close, Expire, Fill)
from agentic_fx.core.paper_broker import PaperBroker
from agentic_fx.core.paper_dd import DDPolicy, PaperDDHealth, PaperDDRecordError
from agentic_fx.core.paper_fills import price_offsets
from agentic_fx.core.protection_reader import BarsFrom, Look, ProtectionReader
from agentic_fx.core.supervisor import SubmitResult
from agentic_fx.core.writer_admission import WriterAdmission
from agentic_fx.store import (
    alert_state, cron_cursor, econ_events, fetch_attempts, ohlcv, order_protection,
    order_uncertainties, order_sources, orders, outage_facts)
from agentic_fx.store.db import cumulative_cut_warning, read_cut_totals, rollback_or_block
from agentic_fx.store.state import StateStore

_log = logging.getLogger("agentic_fx.scheduler")


def _always_ready() -> str:
    return "ready"


# 途中の状態と、照合へ回す先。発注と取消は core_lock の中で終わるので、tick が見るこれらは
# 落ちたか書込みに失敗した注文
_STRANDED = {S.SUBMITTING: S.SUBMIT_UNKNOWN, S.SUBMITTED: S.SUBMIT_UNKNOWN,
             S.CANCELLING: S.CANCEL_UNKNOWN}
_NEWS_INTERVAL = timedelta(minutes=30)
_FETCH_KEYS = {"news": fetch_attempts.NEWS_KEY, "econ": fetch_attempts.ECON_KEY}
_BAR_FRESHNESS = timedelta(minutes=5)
_ONE_MINUTE = timedelta(minutes=1)
# 期限の足を待つ長さ。取得の周期 1 分 + 足幅 1 分 + 確定の猶予 30 秒に余裕を足した値
_DEADLINE_WAIT = timedelta(minutes=3)
# 足が終わってからこれ以上たった決済は、遅れとして記録する
_LATE_CLOSE = timedelta(minutes=2)
# service の scheduler thread が次の tick を始めるまでの最短間隔。待機上限の式の T。
TICK_INTERVAL_SEC = 60


@dataclass(frozen=True)
class _ReservationTotals:
    """予約の見直しで測った合計・換算レート・取得した時刻。同じ tick の約定の検査が使う。"""
    total_risk: float
    rates: Mapping[str, ConversionRate]
    captured_at: datetime
    captured_mono: float


class SchedulerProgress:
    """scheduler thread が最後に処理を進めた時刻 (単調時計)。

    市場の値ではなく処理の進みを数えるので、閉場中も止まらない。同じ処理は別の
    thread でも走る (日次 report など) ので、`bind` した thread の記録だけを受ける。
    """

    def __init__(self, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._monotonic = monotonic
        self._owner: int | None = None
        self._at: float | None = None

    def bind(self) -> None:
        self._owner = threading.get_ident()
        self._at = self._monotonic()

    def mark(self) -> None:
        if threading.get_ident() == self._owner:
            self._at = self._monotonic()

    def idle_sec(self) -> float | None:
        """最後の記録からの秒数。`bind` の前は None。"""
        at = self._at
        return None if at is None else self._monotonic() - at


class _FlagHold:
    """書込み要求フラグを途中で下ろせるようにする覆い。`down` は何度呼んでもよい。"""

    def __init__(self, scope) -> None:
        self._scope = scope
        self._up = False

    def up(self) -> None:
        self._scope.__enter__()
        self._up = True

    def down(self) -> None:
        if self._up:
            self._up = False
            self._scope.__exit__(None, None, None)


#: 日次 report の callback を同一取引日に試す上限 (失敗の再試行を含む)
_REPORT_MAX_ATTEMPTS = 3


class Scheduler:
    """クロック駆動 tick。

    クロック契約 (レビュー修正 8): ``tick(now)`` に渡す ``now`` は
    ``Executor.clock.now()`` と **同一の Clock** から供給すること。両者が
    ズレると (例: tick 側だけ実時計、Executor 側だけ別の固定時計)、
    ``expires_at`` 等 Executor 側で計算した時刻と tick の判定基準が食い違い、
    期限切れ判定やクローズ移行判定が意図せずズレる。テストの `Env` フィクス
    チャは両者に同じ基準時刻を渡すことでこれを担保している。
    """

    def __init__(self, *, conn: sqlite3.Connection, executor: Executor,
                 settings: Settings, state_store: StateStore,
                 activity: ActivityLog, dd_policy: DDPolicy,
                 bars_fn: Callable[[str], Bar | None],
                 on_trade_mission: Callable[..., SubmitResult],
                 on_news_cycle: FetchCycle | None,
                 on_econ_cycle: FetchCycle | None,
                 fill_quotes: PrefetchedQuotes | ConfiguredSpreadOnly,
                 on_econ_result: Callable[[FetchOutcome], object] | None = None,
                 monotonic: Callable[[], float] = time.monotonic,
                 on_signal_maintenance: Callable[[datetime], None] | None = None,
                 on_cache_maintenance: Callable[[datetime], None] | None = None,
                 on_improve_tick: Callable[[datetime], None] | None = None,
                 on_calendar_observe: Callable[[datetime], None] | None = None,
                 on_clock_observe: Callable[[datetime], None] | None = None,
                 signal_due_fn: Callable[[datetime], bool] | None = None,
                 stop_event: threading.Event | None = None,
                 bar_freshness: timedelta = _BAR_FRESHNESS,
                 bars_from_fn: BarsFrom | None = None,
                 late_bars_fn: Callable[[], Sequence[Bar]] | None = None,
                 bar_width: timedelta = _ONE_MINUTE,
                 live_quote_close: bool = True,
                 bar_source: str | None = None,
                 state_fn: Callable[[], str] = _always_ready,
                 econ_window: WindowSettings | None = None,
                 pair_currencies: Mapping[str, tuple[str, str]] | None = None,
                 progress: SchedulerProgress | None = None,
                 writer_admission: WriterAdmission | None = None,
                 paper_dd_health: PaperDDHealth | None = None,
                 app_state_health: AppStateHealth | None = None,
                 strategy_standing: Callable[[str], str] | None = None,
                 indicator_deps: Callable[[str, str], frozenset[str] | None] | None = None,
                 close_only_pairs: Collection[str] = (),
                 ) -> None:
        self.conn = conn
        self.bar_source = settings.datafeed.primary if bar_source is None else bar_source
        self.close_only_pairs = frozenset(close_only_pairs)
        if not isinstance(dd_policy, DDPolicy):
            raise TypeError(f"dd_policy must be DDPolicy, got {dd_policy!r}")
        if dd_policy is not executor.dd_policy:
            raise ValueError(
                "Scheduler と Executor の dd_policy が一致しない: "
                f"{dd_policy!r} != {executor.dd_policy!r}")
        self.dd_policy = dd_policy
        if paper_dd_health is not executor.paper_dd_health:
            raise ValueError(
                "Scheduler と Executor の paper_dd_health は同一インスタンス")
        self.paper_dd_health = paper_dd_health
        # 処理の 1 段が終わるたびに呼ぶ。停滞の見張りが読む。
        self._progress = (lambda: None) if progress is None else progress.mark
        # 渡されたときだけ、tick ごとに状態ファイルを読めているか観測する。
        # 渡さない構成 (replay・既存 test) は state を読まない。
        self.app_state_health = app_state_health
        self._dirty_txn = False
        self._trip_skipped = False
        # 指値の約定前の検査の spread の元。渡し忘れや None は構築で落とす
        if not isinstance(fill_quotes, (PrefetchedQuotes, ConfiguredSpreadOnly)):
            raise TypeError(f"invalid fill_quotes: {fill_quotes!r}")
        self.fill_quotes = fill_quotes
        self._reservation: _ReservationTotals | None = None
        self._fill_spread_notes: dict[int, str] = {}
        # 約定直前の再検査に通った換算率 (注文ごと)。約定の記録に使う
        self._fill_rates: dict[int, float] = {}
        self._fill_guard_unavailable = False
        self._drawdown_fill_hold = False
        self.executor = executor
        self.settings = settings
        self.state = state_store
        self.activity = activity
        self.bars_fn = bars_fn
        self.on_trade_mission = on_trade_mission
        # on_news_cycle・on_econ_cycle は必須の引数。配線し忘れると予定表が空のまま気づけない
        self.on_news_cycle = on_news_cycle
        self.on_econ_cycle = on_econ_cycle
        self.on_econ_result = on_econ_result
        self._monotonic = monotonic
        self._econ_wait_started: float | None = None
        self._econ_observed_at: datetime | None = None
        self._econ_clock_reversed = False
        self._news_started: float | None = None
        self._news_overdue_recorded = False
        # プラン 7 Task 8: signal 起動を追加する新設フック。既定 None =
        # 機能無効 (既存テスト互換) — on_signal_maintenance が None なら
        # 保守処理 (producer/reclaim) を一切呼ばず、signal_due_fn が None
        # なら `_trade_mission_due` は cron のみを見る (signal 判定を
        # スキップ)。
        self.on_signal_maintenance = on_signal_maintenance
        # プラン 9 Task 16: ohlcv_cache の保持ポリシー (prune) 用フック。
        # 既定 None = 機能無効 (既存テスト互換)。signal maintenance とは
        # 責務が異なるため専用フックにする (責務混在を避ける)。
        self.on_cache_maintenance = on_cache_maintenance
        # プラン 10 Task 9: improve loop の tick 発火フック。既定 None =
        # 機能無効 (Task 9 単独では未配線が正しい状態、Task 12 で活性化
        # 配線)。ImproveSupervisor.tick は sqlite write + thread spawn を
        # 行うため core_lock 保持下では実行できない。`tick()` は
        # core_lock 下では「発火すべきか」の判定のみを行い、実際の呼び出しは
        # 遅延 callable として戻り値のリストに積む — 呼び出し元
        # (`service._scheduler_tick_once`) が `with app.core_lock:` を
        # 抜けた後にそれらを実行する (検収 B2、2026-08-22)。
        self.on_improve_tick = on_improve_tick
        self.signal_due_fn = signal_due_fn
        # calendar の鮮度を毎 tick 観測するフック (refresh の周期とは独立)。
        self.on_calendar_observe = on_calendar_observe
        self.on_clock_observe = on_clock_observe
        self._stop_event = stop_event
        self.bar_freshness = bar_freshness
        # 期限の足が届かないとき、実際の気配で決済するか (気配の無い再生では False)
        self.live_quote_close = live_quote_close
        # 範囲で足を読めない構成 (最新の 1 本だけを返す provider) では、取り逃しは戻らない
        self._late_bars_fn = late_bars_fn
        self._late_snapshot: dict[str, list[Bar]] | None = None
        self._late_read_error: Exception | None = None
        self._in_tick = False
        self._late_errors: dict[str, tuple[type, str]] = {}
        self._late_held_back: set[str] = set()
        self._bars_unapplied = False    # この tick の保護で、判定していない足が残った
        self.protection = ProtectionReader(
            conn=conn, bars_from_fn=bars_from_fn or self._latest_bar_only,
            offsets_fn=self._offsets_for, width=bar_width,
            before_fn=lambda pair: day_close_before(settings.risk.pair_rules.get(pair)),
            deadline_fn=self._day_close_deadline,
            late_fn=self._late_for if late_bars_fn is not None else None)
        executor.protection = self.protection
        # 指値の約定を許し始めた tick。これ以後に始まる足だけが約定できる
        self._fills_open_since: datetime | None = None
        # 指値が約定した (tick, 足の終わり)。口座の記録がそれを含むまで、残りの指値は約定させない
        self._unsettled_fill: tuple[datetime, datetime] | None = None
        self._daily_held = False
        self.limit_fill_hold_reason: str | None = None    # 表示用。判定できない tick では消す
        self._fill_skip_notices: set[tuple[int, str]] = set()
        self._rate_held_pairs: set[str] = set()     # 換算できず約定を止めている pair
        # 戦略名 -> 配備の状態。None なら指値の出所を見ない
        self.strategy_standing = strategy_standing
        self.indicator_deps = indicator_deps
        # 内容が同じなら依存も同じなので、読めた結果だけを覚える
        self._indicator_deps_read: dict[tuple[str, str], frozenset[str]] = {}
        # この tick で約定させてよいと確かめた指値。None なら絞らない
        self._source_cleared: set[int] | None = None
        self._snapshot_at: datetime | None = None
        #: 直近の tick が時価評価を記録したか
        self.snapshot_in_tick = False
        self._day_close_window: tuple[datetime, bool, object] | None = None
        self._day_close_deferred: set[tuple[int, datetime]] = set()
        # `app.outage` (OutageStateMachine) の観測結果を Scheduler へ
        # 注入する。Scheduler 自身は outage を知らない (signal_due_fn と
        # 同じ流儀の注入点) — 既定は常に "ready" (既存呼び出し元・テストは
        # 無改変で動く)。"ready" 以外の間、新規判断 mission (cron/signal)・
        # signal maintenance・新規ペーパー約定を止める。
        self._failure_reports = FailureBackoff()
        self._clock_went_back = False
        self.state_fn = state_fn
        # core_lock の外 (signal maintenance) で読むための口。service が、scheduler の
        # 接続に触れない読み方へ差し替える。
        self.unlocked_state_fn = state_fn
        # 指標回避帯の設定と pair ごとの対象通貨。どちらかが None なら limit の
        # 約定抑止は無効 (既存呼び出し元・テストは無改変で動く)。
        self.econ_window = econ_window
        self.pair_currencies = pair_currencies
        # scheduler の DB 書込み要求フラグ。tick の間、立て続ける。
        self.writer_admission = writer_admission
        self._daily_report: Callable[[datetime], None] | None = None
        # 週次の確定の起動。毎 tick 呼ぶだけで、重い処理は呼ばれた側の専用 thread が行う
        self._weekly_review: Callable[[datetime], None] | None = None
        # 取り込み済みの足の履歴への写しの起動。同じく呼ぶだけで、仕事は呼ばれた側の thread が行う
        self._history_promote: Callable[[datetime], None] | None = None
        # 参照銘柄の履歴の取得の起動。同じく呼ぶだけで、仕事は呼ばれた側の thread が行う
        self._history_reference: Callable[[datetime], None] | None = None
        # 見取り図の価格の取得の起動。同じく呼ぶだけ
        self._market_map: Callable[[datetime], None] | None = None
        # 日次 report は scheduler thread で同期実行せず、専用の 1 本の thread に渡す
        self._report_queue: collections.deque = collections.deque()
        self._report_lock = threading.Lock()
        self._report_thread: threading.Thread | None = None
        # 日次 report: queue に渡した取引日 (プロセス内で最大 1 回) と、実行が終わって
        # alert_state への記録を待つ取引日 (次の tick が書く)
        self._report_enqueued: set[str] = set()
        self._report_done: list[str] = []
        self._report_attempts: dict[str, int] = {}
        # 帯判定の例外を (order, 運用日) ごとに 1 回だけ技術ログへ出す記録
        self._band_error_logged: set[tuple[int, str]] = set()
        # 抑止中の limit 件数 (status 用の不変 snapshot。tick ごとに差し替える)
        self.suppressed_limit_count = 0
        self._cron_watermarks: dict[tuple[str, str], datetime] = {}
        self._pending_cron_watermarks: dict[tuple[str, str], datetime] = {}
        self._cron_hold: set[tuple[str, str]] = set()
        # その tick に「前進した」(W > L) pair だけの確定足。見送り・合流の
        # 記録と (受理時の) provenance に使う。
        self._due_cron_watermarks: dict[tuple[str, str], datetime] = {}
        # cron_mission_deferred を書いた (pair, interval, bar_time)。
        # 同じ watermark の見送りは 1 回だけ書く。受理で空に戻す。
        self._cron_deferred_logged: set[tuple[str, str, datetime]] = set()
        self._last_news: datetime | None = None
        self._last_econ: datetime | None = None
        self._econ_interval = fetch_attempts.ECON_RETRY_INTERVAL
        # 永続した前回の試行時刻で _last_* を初期化したか (プロセスで 1 回だけ)
        self._fetch_anchors_loaded = False
        self._closed_bar_unavailable_pairs: set[str] = set()
        self._day_close_window_logged: set[date] = set()
        # 永続化に失敗した (pair, interval)。同一プロセスが生きている間は
        # tick の finally で再試行する (at-least-once)。
        self._dirty_cron_cursor: set[tuple[str, str]] = set()
        # tick ごとに tick() の冒頭で空集合にリセットし、(pair, interval)
        # ごとに記録した時点でその key を追加する (tick ローカルの集合)。
        # `now` の値同士を比べると、同一 `now` で tick が 2 回呼ばれた場合に
        # 2 回目が無音になる。単一の bool にすると、同じ tick 内で複数
        # pair が失敗したとき 2 件目以降が無音になる。
        self._cron_cursor_failure_logged_this_tick: set[tuple[str, str]] = set()
        self._restore_cron_cursor()

    def _writer_scope(self):
        if self.writer_admission is None:
            return nullcontext()
        return self.writer_admission.scheduler_write()

    def tick(self, now: datetime) -> list[Callable[[], None]]:
        """1 tick 分の決定論的処理。scheduler の DB 書込み要求フラグは、tick が DB に
        書く範囲 (決定論ブロック、日次 report の記録、cron cursor の再試行、mission の
        起動) だけ立てる。cache prune はその外で走る (遅延 callable の書込みは、
        呼び出し元の service がそれぞれ覆う)。

        news / econ の取得はこの中では走らない。予定の時刻に裏の取得を起こし、終わって
        いれば結果を受け取るだけで、通信を待たない (経済指標の保存は受け取った tick が行う)。

        **戻り値 (検収 B2, 2026-08-22)**: `tick()` は core_lock 保持下で
        呼ばれる (`service._scheduler_tick_once`)。`on_improve_tick` は
        sqlite write + thread spawn を伴うため core_lock 下では実行できない
        — `tick()` はその発火判定のみを行い、実際の呼び出しは遅延
        callable として戻り値のリストに積んで返す。呼び出し元が
        core_lock を抜けた後にそれらを順に実行する。`on_improve_tick` が
        None のとき、リストは常に空。

        **呼び出し契約 (codex C-M5)**: `tick()` は **単一スレッド・単一
        タイマーからの逐次呼び出し**を前提とする。再入ガード (ロック) は
        **持たない** — 同時に 2 本走らせると、足の水位の
        read-modify-write や「取消 → 約定スキップ」の 2 段構えが
        インターリーブし、同じバーの二重約定や取消と約定の競合を生む。
        直列化はプロセス側の責務で、service 配線が `core_lock` の下に
        置く (プラン 5)。ここでロックを持たないのは、tick と裁量操作
        (Mission 由来の発注/クローズ) を **同じ**ロックで直列化する必要が
        あり、scheduler 内部の自前ロックではその範囲を張れないため。

        **tick 再編 (プラン 8, 設計書 §3.2 codex C2-1/C3-1)**: 決定論
        ブロック (時計の逆行の検査 → 結果不明の照合 → `_protect_held` →
        mark-to-market → fills_allowed 判定 → account/予約再検証 →
        `_process_pending`) はこの順序のまま先頭で実行する。データ hooks (news/econ/signal
        maintenance) は `_run_hooks` に切り出し、**try/finally で構造的に
        全ての return パスおよび未捕捉例外経路でも必ず呼ぶ** — 市場閉鎖中も
        hooks が走ることを維持する (cross-plan 修正① の意図の保存。単純に
        「決定論ブロックの後ろ」だけに置くと、決定論ブロックが `open_now`
        判定の内側にしか無いため市場閉鎖中に hooks が一切走らなくなる)。
        例外経路の保護により、未捕捉例外で tick が抜ける場合でも hooks は
        確実に実行される (プラン 8 レビュー修正 F1)。
        """
        self._in_tick = True
        self._late_snapshot = None
        self._late_read_error = None
        try:
            return self._tick_body(now)
        finally:
            self._in_tick = False
            self._late_snapshot = None
            self._late_read_error = None

    def _tick_body(self, now: datetime) -> list[Callable[[], None]]:
        pending: list[Callable[[], None]] = []
        self.snapshot_in_tick = False
        # 約定を許すと確かめ終えるまでは、許していない扱いにする。未確定の transaction・閉場・
        # 時計の逆行・途中の失敗で tick を抜けたときも、次に許した時刻から数え直すため。
        fills_open_since, self._fills_open_since = self._fills_open_since, None
        self._reservation = None
        self._fill_spread_notes = {}
        self._fill_rates = {}
        self._source_cleared = None
        # 状態ファイルの観測は何より先に 1 回 (開場・閉場とも)。lock は待たず、
        # 例外も出さないので、これより後の保護の処理を止めない。
        if self.app_state_health is not None:
            self.app_state_health.observe()
        # 未確定の transaction が残る接続は、何を使うより先に片付ける。片付かない
        # 間はこの tick で接続を使う処理 (hooks・cursor・約定・exits・mission) を
        # 一切走らせない。
        if not self.settle_residual(now):
            return pending
        self._cron_cursor_failure_logged_this_tick.clear()
        # 書込み要求フラグは DB に書く範囲だけ立てる。決定論ブロックの間は立て、
        # cache prune の間は下ろす。
        hold = _FlagHold(self._writer_scope())
        hold.up()
        try:
            open_now = market_hours.is_market_open(now)
            in_order = self._clock_in_order(now)
            if not open_now:
                self.limit_fill_hold_reason = None
                # 到着済みの足による既存建玉の保護は、閉場中も、時計が戻っている間も行う
                self._protect_held(now)
                if not self.settle_residual(now):
                    return pending
                self.cancel_close_only_limits()
                if not self.settle_residual(now):
                    return pending
                self._cancel_stopped_limits()
                if not self.settle_residual(now):
                    return pending
                # state_fn() が "ready" のときだけ cursor を最新確定足まで
                # 進める。degraded 中に閉場を迎えた場合、gate でまだ未
                # submit の判断足まで cursor を進めてしまうと、resume 後
                # 最初の開場 tick で cron mission が (その足はもう
                # 「baseline 済み」扱いになり) 発火しなくなる。degraded 中は
                # cursor を保持し、resume 後の最初の開場 tick で最新確定足
                # の mission を 1 回発火させる (coalesce)。
                if self.state_fn() == "ready":
                    self._baseline_cron_watermarks(now)
                return pending
            self._observe_closed_bar_availability(now)

            # 時計が最新の snapshot より前へ戻っている間は、今の時計で終わったと分かる足による
            # 建玉の保護だけを行い、残りは見送る。
            if not in_order:
                self._protect_held(now)
                self.settle_residual(now)
                return pending
            self._recover_stranded(now)
            if not self.settle_residual(now):
                return pending
            self._resolve_unknowns(now)
            if not self.settle_residual(now):
                return pending
            # 既存建玉の保護を時価評価より先に行う。過去の足で決済されるはずの建玉を
            # 最新の価格で評価し、DD の作動を記録しないため。
            caught_up = self._protect_held(now)
            self._bars_unapplied = not caught_up
            if not self.settle_residual(now):
                return pending
            # 時価評価で tick を抜ける場合と、予約の見直し・約定より前に行う
            self.cancel_close_only_limits()
            if not self.settle_residual(now):
                return pending
            self._cancel_stopped_limits()
            if not self.settle_residual(now):
                return pending
            if caught_up:
                if not self._mark_to_market(now):
                    return pending
                if self._snapshot_at == now:
                    self.executor.protection_behind = False
            else:
                self._note_protection_behind()
            # kill switch ラッチ・state 読取障害は約定だけを止める。以降の
            # 判定は AND で重ね、ここで落とした False を True に戻さない。
            fills_allowed = self._fills_allowed_by_state(now)
            if self.executor.account_hold_reason() is not None:
                fills_allowed = False
            # codex 1: account snapshot が陳腐化/欠損 (current_account が None) の
            # 場合、総リスク・レバレッジを再検証できない。_maintain_reservations
            # が何もせず戻るだけでは、同じ tick で _process_fills が新たな建玉を
            # 生んでしまう (fail-open)。account が不明なら全 pending_fill を
            # 取消し、この tick の fills 処理はスキップする。
            # codex C-I1: equity<=0 (債務超過) は account 欠損と **同等以上** に
            # 扱う。以前は _maintain_reservations が equity<=0 で早期 return し
            # 「新規発注側の gate (fail closed) に委ねる」としていたが、gate は
            # **新規発注時にしか走らない** — 予約済み指値が約定する経路
            # (_process_pending) では再実行されないので、到達バーが来れば
            # 債務超過のまま OPEN が生まれてしまう (fail-open)。account 欠損と
            # 同じ経路で全 pending_fill を取消し、この tick の約定処理も飛ばす。
            account_error = False
            try:
                account = accounting.current_account(self.conn, now)
            except Exception as e:  # noqa: BLE001 — 約定だけを止め、保護と期限の処理は続ける
                _log.warning("account snapshot unreadable: %s", safe_error_text(e))
                account, account_error = None, True
            if account is None or account[0] <= 0:
                self.limit_fill_hold_reason = None
            elif self._daily_fill_hold(now, account[0]):
                fills_allowed = False
            if (self._unsettled_fill is not None and self._snapshot_at is not None
                    and self._snapshot_at > self._unsettled_fill[0]):
                if fills_open_since is not None:
                    # 読取に失敗して残った注文も、約定した足以前では約定させない
                    fills_open_since = max(fills_open_since, self._unsettled_fill[1])
                self._unsettled_fill = None
            fills_allowed = (fills_allowed and account is not None
                             and account[0] > 0)
            if (self.dd_policy is DDPolicy.LATCH and account is not None
                    and account[0] > 0):
                reached = accounting.drawdown_kill_reached(
                    account[0], account[1], self.settings.risk.drawdown_kill_pct)
                if reached:
                    # 予約約定では gate を再実行しないため、現在 DD が閾値以上の
                    # 間は約定だけを止める (取消もラッチ書込みもしない)。
                    fills_allowed = False
                self._note_drawdown_fill_hold(reached, account[0], account[1])
            if account is None and (not caught_up or account_error):
                # 建玉の保護が追いつくのを待つ間は時価評価を記録しない。約定は上で
                # 止めてあるので、予約は取り消さずに残す。
                pass
            elif account is None:
                self._cancel_all_pending(
                    now, reason="account_unknown",
                    event="account_unknown_cancel_pending",
                    why="口座 snapshot が陳腐化/欠損 — 総リスク再検証不能")
            elif account[0] <= 0:
                self._cancel_all_pending(
                    now, reason="equity_nonpositive",
                    event="equity_nonpositive_cancel_pending",
                    why="equity<=0 (債務超過) — 予約を維持できない")
            else:
                # 新規 Important (fix round 2): _maintain_reservations が
                # リスク超過の予約取消に失敗して中断 (C1 の except -> return)
                # した場合でも、ここで fills_allowed を False に落とさないと、
                # その予約が同一 tick の _process_pending で (取消対象と
                # 判定されたにも関わらず) 到達バーで約定してしまう fail-open
                # 窓が開く (gate は予約約定経路では再実行されないため —
                # レビュアー実測)。account 不明 / equity<=0 と同じ 2 層構えに
                # 揃え、_maintain_reservations の戻り値 (bool) で判定する。
                #
                # 新規 Critical site 1 (fix round 3): _maintain_reservations
                # 呼び出し自体も無保護だった。内部の open_risk_and_notional は
                # _EXPOSURE 全行に spec_fn(pair) を回すため、1 件の予約/建玉が
                # spec を引けないペア (DataUnhealthy 等) だと、呼び出しが
                # 無保護なら tick 全体が死ぬ (レビュアー実測: GBPJPY の
                # PENDING_FILL 1 件 + spec_fn が GBPJPY のみ raise + USDJPY
                # OPEN の SL 未執行)。取消失敗時と同じ 2 層構えに揃え、例外時は
                # fills_allowed=False にして tick の残りを必ず生かす。
                try:
                    if not self._maintain_reservations(now, account):
                        fills_allowed = False
                except Exception as e:  # noqa: BLE001 — 資金保護を止めない
                    text = safe_error_text(e)
                    self.activity.write(
                        Category.TRADE, "maintain_reservations_error",
                        f"{text} — この tick の予約維持処理を中断")
                    _log.warning("maintain_reservations failed: %s", text)
                    fills_allowed = False
            # 新規ペーパー約定 (指値到達) は state != "ready" の間止める。
            if fills_allowed and self.state_fn() == "ready":
                self._fills_open_since = fills_open_since or now
            self._process_pending(now)
            if not self.settle_residual(now):
                return pending
            self._refresh_suppressed_count()
        finally:
            hold.down()
            # この tick の記録で残った transaction を、hooks・cursor・日次 report の
            # 書込みや改善の発火判定が確定させないよう、残存中は何も走らせない。
            if not self._residual():
                # dirty cursor の再試行は `_run_hooks` の成否に
                # 関係なく必ず走る独立した try/finally にする。`_run_hooks` が
                # (signal maintenance ゲートの `state_fn()` 等で) 例外を
                # 送出すると、以前は同じ finally 節内の後続文である
                # `_retry_dirty_cron_cursor` がスキップされていた。
                try:
                    pending.extend(self._run_hooks(now))
                    with self._writer_scope():
                        pending.extend(self._daily_report_pending(now))
                    self._weekly_review_poll(now)
                    self._history_promote_poll(now)
                    self._history_reference_poll(now)
                    self._market_map_poll(now)
                finally:
                    with self._writer_scope():
                        self._retry_dirty_cron_cursor(now)
                # 検収 B2 (2026-08-22): improve tick の発火判定。
                # `on_improve_tick` が None (未配線、Task 9 単独では常にこれ) な
                # ら何も積まない。停止中 (`_stopping()`) も判定のみで発火しない
                # — 判定自体は `_run_hooks` と同じ規約で全 return パスで必ず
                # 行う (finally)。ただし未捕捉例外で tick が抜ける経路では、
                # この `pending` リストが呼び出し元へ渡らない (例外がそのまま
                # 伝播する) ため on_improve_tick は発火しない — `_run_hooks`
                # (副作用がその場で完結) とはこの点で非対称。period key は
                # CAS 前なので未消費のまま残り、次 tick で回復する (fail-safe)。
                # 実際の呼び出しは core_lock の外 (呼び出し元) で行われる。
                if self.on_improve_tick is not None and not self._stopping():
                    hook = self.on_improve_tick
                    pending.append(lambda hook=hook, now=now: hook(now))

        reason = (None if self._stopping() or self._econ_fetch_waiting()
                  else self._trade_mission_due(now))
        if reason is not None:
            # その tick で前進した pair だけの確定足を不変の snapshot にして渡す。
            # 次 tick で _due_cron_watermarks が上書きされても受理済み mission
            # が見る値は変わらない。signal 起動では空。
            snapshot = MappingProxyType(
                dict(self._due_cron_watermarks) if reason == "cron" else {})
            result = self.on_trade_mission(reason, decision_bars=snapshot)
            if reason == "cron":
                if result.accepted:
                    previous = dict(self._cron_watermarks)
                    advanced = self._advance_cron_watermarks(
                        self._pending_cron_watermarks)
                    self._cron_deferred_logged.clear()
                    with self._writer_scope():
                        self._persist_cron_cursor(advanced, now)
                    self._record_cron_coalesced(previous)
                else:
                    self._record_cron_deferred(result)
        return pending

    def _stopping(self) -> bool:
        return self._stop_event is not None and self._stop_event.is_set()

    def _run_hooks(self, now: datetime) -> list[Callable[[], None]]:
        """取得の受け取りと開始、保守処理を毎 tick 行う。"""
        pending: list[Callable[[], None]] = []
        if self._stopping():
            return pending
        with self._writer_scope():
            if self._econ_observed_at is not None:
                if now < self._econ_observed_at:
                    self._econ_clock_reversed = True
                self._econ_observed_at = now
            self._load_fetch_anchors(now)
        for kind, hook in (("news", self.on_news_cycle), ("econ", self.on_econ_cycle)):
            if hook is not None:
                self._advance_fetch(kind, hook, now)
        # signal maintenance (producer 評価 = signal 生成) だけを outage
        # gate する。news/econ/cache maintenance は継続 (価格源不通と無関係)。
        if self.on_signal_maintenance is not None:
            pending.append(lambda now=now: self.run_signal_maintenance(now))
        if self.on_cache_maintenance is not None:
            self._run_data_hook(
                "cache_maintenance", lambda: self.on_cache_maintenance(now))
        if self.on_calendar_observe is not None:
            self._run_data_hook(
                "calendar_observe", lambda: self.on_calendar_observe(now))
        if self.on_clock_observe is not None:
            self._run_data_hook(
                "clock_observe", lambda: self.on_clock_observe(now))
        return pending

    def _advance_fetch(self, kind: str, hook: FetchCycle, now: datetime) -> None:
        """終わった取得を受け取り、予定の時刻を過ぎていれば次を始める。"""
        if hook.running:
            if kind == "news":
                self._note_news_overdue()
            return
        # 受け取るのは、終わったと確かめた後。先に見ると、その間に終わった結果を残したまま
        # 次の試行を記録してしまう
        with self._writer_scope():
            self._receive_fetch(kind, hook, now)
        key = _FETCH_KEYS[kind]
        last = getattr(self, f"_last_{kind}")
        if last is not None and now < last:
            with self._writer_scope():
                last = self._reload_anchor(key, now, self._fetch_interval(kind, now))
            setattr(self, f"_last_{kind}", last)
        if last is not None and now - last < self._fetch_interval(kind):
            return
        setattr(self, f"_last_{kind}", now)
        with self._writer_scope():
            self._record_fetch_attempt(key, now)
        if kind == "econ":
            self._econ_wait_started = self._monotonic()
            self._econ_observed_at = now
            self._econ_clock_reversed = False
        else:
            self._news_started = self._monotonic()
            self._news_overdue_recorded = False
        hook.start()
        if not hook.running:
            with self._writer_scope():
                self._receive_fetch(kind, hook, now)

    def receive_econ_on_stop(self, now: datetime) -> None:
        """停止のとき、終わっている経済指標の取得の結果を保存する。

        受け取りは次の tick なので、取得の直後に止めると、保存しないまま次の取得が 6 時間
        後になる。tick の thread が終わった後に、`core_lock` を持って呼ぶ。
        """
        hook = self.on_econ_cycle
        if hook is None or hook.running:
            return
        with self._writer_scope():
            self._receive_fetch("econ", hook, now)

    def _fetch_interval(self, kind: str, reload_at: datetime | None = None) -> timedelta:
        """取得の間隔。経済指標は直前の結果で変わり、`reload_at` があれば DB から読み直す。"""
        if kind == "news":
            return _NEWS_INTERVAL
        if reload_at is not None:
            self._econ_interval = self._read_econ_interval(reload_at)
        return self._econ_interval

    def _restore_attempt(self, key: str, started: datetime | None, now: datetime) -> None:
        """始めるときに書けなかった試行の時刻を、結果を記録する前に書き直す。"""
        if started is None or started > now:
            return
        try:
            loaded = fetch_attempts.load(self.conn, key)
        except Exception:  # noqa: BLE001 — 読めない値は、次の予定を決める所が直す
            return
        if loaded is None or loaded[0] < started:
            self._record_fetch_attempt(key, started)

    def _note_news_overdue(self) -> None:
        """次の予定を過ぎても終わらない回を、1 回だけ記録する。"""
        started = self._news_started
        if (started is None or self._news_overdue_recorded
                or self._monotonic() - started <= _NEWS_INTERVAL.total_seconds()):
            return
        self._news_overdue_recorded = True
        self.activity.write(Category.SYSTEM, "news_cycle_overdue",
                            "ニュースの収集が終わっていない。afx の再起動が要る")

    def _econ_fetch_waiting(self) -> bool:
        started = self._econ_wait_started
        return started is not None and self._monotonic() - started < 120

    def _receive_fetch(self, kind: str, hook: FetchCycle, now: datetime) -> None:
        outcome = hook.take()
        if outcome is None:
            return
        if kind == "econ" and self._econ_clock_reversed and outcome.error is None:
            outcome = replace(outcome, error=ValueError("calendar clock reversed"))
        key, started = _FETCH_KEYS[kind], getattr(self, f"_last_{kind}")
        self._restore_attempt(key, started, now)
        try:
            if kind == "econ" and self.on_econ_result is not None:
                self._run_data_hook("econ", lambda: self.on_econ_result(outcome))
            elif outcome.error is not None:
                from agentic_fx.datafeed.econ_fetch import FetchCancelled

                if not isinstance(outcome.error, FetchCancelled):
                    self._record_cycle_error(kind, outcome.error)
        finally:
            if kind == "econ":
                self._econ_wait_started = None
                self._econ_observed_at = None
            anchor = self._reload_anchor(
                key, now, self._fetch_interval(kind, now), fallback=started)
            # 試行の記録に失敗し続けても、始めた時刻より前からは数えない
            setattr(self, f"_last_{kind}", anchor if started is None else max(anchor, started))

    # ---- 親 report の hook ------------------------------------------------

    def register_daily_report(self, callback: Callable[[datetime], None]) -> None:
        """市場の取引日が閉じた後に、取引日ごとに少なくとも 1 回 `callback(close_at)` を呼ぶ。

        契約は at-least-once: callback は冪等であること (report 生成側が取引日で一意化
        する)。callback が正常に return したときだけ記録を書く。例外なら記録せず次の
        tick で再試行する (同一取引日で最大 3 回、超えたら技術ログ warning で諦める)。
        再起動による同日の再実行も契約の内。

        `close_at` は閉じた取引日の終端 (NY 17:00 の rollover、夏 21:00 UTC / 冬 22:00 UTC)。
        callback は scheduler thread では走らず、この hook が持つ専用の 1 本の thread
        で順に呼ばれる (遅い callback が次 tick の kill switch・SL / TP を遅らせない)。
        起動後の最初の tick で、直近に閉じた取引日の分が未起動なら 1 回だけ追い
        つく (複数日ぶんを溜めて呼ばない)。取引日の記録 (`alert_state`) は、callback
        の実行が終わった後に次の tick が書く。tick が例外で抜けて callback が queue に
        渡らなかった日は記録されず、次の tick で再試行する。プロセス内では同じ取引日を
        2 回 queue に渡さない (失敗の再試行を除く)。実行が終わってから記録までの間に再起動すると、その日を
        もう一度呼ぶ。callback の失敗は技術ログと activity に残る。
        """
        self._daily_report = callback

    def register_weekly_review(self, poll: Callable[[datetime], None]) -> None:
        """週次の確定の起動 hook。毎 tick `poll(now)` を呼ぶ。`poll` は待たずに返ること
        (日次 report の hook とは独立で、発注の tick を塞がない)。"""
        self._weekly_review = poll

    def _weekly_review_poll(self, now: datetime) -> None:
        poll = self._weekly_review
        if poll is None or self._stopping():
            return
        try:
            poll(now)
        except Exception as e:  # noqa: BLE001 — 週次の都合で tick を止めない
            _log.warning("weekly review poll failed: %s", safe_error_text(e))

    def register_history_promote(self, poll: Callable[[datetime], None]) -> None:
        """取り込み済みの足を履歴へ写す処理の起動 hook。毎 tick `poll(now)` を呼ぶ。`poll` は
        待たずに返ること。"""
        self._history_promote = poll

    def _history_promote_poll(self, now: datetime) -> None:
        poll = self._history_promote
        if poll is None or self._stopping():
            return
        try:
            poll(now)
        except Exception as e:  # noqa: BLE001 — 写しの都合で tick を止めない
            _log.warning("history promote poll failed: %s", safe_error_text(e))

    def register_history_reference(self, poll: Callable[[datetime], None]) -> None:
        """参照銘柄の履歴を bridge から取る処理の起動 hook。毎 tick `poll(now)` を呼ぶ。`poll` は
        待たずに返ること。"""
        self._history_reference = poll

    def _history_reference_poll(self, now: datetime) -> None:
        poll = self._history_reference
        if poll is None or self._stopping():
            return
        try:
            poll(now)
        except Exception as e:  # noqa: BLE001 — 参照銘柄の取得の都合で tick を止めない
            _log.warning("history reference poll failed: %s", safe_error_text(e))

    def register_market_map(self, poll: Callable[[datetime], None]) -> None:
        """相場の見取り図の価格を取る処理の起動 hook。毎 tick `poll(now)` を呼ぶ。`poll` は
        待たずに返ること。"""
        self._market_map = poll

    def _market_map_poll(self, now: datetime) -> None:
        poll = self._market_map
        if poll is None or self._stopping():
            return
        try:
            poll(now)
        except Exception as e:  # noqa: BLE001 — 見取り図の取得の都合で tick を止めない
            _log.warning("market map poll failed: %s", safe_error_text(e))

    @staticmethod
    def latest_trading_close(now: datetime) -> datetime | None:
        """`now` 以前で最後に閉じた取引日の終端 (NY 17:00 の rollover)。

        その直前の 1 分に市場が開いていた日だけが取引日。週末と休場日の境界は
        数えない。境界は NY の日付で 1 日ずつ遡る (夏冬の切替をまたいでも 24 時間の
        固定幅にしない)。直近 14 日に無ければ None。
        """
        boundary = market_hours.trading_day_start(now)
        for _ in range(14):
            if market_hours.is_market_open(boundary - _ONE_MINUTE):
                return boundary
            boundary = market_hours.trading_day_start(boundary - _ONE_MINUTE)
        return None

    @staticmethod
    def _report_label(close_at: datetime) -> date:
        """閉じた境界の 1 分前の取引日ラベル。旧 21:00Z と新 22:00Z の終端は同じ日になる。"""
        return market_hours.trading_date(close_at - _ONE_MINUTE)

    @classmethod
    def _marker_label(cls, value: object, legacy: bool = False) -> date | None:
        """記録された終端 (ISO 文字列) の取引日ラベル。読めなければ None。

        `legacy` (切替の過渡期間) では旧規則の読みと新規則の読みの遅い方を返す。"""
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        label = cls._report_label(parsed)
        if legacy:
            label = max(label, time_cutover.legacy_trading_date(parsed - _ONE_MINUTE))
        return label

    def _daily_report_pending(self, now: datetime) -> list[Callable[[], None]]:
        try:
            return self._daily_report_due(now)
        except Exception as e:  # noqa: BLE001 — report の都合で tick を止めない
            _log.warning("daily report check failed: %s", safe_error_text(e))
            return []

    def _daily_report_due(self, now: datetime) -> list[Callable[[], None]]:
        callback = self._daily_report
        if callback is None or self._stopping():
            return []
        close_at = self.latest_trading_close(now)
        if close_at is None:
            return []
        day = close_at.isoformat()
        label = self._report_label(close_at)
        # 過渡期間は記録の日付を旧新の遅い方で読み、切替日に同じ日を出し直さない
        legacy = time_cutover.active_window(self.conn, now) is not None
        try:
            raw = alert_state.get(self.conn, alert_state.DAILY_REPORT_KEY)
            last = json.loads(raw)["day"] if raw else None
        except (ValueError, KeyError, TypeError):
            last = None
        with self._report_lock:
            finished = sorted(self._report_done)
        last_label = self._marker_label(last, legacy)
        if finished and not (last_label is not None
                             and last_label >= self._marker_label(finished[-1], legacy)):
            alert_state.set(self.conn, alert_state.DAILY_REPORT_KEY,
                            json.dumps({"day": finished[-1]}), now=now)
            last = finished[-1]
            last_label = self._marker_label(last, legacy)
        with self._report_lock:
            self._report_done = [d for d in self._report_done
                                 if not (last_label is not None
                                         and self._marker_label(d, legacy) <= last_label)]
            queued = day in self._report_enqueued
        if queued or (last_label is not None and last_label >= label):
            return []
        return [lambda: self._enqueue_daily_report(callback, close_at)]

    def _enqueue_daily_report(self, callback: Callable[[datetime], None],
                              close_at: datetime) -> None:
        """callback を専用 thread の queue に積む。thread は queue が空になると終わり、
        次に積まれたときに起こし直す。"""
        with self._report_lock:
            self._report_enqueued.add(close_at.isoformat())
            self._report_queue.append((callback, close_at))
            if self._report_thread is not None and self._report_thread.is_alive():
                return
            thread = threading.Thread(target=self._drain_daily_reports,
                                      name="daily-report", daemon=True)
            self._report_thread = thread
            thread.start()

    def _drain_daily_reports(self) -> None:
        while True:
            with self._report_lock:
                if not self._report_queue:
                    self._report_thread = None
                    return
                callback, close_at = self._report_queue.popleft()
            ok = self._run_data_hook("daily_report", lambda: callback(close_at))
            day = close_at.isoformat()
            with self._report_lock:
                if ok:
                    self._report_done.append(day)
                    continue
                attempts = self._report_attempts.get(day, 0) + 1
                self._report_attempts[day] = attempts
                if attempts < _REPORT_MAX_ATTEMPTS:
                    # 記録せず、次の tick で再試行する
                    self._report_enqueued.discard(day)
                    continue
            _log.warning("daily report for %s gave up after %d failed attempts",
                         day, _REPORT_MAX_ATTEMPTS)

    def join_daily_report(self, timeout: float | None = None) -> bool:
        """report thread が止まる (queue が空になる) まで待つ。止まれば True。"""
        with self._report_lock:
            thread = self._report_thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    # ---- internal -------------------------------------------------------

    def _trade_mission_due(self, now: datetime) -> str | None:
        """Mission の起動要否と起動理由を返す。

        ① cron は確定判断足の watermark に未消費分があるとき優先する。
        ② cron が due でないときのみ `signal_due_fn` (既定 None = 常に不発火) を
        見て `"signal"` を返す。plugin 名はここでは確定しない (`"signal"`
        のまま — 実際にどの plugin の signal を消費するかは TradeLoop の
        claim 結果で確定する。codex R1 I3)。

        戻り値を `str | None` にしておくことで、将来トリガー種別が増えても
        `tick()` 側を変更せずに済む (missions.trigger の監査列を殺さないため
        `on_trade_mission` には必ず理由を渡す)。

        **原子性の注記**: `signal_due_fn` の判定 (`signals.pending_exists`
        AND `missions.signals_rate_ok`) から `on_trade_mission`
        呼び出しまでの間に他の書き込みが割り込まないことは、`tick()` が
        単一スレッド・単一タイマーからの逐次呼び出しであること (docstring
        参照) にのみ依存する。複数スレッド/プロセスから同時に判定・起動が
        行われる構成には拡張されていない (プラン 8 で再検討)。

        `signal_due_fn` 自体の例外は「起動しない」に倒す (fail-open だが
        tick は殺さない) — 判定失敗が資金保護より後段の Mission 起動判断
        1 件を諦めるだけで済むようにする。

        停止中と、判定していない足が残る tick は cursor に触れず、追いついた tick で最新の
        判断足に合流する。口座の記録を待つ `executor.protection_behind` は新規だけを止め、
        決済もできる判断の起動は止めない。
        """
        self._due_cron_watermarks = {}
        if self.state_fn() != "ready" or self._bars_unapplied:
            return None
        # [decision-timeframe-b2] I3: 毎 tick、受理判定 (L/W 比較・hold 判定)
        # の前に永続 L を読み直し、メモリ L と max で合流する。稼働中に別
        # 接続 (手動 DB 編集等) で cron_cursor が書き換えられても、次 tick
        # で確実に拾う (upsert 自体が < 0.03ms/tick なので読みも安価)。
        self._reload_cron_cursor()
        latest = self._latest_cron_watermarks(now)
        self._pending_cron_watermarks = latest
        due: dict[tuple[str, str], datetime] = {}
        for key, watermark in latest.items():
            cursor = self._cron_watermarks.get(key)
            if cursor is not None and watermark < cursor:
                self._hold_future_cursor(key, cursor, watermark)
                continue
            if key in self._cron_hold:
                self._release_future_cursor(key, cursor, watermark)
            if cursor is None or watermark > cursor:
                due[key] = watermark
        if due:
            due = self._drop_previous_session_bars(due, now)
        self._due_cron_watermarks = due
        if due:
            return "cron"
        if self.signal_due_fn is not None:
            try:
                if self.signal_due_fn(now):
                    return "signal"
            except Exception as e:  # noqa: BLE001 — 判定失敗は起動しないに倒す
                text = safe_error_text(e)
                self.activity.write(Category.SYSTEM, "signal_due_check_error", text)
                _log.warning("signal_due_fn failed: %s", text)
        return None

    def _latest_cron_watermarks(self, now: datetime) -> dict[tuple[str, str], datetime]:
        interval = self.settings.datafeed.decision_timeframe
        width = self.settings.datafeed.decision_timeframe_width
        grace = timedelta(seconds=self.settings.datafeed.closed_bar_grace_sec)
        # primary から導出した storage source で絞る。別 source (readonly
        # healthcheck 経由の yfinance 等) の残存行を cron 起動の根拠にしない。
        source = self._storage_source()
        latest: dict[tuple[str, str], datetime] = {}
        for pair in self.settings.pairs:
            bar_time = ohlcv.latest_closed_cache_bar_time(
                self.conn, pair, interval, now=now, width=width, grace=grace,
                source=source)
            if bar_time is not None:
                latest[(pair, interval)] = bar_time
        return latest

    def _baseline_cron_watermarks(self, now: datetime) -> None:
        advanced = self._advance_cron_watermarks(self._latest_cron_watermarks(now))
        # 前進した pair だけ書く (閉場中に同じ値を毎 tick 書き直さない)
        self._persist_cron_cursor(advanced, now)

    def _advance_cron_watermarks(self, latest: dict) -> list[tuple[str, str]]:
        # cursor は key ごとに単調にしか進めない。別 pair の新しい足で受理した tick に
        # 後退中の pair が混ざっても、その pair の cursor を巻き戻さない (巻き戻すと
        # 元の足が戻ったときに同じ足で再発火する)
        advanced: list[tuple[str, str]] = []
        for key, bar_time in latest.items():
            cur = self._cron_watermarks.get(key)
            if cur is None or bar_time > cur:
                self._cron_watermarks[key] = bar_time
                advanced.append(key)
        return advanced

    def _storage_source(self) -> str:
        # primary から導出した storage source。別 source の残存行を cron の
        # 根拠にしない。
        return ("mt5-live" if self.settings.datafeed.primary == "mt5"
                else self.settings.datafeed.primary)

    def _record_cron_deferred(self, result: SubmitResult) -> None:
        for (pair, interval), bar_time in sorted(self._due_cron_watermarks.items()):
            marker = (pair, interval, bar_time)
            if marker in self._cron_deferred_logged:
                continue
            self._cron_deferred_logged.add(marker)
            self.activity.write(
                Category.SYSTEM, "cron_mission_deferred",
                f"{pair} {interval} bar={bar_label(bar_time)} "
                f"busy ({_busy_text(result)})")

    def _record_cron_coalesced(self, previous: dict) -> None:
        source = self._storage_source()
        for (pair, interval), bar_time in sorted(self._due_cron_watermarks.items()):
            prev = previous.get((pair, interval))
            if prev is None:
                continue
            try:
                rows = ohlcv.load_cache_bars(self.conn, pair, interval,
                                             source=source, since=prev,
                                             until=bar_time)
            except Exception as e:  # noqa: BLE001 — 観測の失敗で受理済みの判断を巻き戻さない
                _log.warning("coalesced count failed for %s %s: %s",
                             pair, interval, safe_error_text(e))
                continue
            skipped = [row.ts for row in rows if prev < row.ts < bar_time]
            if skipped:
                self.activity.write(
                    Category.SYSTEM, "cron_mission_coalesced",
                    f"{pair} {interval} accepted={bar_label(bar_time)} "
                    f"skipped={len(skipped)} "
                    f"({', '.join(bar_label(t) for t in skipped)})")

    def _drop_previous_session_bars(self, due: dict, now: datetime) -> dict:
        """`W + 足幅 <= session_start(now)` の足 (前セッションの足) では
        起動しない。cursor はその足まで進め、1 回だけ記録する。"""
        session = market_hours.session_start(now)
        width = self.settings.datafeed.decision_timeframe_width
        current = {key: bar for key, bar in due.items() if bar + width > session}
        previous = {key: bar for key, bar in due.items() if bar + width <= session}
        if previous:
            self._persist_cron_cursor(self._advance_cron_watermarks(previous), now)
            for (pair, interval), bar_time in sorted(previous.items()):
                self.activity.write(
                    Category.SYSTEM, "cron_previous_session_bar_skipped",
                    f"{pair} {interval} bar={bar_label(bar_time)} "
                    f"session_start={bar_label(session)}")
        return current

    def _restore_cron_cursor(self) -> None:
        try:
            restored = cron_cursor.load_all(self.conn)
        except Exception as e:  # noqa: BLE001 — 空の cursor で起動する (現行どおり最新 1 本で発火)
            text = safe_error_text(e)
            _log.warning("cron cursor restore failed: %s", text)
            self.activity.write(
                Category.SYSTEM, "cron_cursor_restore_failed",
                f"{text} — 空の cursor で起動 (最新の確定足 1 本で発火し得る)")
            return
        self._cron_watermarks.update(restored)

    def _reload_cron_cursor(self) -> None:
        """永続 L を読み直し、メモリ L (`_cron_watermarks`) と max で合流
        する。読み直しに失敗した場合はメモリ L を維持する (fail-safe —
        `_restore_cron_cursor` の起動時読み込みと同じ方針)。"""
        try:
            persisted = cron_cursor.load_all(self.conn)
        except Exception as e:  # noqa: BLE001 — 読み直しの失敗でメモリ L を維持
            _log.warning("cron cursor reload failed: %s", safe_error_text(e))
            return
        for key, bar_time in persisted.items():
            cur = self._cron_watermarks.get(key)
            if cur is None or bar_time > cur:
                self._cron_watermarks[key] = bar_time

    def _persist_cron_cursor(self, keys, now: datetime) -> None:
        for key in keys:
            bar_time = self._cron_watermarks.get(key)
            if bar_time is None:
                self._dirty_cron_cursor.discard(key)
                continue
            try:
                cron_cursor.upsert(self.conn, key[0], key[1], bar_time, now=now)
            except Exception as e:  # noqa: BLE001 — 永続化の失敗で tick を止めない (at-least-once)
                self._dirty_cron_cursor.add(key)
                self._note_cron_cursor_write_failure(key, bar_time, e, now)
            else:
                self._dirty_cron_cursor.discard(key)

    def _retry_dirty_cron_cursor(self, now: datetime) -> None:
        # tick の finally から呼ぶ: 閉場中・degraded 中の早期 return を含む
        # 全 return 経路で再試行する。
        if not self._dirty_cron_cursor:
            return
        try:
            self._persist_cron_cursor(sorted(self._dirty_cron_cursor), now)
        except Exception:  # noqa: BLE001 — finally から例外を漏らさない
            _log.exception("cron cursor retry failed")

    def _note_cron_cursor_write_failure(self, key, bar_time: datetime,
                                        error: Exception, now: datetime) -> None:
        text = safe_error_text(error)
        _log.warning("cron cursor write failed for %s %s: %s", key[0], key[1], text)
        # 失敗が続く間は key (pair, interval) ごとに tick 内で 1 回だけ
        # 書く (同じ tick の受理と再試行で二重に書かない)。tick ローカルの
        # 集合で判定する — `now` の値の同一性で判定すると、同じ `now` で
        # tick が 2 回呼ばれた場合に 2 回目が無音になる。単一の bool だと
        # 同じ tick 内で他 key が先に記録済みだと無音になる。
        if key in self._cron_cursor_failure_logged_this_tick:
            return
        self._cron_cursor_failure_logged_this_tick.add(key)
        self.activity.write(
            Category.SYSTEM, "cron_cursor_write_failed",
            f"{key[0]} {key[1]} bar={bar_label(bar_time)} "
            f"dirty={len(self._dirty_cron_cursor)}: {text} — 次 tick で再試行 "
            "(成功までの間に再起動すると同じ足を再判断し得る)")

    def _hold_future_cursor(self, key, cursor: datetime,
                            watermark: datetime) -> None:
        if key in self._cron_hold:
            return
        self._cron_hold.add(key)
        _log.warning("cron watermark regressed for %s %s: %s < %s",
                     key[0], key[1], watermark.isoformat(), cursor.isoformat())
        self.activity.write(
            Category.SYSTEM, "cron_cursor_future_watermark",
            f"{key[0]} {key[1]} L={bar_label(cursor)} W={bar_label(watermark)} "
            "(この pair の cron 判定を保留、W が L に追いつくと自動で再開)")

    def _release_future_cursor(self, key, cursor: datetime,
                               watermark: datetime) -> None:
        self._cron_hold.discard(key)
        self.activity.write(
            Category.SYSTEM, "cron_cursor_future_watermark_resolved",
            f"{key[0]} {key[1]} L={bar_label(cursor)} W={bar_label(watermark)} "
            "(cron 判定を再開)")

    def _load_fetch_anchors(self, now: datetime) -> None:
        """再起動をまたいで取得の間隔を守る。

        メモリの _last_* だけだと起動のたびに取得が走り、再起動の連打が先方への
        連打 (429) になる。永続した前回の試行時刻 (成功・失敗とも) から間隔が
        経つまでは取得しない。記録が無い (初回起動) なら従来どおり直ちに取得する。
        永続層の故障は取得を止める理由にしない (fail-open、記録は技術ログのみ)。
        """
        if self._fetch_anchors_loaded:
            return
        self._fetch_anchors_loaded = True
        self._econ_interval = self._read_econ_interval(now)
        for kind, key, interval in (
                ("news", fetch_attempts.NEWS_KEY, _NEWS_INTERVAL),
                ("econ", fetch_attempts.ECON_KEY, self._econ_interval)):
            try:
                anchor = fetch_attempts.due_anchor(
                    self.conn, key, now=now, interval=interval)
            except Exception as e:  # noqa: BLE001 — 取得の間隔管理で tick を止めない
                _log.warning("%s fetch anchor load failed: %s", kind,
                             safe_error_text(e))
                continue
            if anchor is None:
                continue
            if kind == "news":
                self._last_news = anchor
            else:
                self._last_econ = anchor
            due = anchor + interval
            if due > now:
                builder = (display_time.news_fetch_skipped if kind == "news"
                           else display_time.econ_fetch_skipped)
                self.activity.write(*builder(due))

    def _record_fetch_attempt(self, key: str, now: datetime) -> None:
        # 取得の前に残す: 取得中にプロセスが落ちても「試みた」ことは残る
        try:
            fetch_attempts.record_attempt(self.conn, key, now)
        except Exception as e:  # noqa: BLE001 — 記録できなくても取得は続ける
            _log.warning("fetch attempt record failed (%s): %s", key,
                         safe_error_text(e))

    def _read_econ_interval(self, now: datetime) -> timedelta:
        """直前の取得の結果で決まる間隔。読めなければ短い方で待つ。"""
        try:
            return fetch_attempts.econ_interval(self.conn, now)
        except Exception as e:  # noqa: BLE001 — 取得の間隔管理で tick を止めない
            _log.warning("econ interval read failed: %s", safe_error_text(e))
            return fetch_attempts.ECON_RETRY_INTERVAL

    def _reload_anchor(self, key: str, now: datetime,
                       interval: timedelta, *,
                       fallback: datetime | None = None) -> datetime:
        """取得フックが残した Retry-After を、次の取得時刻に反映する。"""
        try:
            anchor = fetch_attempts.due_anchor(
                self.conn, key, now=now, interval=interval)
        except Exception as e:  # noqa: BLE001
            _log.warning("fetch anchor reload failed (%s): %s", key,
                         safe_error_text(e))
            return now if fallback is None else fallback
        return (now if fallback is None else fallback) if anchor is None else anchor

    def run_signal_maintenance(self, now: datetime) -> None:
        """signal maintenance を fail-open で 1 回実行する。core_lock を握らずに
        呼ぶこと。tick の遅延 callable と、tick が例外で抜けたときの
        呼び出し元 (service) の両方がこの入口を使う。停止中は何もしない。"""
        hook = self.on_signal_maintenance
        if hook is None or self._stopping():
            return
        self._run_data_hook("signal_maintenance", lambda: hook(now))

    def _run_data_hook(self, kind: str, fn: Callable[[], None]) -> bool:
        """hook を呼び、例外は記録して False を返す。

        ニュースや指標が欠けても取引は止めないので、例外を tick へ出さない。黙って
        握ると恒常的な失敗に気づけないため、技術ログと activity の両方に残す。
        源ごとの普通の取得失敗は各 hook が自分で記録し、ここに来るのは想定外の例外。
        """
        try:
            fn()
            self._progress()
            return True
        except Exception as error:
            self._record_cycle_error(kind, error)
            return False

    def _record_cycle_error(self, kind: str, error: BaseException) -> None:
        # 例外の文に URL や鍵が載りうるので伏せる。記録の失敗も tick へ出さない
        self._progress()
        text = safe_error_text(error)
        _log.warning("%s cycle failed: %s", kind, text)
        try:
            self.activity.write(Category.SYSTEM, f"{kind}_cycle_error", text)
        except Exception:
            _log.exception("%s cycle failed and activity.write also failed", kind)

    def _latest_bar_only(self, pair: str, start: datetime, now: datetime,
                         limit: int) -> list[Bar]:
        bar = self.bars_fn(pair)
        if bar is None or bar.ts < start or now - bar.ts > self.bar_freshness:
            return []
        return [bar]

    def _clock_in_order(self, now: datetime) -> bool:
        """時計が最新の snapshot より前へ戻っていなければ True。読めないときは止めない
        (時価評価の記録が同じ検査をもう一度行う)。"""
        try:
            accounting.require_clock_in_order(self.conn, now)
        except accounting.SnapshotOutOfOrder as e:
            if self.paper_dd_health is not None:
                self.paper_dd_health.note_skipped("snapshot_out_of_order")
            if not self._clock_went_back:
                self._clock_went_back = True
                # ニュースと経済指標の前回の取得時刻も未来に残るので、次の取得で数え直す
                self._fetch_anchors_loaded = False
                text = safe_error_text(e)
                _log.warning("only protection runs (clock regression?): %s", text)
                self._note_clock("snapshot_out_of_order", text,
                                 "時計が口座の最新の記録より前へ戻った — 追いつくまで、新しい判断と"
                                 "指値の約定を止め、建玉の保護だけを続ける")
            return False
        except Exception as e:  # noqa: BLE001 — 観測の失敗で保護を止めない
            _log.warning("clock order check failed: %s", safe_error_text(e))
            return True
        if self._clock_went_back:
            self._clock_went_back = False
            text = "時計が口座の最新の記録に追いついた — 通常の処理に戻る"
            self._note_clock("snapshot_order_restored", text, text)
        return True

    def _note_clock(self, event: str, detail: str, message: str) -> None:
        """時計の逆行の始まりと終わりを残す。失敗しても保護を止めない。"""
        self._note_health(event, detail)
        try:
            self.executor._notify(f"[agentic-fx] {message}")
        except Exception as e:  # noqa: BLE001
            _log.warning("%s notification failed: %s", event, safe_error_text(e))

    @property
    def snapshot_recorded(self) -> bool:
        """起動してから時価評価を記録したか (建玉の保護が追いつき、価格もそろった印)。"""
        return self._snapshot_at is not None

    def _note_protection_behind(self) -> None:
        """未判定の足が残る tick。時価評価の記録を見送る。"""
        self.activity.write(Category.SYSTEM, "snapshot_protection_behind_skip",
                            "未判定の足が残る建玉がある — 時価評価を見送り、新規を止める")
        if self.paper_dd_health is not None:
            self.paper_dd_health.note_skipped("protection_behind")

    def _observe_closed_bar_availability(self, now: datetime) -> None:
        """保護対象の確定足欠落を、継続中の障害ごとに一度だけ記録する。"""
        rows = orders.list_by_status(self.conn, S.OPEN, S.PENDING_FILL)
        pairs = {row["pair"] for row in rows}
        self._closed_bar_unavailable_pairs.intersection_update(pairs)
        for pair in pairs:
            try:
                bar = self.bars_fn(pair)
            except Exception as exc:  # noqa: BLE001 — 観測失敗は tick を止めない
                _log.warning("closed-bar availability failed for %s: %s", pair,
                             safe_error_text(exc))
                bar = None
            fresh = bar is not None and now - bar.ts <= self.bar_freshness
            if fresh:
                self._closed_bar_unavailable_pairs.discard(pair)
            elif pair not in self._closed_bar_unavailable_pairs:
                self.activity.write(
                    Category.SYSTEM, "closed_bar_unavailable",
                    f"{pair}: 確定 1 分足が欠落または陳腐化",
                    ref_id=pair)
                self._closed_bar_unavailable_pairs.add(pair)

    def _mark_to_market(self, now: datetime) -> bool:
        """時価 snapshot — gate の equity/hwm と kill switch (unrealized 込み) の源泉。

        戻り値は「tick 全体を継続してよいか」(record_snapshot の時系列逆行の
        みFalse)。open ポジションのバーが欠落/陳腐化している場合は **この
        tick の snapshot 記録だけ** を見送る (レビュー修正 7: 古い価格で
        含み損益を計算し kill switch の判定を誤らせないため)。tick 自体は
        継続する (day 強制クローズ等はバー鮮度に依存せず独立して機能する)。

        codex C-I2: 評価の本体は広い try で包む。`bars_fn` (= latest_1m_bar)
        は `DataUnhealthy` を握って None を返すので典型的なデータ不健全は
        既に安全だが、`broker.equity()` / `spec_fn` (未知ペアの
        DataUnhealthy) / sqlite3.Error 等の**想定外例外**は貫通し、
        tick 全体 = `_protect_held` (SL/TP 監視 = 資金保護) を殺していた。
        想定外例外では snapshot を記録せず **tick は継続** する
        (snapshot が止まれば current_account がやがて陳腐化し、新規約定側は
        自動的に fail closed になる — 止まってはいけないのは保護の側だけ)。
        """
        health = self.paper_dd_health
        try:
            balance, unrealized, stale = self._evaluate_positions(now)
        except Exception as e:  # noqa: BLE001 — 資金保護を止めない
            text = safe_error_text(e)
            self.activity.write(Category.SYSTEM, "mark_to_market_error",
                                f"{text} — snapshot 見送り (tick は継続)")
            _log.warning("mark-to-market failed: %s", text)
            if health is not None:
                health.note_skipped("mark_to_market_error")
            return True
        if stale:
            if health is not None:
                health.note_skipped("stale")
            return True  # snapshot は記録しないが tick は継続する
        # レビュー修正 3 の裁定 (時系列逆行 = 時計異常 → tick 全体スキップ)
        # は **上の広い except の外** に置く。中に入れると、将来 except の
        # 側を触ったときに「時計異常でも tick 継続」へ無音で変質しうる。
        record_only = self.dd_policy is DDPolicy.RECORD_ONLY
        try:
            snap = accounting.record_snapshot(
                self.conn, now=now, balance=balance,
                equity=balance + unrealized,
                paper_dd_threshold_pct=(
                    self.settings.risk.drawdown_kill_pct
                    if record_only else None))
        except accounting.SnapshotOutOfOrder as e:
            # 接続に残った transaction の始末を何より先に (commit を拒否させる)
            residual = not self._attempt_clear_residual()
            text = safe_error_text(e)
            self.activity.write(Category.SYSTEM, "snapshot_out_of_order", text)
            _log.warning("mark-to-market skipped (clock regression?): %s", text)
            if health is not None:
                if residual:
                    if health.note_residual(now) == "failed":
                        self._note_residual_failed()
                else:
                    health.note_skipped("snapshot_out_of_order")
            return False
        except Exception as e:  # noqa: BLE001 — DB 障害でも資金保護は止めない
            residual = not self._attempt_clear_residual()
            text = safe_error_text(e)
            # 故障状態は activity・event より先に立てる (同じ tick の新規・約定を止める)
            transition = None
            if health is not None and isinstance(e, PaperDDRecordError):
                transition = health.record_failure(now, "record_failed")
            if health is not None and residual:
                transition = health.note_residual(now) or transition
            self.activity.write(Category.SYSTEM, "mark_to_market_error",
                                f"{text} — snapshot 見送り (tick は継続)")
            _log.warning("record_snapshot failed: %s", text)
            if transition == "failed":
                if residual:
                    self._note_residual_failed()
                else:
                    self._note_health(
                        "paper_dd_record_failed",
                        "口座記録の故障 (DD 記録を含む) — 新規 open・指値約定を止める")
            return not residual
        self._snapshot_at = now
        self.snapshot_in_tick = True
        if health is not None:
            if health.record_valid(now) == "restored":
                self._note_health(
                    "paper_dd_record_restored",
                    "口座記録が回復 — 新規 open・指値約定を再開")
        trip = snap.get("trip") if record_only else None
        if trip is not None:
            self._note_paper_dd_trip(trip)
        elif record_only:
            self._note_trip_skipped(snap)
        return True

    def _note_health(self, event: str, text: str) -> None:
        try:
            self.activity.write(Category.SYSTEM, event, text)
        except Exception as e:  # noqa: BLE001 — 観測は best effort
            _log.warning("%s activity failed: %s", event, safe_error_text(e))

    def _note_trip_skipped(self, snap: dict) -> None:
        """有限な equity<=0 は trip の対象外。状態が変わったときだけ残す。"""
        skipped = snap["equity"] <= 0 or snap["hwm"] <= 0
        if skipped == self._trip_skipped:
            return
        self._trip_skipped = skipped
        if skipped:
            self._note_health(
                "paper_dd_trip_skipped",
                "equity か HWM が 0 以下 — DD 作動の判定対象外 "
                "(既存の保護が効く)")

    def _residual(self) -> bool:
        """未確定の transaction が残っている (または commit を拒否している) か。"""
        return self._dirty_txn or bool(getattr(self.conn, "commit_blocked", False))

    def _attempt_clear_residual(self) -> bool:
        """残った transaction を rollback で片付ける。片付いた (残りが無い) なら True。

        残る間は接続に commit を拒否させ、同じ接続を使う後続の処理が
        未確定の書込みを確定させないようにする。
        """
        if self.conn.in_transaction:
            try:
                self.conn.rollback()
            except Exception as e:  # noqa: BLE001
                _log.warning("residual transaction rollback failed: %s",
                             safe_error_text(e))
        block = getattr(self.conn, "block_commit", None)
        if self.conn.in_transaction:
            self._dirty_txn = True
            if block is not None:
                block("transaction_residual")
            return False
        self._dirty_txn = False
        unblock = getattr(self.conn, "unblock_commit", None)
        if unblock is not None:
            unblock()
        return True

    def settle_residual(self, now: datetime) -> bool:
        """接続を使う何よりも先に呼ぶ。transaction が残っていれば rollback を試し、
        片付かなければ False (呼出し元はこの接続への書込みを一切しない)。

        残存 transaction が片付かない間は、exits・強制決済も止まる (汚れた接続で
        書いて未確定の書込みを確定させないため)。その事実は health の failed で
        知らせる。"""
        if not self._residual():
            return True
        if self._attempt_clear_residual():
            return True
        _log.warning("transaction_residual: 接続に未確定の書込みが残っている "
                     "— この接続を使う処理を止めている")
        health = self.paper_dd_health
        if health is not None and health.note_residual(now) == "failed":
            self._note_residual_failed()
        return False

    def _note_residual_failed(self) -> None:
        self._note_health(
            "paper_dd_record_failed",
            "口座記録の故障 (DD 記録を含む) — 未確定の書込みが接続に残っている。"
            "新規 open・指値約定を止め、この接続を使う処理も止める")

    def _note_paper_dd_trip(self, trip: dict) -> None:
        """commit 済みの作動を activity に残す (失敗は握る)。"""
        try:
            self.activity.write(
                Category.SYSTEM, "paper_dd_trip",
                f"paper の DD 作動 #{trip['id']} — 記録のみ (取引は続行)。"
                f"HWM {trip['hwm_before']:.2f} -> {trip['hwm_after']:.2f}",
                ref_id=str(trip["id"]))
        except Exception as e:  # noqa: BLE001 — 観測は best effort
            _log.warning("paper dd trip activity failed: %s",
                         safe_error_text(e))
        self._warn_cumulative_cut(trip)

    def _warn_cumulative_cut(self, trip: dict) -> None:
        """累積 cut 率 (自動の作動と手動の付け直しの各回率の合計) が今の閾値の 3 倍を
        厳密に超えていれば、作動ごとに activity で警告する (止めない)。"""
        try:
            totals = read_cut_totals(self.conn)
            threshold = float(self.settings.risk.drawdown_kill_pct)
            cumulative = totals["auto"]["cut_pct"] + totals["manual"]["cut_pct"]
            invalid = totals["auto"]["invalid"] + totals["manual"]["invalid"]
            if invalid == 0 and not cumulative_cut_warning(cumulative, threshold):
                return
            reason = (f"警告: 台帳に有限でない行が {invalid} 件あり、累積 cut 率を信用できない "
                      f"(有限な行の合計 {cumulative:.2f}%、DD 閾値 {threshold:g}%)"
                      if invalid else
                      f"警告: 累積 cut 率 {cumulative:.2f}% が DD 閾値 {threshold:g}% の 3 倍を超えた")
            self.activity.write(
                Category.SYSTEM, "paper_dd_cumulative_cut_warning",
                f"{reason} "
                f"(自動 {totals['auto']['count']} 回・手動 {totals['manual']['count']} 回の各回率の合計)。"
                "止めてはいない",
                ref_id=str(trip["id"]))
        except Exception as e:  # noqa: BLE001 — 観測は best effort
            _log.warning("paper dd cumulative warning failed: %s", safe_error_text(e))

    def _evaluate_positions(self, now: datetime) -> tuple[float, float, bool]:
        """(balance, unrealized, stale) を返す。例外は呼び出し側が握る。

        設計書 §5: 時価評価はポジション毎に quote→account 換算してから
        合算する。**いずれかのポジションのレートが解決できない tick は
        snapshot を記録しない** — バー陳腐化と同じ扱い (stale=True)。
        1 回の判断 (このサイクル) 内でレートを固定する (`cycle_rate_fn`) —
        このメソッドの呼び出しをまたいで使い回さない (毎 tick 新規に作る)。
        """
        balance, _ = self.executor.broker.equity()
        unrealized = 0.0
        stale = False
        cycle_rate = self.executor.cycle_rate_fn(now)
        for row in orders.list_by_status(self.conn, S.OPEN):
            self._progress()
            bar = self.bars_fn(row["pair"])
            if bar is None or now - bar.ts > self.bar_freshness:
                stale = True
                self.activity.write(
                    Category.SYSTEM, "snapshot_stale_bar_skip",
                    f"{row['pair']}: バー欠落/陳腐化 — 時価評価を見送り",
                    ref_id=str(row["id"]))
                continue
            spec = self.executor.spec_fn(row["pair"])
            try:
                rate = cycle_rate(spec.quote_currency)
            except Exception as e:  # noqa: BLE001 — バー陳腐化と同じ扱い
                stale = True
                text = safe_error_text(e)
                self.activity.write(
                    Category.SYSTEM, "snapshot_stale_rate_skip",
                    f"{row['pair']}: {text} — 時価評価を見送り",
                    ref_id=str(row["id"]))
                _log.warning("mark-to-market rate unavailable for %s: %s",
                            row["pair"], text)
                continue
            sign = 1.0 if row["direction"] == "long" else -1.0
            unrealized += (bar.close - row["avg_fill_price"]) \
                * spec.contract_size * (row["quantity"] or 0.0) * sign \
                * rate.value
        return balance, unrealized, stale

    def _recover_stranded(self, now: datetime) -> None:
        """途中の状態に残った注文を結果不明へ移す。先は照合が進める。

        置き去りの成行を後から約定したことにはしない (約定の記録が無い)。"""
        for row in orders.list_by_status(self.conn, *_STRANDED):
            try:
                to = _STRANDED[S(row["status"])]
                transitions.transition_with_record(
                    self.conn, row["id"], [(to, {})], now, record=None)
                self.activity.write(
                    Category.TRADE, "stranded_order_recovered",
                    f"#{row['id']} {row['pair']}: {row['status']} -> {to.value}",
                    ref_id=str(row["id"]))
            except Exception as e:  # noqa: BLE001 — 他の注文の回収と建玉の保護を止めない
                _log.warning("stranded order recovery failed #%s: %s", row["id"],
                             safe_error_text(e))

    def _resolve_unknowns(self, now: datetime) -> None:
        resolution = {
            S.SUBMIT_UNKNOWN.value: S.REJECTED,   # 注文なし → 発注されていない
            S.CANCEL_UNKNOWN.value: S.CANCELLED,  # 注文なし → 取消済み
            S.CLOSE_UNKNOWN.value: S.CLOSING,     # 再試行へ
        }
        for row in orders.list_by_status(self.conn, S.SUBMIT_UNKNOWN,
                                         S.CANCEL_UNKNOWN, S.CLOSE_UNKNOWN):
            self._progress()
            # 修正ラウンド 2: scheduler が直接呼ぶ broker.reconcile が例外を
            # 投げても、その注文だけスキップして次の注文の処理・tick 全体は
            # 継続する (executor 側は codex 2 で保護済みだが、scheduler が
            # 直接呼ぶ箇所は未保護だった — ここで例外が伝播すると tick の
            # 残り (SL/TP 監視含む) が全部飛ぶ)。
            try:
                br = self.executor.broker.reconcile(row)
            except Exception as e:  # noqa: BLE001
                # codex C-I3: 例外テキストは必ず safe_error_text を通す。
                # 現状の broker は paper なので実害は薄いが、Phase 3 で
                # broker が MT5 bridge (httpx) になると、この文字列に
                # bridge の URL がそのまま載って activity / 通知に流れる。
                text = safe_error_text(e)
                self.activity.write(
                    Category.TRADE, "reconcile_error",
                    f"#{row['id']}: {text} — 次 tick 再試行",
                    ref_id=str(row["id"]))
                _log.warning("reconcile failed #%s: %s", row["id"], text)
                continue
            # codex 4: 終端 (rejected/cancelled) への変換は、broker が
            # 「注文なし」と明言した (status=="ok" かつ message=="not_found")
            # ときだけ行う。status=="ok" だけで終端化すると、将来の broker が
            # 「照会成功・注文はまだ存在する」を ok で返した場合に、実注文が
            # 残っているのに DB を終端にしてしまう。
            if br.status == "ok" and br.message == "not_found":
                to = resolution[row["status"]]
                try:
                    transitions.transition_with_record(
                        self.conn, row["id"], [(to, {})], now, record=None)
                    self.activity.write(Category.TRADE, "unknown_resolved",
                                        f"#{row['id']} -> {to.value}",
                                        ref_id=str(row["id"]))
                except Exception as e:  # noqa: BLE001 — 他の注文と建玉の保護を止めない
                    _log.warning("unknown resolution failed #%s: %s", row["id"],
                                 safe_error_text(e))
            else:
                # codex C-I3 (5 箇所の列挙に無かった同型の経路): br.message は
                # **broker が返す外部由来のテキスト**。Phase 3 の MT5 bridge
                # がエラー本文に自分のエンドポイントを載せれば、ここから
                # activity に URL が出る。safe_text を通す。
                self.activity.write(
                    Category.TRADE, "reconcile_pending",
                    f"#{row['id']}: status={br.status} "
                    f"message={safe_text(str(br.message))!r} — 次 tick 再試行",
                    ref_id=str(row["id"]))
        # レビュー修正 2: CLOSING (今 tick 新規に遷移したものも、過去 tick から
        # quote 障害等で滞留しているものも含む) を毎 tick 再走査し、quote が
        # 復旧次第クローズを完結させる。executor._UNKNOWN 側にも CLOSING を
        # 含めているため、解決するまでは gate が新規発注を止め続ける。
        if self._residual():
            return    # 片付かない書込みが残る接続では、決済の再試行を始めない
        for row in orders.list_by_status(self.conn, S.CLOSING):
            self._retry_close(row, now)
            self._progress()
            if self._residual():
                return

    def _retry_price(self, row: dict) -> float:
        """決済の開始と同時に保存した価格。旧い記録に無ければ、いまの気配。"""
        mark = order_protection.get(self.conn, row["id"])
        if mark is not None and mark["close_price"] is not None:
            return mark["close_price"]
        return self._exit_price_from(self.executor.quote_fn(row["pair"]), row)

    def _exit_price_from(self, quote: Quote, row: dict) -> float:
        return sizing.exit_price(
            quote, row["direction"], self.settings.risk.pair_rules.get(row["pair"]),
            self.executor.spec_fn(row["pair"]))

    def _retry_close(self, row: dict, now: datetime) -> None:
        """CLOSING の再試行。失敗は記録と通知に出し、他の注文と建玉の保護は続ける。

        broker に送る前の失敗では CLOSING に残し、次の tick でもう一度送る。送った後の失敗は、
        broker では閉じているかもしれないので送り直さず、CLOSE_UNKNOWN に進めて照合に任せる。
        どちらの状態でも、片付くまで新規は止まる。
        """
        failure = ("close_retry_failed", row["id"])
        try:
            if self._send_close(row, now):
                self._failure_reports.recovered(failure)
        except Exception as e:  # noqa: BLE001 — 他の注文と建玉の保護を止めない
            text = safe_error_text(e)
            # 接続に残った書きかけの始末を、次に使う前に行う
            if self._attempt_clear_residual() and row["id"] in self.executor.close_sent:
                self._leave_close_to_reconcile(row, now)
            if not self._failure_reports.due(failure, now, type(e).__name__):
                return
            _log.warning("close retry failed #%s: %s", row["id"], text)
            try:
                self.activity.write(Category.TRADE, "close_retry_failed",
                                    f"#{row['id']} {row['pair']}: {text} — 新規を止めたまま"
                                    "次 tick 再試行", ref_id=str(row["id"]))
                self.executor._notify(
                    f"[agentic-fx] 決済の再試行に失敗 #{row['id']} — 片付くまで新規を止める")
            except Exception as report_err:  # noqa: BLE001
                _log.warning("close retry report failed #%s: %s", row["id"],
                             safe_error_text(report_err))

    def _leave_close_to_reconcile(self, row: dict, now: datetime) -> None:
        """送信済みの決済を結果不明に進める。書けなければ `executor.close_sent` に残し、次の tick で
        送るより先にもう一度試す。"""
        try:
            fresh = orders.get(self.conn, row["id"])
            if fresh is not None and fresh["status"] == S.CLOSING.value:
                transitions.transition(self.conn, row["id"], S.CLOSE_UNKNOWN, now)
            self.executor.close_sent.discard(row["id"])
        except Exception as e:  # noqa: BLE001 — 保護を止めない
            self._attempt_clear_residual()
            _log.warning("close -> close_unknown failed #%s: %s", row["id"],
                         safe_error_text(e))

    def _send_close(self, row: dict, now: datetime) -> bool:
        """決済を 1 回送って確定する。確定まで済めば True。"""
        if row["id"] in self.executor.close_sent:
            self._leave_close_to_reconcile(row, now)
            return False
        try:
            price = self._retry_price(row)
        except Exception as e:  # noqa: BLE001 — broker 未接触。次 tick 再試行
            text = safe_error_text(e)
            self.activity.write(Category.TRADE, "close_retry_deferred",
                                f"{row['pair']}: {text}", ref_id=str(row["id"]))
            _log.warning("close retry deferred (quote) #%s: %s", row["id"],
                         text)
            return False
        spec = self.executor.spec_fn(row["pair"])    # 送った後に失敗させない
        fresh = orders.get(self.conn, row["id"])
        self.executor.close_sent.add(row["id"])
        try:
            br2 = self.executor.broker.close(fresh, price, "retry")
        except Exception as e:  # noqa: BLE001 — broker 側は成功済みかもしれない
            text = safe_error_text(e)
            transitions.transition(self.conn, row["id"], S.CLOSE_UNKNOWN, now)
            self.executor.close_sent.discard(row["id"])
            self.activity.write(Category.TRADE, "close_unknown",
                                f"{row['pair']} — reconcile 待ち "
                                f"(broker error: {text})", ref_id=str(row["id"]))
            self.executor._notify(
                f"[agentic-fx] クローズ結果不明 #{row['id']}")
            _log.warning("close retry -> close_unknown (broker error) "
                        "#%s: %s", row["id"], text)
            return False
        if br2.status != "ok":
            transitions.transition(self.conn, row["id"], S.CLOSE_UNKNOWN, now)
            self.executor.close_sent.discard(row["id"])
            return False
        # 設計書 §5: クローズはレート欠損でも妨げない
        rate, degraded, degraded_reason = self.executor.resolve_close_rate(
            spec.quote_currency, now)
        self.executor._finish_close(
            fresh, price, spec.contract_size, rate, degraded,
            fresh["close_reason"] or "retry", now, degraded_reason)
        return True

    def _expire_limit(self, row: dict, now: datetime) -> None:
        """期限を過ぎた指値 1 件を取り消す。例外は出さない。"""
        # broker が結論 (br.status) を返した後の失敗か、その前の失敗か。後なら
        # CANCELLING に残し、次の tick の `_recover_stranded` に任せる。照合は
        # 「注文なし」を取消済みとみなすので、約定済みでも取消を "rejected" で返し
        # 得る broker では、照合が約定を区別して答える必要がある (PaperBroker は
        # "ok" しか返さない)。
        broker_answered = False
        try:
            transitions.transition(self.conn, row["id"], S.CANCELLING, now)
            br = self.executor.broker.cancel(row)
            broker_answered = True
            if br.status == "ok":
                transitions.transition(self.conn, row["id"], S.EXPIRED, now)
                self.activity.write(Category.TRADE, "limit_expired",
                                    f"{row['pair']}", ref_id=str(row["id"]))
            elif br.status == "rejected":
                transitions.transition(self.conn, row["id"],
                                       S.PROTECTION_PENDING, now)
            else:
                transitions.transition(self.conn, row["id"],
                                       S.CANCEL_UNKNOWN, now)
        except Exception as e:  # noqa: BLE001 — 他の期限切れ注文を止めない
            text = safe_error_text(e)
            # 以前の文言「— 次 tick 再試行」は事実に
            # 反していた。broker.cancel 例外後の行は CANCELLING に
            # 留まり、_process_pending の PENDING_FILL 走査にも
            # _resolve_unknowns の走査集合 (_UNKNOWN) にも入らず、
            # 誰も再試行しない (gate も止まらない一方、_EXPOSURE には
            # 算入されリスク枠を恒久占有する — 実測)。CANCEL_UNKNOWN へ
            # 遷移させ _resolve_unknowns の走査に乗せる。
            #
            # broker_answered が True (= broker が結論を返した後の失敗) の
            # 場合はここでは遷移しない。CANCELLING に残った行は次の tick の
            # `_recover_stranded` が CANCEL_UNKNOWN へ移し、照合が決める。
            #
            # 遷移の罠: 例外源が CANCELLING 遷移そのものだった場合、
            # 行はまだ PENDING_FILL のままで ALLOWED[PENDING_FILL] に
            # CANCEL_UNKNOWN は無く、無条件に遷移を試みると
            # IllegalTransition がこのハンドラから漏れる。現在状態を
            # 読み直し、CANCEL_UNKNOWN へ遷移可能な場合のみ試みる。
            # 遷移呼び出し自体も独自の try で包み、どんな失敗でも
            # この隔離を破らない。
            note = "次の tick で照合または再処理"
            if not broker_answered:
                # 以前はこの復旧処理の
                # うち transitions.transition だけを内側 try で
                # 包んでおり、orders.get / S(current["status"]) は
                # 無保護のままだった。外側例外 (broker.cancel の
                # 例外) の最も自然な源は DB 障害であり、**同じ conn**
                # を使うこの orders.get も同じ理由で落ちうる
                # (実測: sqlite3.OperationalError で SL
                # 未執行)。ここで例外が漏れると _process_pending に
                # 外側 try が無いため tick を貫通し、後続の
                # _protect_held (SL/TP 監視) が丸ごと死ぬ。
                # orders.get / S(...) / 遷移をまとめて 1 つの try で
                # 包み、どんな失敗でもこの隔離を破らないようにする。
                try:
                    current = orders.get(self.conn, row["id"])
                    cur_status = (S(current["status"])
                                 if current else None)
                    if (cur_status is not None and S.CANCEL_UNKNOWN
                            in transitions.ALLOWED.get(cur_status,
                                                       frozenset())):
                        transitions.transition(self.conn, row["id"],
                                               S.CANCEL_UNKNOWN, now)
                        note = ("cancel_unknown へ遷移 — 次 tick の "
                               "reconcile で解決")
                except Exception as trans_err:  # noqa: BLE001 —
                    # 隔離を破らない (復旧処理の失敗でもこの注文を
                    # スキップするのみ)
                    _log.warning(
                        "limit expire -> cancel_unknown failed "
                        "#%s: %s", row["id"],
                        safe_error_text(trans_err))
            self.activity.write(
                Category.TRADE, "limit_expire_error",
                f"#{row['id']} {row['pair']}: {text} — {note}",
                ref_id=str(row["id"]))
            _log.warning("limit expire failed #%s: %s", row["id"], text)

    def _fills_allowed_by_state(self, now: datetime) -> bool:
        """state を一度だけ非 blocking で読み、約定してよいかを返す。

        ラッチ中 (reset marker の投影を含む) は全 pending を取消して False。
        共有 lock 競合・state 読取不能・例外は約定停止だけ (取消しない)。
        scheduler は state を書かない。
        """
        try:
            # 取得開始前に到達済みの deadline で、lock 競合時は待たず即時に
            # StateLockTimeout になる (sleep・再試行なし)。
            with self.state.shared_guard(
                    deadline=self.state._monotonic()) as guard:
                projected = guard.projected
        except Exception as e:  # noqa: BLE001 — 読取障害は約定停止だけ
            self._note_fill_guard_unavailable(safe_error_text(e))
            return False
        if projected is None:
            self._note_fill_guard_unavailable("state を読めない")
            return False
        if self._fill_guard_unavailable:
            self._fill_guard_unavailable = False
            try:
                self.activity.write(
                    Category.SYSTEM, "kill_switch_fill_guard_restored",
                    "state を読めた — 約定判定を再開")
            except Exception as e:  # noqa: BLE001 — 観測は best effort
                _log.warning("fill guard restored activity failed: %s",
                             safe_error_text(e))
        if self.dd_policy is DDPolicy.RECORD_ONLY \
                or not projected.kill_switch_latched:
            return True
        try:
            self._cancel_all_pending(
                now, reason="kill_switch",
                event="kill_switch_pending_cancel",
                why="kill switch ラッチ中")
        except Exception as e:  # noqa: BLE001 — 取消・観測の失敗で exits を止めない
            text = safe_error_text(e)
            _log.warning("kill switch pending cancel failed: %s", text)
        return False

    def _note_drawdown_fill_hold(self, reached: bool, equity: float,
                                 hwm: float) -> None:
        if reached == self._drawdown_fill_hold:
            return
        self._drawdown_fill_hold = reached
        pct = accounting.drawdown_pct(equity, hwm)
        threshold = self.settings.risk.drawdown_kill_pct
        if reached:
            event = "drawdown_fill_hold"
            text = (f"DD {pct:.2f}% が閾値 {threshold}% 以上 — "
                    "新規の約定を止める (注文は維持)")
        else:
            event = "drawdown_fill_resumed"
            text = (f"DD {pct:.2f}% が閾値 {threshold}% 未満へ戻った — "
                    "約定判定を再開")
        try:
            self.activity.write(Category.SYSTEM, event, text)
        except Exception as e:  # noqa: BLE001 — 観測は best effort
            _log.warning("drawdown fill hold activity failed: %s",
                         safe_error_text(e))

    def _note_fill_guard_unavailable(self, text: str) -> None:
        if self._fill_guard_unavailable:
            return
        self._fill_guard_unavailable = True
        try:
            self.activity.write(
                Category.SYSTEM, "kill_switch_fill_guard_unavailable",
                f"{text} — この tick の約定を止める")
        except Exception as e:  # noqa: BLE001 — 観測は best effort
            _log.warning("fill guard activity failed: %s", safe_error_text(e))

    def _cancel_all_pending(self, now: datetime, *, reason: str, event: str,
                            why: str) -> None:
        """予約済み指値を「約定させてはいけない」状態で全取消しする共通経路。

        codex 1: current_account が陳腐化/欠損している場合、総リスク・
        レバレッジを再検証できないまま指値を約定させるのは fail-open。
        codex C-I1: equity<=0 (債務超過) も同じ — むしろこちらは口座値が
        分かっていて「維持できないと確定している」ぶん強い。どちらも
        全 pending_fill を取消し (取消結果が cancel_unknown になったものは
        そのまま新規発注停止に接続される)、この tick は約定処理をしない。

        `reason` は orders.close_reason に載る (取消理由が activity と DB の
        両方で区別できるよう、原因ごとに別の値を渡す)。
        """
        try:
            pending = orders.list_by_status(self.conn, S.PENDING_FILL)
        except Exception as e:  # noqa: BLE001 — 列挙の失敗で資金保護を止めない
            _log.warning("cancel_all_pending enumeration failed (%s): %s",
                         reason, safe_error_text(e))
            self._rate_held_pairs = set()  # 何が残ったか分からないので初めから
            return
        try:
            self._cancel_listed_pending(pending, reason=reason, event=event, why=why)
        finally:
            self._keep_rate_holds_of_pending_left()

    def _cancel_listed_pending(self, pending: list[dict], *, reason: str, event: str,
                               why: str) -> None:
        if pending:
            try:
                self.activity.write(
                    Category.SYSTEM, event,
                    f"{len(pending)} 件の pending_fill を取消 ({why})")
            except Exception as e:  # noqa: BLE001 — 観測の失敗で取消を止めない
                _log.warning("cancel_all_pending activity failed: %s",
                             safe_error_text(e))
        for row in pending:
            # N3: この関数は equity<=0 (債務超過 = SL/TP が最も要る状態) で
            # 呼ばれ、_protect_held より **前** に立つ。1 件の cancel_order
            # 例外で以降の取消と後続の資金保護が全部止まってはならない —
            # 注文単位で隔離する (_process_pending / _protect_held と
            # 同型パターン)。
            try:
                self.executor.cancel_order(row, reason=reason)
            except Exception as e:  # noqa: BLE001 — 他注文の取消を止めない
                text = safe_error_text(e)
                try:
                    self.activity.write(
                        Category.TRADE, "cancel_all_pending_error",
                        f"#{row['id']} {row['pair']}: {text} — 次 tick 再試行",
                        ref_id=str(row["id"]))
                except Exception as we:  # noqa: BLE001 — 観測の失敗で次の取消を止めない
                    _log.warning("cancel_all_pending activity failed: %s",
                                 safe_error_text(we))
                _log.warning("cancel_all_pending failed #%s: %s", row["id"],
                            text)

    def _keep_rate_holds_of_pending_left(self) -> None:
        """全取消の後、取消せた pair の換算不能の記録は初めからにする。取消せずに残った
        予約の記録は残し、同じ停止を tick ごとに書き直さない。"""
        try:
            left = {row["pair"] for row in
                    orders.list_by_status(self.conn, S.PENDING_FILL)}
        except Exception:  # noqa: BLE001 — 分からなければ初めからにする
            left = set()
        self._rate_held_pairs &= left

    def _maintain_reservations(self, now: datetime,
                               account: tuple[float, float]) -> bool:
        """口座変動で維持できなくなった指値予約を約定前に取消す (設計書 §5)。

        戻り値 (fix round 2): **True** = 通常終了 (超過なし、または
        解消できた/pending 無し)。**False** = 予約のある pair の換算レートが
        取れない場合 (予約は残す)、または cancel_order の例外で
        トリミングを中断した場合 — 呼び出し元 tick() は**この tick の
        fills_allowed を False にしなければならない**。

        以前は戻り値を持たず、except -> return (C1 の無限ループ回避) だけ
        していた。しかしそれだけだと、リスク超過と判定され取消対象に
        上がった予約が、cancel_order 失敗で PENDING_FILL に残ったまま
        fills_allowed=True の tick で _process_pending に処理され、
        到達バーがあれば約定してしまう fail-open 窓が開く (gate は予約
        約定経路では再実行されないため — レビュアー実測)。account 不明 /
        equity<=0 のときの 2 層構え (全 pending 取消 + fills_allowed=False)
        に揃え、`_protect_held` (資金保護) は影響を受けず通常どおり走る。
        """
        equity, _ = account
        if equity <= 0:
            # レビュー修正 6: equity<=0 だと notional/equity がゼロ除算になる。
            # codex C-I1: 呼び出し側 (tick) が equity<=0 を先に捌く
            # (全 pending 取消 + 約定スキップ) ので、ここは到達しない想定の
            # 保険。**「gate の fail closed に委ねる」は誤り**だった —
            # gate は新規発注時にしか走らず、予約済み指値の約定では
            # 再実行されない。ゼロ除算だけは常に避ける。
            return True
        risk = self.settings.risk
        # 設計書 §5: 1 回の予約再検証サイクル (この呼び出し全体、while ループ
        # を含む) 内でレートを固定する。呼び出しをまたいで使い回さない
        # (毎 tick 新規に作る) — 「予約再検証はその時点の現在レートで行う」
        # という運用方針と一貫させるため。
        inner_rate = self.executor.cycle_rate_fn(now)
        rates: dict[str, ConversionRate] = {}
        captured_at = self.executor.clock.now()
        captured_mono = self.executor.monotonic_fn()

        def cycle_rate(ccy: str) -> ConversionRate:
            rates[ccy] = inner_rate(ccy)
            return rates[ccy]

        if not self._hold_pairs_with_unavailable_rate(cycle_rate):
            # 換算できない予約を含む総リスクは測れない。集計・取消に進まず、この tick は
            # 約定させない。予約は残し、期限の規則に従わせる (正本 §6.1)
            return False
        ok = True
        while True:
            total_risk, notional, count = open_risk_and_notional(
                self.conn, self.executor.spec_fn, risk, cycle_rate,
                self.executor.last_spread_fn)
            within = (total_risk <= equity * risk.max_total_risk_pct / 100
                      and notional / equity <= risk.max_leverage
                      and count <= risk.max_positions)
            if within:
                self._reservation = _ReservationTotals(
                    total_risk, rates, captured_at, captured_mono)
                return ok
            pending = orders.list_by_status(self.conn, S.PENDING_FILL)
            if not pending:
                return ok  # 指値以外の超過は取消では解消できない
            newest = pending[-1]
            # C1 (fix round 1): この while True ループは「予約が 1 件
            # 減って条件を再評価する」進行を cancel_order の成功
            # (CANCELLING への遷移) に依存している。ここで try/except →
            # continue を当てると、cancel_order が同じ行で毎回 raise する
            # 限り同じ行を掴み続けて無限ループ (tick ハング) になる
            # (レビュアー実測)。他の隔離 site と異なり **return** して
            # この tick の予約トリミングを諦め、後続の _protect_held
            # (資金保護) に処理を渡す。
            try:
                if self.executor.cancel_order(newest, reason="reservation") is not S.CANCELLED:
                    # 結果が確定するまで超過を解消できたか判断できない。
                    return False
            except Exception as e:  # noqa: BLE001 — 資金保護 (SL/TP 監視) は
                # この関数の外で続く。ここで諦めるのは「予約トリミング」
                # だけであり、無限ループより安全側。
                text = safe_error_text(e)
                # I2 と同根の注意: cancel_order 内部の遷移が途中まで進んで
                # いた場合、この行は PENDING_FILL から外れている可能性が
                # あり (例: CANCELLING で停止)、その場合「次 tick 再試行」
                # は事実に反する (次 tick の走査対象から漏れうる)。ここでは
                # 断定を避け、事実 (この tick では打ち切った) だけを書く。
                self.activity.write(
                    Category.TRADE, "reservation_trim_error",
                    f"#{newest['id']} {newest['pair']}: {text} "
                    "— この tick の予約トリミングを打ち切り",
                    ref_id=str(newest["id"]))
                _log.warning("reservation trim failed #%s: %s",
                            newest["id"], text)
                # 新規 Important (fix round 2): False を返し、呼び出し元
                # tick() にこの tick の fills_allowed=False を委ねる
                # (上の docstring 参照)。
                return False

    def _hold_pairs_with_unavailable_rate(
            self, cycle_rate: Callable[[str], ConversionRate]) -> bool:
        """予約のある pair の換算レートを確かめる。全部取れたら True。

        取れない pair があれば False を返し、呼び出し元はこの tick の約定を止める。予約は
        取消さず、期限の規則に従わせる (正本 §6.1「不成立ならその足では約定させず注文は
        期限規則に従う」)。開場の直後は bridge の時刻規則が確かめられるまで気配が取れない
        ことがあり、取消すと期限内の指値が週明けに消える。

        `spec_fn(pair)` の例外はここでは保護しない (spec 自体が引けないのは換算不能と別の
        障害で、呼び出し元の広い except に委ねる)。`cycle_rate` は判断内の全レートの時刻の
        幅も検査するので、pair は `sorted()` の決定的な順で回し、幅を破った側の pair を
        記録に出す。記録は pair ごとに、取れなくなったときに 1 回だけ書く。
        """
        pairs = sorted({row["pair"]
                       for row in orders.list_by_status(self.conn,
                                                        S.PENDING_FILL)})
        # 予約の無くなった pair は外す。まだ確かめていない pair は、取れたことにしない
        held = self._rate_held_pairs & set(pairs)
        unavailable = False
        try:
            for pair in pairs:
                spec = self.executor.spec_fn(pair)   # 保護しない (docstring 参照)
                try:
                    cycle_rate(spec.quote_currency)
                    cycle_rate(spec.base_currency)
                except Exception as e:  # noqa: BLE001 — 換算不能は約定を止めるだけ
                    unavailable = True
                    if pair not in held:
                        text = safe_error_text(e)
                        self.activity.write(
                            Category.TRADE, "reservation_rate_unavailable",
                            f"{pair}: {text} — 約定を止める (予約は残し、期限の規則に従う)")
                        _log.warning("reservation rate unavailable for %s: %s",
                                    pair, text)
                        held.add(pair)
                else:
                    held.discard(pair)
        finally:
            self._rate_held_pairs = held
        return not unavailable

    def _day_close_deadline(self, opened: datetime, now: datetime,
                            before: timedelta) -> datetime:
        """`opened` に建てた day の建玉を閉じる期限。

        切替の窓は tick の間変わらないので 1 度だけ引く。読めなければ旧規則と新規則の
        早い方で閉じる (期限を延ばさない側に倒す)。
        """
        if self._day_close_window is None or self._day_close_window[0] != now:
            readable, window = True, None
            try:
                window = time_cutover.active_window(self.conn, now)
            except Exception as e:  # noqa: BLE001 — 保護を止めない
                readable = False
                text = safe_error_text(e)
                day = market_hours.trading_date(now)
                if day not in self._day_close_window_logged:
                    self._day_close_window_logged.add(day)
                    self.activity.write(
                        Category.TRADE, "day_close_window_unreadable",
                        f"切替の窓を読めない: {text} — 旧規則と新規則の早い方の"
                        "期限で day 建玉を閉じる", ref_id=day.isoformat())
                _log.warning("day close window unreadable: %s", text)
            self._day_close_window = (now, readable, window)
        _, readable, window = self._day_close_window
        return (time_cutover.day_close_deadline(window, opened, before) if readable
                else time_cutover.earliest_day_close_deadline(opened, before))

    def _protect_held(self, now: datetime) -> bool:
        """保有中の注文に、まだ判定していない足を時刻の順に当てる。全件が追いつけば True。

        口座 snapshot の有無・data の停止・約定の可否に関わらず必ず行う (資金保護)。
        追いつかない注文が残れば、新規のリスクを止める印を立てる。
        """
        if self._residual():
            self.executor.protection_behind = True
            return False
        caught_up = self._recover_fills(now)
        self._late_held_back = {
            row["pair"] for row in orders.list_by_status(self.conn, S.PROTECTION_PENDING)
            if row["filled_at"]}
        for row in orders.list_by_status(self.conn, S.OPEN):
            protected = self._protect(row, now)
            if not protected:
                self._late_held_back.add(row["pair"])
            caught_up = protected and caught_up
            if self._residual():
                break
        if not self._settle_late_bars(now):
            self.executor.protection_behind = True
            return False
        return caught_up

    def _late_bars(self) -> dict[str, list[Bar]]:
        if self._in_tick and self._late_snapshot is not None:
            return self._late_snapshot
        if self._in_tick and self._late_read_error is not None:
            raise self._late_read_error
        grouped: dict[str, list[Bar]] = {}
        try:
            for bar in self._late_bars_fn() if self._late_bars_fn is not None else ():
                if bar.interval == "1m":
                    grouped.setdefault(bar.symbol, []).append(bar)
        except Exception as exc:
            if self._in_tick:
                self._late_read_error = exc
            raise
        if self._in_tick:
            self._late_snapshot = grouped
        return grouped

    def _late_for(self, pair: str) -> Sequence[Bar]:
        """読めなければ記録して送出する。保護を続けるか決済を断るかは呼び出し側が決める。"""
        try:
            return self._late_bars().get(pair, ())
        except Exception as exc:  # noqa: BLE001
            self._late_error("*", exc)
            raise

    def _late_error(self, pair: str, exc: Exception) -> None:
        text = safe_error_text(exc)
        failure = (type(exc), text)
        if self._late_errors.get(pair) == failure:
            return
        self._late_errors[pair] = failure
        try:
            self.activity.write(Category.TRADE, "late_bar_settle_error",
                                f"{pair}: {text} — 後着足を残して次 tick 再試行", ref_id=pair)
        except Exception:
            _log.warning("late bar settle error activity failed: %s", pair)

    def _settle_late_bars(self, now: datetime) -> bool:
        """食い違いを記録して後着足を消費する。後着足を読めなければ False。"""
        if self._residual() or self._late_bars_fn is None:
            return True
        try:
            grouped = self._late_bars()
        except Exception as exc:
            self._late_error("*", exc)
            return False
        self._late_errors = {pair: error for pair, error in self._late_errors.items()
                             if pair in grouped}
        source = self._storage_source()
        for pair, bars in grouped.items():
            if self._residual():
                return True
            if pair in self._late_held_back:
                continue
            try:
                overlapping = orders.list_overlapping(
                    self.conn, [pair], min(b.ts for b in bars),
                    max(b.ts for b in bars) + self.protection.width)
                differences = [d for row in overlapping
                               for d in self.protection.late_differences(row, now)]
                try:
                    self.conn.execute("BEGIN IMMEDIATE")
                    order_uncertainties.add(self.conn, differences, source, detected_at=now)
                    outage_facts.delete_late_bars(
                        self.conn, source, [(b.symbol, b.interval, b.ts) for b in bars])
                    self.conn.commit()
                except BaseException:
                    rollback_or_block(self.conn)
                    raise
            except Exception as exc:
                self._late_error(pair, exc)
                continue
            self._late_errors.pop(pair, None)
            for difference in differences:
                kind = order_uncertainties.KIND_TEXT[difference.kind]
                decided = "約定" if difference.kind == KIND_LIMIT else "決済"
                if difference.decided_price is None and difference.decided_at is None:
                    recorded = f"保存済みの{decided}は無い"
                else:
                    at = (bar_label(difference.decided_at)
                          if difference.decided_at is not None else "不明")
                    recorded = f"保存済みの{decided} 価格 {difference.decided_price}、時刻 {at}"
                try:
                    self.activity.write(
                        Category.TRADE, "late_bar_uncertain",
                        f"#{difference.order_id} {pair}: 足 {bar_label(difference.bar.ts)} "
                        f"{kind} — {recorded}",
                        ref_id=str(difference.order_id))
                except Exception as exc:
                    _log.warning("late bar activity failed #%s: %s",
                                 difference.order_id, safe_error_text(exc))
        return True

    def _recover_fills(self, now: datetime) -> bool:
        """約定の途中で落ちた注文を保有中に進める。約定は済んでいるので、保護に載せる。"""
        recovered = True
        for row in orders.list_by_status(self.conn, S.PROTECTION_PENDING):
            if not row["filled_at"]:
                continue
            try:
                transitions.transition(self.conn, row["id"], S.OPEN, now)
            except Exception as e:  # noqa: BLE001 — 他の注文の保護を止めない
                recovered = False
                self.executor.protection_behind = True
                _log.warning("fill recovery failed #%s: %s", row["id"], safe_error_text(e))
                continue
            self.activity.write(Category.TRADE, "protection_pending_recovered",
                                f"#{row['id']} {row['pair']}: 約定の途中で止まっていた注文を"
                                "保有中に進めた", ref_id=str(row["id"]))
        return recovered

    def _protect(self, row: dict, now: datetime) -> bool:
        """注文 1 件の保護。失敗しても他の注文を止めず、水位を進めないので次の tick に
        同じ足から判定し直す。架空の価格では決済しない。"""
        failure = ("exit_check_error", row["id"])
        try:
            protected = self._apply_protection(row, now)
            self._failure_reports.recovered(failure)
        except Exception as e:  # noqa: BLE001 — 他注文の保護を止めない
            protected = False
            if self._failure_reports.due(failure, now, type(e).__name__):
                text = safe_error_text(e)
                # 注入された activity が例外を投げても、残りの注文の保護は止めない
                try:
                    self.activity.write(
                        Category.TRADE, "exit_check_error",
                        f"#{row['id']} {row['pair']}: {text} — 次 tick 再試行",
                        ref_id=str(row["id"]))
                except Exception as write_err:  # noqa: BLE001
                    _log.warning("activity write failed (exit_check_error) #%s: %s",
                                 row["id"], safe_error_text(write_err))
                _log.warning("exit check failed #%s: %s", row["id"], text)
        if not protected:
            self.executor.protection_behind = True
            self._bars_unapplied = True
        self._progress()
        return protected

    def _apply_protection(self, row: dict, now: datetime) -> bool:
        """到着済みの足に追いついたか。"""
        # spec を引けない注文は、判定する足が無くても失敗にする (新しい判断を止める)
        self.executor.spec_fn(row["pair"])
        look = self.protection.held(row, now)
        if look.plan.action is not None:
            return self._close_by_rule(row, look, look.plan.action, now) is S.CLOSED
        if look.progress:
            order_protection.advance(self.conn, row["id"], now=now, **look.progress)
        if look.more:
            return False
        self._close_at_quote_if_due(row, look, now)
        return not look.late_unread

    def _close_by_rule(self, row: dict, look: Look, close: Close, now: datetime) -> S:
        """規則で決まった価格で決済する。証拠は決済の開始と同時に確定する。"""
        status = self.executor.close_order(row, close.price, reason=close.reason, record={
            **look.progress, "deadline_at": look.deadline, "close_price_at": close.price_at,
            "close_price": close.price, "close_reason": close.reason,
            "close_basis": close.basis})
        delay = now - close.price_at
        if close.basis == BASIS_QUOTE:
            note = "期限の足が届かず、いまの気配で決済した"
        elif close.basis not in (BASIS_BAR, BASIS_DEADLINE):
            note = "期限の足が欠けていたので、次に届いた足の始値で決済した"
        elif delay >= self.protection.width + _LATE_CLOSE:
            note = "過ぎた足の判定で決済した"
        else:
            return status
        if status is not S.CLOSED:
            note += " (決済の結果は未確定)"
        self.activity.write(
            Category.TRADE, "protection_close_late",
            f"#{row['id']} {row['pair']} {close.reason}: {note} "
            f"(価格の時刻 {bar_label(close.price_at)}、処理 {bar_label(now)}、"
            f"遅れ {int(delay.total_seconds() // 60)} 分)", ref_id=str(row["id"]))
        return status

    def _close_at_quote_if_due(self, row: dict, look: Look, now: datetime) -> None:
        """期限を過ぎても期限以後の足が 1 本も届かない day の建玉を、実際の気配で決済する。

        取得済みの足は全部判定し終えている。気配も無ければ保有のまま待つ。"""
        if (look.deadline is None or now < look.deadline + _DEADLINE_WAIT
                or not self.live_quote_close or not market_hours.is_market_open(now)):
            return
        try:
            q = self.executor.quote_fn(row["pair"])
            if q.ts < look.deadline:
                raise ValueError(f"quote is older than the deadline: {q.ts.isoformat()}")
            price = self._exit_price_from(q, row)
        except Exception as e:  # noqa: BLE001 — 架空価格・期限より前の価格で閉じない
            key = (row["id"], look.deadline)
            if key not in self._day_close_deferred:
                self._day_close_deferred.add(key)
                self.activity.write(Category.TRADE, "day_close_deferred",
                                    f"{row['pair']}: {safe_error_text(e)}",
                                    ref_id=str(row["id"]))
            return
        self._close_by_rule(row, look, Close(REASON_DAY, price, q.ts, BASIS_QUOTE), now)

    def cancel_close_only_limits(self) -> None:
        """決済だけの通貨の、約定待ちの指値を取り消す。取り消せなければ次の tick でまた試す。"""
        if not self.close_only_pairs:
            return
        try:
            pending = [row for row in orders.list_by_status(self.conn, S.PENDING_FILL)
                       if row["pair"] in self.close_only_pairs]
        except Exception as e:  # noqa: BLE001 — 保護を止めない
            _log.warning("close-only limits unreadable: %s", safe_error_text(e))
            return
        self._cancel_listed_pending(
            pending, reason="close_only_pair", event="close_only_cancel_pending",
            why="pairs に無い決済だけの通貨")

    def _cancel_stopped_limits(self) -> None:
        """配備されていない戦略と、使う指標の配備が無い戦略の指値を取り消し、この tick で
        約定させてよい指値を決める。

        出所か配備を確かめられない指値は、取り消さず約定もさせない。paper だけの保証
        (broker に残る指値の照合は持たない)。"""
        if self.strategy_standing is None or type(self.executor.broker) is not PaperBroker:
            return
        self._source_cleared = set()    # 途中で失敗したら、残りは約定させない
        standings: dict[str, str] = {}

        def standing(name: str) -> str:
            if name not in standings:
                standings[name] = self.strategy_standing(name)
            return standings[name]

        try:
            pending = orders.list_by_status(self.conn, S.PENDING_FILL)
        except Exception as e:  # noqa: BLE001 — 保護を止めない
            _log.warning("stopped strategy limits unreadable: %s", safe_error_text(e))
            return
        for row in pending:
            try:
                source = order_sources.order_source(self.conn, row["intent_id"])
                found: set[str] = set()
                unconfirmed: set[str] = set()
                gone: set[str] = set()
                for name, content_hash in source.versions:
                    state, stopped = self._version_standing(name, content_hash, standing)
                    found.add(state)
                    gone.update(stopped)
                    if state != order_sources.STOPPED:
                        unconfirmed.add(name)
                if source.unknown is None and (
                        not found or order_sources.DEPLOYED in found):
                    self._source_cleared.add(row["id"])
                elif found == {order_sources.STOPPED}:
                    note = f"indicator: {','.join(sorted(gone))}" if gone else None
                    self.executor.cancel_order(
                        row, reason="strategy_stopped", **({"note": note} if note else {}))
                else:
                    cause = source.unknown or ",".join(sorted(unconfirmed))
                    self._note_fill_skip(
                        row, f"strategy deployment unconfirmed ({cause})")
            except Exception as e:  # noqa: BLE001 — 他の注文と建玉の保護を止めない
                text = safe_error_text(e)
                _log.warning("stopped strategy limit failed #%s: %s", row["id"], text)
                try:
                    self.activity.write(
                        Category.TRADE, "stopped_limit_error",
                        f"#{row['id']} {row['pair']}: {text} — 次 tick 再試行",
                        ref_id=str(row["id"]))
                except Exception as write_err:  # noqa: BLE001
                    _log.warning("activity write failed (stopped_limit_error): %s",
                                 safe_error_text(write_err))
            self._progress()
            if self._residual():
                return

    def _version_standing(self, name: str, content_hash: str,
                          standing: Callable[[str], str]) -> tuple[str, list[str]]:
        """signal を出した版の配備の状態と、配備が無い指標の名前。版の一致は問わない。"""
        own = standing(name)
        if own == order_sources.STOPPED:
            return own, []
        used = self._indicator_deps_read.get((name, content_hash))
        if used is None and self.indicator_deps is not None:
            used = self.indicator_deps(name, content_hash)
            if used is not None:
                self._indicator_deps_read[(name, content_hash)] = used
        if used is None:
            return order_sources.UNKNOWN, []
        states = {indicator: standing(indicator) for indicator in sorted(used)}
        gone = [i for i, state in states.items() if state == order_sources.STOPPED]
        if gone:
            return order_sources.STOPPED, gone
        if own == order_sources.UNKNOWN or order_sources.UNKNOWN in states.values():
            return order_sources.UNKNOWN, []
        return order_sources.DEPLOYED, []

    def _process_pending(self, now: datetime) -> None:
        """約定待ちの指値に、まだ判定していない足を時刻の順に当てる。

        約定を許していない tick でも水位は進める (後から許しても、その足では約定しない)。
        1 注文の失敗は、その注文だけを見送る。
        """
        for row in orders.list_by_status(self.conn, S.PENDING_FILL):
            try:
                self._advance_pending(row, now)
            except Exception as e:  # noqa: BLE001 — 他の注文を止めない
                text = safe_error_text(e)
                self.activity.write(Category.TRADE, "limit_fill_error",
                                    f"#{row['id']} {row['pair']}: {text} "
                                    "— 次 tick 再試行", ref_id=str(row["id"]))
                _log.warning("limit fill failed #%s: %s", row["id"], text)
            self._progress()
            if self._residual():
                return

    def _advance_pending(self, row: dict, now: datetime) -> None:
        since = self._fills_open_since
        expires = datetime.fromisoformat(row["expires_at"]) if row["expires_at"] else None
        overdue = expires is not None and now > expires
        # 約定しえない注文と、期限から十分に待った注文は、まだ届かない足を待たない
        give_up = overdue and (since is None or now > expires + _DEADLINE_WAIT)
        if self._source_cleared is not None and row["id"] not in self._source_cleared:
            # 水位を進めないので、確かめられた後に同じ足から判定する
            if give_up:
                self._expire_limit(row, now)
            return
        try:
            look = self.protection.pending(
                row, now, expires_at=expires,
                may_fill=lambda bar, price: (since is not None and bar.ts >= since
                    and not self._suppress_fill(row, bar, now)
                    and self._may_fill_rechecked(row, bar, price, now)))
        except Exception:
            if give_up:
                self._expire_limit(row, now)
                return
            raise
        action = look.plan.action
        # 届いている足が残るうちは、期限を過ぎていても先に全部を判定する
        unread = look.more and since is not None
        if isinstance(action, Fill):
            self._fill_limit(row, look, action, now)
        elif isinstance(action, Expire) or (give_up and not unread) or (
                overdue and self.protection.covers(look, expires)):
            self._expire_limit(row, now)
        elif look.progress:
            order_protection.advance(self.conn, row["id"], now=now, **look.progress)

    def _fill_limit(self, row: dict, look: Look, fill: Fill, now: datetime) -> None:
        """約定を記録と同時に確定し、同じ足から続けて保護を判定する。"""
        filled = transitions.transition_with_record(
            self.conn, row["id"],
            [(S.PROTECTION_PENDING, {"avg_fill_price": fill.price,
                                     "filled_quantity": row["quantity"],
                                     "remaining_quantity": 0.0,
                                     "filled_at": now.isoformat(),
                                     "fill_quote_rate": self._fill_rates.pop(row["id"], None)}),
             (S.OPEN, {})], now,
            record={**look.progress, **self.protection.limit_fill(fill.bar)})
        self._unsettled_fill = (now, fill.bar.ts + self.protection.width)
        note = self._fill_spread_notes.get(row["id"])
        self.activity.write(Category.TRADE, "limit_filled",
                            f"{row['pair']} @{fill.price}" + (f" ({note})" if note else ""),
                            ref_id=str(row["id"]))
        if not self._protect(filled, now):
            # 口座の値を信用できなくなったので、次に許した tick から数え直す
            self._fills_open_since = None

    def _daily_fill_hold(self, now: datetime, equity: float) -> bool:
        """日次損失で指値の約定を止めるか。止め始めと解除を、約定待ちがあるときだけ記録する。"""
        try:
            reasons = risk_gate.daily_loss_reasons(
                accounting.daily_start_equity(self.conn, now), equity, self.settings.risk)
        except Exception as e:  # noqa: BLE001 — 基準を読めない間も、保護と期限の処理は続ける
            _log.warning("daily start equity unavailable: %s", safe_error_text(e))
            reasons = ["daily start equity unavailable (fail closed)"]
        pending = orders.list_by_status(self.conn, S.PENDING_FILL)
        reason = "; ".join(reasons) if reasons and pending else None
        if pending and bool(reason) != self._daily_held:
            self.activity.write(
                Category.TRADE, "limit_fill_held" if reason else "limit_fill_released",
                f"{reason} — 指値の約定を止める (注文は残す)" if reason
                else "日次損失による指値の約定の停止を解除")
        self._daily_held = reason is not None
        self.limit_fill_hold_reason = reason
        return bool(reasons)

    def _may_fill_rechecked(self, row: dict, bar: Bar, price: float, now: datetime) -> bool:
        """指値に届いた足で約定させてよいか。発注の後に変わり得る資金の制約を見直す。

        口座の値は今のものなので、離れた時刻の足には当てない。確かめられなければ約定させない。"""
        try:
            reasons = self._fill_reject_reasons(row, bar.ts + self.protection.width, price, now, bar=bar)
        except Exception as e:  # noqa: BLE001
            _log.warning("limit fill recheck failed #%s: %s", row["id"], safe_error_text(e))
            reasons = ["fill recheck unavailable"]
        for reason in reasons:
            self._note_fill_skip(row, reason)
        return not reasons

    def _fill_reject_reasons(self, row: dict, filled_at: datetime, price: float,
                             now: datetime, *, bar: Bar | None = None) -> list[str]:
        # 取消しに失敗して残った指値からも、新しい建玉を作らない
        if row["pair"] in self.close_only_pairs:
            return ["close-only pair"]
        risk, horizon = self.settings.risk, Horizon(row["horizon"])
        if self._unsettled_fill is not None:
            return ["another limit filled and the account snapshot does not include it yet"]
        if has_unresolved_unknown(self.conn):
            return ["unresolved unknown orders exist"]
        if risk_gate.friday_cutoff(horizon, filled_at, risk):
            return ["friday swing cutoff"]
        if accounting.is_stale(filled_at, now):
            return ["fill bar too old"]
        spec = self.executor.spec_fn(row["pair"])
        rule = risk.pair_rules.get(row["pair"])
        # 再生は足の値を使い、本番は先取りした気配が無ければ見送る。
        live = isinstance(self.fill_quotes, PrefetchedQuotes)
        quote = self._fill_quote(row["pair"]) if live else None
        if live and quote is None:
            return ["quote unavailable"]
        spread, source = (sizing.effective_spread(quote, rule, spec) if live else
                          (0.0, sizing.SPREAD_CONFIGURED) if rule is None else
                          sizing.select_spread(None, rule, spec) if bar is None else
                          sizing.bar_spread(bar, rule, spec))

        def noted(reason: str) -> str:
            return sizing.with_spread(reason, spread, source, spec)

        reasons = risk_gate.entry_reasons(
            pair=row["pair"], direction=Direction(row["direction"]), entry=price,
            sl=row["stop_loss"], tp=row["take_profit"], spec=spec, risk=risk,
            spread=spread)
        if reasons:
            return [noted(r) if r.startswith("rr ") else r for r in reasons]
        account = accounting.current_account(self.conn, now)
        if account is None:
            return ["no fresh account snapshot"]
        reservation = None
        if live or source != sizing.SPREAD_CONFIGURED:
            reservation = self._usable_reservation()
            if reservation is None or spec.quote_currency not in reservation.rates:
                return ["reservation rates unavailable or stale"]
            rate = reservation.rates[spec.quote_currency]
        else:
            rate = self.executor.cycle_rate_fn(now)(spec.quote_currency)
        if sizing.exceeds_trade_risk(
                quantity=row["quantity"], equity=account[0], entry_price=price,
                stop_loss=row["stop_loss"], horizon=horizon, pair=row["pair"], spec=spec,
                risk=risk, account_currency=self.settings.account_currency,
                quote_to_account=rate, spread=spread):
            return [noted("per trade risk exceeds limit")]
        if source != sizing.SPREAD_CONFIGURED:
            # 予約の見直しは設定値で数えているので、この予約の分を約定候補の分に差し替える
            reserved = order_risk(
                row, entry=row["requested_price"] or 0.0,
                spread=rule.assumed_spread_pips * spec.pip_size, spec=spec,
                risk=risk, rate_value=rate.value)
            candidate = order_risk(row, entry=price, spread=spread, spec=spec,
                                   risk=risk, rate_value=rate.value)
            total = reservation.total_risk - reserved + candidate
            cap = account[0] * risk.max_total_risk_pct / 100
            if not total <= cap:
                return [noted(f"total risk {total:.0f} > cap {cap:.0f}")]
        if live:
            self._fill_spread_notes[row["id"]] = sizing.spread_text(spread, source, spec)
        self._fill_rates[row["id"]] = rate.value
        return []

    def _fill_quote(self, pair: str) -> Quote | None:
        """先取りした気配。無い・古い・壊れているときは None。"""
        got = self.fill_quotes.get(pair)
        if got is None:
            return None
        quote, captured_at, captured_mono = got
        try:
            now = self.executor.clock.now()
            validate_quote(quote, now, self.settings.datafeed.freshness_max_min)
        except Exception as e:  # noqa: BLE001 — 検査できない気配は使わない
            _log.warning("fill quote unusable for %s: %s", pair, safe_error_text(e))
            return None
        if quote.symbol != pair:
            _log.warning("fill quote unusable for %s: symbol %s", pair, quote.symbol)
            return None
        if not self._still_current(now, captured_at, captured_mono):
            _log.warning("fill quote for %s is past the age limit", pair)
            return None
        return quote

    def _still_current(self, now: datetime, captured_at: datetime,
                       captured_mono: float) -> bool:
        """取得からの経過が上限内か。壁時計は戻り得るので単調時計でも測り、
        壁時計が取得時より前を指すときも使わない。"""
        limit = self.settings.worker.snapshot_max_age_sec
        wall = (now - captured_at).total_seconds()
        return (0 <= wall <= limit
                and self.executor.monotonic_fn() - captured_mono <= limit)

    def _usable_reservation(self) -> _ReservationTotals | None:
        """予約の見直しの値がまだ使えるか。外れていても取り直さない。"""
        reservation = self._reservation
        if reservation is None:
            return None
        now = self.executor.clock.now()
        if not self._still_current(now, reservation.captured_at,
                                   reservation.captured_mono):
            _log.warning("reservation rates are past the age limit")
            return None
        try:
            validate_rate_snapshot(
                reservation.rates.values(), now,
                freshness_max_min=self.settings.datafeed.freshness_max_min,
                max_skew_min=self.settings.datafeed.conversion_skew_max_min)
        except Exception as e:  # noqa: BLE001 — 検査できないレートは使わない
            _log.warning("reservation rates unusable: %s", safe_error_text(e))
            return None
        return reservation

    def _note_fill_skip(self, row: dict, reason: str) -> None:
        """(注文, 理由) ごとに 1 回だけ記録する。数字つきの理由は数字を除いて数える。"""
        rule = next((prefix for prefix in (
                         "sl distance", "rr ", "per trade risk exceeds limit",
                         "total risk ")
                     if reason.startswith(prefix)), reason)
        key = (row["id"], rule)
        if key not in self._fill_skip_notices:
            self.activity.write(Category.TRADE, "limit_fill_skipped",
                                f"#{row['id']} {row['pair']}: {reason} — 約定を見送り (注文は残す)",
                                ref_id=str(row["id"]))
            self._fill_skip_notices.add(key)

    def _suppress_fill(self, row: dict, bar: Bar, now: datetime) -> bool:
        """足 `[bar.ts, bar.ts + 足幅]` が指標回避帯と交差するなら、約定させない。

        注文は cancel せず期限も延ばさない。
        帯は足の区間だけで決め、`now` を使わない。通知は order × 連結成分で 1 回
        (成分は event を共有する限り同じ)。判定、保存、通知のどれかが例外を出したときは
        この足を約定させず (fail-closed)、(order, 運用日) ごとに 1 回だけ warning を出す。
        `limit_fill_error` は書かない。
        """
        if self.econ_window is None or self.pair_currencies is None:
            return False
        currencies = self.pair_currencies.get(row["pair"])
        if currencies is None:
            return False
        try:
            return self._judge_band(row, bar, now, currencies)
        except Exception as e:  # noqa: BLE001 — 判定できない足は約定させない (fail-closed)
            self._log_band_error_once(row, now, e)
            return True

    def _judge_band(self, row: dict, bar: Bar, now: datetime, currencies) -> bool:
        components = econ_events.bar_components(
            self.conn, bar.ts, bar.ts + self.protection.width, settings=self.econ_window,
            currencies=currencies)
        if not components:
            return False
        key = alert_state.limit_suppress_key(row["id"])
        before = band_notice.load(alert_state.get(self.conn, key))
        records = before
        fresh: list = []
        for component in components:
            records, notify = band_notice.record_suppression(
                records, component.id, (e.id for e in component.events))
            if notify:
                fresh.append(component)
        if records != before:
            alert_state.set(self.conn, key, band_notice.dump(records), now=now)
        for component in fresh:
            self.activity.write(
                Category.TRADE, "limit_fill_suppressed_econ_window",
                f"#{row['id']} {row['pair']}: 指標回避帯 (成分 {component.id}) "
                f"と足 {bar_label(bar.ts)} が交差 — 約定を見送り (注文は維持)",
                ref_id=str(row["id"]))
        return True

    def _log_band_error_once(self, row: dict, now: datetime, exc: Exception) -> None:
        """帯判定・通知の例外で足の約定を見送っていることを、(order, 運用日) ごとに 1 回だけ
        技術ログの warning に出す。activity の語は増やさない。"""
        day = market_hours.trading_day_start(now).isoformat()
        self._band_error_logged = {k for k in self._band_error_logged if k[1] == day}
        key = (row["id"], day)
        if key in self._band_error_logged:
            return
        self._band_error_logged.add(key)
        _log.warning("limit fill held: band judgement failed #%s %s day=%s: %s",
                     row["id"], row["pair"], day, safe_error_text(exc))

    def _refresh_suppressed_count(self) -> None:
        try:
            live = {r["id"] for r in orders.list_by_status(self.conn, S.PENDING_FILL)}
            self._fill_skip_notices = {k for k in self._fill_skip_notices if k[0] in live}
            if not live:
                self.limit_fill_hold_reason = None
                self._daily_held = False
            self.suppressed_limit_count = self._prune_limit_suppress()
        except Exception as e:  # noqa: BLE001 — 観測の更新で資金保護を止めない
            _log.warning("limit suppress state refresh failed: %s", safe_error_text(e))

    def _prune_limit_suppress(self) -> int:
        """約定待ちでなくなった order の抑止通知状態を消し、残りの件数を返す。"""
        keys = alert_state.keys_with_prefix(self.conn, alert_state.LIMIT_SUPPRESS_PREFIX)
        if not keys:
            return 0
        live = {alert_state.limit_suppress_key(r["id"])
                for r in orders.list_by_status(self.conn, S.PENDING_FILL)}
        kept = 0
        for key in keys:
            if key in live:
                kept += 1
            else:
                alert_state.delete(self.conn, key)
        return kept

    def _offsets_for(self, bar: Bar) -> tuple[float, float]:
        spec = self.executor.spec_fn(bar.symbol)
        rule = self.settings.risk.pair_rules.get(bar.symbol)
        spread, _ = sizing.bar_spread(
            bar, rule, spec, fallback=self._spread_for(bar.symbol) if rule is None and bar.spread is None else 0.0)
        return price_offsets(self.bar_source, spread)

    def _spread_for(self, pair: str) -> float:
        """設定の無い銘柄を保護するときの代用値 (価格単位)。"""
        return protection_spread(pair, self.executor.spec_fn(pair), self.settings.risk,
                                 self.executor.last_spread_fn)


_WEEKDAY_NAMES = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4,
                  "Sat": 5, "Sun": 6}
DAILY_AT_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
WEEKLY_AT_RE = re.compile(r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun) "
                            r"([01]\d|2[0-3]):([0-5]\d)$")


def latest_scheduled_occurrence(
    now: datetime, *, cadence: str, at: str, display_timezone: str,
) -> datetime:
    """`now` 以下 (inclusive) で最新の scheduled occurrence を返す
    (設計書 §3.1 第1文)。`at` は表示 TZ での局所時刻として解釈する。

    **検収 B1 (2026-08-22)**: 戻り値は **display_timezone の aware
    datetime**。以前は末尾で `now.tzinfo or tz` へ戻していたため、`now`
    が UTC (本番の `SystemClock.now()`) で `display_timezone` が非 UTC
    (本番 `config/settings.yaml.example` の既定 `Asia/Tokyo`) のとき、
    `period_key_of` が「local occurrence の属する period」ではなく
    「UTC レンダリング時刻の period」を返し period key が 1 period ずれて
    いた (daily cadence では毎日、weekly でも一部の `at` でずれる)。
    `period_key_of` は必ずこの関数の戻り値 (display TZ の aware datetime)
    から period key を切ること。

    `now` が naive (tzinfo なし) だと `astimezone()` は暗黙にシステムの
    ローカル TZ で解釈してしまう (B4 で実際に踏んだ罠)。period key の
    誤り = wave 行の二重消費/取りこぼしに直結するため、naive `now` は
    fail closed で `ValueError` にする。
    """
    if now.tzinfo is None:
        raise ValueError(
            "latest_scheduled_occurrence: now must be tz-aware "
            "(naive datetime would be interpreted using the system's "
            "local timezone, which is fail-open for period-key correctness)")
    tz = ZoneInfo(display_timezone)
    now_local = now.astimezone(tz)
    if cadence == "daily":
        m = DAILY_AT_RE.fullmatch(at)
        if not m:
            raise ValueError(f"invalid 'at' format for daily cadence: {at!r}")
        hh, mm = int(m.group(1)), int(m.group(2))
        candidate = now_local.replace(hour=hh, minute=mm, second=0,
                                      microsecond=0)
        if candidate > now_local:
            candidate = candidate - timedelta(days=1)
        return candidate
    if cadence == "weekly":
        m = WEEKLY_AT_RE.fullmatch(at)
        if not m:
            raise ValueError(f"invalid 'at' format for weekly cadence: {at!r}")
        weekday = _WEEKDAY_NAMES[m.group(1)]
        hh, mm = int(m.group(2)), int(m.group(3))
        days_back = (now_local.weekday() - weekday) % 7
        candidate = (now_local - timedelta(days=days_back)).replace(
            hour=hh, minute=mm, second=0, microsecond=0)
        if candidate > now_local:
            candidate = candidate - timedelta(days=7)
        return candidate
    raise ValueError(f"unknown cadence: {cadence!r}")


def period_key_of(occurrence: datetime, *, cadence: str) -> str:
    """weekly = ISO 週 'YYYY-Www'、daily = 'YYYY-MM-DD' (設計書 §3.1)。"""
    if cadence == "daily":
        return occurrence.date().isoformat()
    if cadence == "weekly":
        iso = occurrence.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    raise ValueError(f"unknown cadence: {cadence!r}")


@dataclass(frozen=True)
class ScheduledPeriod:
    """改善の予定期。`occurrence` は表示 TZ の aware datetime。"""
    occurrence: datetime
    period_key: str


def scheduled_period(settings: Settings, now: datetime) -> ScheduledPeriod:
    """`now` 時点で最新の改善予定時刻とその期キーを 1 箇所で導く。
    supervisor の起動判定と初期設定の消費印は必ずこれを通す。"""
    s = settings.schedule
    occurrence = latest_scheduled_occurrence(
        now, cadence=s.improve, at=s.improve_at,
        display_timezone=settings.display_timezone)
    return ScheduledPeriod(
        occurrence=occurrence,
        period_key=period_key_of(occurrence, cadence=s.improve))


def _busy_text(result: SubmitResult) -> str:
    if result.reason == "running" and result.busy_elapsed_sec is not None:
        return f"running {result.busy_elapsed_sec / 60:.1f} min"
    return str(result.reason)
