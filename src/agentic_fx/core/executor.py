"""Executor — intent の全件記録・origin 検証・gate・発注経路 (設計書 §5)。"""
from __future__ import annotations

import math
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Protocol

from agentic_fx._safe_error import safe_error_text
from agentic_fx.activity import ActivityLog, Category
from agentic_fx.config import Settings
from agentic_fx.core import accounting, transitions
from agentic_fx.core.app_state_health import SETTINGS_HOLD_STATE, UNAVAILABLE_STATE
from agentic_fx.core.contracts import (
    Action, BrokerResult, Clock, ConversionRate, InstrumentSpec, Origin,
    OrderStatus as S, Quote, TradeIntent,
)
from agentic_fx.core.notifier import Notifier
from agentic_fx.core.paper_broker import PaperBroker, compute_pnl
from agentic_fx.core.protection_reader import ProtectionReader
from agentic_fx.core.paper_dd import DDPolicy, PaperDDHealth, validate_policy
from agentic_fx.core.risk_gate import GateContext, evaluate
from agentic_fx.core.sizing import (BID_ASK_SOURCES, _SPREAD_TOLERANCE_PIPS,
                                    exit_price, fill_sides, spread_text)
from agentic_fx.datafeed.health import DataUnhealthy, validate_quote
from agentic_fx.store import intents as intents_store
from agentic_fx.store import missions as missions_store
from agentic_fx.store import orders
from agentic_fx.store.state import DurabilityUncertain, StateStore

# broker 上で存在を否定できない全状態 (保守的にリスク予約へ算入)
_EXPOSURE = (S.OPEN, S.PENDING_FILL, S.PROTECTION_PENDING, S.SUBMITTING,
             S.SUBMITTED, S.CLOSING, S.CANCELLING, S.SUBMIT_UNKNOWN,
             S.CANCEL_UNKNOWN, S.CLOSE_UNKNOWN)
# レビュー修正 (Task 10 fix 2): CLOSING は「broker 側は close 済みかもしれないが
# DB 未確定」の状態であり、quote 障害等で滞留しうる。これを「未解決」扱いから
# 除外すると gate が新規発注を許可し続けてしまうため、SUBMIT/CANCEL/CLOSE の
# unknown と同じ扱いにする (has_unresolved_unknown に含める)。
# 発注・取消は core_lock の中で終わるので、外から見える SUBMITTING・SUBMITTED・CANCELLING は
# 落ちたか書込みに失敗した注文。照合へ移せていない間も新規を止める。
_UNKNOWN = (S.SUBMIT_UNKNOWN, S.CANCEL_UNKNOWN, S.CLOSE_UNKNOWN, S.CLOSING,
            S.SUBMITTING, S.SUBMITTED, S.CANCELLING)


# pair -> 最後に受け取った実際の spread (価格単位)。無ければ None
LastSpreadFn = Callable[[str], float | None]


def _always_ready() -> str:
    return "ready"


def order_risk(row: dict, *, entry: float, spread: float, spec: InstrumentSpec,
               risk, rate_value: float) -> float:
    """注文 1 件の損失額 (口座通貨)。"""
    qty = row["quantity"] or 0.0
    return (abs(entry - (row["stop_loss"] or entry)) + spread) \
        * spec.contract_size * qty * rate_value \
        + risk.commission_per_lot * qty


def _no_last_spread(_pair: str) -> float | None:
    return None


def protection_spread(pair: str, spec: InstrumentSpec, risk,
                      last_spread_fn: LastSpreadFn) -> float:
    """既存の注文に使う spread (価格単位)。設定値が無ければ最後に受け取った実際の値、
    それも無ければ 0。"""
    rule = risk.pair_rules.get(pair)
    if rule is not None:
        return rule.assumed_spread_pips * spec.pip_size
    last = last_spread_fn(pair)
    return 0.0 if last is None else last


def open_risk_and_notional(
        conn: sqlite3.Connection, spec_fn: Callable[[str], InstrumentSpec],
        risk, rate_fn: Callable[[str], ConversionRate],
        last_spread_fn: LastSpreadFn = _no_last_spread,
) -> tuple[float, float, int]:
    """既存の予約・建玉の総リスク・総 notional (いずれも口座通貨建て)。

    設計書 §5「口座通貨と換算」: 損失・リスク額はクォート通貨建てなので
    `rate_fn(spec.quote_currency)` で口座通貨へ換算する。commission_per_lot
    は口座通貨建て (config で明記) のため換算しない。notional はベース通貨の
    想定元本 (`qty × contract_size`、価格は掛けない) を
    `rate_fn(spec.base_currency)` で換算する。`rate_fn` は呼び出し側が
    1 回の判断 (gate 評価・予約再検証サイクル) 内で固定したスナップショット
    (同一通貨は 1 回だけ取得) を渡すこと — ここでは呼び出し回数を制御しない。
    """
    total_risk = total_notional = 0.0
    rows = orders.list_by_status(conn, *_EXPOSURE)
    for r in rows:
        spec = spec_fn(r["pair"])
        spread = protection_spread(r["pair"], spec, risk, last_spread_fn)
        entry = r["avg_fill_price"] or r["requested_price"] or 0.0
        qty = r["quantity"] or 0.0
        quote_rate = rate_fn(spec.quote_currency)
        total_risk += order_risk(r, entry=entry, spread=spread, spec=spec,
                                 risk=risk, rate_value=quote_rate.value)
        base_rate = rate_fn(spec.base_currency)
        total_notional += qty * spec.contract_size * base_rate.value
    return total_risk, total_notional, len(rows)


@dataclass(frozen=True, slots=True)
class ExecutionSnapshot:
    """commit-pre 相が集めた Risk Gate 評価用の外部取得スナップショット
    (設計書 §3.1)。`captured_at` は commit-core の鮮度再検証が使う。"""
    quote: Quote
    spec: InstrumentSpec
    specs_by_pair: dict
    rates: dict
    captured_at: datetime


def snapshot_age_exceeded(snapshot: ExecutionSnapshot, now: datetime,
                          max_age_sec: float) -> str | None:
    age_sec = (now - snapshot.captured_at).total_seconds()
    if age_sec <= max_age_sec:
        return None
    return (f"execution snapshot is stale ({age_sec:.1f}s > "
            f"{max_age_sec}s) — rejecting rather than re-fetching while holding "
            "core_lock (設計書 §3.1)")


class NotTradableSymbol(Exception):
    """`settings.pairs` に無い pair の open。参照 symbol は発注対象にならない。"""


NOT_TRADABLE_REASON = "not_tradable_symbol"
EXPOSURE_NOT_TRADABLE_REASON = "exposure_not_tradable_symbol"


class ExposureNotTradableSymbol(Exception):
    """既存 exposure に発注対象外の symbol が混在している。"""


class SnapshotCoverageError(Exception):
    """commit-core 開始時点の exposure がスナップショットでカバーされて
    いない (設計書 §12 申し送り① N4-2 — commit-pre と commit-core の間に
    新規 exposure が確定した場合)。lock 内で再取得せず intent 拒否する。"""


@dataclass(frozen=True, slots=True)
class CloseSnapshot:
    """commit-pre 相が集めた CLOSE 用の外部取得スナップショット (裁定書
    F-1 / CR-2 / P8-01)。`captured_at` は commit-core の鮮度再検証が使う。

    `order_id`/`pair` は commit-core の同一性検査用 (レビュー 3 周目)。
    **`pair` だけでは足りない** — `price` は `row["direction"]` で bid/ask
    を選び分けた値なので、同一 pair の long/short 2 本を取り違えると
    pair 検査を素通りして**スプレッドの反対側でクローズ**してしまう。
    `order_id` が pair と direction の両方を含意する最も強い束縛。"""
    order_id: int
    pair: str
    price: float
    spec: InstrumentSpec
    rate: ConversionRate | None
    rate_degraded: bool
    captured_at: datetime
    # `resolve_close_rate` が吸収した例外の要旨 (`safe_error_text` 済み)。
    # commit-core の `_finish_close` が degraded activity に載せて
    # 「gather deadline 打ち切り」と「ベンダ障害」を運用ログ上で識別可能に
    # するためだけの観測用フィールド (判定には一切使わない)。既存の
    # 位置引数構築を壊さないよう**末尾に**既定値つきで足す。
    rate_degraded_reason: str | None = None


def open_risk_and_notional_from_snapshot(
        conn: sqlite3.Connection, risk,
        snapshot: ExecutionSnapshot,
        last_spread_fn: LastSpreadFn = _no_last_spread) -> tuple[float, float, int]:
    """`open_risk_and_notional` の DB-only 版 (commit-core 専用 — 外部
    I/O を一切行わない)。exposure 行の pair/通貨がスナップショットに
    無ければ `SnapshotCoverageError` (N4-2)。"""
    total_risk = total_notional = 0.0
    rows = orders.list_by_status(conn, *_EXPOSURE)
    for r in rows:
        pair = r["pair"]
        spec = snapshot.specs_by_pair.get(pair)
        if spec is None:
            raise SnapshotCoverageError(
                f"pair {pair!r} is not covered by the execution snapshot "
                "(exposure grew after commit-pre — N4-2)")
        if (spec.quote_currency not in snapshot.rates
                or spec.base_currency not in snapshot.rates):
            raise SnapshotCoverageError(
                f"currency for pair {pair!r} is not covered by the "
                "execution snapshot (exposure grew after commit-pre — N4-2)")
        spread = protection_spread(pair, spec, risk, last_spread_fn)
        entry = r["avg_fill_price"] or r["requested_price"] or 0.0
        qty = r["quantity"] or 0.0
        quote_rate = snapshot.rates[spec.quote_currency]
        total_risk += order_risk(r, entry=entry, spread=spread, spec=spec,
                                 risk=risk, rate_value=quote_rate.value)
        base_rate = snapshot.rates[spec.base_currency]
        total_notional += qty * spec.contract_size * base_rate.value
    return total_risk, total_notional, len(rows)


def has_unresolved_unknown(conn: sqlite3.Connection) -> bool:
    return bool(orders.list_by_status(conn, *_UNKNOWN))


class RateFn(Protocol):
    """`Executor` に注入する換算レート供給の契約 (Task 7, プラン9 束B)。

    `deadline_check` は **keyword-only かつ受理必須** — gather 経路
    (`gather_open_snapshot` → `cycle_rate_fn` / `gather_close_snapshot` →
    `resolve_close_rate`) は無条件に kwarg 付きで呼ぶ。gather 以外の経路
    (`_open` 等) は kwarg を渡さないので、実装側は既定値 `None` を持つ
    こと。

    `Callable[[str, str, datetime], ConversionRate]` は keyword-only 引数を
    表現できず、3 引数しか受けない実装を「適合」に見せてしまうため
    Protocol にする (束B レビュー: codex 静的読解の指摘)。3 引数の実装を
    配線すると gather で `TypeError` になり、OPEN は健全でも
    `"execution snapshot unavailable: ..."` の gate 拒否、CLOSE は
    `resolve_close_rate` の広い `except` に吸収されて degraded
    (最後の健全レートか発注時のレート) になる。

    構造的部分型なので実装側の継承・import は不要 (kwarg を受ければ適合)。
    **本リポジトリは静的型検査器を使っていない (CI は pytest のみ) ため、
    この宣言に強制力は無い。** 実際の退行検出は gather を実駆動する配線
    テスト (`tests/test_service_app.py` の
    `test_build_app_open_gather_drives_production_rate_fn` /
    `test_build_app_close_gather_is_not_degraded`) が担う。
    """

    def __call__(self, ccy: str, account_ccy: str, now: datetime, *,
                 deadline_check: Callable[[str], None] | None = None
                 ) -> ConversionRate: ...

# 決済の換算に使ったレートの出所 (activity に書く)
RATE_CURRENT = "current"
RATE_LAST_GOOD = "last_good"
RATE_ENTRY = "entry"
_DEGRADED_RATE_TEXT = {
    RATE_LAST_GOOD: "最後の健全レートで計算",
    RATE_ENTRY: "発注時に保存したレートで計算",
    None: "使えるレートが無く realized_pnl は未確定",
}


def _usable_rate(value: object) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value) and value > 0


REASON_PROTECTION_BEHIND = "protection_behind"
REASON_PROTECTION_DUE = "protection_due"
REASON_PROTECTION_UNKNOWN = "protection_unknown"


class Executor:
    def __init__(self, *, conn: sqlite3.Connection, broker: PaperBroker,
                 settings: Settings, state_store: StateStore,
                 activity: ActivityLog, notifier: Notifier, clock: Clock,
                 dd_policy: DDPolicy,
                 monotonic_fn: Callable[[], float] = time.monotonic,
                 quote_fn: Callable[[str], Quote],
                 spec_fn: Callable[[str], InstrumentSpec],
                 rate_fn: RateFn,
                 state_fn: Callable[[], str] = _always_ready,
                 paper_dd_health: PaperDDHealth | None = None,
                 last_spread_fn: LastSpreadFn = _no_last_spread,
                 ) -> None:
        self.conn = conn
        self.last_spread_fn = last_spread_fn
        self.broker = broker
        self.dd_policy = validate_policy(dd_policy, broker)
        if (self.dd_policy is DDPolicy.RECORD_ONLY) != (
                paper_dd_health is not None):
            raise ValueError(
                "paper_dd_health は RECORD_ONLY のときだけ (必須) 渡す")
        self.paper_dd_health = paper_dd_health
        # 注文ごとの未判定の足を読む口。scheduler が作って渡す (無い構成では検査しない)
        self.protection: ProtectionReader | None = None
        # 未判定の足に追いつけていない建玉があり、口座の値を信用できない
        self.protection_behind = False
        # 決済を broker に送ったが、結果をまだ DB に確定できていない注文。照合より先に送り直さない
        self.close_sent: set[int] = set()
        self.settings = settings
        self.state = state_store
        self.activity = activity
        self.notifier = notifier
        self.clock = clock
        # Task 6 (プラン9 束B): gather deadline の経過測定専用。
        # `self.clock` は captured_at にのみ使う — FixedClock/ReplayClock
        # は進まないため clock 基準の deadline は永久に到来しない
        # (spec 改稿 C1)。
        self.monotonic_fn = monotonic_fn
        self.quote_fn = quote_fn
        self.spec_fn = spec_fn
        # `app.outage` (OutageStateMachine) の観測結果を受け取る注入点
        # (Scheduler の state_fn と同じ流儀)。既定は常に "ready" (既存
        # 呼び出し元・テストは無改変で動く)。
        self.state_fn = state_fn
        # 通貨 1 単位 = 口座通貨いくらか (設計書 §5)。quote_fn/spec_fn と同じ
        # 注入点の作法 (PriceProvider.to_account_rate を呼び出し側が
        # account_currency/max_skew_min を束縛して渡す想定)。
        self.rate_fn = rate_fn
        # 「最後に健全性検証を通ったレート」キャッシュ (クローズ経路専用 —
        # 設計書 §5: クローズはレート欠損でも妨げない。**予約再検証・
        # mark-to-market・gate 評価には使わない** — それらは判断の精度が
        # 目的 (設計書 §5)。
        # このキャッシュは tick/判断をまたいで永続する意図的な例外。
        self._last_good_rate: dict[tuple[str, str], ConversionRate] = {}
        # commit-core 相 (core_lock 保持中) の通知を溜める先。None のとき
        # は即時送信 (scheduler・バックテスト経路の既定)。設計書 §3.1 /
        # Task 14 申し送り: Notifier.send は urlopen(timeout=10) の同期
        # 実行なので、commit-core で呼ぶと core_lock を握ったまま最大 10 秒
        # ブロックし、SL/TP 監視が止まる。
        self._deferred_notifications: list[str] | None = None

    def _notify(self, text: str) -> None:
        """通知の単一出口。遅延中なら溜めるだけ、そうでなければ即時送信。"""
        if self._deferred_notifications is not None:
            self._deferred_notifications.append(text)
            return
        self.notifier.send(text)

    @contextmanager
    def defer_notifications(self):
        """commit-core / scheduler tick 相専用 — この中の通知は送らずに
        溜め、`with` と core_lock を抜けた後に呼び出し元が送る。

        **スレッド安全性の根拠 (レビュー 3 周目 codex E4 — docstring 訂正:
        以前の記述「commit-core も scheduler tick も core_lock を保持
        している間しか executor を触らない」は本 task (プラン8 Task 15)
        で既に偽になっている)**: commit-pre 相 (`trade_loop.py` の
        `gather_open_snapshot`/`gather_close_snapshot` 呼び出し箇所) は
        **`core_lock` 非保持で** `Executor` を触り、`cycle_rate_fn`/
        `resolve_close_rate` 経由で `Executor._last_good_rate` (dict) を
        書き換える。したがって「executor に触るのは lock 内だけ」は成立
        しない。

        本当に守るべき不変条件は**遅延窓 (`with defer_notifications():`
        の内側) が完全に `core_lock` の内側にあること**であり、Mission の
        commit-core と scheduler tick の双方がこの窓を開く —
        `Executor` は Mission スレッドと scheduler スレッドで共有される
        が、**commit-core も scheduler tick も、`_notify` に到達しうる
        呼び出しは `core_lock` を保持している間にしか行わない**
        (`service.py` の `with app.core_lock: app.scheduler.tick(...)`
        および本 task の commit-core `with self._core_lock, \
        self.executor.defer_notifications():`)。commit-pre が lock 非保持
        で executor を触ることは事実だが、commit-pre から `_notify` へ
        到達する経路は現時点で存在しない (`gather_*_snapshot` は
        `_last_good_rate` の更新のみで通知を送らない)。
        したがって遅延窓と tick (および `_notify` に到達しうる呼び出し)
        は相互排他であり、scheduler の通知が Mission の遅延リストに
        紛れ込むことはない。
        **今後 commit-pre (または他の lock 非保持経路) から `_notify` へ
        到達する呼び出しを増やす変更を行うときは、この遅延窓との排他が
        崩れないかを必ず再検討すること** — 崩れると通知が別 Mission の
        `deferred` に紛れ込む。`core_lock` 非保持でこのコンテキストに
        入ってはならない、という制約自体は変わらない。
        """
        assert self._deferred_notifications is None, \
            "defer_notifications is not re-entrant"
        pending: list[str] = []
        self._deferred_notifications = pending
        try:
            yield pending
        finally:
            self._deferred_notifications = None

    # ---- 換算レート -------------------------------------------------------

    def cycle_rate_fn(self, now, *,
                      deadline_check: Callable[[str], None] | None = None
                      ) -> Callable[[str], ConversionRate]:
        """1 回の判断 (gate 評価・予約再検証・mark-to-market サイクル) 内で
        レートを固定するローカルキャッシュを返す (設計書 §5)。呼び出し側は
        `self` に保持せず、その判断の間だけ使い捨てること — 永続させると
        「予約再検証は現在レートで行う」という運用方針に反する。

        成功した取得は `_last_good_rate` (クローズ経路の degraded フォール
        バック専用) も更新する。

        fix round 2 (codex 節目レビュー): 各 `ConversionRate` は自分の脚と
        `reference_ts=now` の差だけを検証する (`to_account_rate` /
        `validate_conversion_skew`) が、`validate_quote` の鮮度窓が
        `[now-freshness, now+2min]` を許すため、**この判断で使う複数の
        レートを跨いだ全体の時刻差**は個別検証だけでは捕まえられない
        (脚 A=now+2min と 脚 B=now-5min はどちらも個別には健全だが、
        両者が同一判断に混在すると全体では 7min 開く)。設計書 §5 ③
        「1 回の判断内のスナップショット全体の時刻差」はこの判断
        (=この `cycle_rate_fn` 呼び出し) で観測した**全レートの leg 時刻の
        running min/max** を見る必要がある。新しいレートを取得するたびに
        その leg 時刻を取り込み、全体 span が `conversion_skew_max_min` を
        超えたら (個々のレート自体は健全でも) `DataUnhealthy` で fail
        closed する。超過を検出したレートはこのサイクルのキャッシュには
        入れない (このサイクル内で確定した「使ってよいレート」ではない)。

        層別動作は変えない: この関数が送出する `DataUnhealthy` は、既存の
        レート不能時の各層の扱い (sizing→SizingError / gate→却下 /
        予約再検証→予約は残してその tick の約定を止める / mark-to-market→
        snapshot 見送り) にそのまま乗る — 呼び出し側は個別レートの
        鮮度失敗とこの全体 skew 失敗を区別しない (どちらも
        「この判断ではこの通貨の換算が使えない」という同じ意味)。

        予約再検証で換算できない pair を記録するときの順序依存: 複数ペアを
        跨ぐ判断では、どのペアが「span を破った側」になるかはペアの処理順に
        依存する — 先に処理されたペアのレートが running span の基準を作り、
        後から処理されたペアのレートがその基準を破れば**後から処理された方**
        が換算不能として記録される (呼び出し元の
        `_hold_pairs_with_unavailable_rate` が `sorted(pairs)` で処理順を
        固定しているため、決定的に再現可能)。先に確定した (キャッシュ済みの)
        ペアは換算不能に数えない。

        fix round 3 (codex 節目レビュー再検証 — 新規 Important): 上記の
        「running span」は**候補値で判定してから確定する**必要がある。
        拒否したレートの leg 時刻を確定済み span (`span_min`/`span_max`)
        に混ぜてしまうと、その外れ値が以後ずっと running span に居座り、
        後続の (本来は健全な) 通貨の要求まで巻き添えで拒否され続ける
        cascade になる (実測: pending 3 ペア = 健全 / 外れ値 / 健全・
        1 ペア目と同時刻、で 3 ペア目まで取消され、エラーメッセージも
        真の外れ値でない通貨を「offending currency」と誤指名した)。
        これは設計書 §5 の「取消はペア単位に限定する (他ペアの予約は
        健全なレートで再検証を継続する)」に反する。修正:
        `span_min`/`span_max` は**このレートを受理する場合の候補値**として
        別変数 (`candidate_min`/`candidate_max`) で計算し、候補が
        `max_skew` 以内のときだけ `span_min`/`span_max`（確定値）と
        `cache[ccy]` を更新する。拒否したレートの leg 時刻は確定値に
        一切混ざらない。

        Task 7 (プラン9 束B): `deadline_check` を渡すと `self.rate_fn` へ
        そのまま転送する — `rate_fn` が `PriceProvider.to_account_rate` に
        束縛されている場合、USD クロスの `for spec in legs` の各脚の前で
        呼ばれる (改稿 C2)。`None` (既定・gather 以外の全呼び出し元
        `_open` 等) では `rate_fn` に kwarg 自体を渡さない — 3 引数のみを
        期待する既存の `rate_fn` 実装 (backtest/runner.py・scheduler 系
        テストの多数の stub) を壊さないため。
        """
        cache: dict[str, ConversionRate] = {}
        account_ccy = self.settings.account_currency
        max_skew = timedelta(
            minutes=self.settings.datafeed.conversion_skew_max_min)
        span_min: datetime | None = None
        span_max: datetime | None = None

        def fn(ccy: str) -> ConversionRate:
            nonlocal span_min, span_max
            if ccy not in cache:
                if deadline_check is not None:
                    rate = self.rate_fn(ccy, account_ccy, now,
                                        deadline_check=deadline_check)
                else:
                    rate = self.rate_fn(ccy, account_ccy, now)
                # 個別に健全と確認できたレートなので degraded フォール
                # バック用キャッシュは (全体 skew の成否に関わらず) 更新
                # する — resolve_close_rate はこの全体 skew 検証の対象外
                # (設計書 §5: クローズはレート欠損でも妨げない)。
                self._last_good_rate[(ccy, account_ccy)] = rate
                # fix round 3: 確定値 (span_min/span_max) はまだ書き換え
                # ない。この呼び出しを受理する場合の候補値だけを計算する。
                candidate_min, candidate_max = span_min, span_max
                for ts in rate.leg_ts:
                    candidate_min = (
                        ts if candidate_min is None else min(candidate_min, ts))
                    candidate_max = (
                        ts if candidate_max is None else max(candidate_max, ts))
                if candidate_max - candidate_min > max_skew:
                    raise DataUnhealthy(
                        f"conversion snapshot skew "
                        f"{candidate_max - candidate_min} exceeds "
                        f"{max_skew} across this decision's rates "
                        f"(offending currency: {ccy})")
                # 受理した場合のみ確定値を進める。拒否した呼び出しの leg
                # 時刻はここに一切反映されない (cascade を防ぐ)。
                span_min, span_max = candidate_min, candidate_max
                cache[ccy] = rate
            return cache[ccy]
        return fn

    def resolve_close_rate(self, ccy: str, now, *,
                           deadline_check: Callable[[str], None] | None = None
                           ) -> tuple[ConversionRate | None, bool, str | None]:
        """クローズ専用のレート解決。現在レートが取れなければ最後に健全性
        検証を通ったレートへ degraded フォールバックする (設計書 §5:
        クローズはレート欠損でも妨げない)。戻り値は
        (rate, degraded, degraded_reason)。
        rate が None なのは、一度も健全なレートを観測できていない場合のみ
        (プロセス起動直後の初回クローズ等) — この場合は `_finish_close` が
        注文に保存した発注時のレートを使う。

        `deadline_check` (Task 7, プラン9 束B): `cycle_rate_fn` と同じ
        転送規約 — `None` (既定) なら `rate_fn` を 3 引数のまま呼ぶ。
        **`deadline_check` が USD クロスの 2 脚目の前で `DataUnhealthy`
        を送出しても、この関数自体の fail-soft 契約は変えない** —
        直下の `except Exception` がそれを吸収し degraded フォールバック
        にする。CLOSE はレート欠損でも妨げない、という既存方針の帰結
        であり、意図的な挙動 (2 脚目相当の外部 I/O だけを打ち切り、
        CLOSE 自体は失敗させない)。

        **吸収した例外の要旨は捨てない (観測性 — /code-review 2 周目)。**
        3 要素目 `degraded_reason` (`safe_error_text` 済み) として返し、
        `_finish_close` が `close_pnl_rate_degraded` activity に載せる。
        これが無いと運用ログ上「gather deadline による打ち切り」と
        「ベンダ障害」がバイト単位で同一になり、`_make_deadline_checker`
        が "deadline exceeded" の文言で確保したはずの識別性がこの吸収
        経路だけ失われる。**fail-soft 契約 (レート欠損でクローズを妨げ
        ない) は不変** — 追加するのは記録だけ。
        """
        account_ccy = self.settings.account_currency
        try:
            if deadline_check is not None:
                rate = self.rate_fn(ccy, account_ccy, now,
                                    deadline_check=deadline_check)
            else:
                rate = self.rate_fn(ccy, account_ccy, now)
            self._last_good_rate[(ccy, account_ccy)] = rate
            return rate, False, None
        except Exception as e:  # noqa: BLE001 — クローズを止めない (設計書 §5)
            return (self._last_good_rate.get((ccy, account_ccy)), True,
                    safe_error_text(e))

    # ---- public ---------------------------------------------------------

    def record_and_validate_intent(
            self, intent: TradeIntent, mission_id: int, *,
            reasoning_source: str | None = None) -> tuple[int, dict | None]:
        """intent の DB 記録 (常に行う) + HOLD 短絡 + origin/loop 検証
        (プラン8 五相再構成 — `handle_intent` から分割。判定ロジックは
        1 文字も変えていない)。

        戻り値: `(iid, None)` なら呼び出し側が open_from_snapshot/
        close_intent/cancel_intent へ dispatch する。`(iid, result)` なら
        `result` がそのまま最終結果 (hold・origin_rejected・
        mission_rejected のいずれか)。
        """
        now = self.clock.now()
        iid = intents_store.insert(self.conn, mission_id,
                                   intent_payload(
                                       intent, reasoning_source=reasoning_source),
                                   now, action=intent.action.value)
        if intent.action is Action.HOLD:
            self.activity.write(Category.AGGREGATE, "hold",
                                intent.reasoning[:120], ref_id=str(iid))
            return iid, {"result": "hold", "order_id": None, "reasons": []}

        # 設計書 §5: origin と mission_id を独立に検証する。origin は呼び出し
        # 側が渡す enum 値に過ぎず、任意の内部コードが Origin.SCHEDULER を
        # 構成できるため、origin 単独では「scheduler が起動した取引判断
        # Mission の出力である」性質を担保できない (codex レビュー 4)。
        # mission_id は DB で照合できるので、loop='trade' を併せて検証する。
        if intent.origin is not Origin.SCHEDULER:
            reasons = ["origin rejected: only scheduler missions may trade"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason="; ".join(reasons),
                                          reject_category="origin")
            self.activity.write(Category.TRADE, "origin_rejected",
                                f"{intent.action.value} from {intent.origin.value}",
                                ref_id=str(iid))
            return iid, {"result": "rejected", "order_id": None, "reasons": reasons}

        loop = missions_store.loop_of(self.conn, mission_id)
        if loop != "trade":
            reasons = [f"mission rejected: loop={loop!r} is not a trade mission"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason="; ".join(reasons),
                                          reject_category="mission")
            self.activity.write(Category.TRADE, "mission_rejected",
                                f"{intent.action.value} from mission "
                                f"#{mission_id} (loop={loop!r})", ref_id=str(iid))
            return iid, {"result": "rejected", "order_id": None, "reasons": reasons}

        return iid, None

    def handle_intent(self, intent: TradeIntent, mission_id: int) -> dict:
        """既存の全経路 (バックテスト runner.py・tests/core/test_executor.py)
        向けの一体化エントリ。`record_and_validate_intent` + dispatch を
        連結しただけで挙動は完全不変。"""
        iid, early = self.record_and_validate_intent(intent, mission_id)
        if early is not None:
            return early
        if intent.action is Action.OPEN:
            return self._open(intent, iid)
        if intent.action is Action.CLOSE:
            return self.close_intent(intent, iid)
        return self.cancel_intent(intent, iid)

    def _reject_if_data_not_ready(self, iid: int, *, order_id: int | None = None,
                                  now=None) -> dict | None:
        """データ状態が ready でなければ intent を fail closed で却下する。

        入口 (quote 取得より前) と submit 直前は別の時点の検査。後者は
        SUBMITTING の order 行を作った後なので、`order_id` を渡して
        REJECTED にする。ready なら None。
        """
        data_state = self.state_fn()
        if data_state == "ready":
            return None
        if data_state == UNAVAILABLE_STATE:
            # データの停止ではない。状態ファイルを読めていない間の停止。
            reasons = ["app state unavailable (fail closed)"]
        elif data_state == SETTINGS_HOLD_STATE:
            reasons = ["settings file is not in effect (fail closed)"]
        else:
            reasons = [f"data state {data_state} (fail closed)"]
        intents_store.set_gate_result(self.conn, iid, accepted=False,
                                      reject_reason=reasons[0],
                                      reject_category="risk_gate")
        if order_id is not None:
            transitions.transition(self.conn, order_id, S.REJECTED, now)
        self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                            ref_id=str(iid))
        return {"result": "rejected", "order_id": order_id, "reasons": reasons}

    def account_hold_reason(self) -> str | None:
        """口座の値を信用できず、新規のリスクを止める理由。無ければ None (core_lock 保持中)。

        建玉の保護が追いついていないか、RECORD_ONLY で口座記録が未検証・故障のとき。"""
        if self.protection_behind:
            return REASON_PROTECTION_BEHIND
        return None if self.paper_dd_health is None else self.paper_dd_health.check()

    def _close_hold_reason(self, row: dict, now: datetime) -> str | None:
        """裁量の決済を断る理由。無ければ None。

        未判定の足・期限で規則の決済が先に決まっていれば、次の tick が規則の価格で閉じる。
        読むのは DB だけで、ここでは決済しない。"""
        if self.protection is None:
            return None
        try:
            look = self.protection.held(row, now)
        except Exception as e:  # noqa: BLE001 — 確かめられなければ通さない
            return f"{REASON_PROTECTION_UNKNOWN}: {safe_error_text(e)}"
        if look.plan.action is not None:
            return (f"{REASON_PROTECTION_DUE}: {look.plan.action.reason} が先に決まっている — "
                    "次の tick が規則の価格で決済する")
        if look.more:
            return f"{REASON_PROTECTION_UNKNOWN}: 未判定の足が残っている"
        if look.late_unread:
            return f"{REASON_PROTECTION_UNKNOWN}: 後から届いた足を読めない"
        return None

    def _reject_close_if_held(self, row: dict, iid: int, now: datetime) -> dict | None:
        reason = self._close_hold_reason(row, now)
        if reason is None:
            return None
        intents_store.set_gate_result(self.conn, iid, accepted=False, reject_reason=reason,
                                      reject_category="execution")
        self.activity.write(Category.TRADE, "gate_rejected", reason, ref_id=str(iid))
        return {"result": "rejected", "order_id": row["id"], "reasons": [reason]}

    def _reject_if_dd_record_unhealthy(self, iid: int) -> dict | None:
        """口座の値を信用できないとき新規 open を止める (core_lock 保持中)。"""
        reason = self.account_hold_reason()
        if reason is None:
            return None
        reasons = [f"{reason} (fail closed)"]
        intents_store.set_gate_result(self.conn, iid, accepted=False,
                                      reject_reason=reasons[0],
                                      reject_category="risk_gate")
        self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                            ref_id=str(iid))
        return {"result": "rejected", "order_id": None, "reasons": reasons}

    # ---- open -----------------------------------------------------------

    def _reject_if_not_tradable(self, intent: TradeIntent, iid: int) -> dict | None:
        """open の発注対象は `settings.pairs` だけ。quote / spec / 換算 / broker の
        どれよりも前に呼ぶ。"""
        if intent.pair in self.settings.pairs:
            return None
        intents_store.set_gate_result(self.conn, iid, accepted=False,
                                      reject_reason=NOT_TRADABLE_REASON,
                                      reject_category="execution")
        self.activity.write(Category.TRADE, "gate_rejected", NOT_TRADABLE_REASON,
                            ref_id=str(iid))
        return {"result": "rejected", "order_id": None,
                "reasons": [NOT_TRADABLE_REASON]}

    def _reject_if_exposure_not_tradable(self, iid: int) -> dict | None:
        exposure = orders.list_by_status(self.conn, *_EXPOSURE)
        if exposure is None:
            return None
        pairs = {row["pair"] for row in exposure}
        if pairs <= set(self.settings.pairs):
            return None
        intents_store.set_gate_result(self.conn, iid, accepted=False,
                                      reject_reason=EXPOSURE_NOT_TRADABLE_REASON,
                                      reject_category="execution")
        self.activity.write(Category.TRADE, "gate_rejected",
                            EXPOSURE_NOT_TRADABLE_REASON, ref_id=str(iid))
        return {"result": "rejected", "order_id": None,
                "reasons": [EXPOSURE_NOT_TRADABLE_REASON]}

    def _open(self, intent: TradeIntent, iid: int) -> dict:
        rejected = self._reject_if_not_tradable(intent, iid)
        if rejected is not None:
            return rejected
        now = self.clock.now()
        # quote 取得・GateContext 構築より前に fail closed する — 不通中は
        # 新規成行 open (新規の drawdown/kill switch 判定を含む) を一切
        # 行わない。
        rejected = self._reject_if_data_not_ready(iid)
        if rejected is not None:
            return rejected
        rejected = self._reject_if_dd_record_unhealthy(iid)
        if rejected is not None:
            return rejected
        account = accounting.current_account(self.conn, now)
        if account is None:
            reasons = ["no fresh account snapshot (fail closed)"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="risk_gate")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": None, "reasons": reasons}
        rejected = self._reject_if_exposure_not_tradable(iid)
        if rejected is not None:
            return rejected
        quote = self.quote_fn(intent.pair)
        spec = self.spec_fn(intent.pair)
        equity, hwm = account
        # 1 回の gate 評価内でレートを固定する (設計書 §5)。既存集計
        # (open_risk_and_notional) とこの intent 自身の換算に同じ
        # スナップショットを使う — 途中で取り直さない。
        cycle_rate = self.cycle_rate_fn(now)
        try:
            risk_total, notional, count = open_risk_and_notional(
                self.conn, self.spec_fn, self.settings.risk, cycle_rate,
                self.last_spread_fn)
            quote_to_account = cycle_rate(spec.quote_currency)
            base_to_account = cycle_rate(spec.base_currency)
        except DataUnhealthy as e:
            reasons = [f"conversion rate unavailable: {safe_error_text(e)}"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="risk_gate")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": None, "reasons": reasons}
        ctx = GateContext(
            quote=quote, spec=spec, equity=equity, hwm=hwm,
            daily_start_equity=accounting.daily_start_equity(self.conn, now),
            open_position_count=count, existing_risk_account=risk_total,
            existing_notional_account=notional,
            kill_switch_latched=self.state.load().kill_switch_latched,
            has_unresolved_unknown=has_unresolved_unknown(self.conn),
            account_currency=self.settings.account_currency,
            quote_to_account=quote_to_account,
            base_to_account=base_to_account,
            now=now, dd_policy=self.dd_policy)
        return self._evaluate_and_execute_open(intent, iid, ctx)

    def _best_effort_record(self, kind: str, msg: str) -> None:
        try:
            self.activity.write(Category.SYSTEM, kind, msg)
        except Exception:  # noqa: BLE001 — 記録の失敗で拒否の完結を妨げない
            pass
        try:
            self._notify(msg)
        except Exception:  # noqa: BLE001
            pass

    def _evaluate_and_execute_open(self, intent: TradeIntent, iid: int,
                                   ctx: GateContext, *, quote_note: str = "",
                                   check_limit_reached: bool = False) -> dict:
        """Risk Gate の後、裁量指値の到達を検査して注文を実行する。"""
        rejected = self._reject_if_dd_record_unhealthy(iid)
        if rejected is not None:
            return rejected
        result = evaluate(intent, ctx, self.settings.risk)
        if not result.accepted:
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason="; ".join(result.reasons),
                                          reject_category=(
                                              "econ_window"
                                              if result.econ_window_rejected
                                              else "risk_gate"))
            if self.dd_policy is DDPolicy.LATCH and any(
                    "kill switch" in r and "latched" not in r
                    for r in result.reasons):
                try:
                    self.state.update(kill_switch_latched=True)
                except DurabilityUncertain:
                    # 書かれてはいるが耐久性が未確認。現在値を確かめ、
                    # ラッチ済みなら専用の記録を残して拒否として完結させる。
                    if not self.state.load().kill_switch_latched:
                        raise
                    msg = ("drawdown threshold hit — 新規停止。ラッチは保存"
                           "されたが耐久性が未確認 (ディスクを確認)")
                    self._best_effort_record("kill_switch_latched_durability_uncertain",
                                             msg)
                else:
                    self.activity.write(
                        Category.SYSTEM, "kill_switch_latched",
                        "drawdown threshold hit — 新規停止 (解除は明示操作)")
            event = ("open_rejected_econ_window"
                     if result.econ_window_rejected else "gate_rejected")
            self.activity.write(Category.TRADE, event,
                                "; ".join(result.reasons)[:200] + quote_note, ref_id=str(iid))
            return {"result": "rejected", "order_id": None,
                    "reasons": result.reasons}

        if check_limit_reached and intent.entry_type.value == "limit":
            bid, ask = fill_sides(ctx.quote, self.settings.risk.pair_rules.get(intent.pair),
                                  ctx.spec)
            tolerance = ctx.spec.pip_size * _SPREAD_TOLERANCE_PIPS
            if ((intent.direction.value == "long" and ask <= intent.limit_price + tolerance)
                    or (intent.direction.value == "short" and bid >= intent.limit_price - tolerance)):
                reason = "limit_already_reached"
                intents_store.set_gate_result(self.conn, iid, accepted=False,
                                              reject_reason=reason, reject_category="execution")
                self.activity.write(Category.TRADE, "gate_rejected", reason + quote_note,
                                    ref_id=str(iid))
                return {"result": "rejected", "order_id": None, "reasons": [reason]}

        intents_store.set_gate_result(self.conn, iid, accepted=True,
                                      reject_reason=None,
                                      reject_category=None)
        is_market = intent.entry_type.value == "market"
        spread_note = spread_text(result.spread, result.spread_source, ctx.spec)
        now = ctx.now
        oid = orders.insert(
            self.conn, pair=intent.pair, direction=intent.direction.value,
            entry_type=intent.entry_type.value, horizon=intent.horizon.value,
            status=S.SUBMITTING, now=now, intent_id=iid,
            client_order_id=f"afx-{iid}-{now.timestamp():.0f}",
            quantity=result.size.quantity,
            remaining_quantity=result.size.quantity,
            requested_price=result.entry_price,
            stop_loss=intent.stop_loss, take_profit=intent.take_profit,
            expires_at=(now + timedelta(hours=intent.expires_in_h)).isoformat()
            if intent.expires_in_h is not None else None,
            entry_quote_rate=ctx.quote_to_account.value)
        row = orders.get(self.conn, oid)
        rejected = self._reject_if_data_not_ready(iid, order_id=oid, now=now)
        if rejected is not None:
            return rejected
        # レビュー修正 (codex 2): タイムアウト等の broker 例外は「結果不明」
        # として扱う (設計書 §12)。Phase 3 の MT5 実装で必ず起きる経路。
        try:
            br = self.broker.submit(row, entry_price=result.entry_price)
        except Exception as e:  # noqa: BLE001
            br = BrokerResult(status="unknown",
                              message=safe_error_text(e))
        if br.status == "rejected":
            transitions.transition(self.conn, oid, S.REJECTED, now)
            self.activity.write(Category.TRADE, "broker_rejected",
                                f"{intent.pair}", ref_id=str(oid))
            return {"result": "rejected", "order_id": oid,
                    "reasons": ["broker rejected"]}
        if br.status == "unknown":
            transitions.transition(self.conn, oid, S.SUBMIT_UNKNOWN, now)
            self.activity.write(Category.TRADE, "submit_unknown",
                                f"{intent.pair} — reconcile 待ち", ref_id=str(oid))
            self._notify(f"[agentic-fx] 送信結果不明 #{oid} — "
                               "解決まで新規発注停止")
            return {"result": "unknown", "order_id": oid, "reasons": []}
        steps = [(S.SUBMITTED, {"broker_order_id": br.broker_order_id,
                                "broker_position_id": br.broker_position_id})]
        record = None
        if is_market:
            record = ({"filled_effective_at": now} if self.protection is None
                      else self.protection.market_fill(now))
            # paper: 保護は常に成功
            steps += [(S.PROTECTION_PENDING, {"avg_fill_price": result.entry_price,
                                              "filled_quantity": result.size.quantity,
                                              "remaining_quantity": 0.0,
                                              "filled_at": now.isoformat(),
                                              "fill_quote_rate": ctx.quote_to_account.value}),
                      (S.OPEN, {})]
        else:
            steps.append((S.PENDING_FILL, {}))
        # 発注の結果は 1 回で確定する。途中で落ちたら SUBMITTING に残り、次の tick が回収する
        transitions.transition_with_record(self.conn, oid, steps, now, record=record)
        if is_market:
            self.activity.write(Category.TRADE, "order_opened",
                                f"{intent.pair} {intent.direction.value} "
                                f"{result.size.quantity}lot @{result.entry_price} "
                                f"({spread_note})",
                                ref_id=str(oid))
            return {"result": "opened", "order_id": oid, "reasons": []}
        self.activity.write(Category.TRADE, "limit_placed",
                            f"{intent.pair} {intent.direction.value} "
                            f"{result.size.quantity}lot @{result.entry_price} "
                            f"({spread_note}){quote_note}",
                            ref_id=str(oid))
        return {"result": "pending", "order_id": oid, "reasons": []}

    def _make_deadline_checker(self, budget: float) -> Callable[[str], None]:
        """1 回の gather (`gather_open_snapshot`/`gather_close_snapshot`)
        専用の deadline checker を作る (Task 6, プラン9 束B — 設計:
        `docs/superpowers/specs/archive/2026-08-11-gather-deadline-design.md`
        確定仕様 #2/#3)。

        - 予算は呼び出し元が渡す (`settings.worker.snapshot_max_age_sec`
          を流用。新 config キーは作らない)。
        - 経過は `self.monotonic_fn()` (既定 `time.monotonic`) で測る。
          `self.clock` は `captured_at` にのみ使う — `FixedClock`/
          `ReplayClock` は進まないため clock 基準の deadline は永久に
          到来しない (改稿 C1)。
        - 比較は `>` (等号は受理側 — commit-core の
          `age_sec > max_snapshot_age_sec` (`open_from_snapshot`/
          `close_from_snapshot`) と揃える)。
        - 戻り値の `check(leg)` は次の脚を呼ぶ**前**に呼ぶこと。予算超過
          なら `DataUnhealthy` を送出する。文言は commit-core の
          `"execution/close snapshot is stale"` と区別できるよう
          "deadline exceeded" を使う (trade_loop.py の commit-pre が
          既存の `except Exception` で捕捉する — 新しい配管は作らない)。
        - Task 7 でこの checker を `cycle_rate_fn`/`resolve_close_rate`
          経由で `PriceProvider.to_account_rate` の `for spec in legs`
          まで伝播させる (改稿 C2)。実行中の 1 脚は中断できない —
          deadline が保証するのは「次の脚に進まないこと」のみ (確定
          仕様 #9)。
        """
        start = self.monotonic_fn()

        def check(leg: str) -> None:
            elapsed = self.monotonic_fn() - start
            if elapsed > budget:
                raise DataUnhealthy(
                    f"snapshot gather deadline exceeded: {elapsed:.1f}s "
                    f"elapsed (budget {budget:.1f}s) — aborting before {leg}")
        return check

    def gather_open_snapshot(self, intent: TradeIntent, *,
                             exposure_pairs: list[str]) -> ExecutionSnapshot:
        """commit-pre 相専用 (設計書 §3.1) — **core_lock を保持しない状態
        で呼ぶこと**。Risk Gate 評価に要る全外部取得 (quote + 全 exposure
        pair の instrument spec + 全 exposure 通貨の換算レート) を 1 回で
        完了させ、timestamp 付きスナップショットにする。

        `exposure_pairs` は呼び出し元 (commit-pre 相) が `conn_supervisor`
        (lock 外の読取専用接続) から読んだ既存 exposure の pair 一覧。

        **Task 6 (プラン9 束B): gather deadline。** 予算は
        `settings.worker.snapshot_max_age_sec` を流用 (新 config キーは
        作らない)。経過は `self.monotonic_fn()` で測る (`self.clock` は
        `captured_at` にのみ使う)。比較は `>` (等号は受理側 — commit-core
        の `age_sec > max_snapshot_age_sec` と揃える)。予算超過は
        `DataUnhealthy` (次の脚を呼ぶ前に打ち切る — 実行中の 1 脚は
        中断できない)。
        """
        if intent.pair not in self.settings.pairs:
            raise NotTradableSymbol(NOT_TRADABLE_REASON)
        if not set(exposure_pairs) <= set(self.settings.pairs):
            raise ExposureNotTradableSymbol(EXPOSURE_NOT_TRADABLE_REASON)
        now = self.clock.now()
        budget = self.settings.worker.snapshot_max_age_sec
        check = self._make_deadline_checker(budget)
        quote = self.quote_fn(intent.pair)
        check(f"spec:{intent.pair}")
        spec = self.spec_fn(intent.pair)
        cycle_rate = self.cycle_rate_fn(now, deadline_check=check)
        specs_by_pair: dict = {intent.pair: spec}
        currencies: set = {spec.quote_currency, spec.base_currency}
        for pair in exposure_pairs:
            check(f"spec:{pair}")
            pair_spec = self.spec_fn(pair)
            specs_by_pair[pair] = pair_spec
            currencies.add(pair_spec.quote_currency)
            currencies.add(pair_spec.base_currency)
        # A3: rates の構築順を安定化 (PYTHONHASHSEED 依存を避ける)。dict
        # comprehension だった箇所を for ループに変える (Task 6: 通貨
        # ごとの deadline 検査を挟むため — ソート順を含め挙動は従前と同一)。
        rates: dict = {}
        for ccy in sorted(currencies):
            check(f"rate:{ccy}")
            rates[ccy] = cycle_rate(ccy)
        return ExecutionSnapshot(quote=quote, spec=spec,
                                 specs_by_pair=specs_by_pair, rates=rates,
                                 captured_at=now)

    def open_from_snapshot(self, intent: TradeIntent, iid: int,
                           snapshot: ExecutionSnapshot, *,
                           max_snapshot_age_sec: float,
                           econ_window: tuple[bool, tuple[int, ...]] | None = None
                           ) -> dict:
        """commit-core 相専用 (設計書 §3.1) — **core_lock 保持中に呼ぶ
        こと**。①スナップショットの鮮度再検証 (lock 内での再取得はしない)
        ②DB 状態を読み直して GateContext を確定 ③Risk Gate 判定・paper
        broker 執行は `_evaluate_and_execute_open` へ委譲 (`_open` と
        完全共有 — 判定ロジック不変)。
        """
        rejected = self._reject_if_not_tradable(intent, iid)
        if rejected is not None:
            return rejected
        now = self.clock.now()
        rejected = self._reject_if_data_not_ready(iid)
        if rejected is not None:
            return rejected
        rejected = self._reject_if_dd_record_unhealthy(iid)
        if rejected is not None:
            return rejected
        if intent.entry_type.value == "market" and intent.ref_price is None:
            reasons = ["market reference price unavailable"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="execution")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": None, "reasons": reasons}
        stale_reason = snapshot_age_exceeded(snapshot, now, max_snapshot_age_sec)
        if stale_reason is not None:
            reasons = [stale_reason]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="execution")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": None, "reasons": reasons}

        account = accounting.current_account(self.conn, now)
        if account is None:
            reasons = ["no fresh account snapshot (fail closed)"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="risk_gate")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": None, "reasons": reasons}
        rejected = self._reject_if_exposure_not_tradable(iid)
        if rejected is not None:
            return rejected
        equity, hwm = account

        try:
            risk_total, notional, count = open_risk_and_notional_from_snapshot(
                self.conn, self.settings.risk, snapshot, self.last_spread_fn)
        except SnapshotCoverageError as e:
            # N4-2: commit-pre と commit-core の間に新規 exposure が確定
            # した。lock 内で再取得せず intent 拒否 (次周期の判断へ送る)。
            reasons = [f"execution snapshot coverage error: {e}"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="execution")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": None, "reasons": reasons}

        # intent と snapshot の紐付けが壊れていないかの fail-closed 検査
        # (CLOSE 側の `snapshot.pair != row["pair"]` と対称)。
        #
        # レビュー 3 周目の指摘: `gather_open_snapshot` が必ず intent.pair を
        # 入れるため、**commit-pre で作った snapshot をそのまま同じ intent で
        # commit-core へ渡す限りこの分岐は到達不能**である。それでも残すのは、
        # 紐付けを行うのが Task 15 の五相配線 (intent は DB から読み直し、
        # snapshot は別途保持する) であり、**その配線が壊れたときに裸の
        # KeyError を core_lock 保持中に飛ばさない**ためのガードだから。
        # 裸の KeyError だと set_gate_result も activity も残らず、mission が
        # 未 finalize のまま落ちる。
        spec = snapshot.specs_by_pair.get(intent.pair)
        if spec is None:
            reasons = [f"pair {intent.pair!r} is not covered by the execution "
                       "snapshot (N4-2)"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="execution")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": None, "reasons": reasons}

        # 直上の spec ガードと対称に fail-closed にする (裸の KeyError を
        # core_lock 保持中に飛ばさない — レビュー 3 周目)
        quote_to_account = snapshot.rates.get(spec.quote_currency)
        base_to_account = snapshot.rates.get(spec.base_currency)
        if quote_to_account is None or base_to_account is None:
            reasons = [f"currency for pair {intent.pair!r} is not covered "
                       "by the execution snapshot (N4-2)"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="execution")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": None, "reasons": reasons}

        # 取得からの経過とは別に、気配そのものの鮮度を執行の直前の時計で見直す。
        # `_open` は再生も通り、気配の時刻が過去の足なので、そちらには入れない
        try:
            validate_quote(snapshot.quote, self.clock.now(),
                           self.settings.datafeed.freshness_max_min)
        except (DataUnhealthy, ValueError) as e:
            reasons = [f"execution snapshot quote is unusable: {safe_error_text(e)}"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="execution")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": None, "reasons": reasons}

        quote_note = ""
        row = self.conn.execute(
            "SELECT m.trigger FROM trade_intents i JOIN missions m ON m.id=i.mission_id WHERE i.id=?",
            (iid,)).fetchone()
        discretionary = row is not None and not (row["trigger"] or "").startswith("signal")
        if discretionary and intent.entry_type.value == "limit":
            rule = self.settings.risk.pair_rules.get(intent.pair)
            bid, ask = fill_sides(snapshot.quote, rule, spec)
            q = snapshot.quote
            derived = (rule is not None and q.bid == q.ask and q.observed_spread is None
                       and q.source not in BID_ASK_SOURCES)
            quote_note = (f" [bid={bid} ask={ask} quote_ts={q.ts.isoformat()} "
                          f"source={q.source} captured_at={snapshot.captured_at.isoformat()} "
                          f"mid_derived={str(derived).lower()}]")

        ctx = GateContext(
            quote=snapshot.quote, spec=spec, equity=equity, hwm=hwm,
            daily_start_equity=accounting.daily_start_equity(self.conn, now),
            open_position_count=count, existing_risk_account=risk_total,
            existing_notional_account=notional,
            kill_switch_latched=self.state.load().kill_switch_latched,
            has_unresolved_unknown=has_unresolved_unknown(self.conn),
            account_currency=self.settings.account_currency,
            quote_to_account=quote_to_account,
            base_to_account=base_to_account,
            now=now, dd_policy=self.dd_policy,
            econ_window_in_window=(econ_window[0]
                                   if econ_window is not None else None),
            econ_window_event_ids=(econ_window[1]
                                   if econ_window is not None else ()))
        return self._evaluate_and_execute_open(intent, iid, ctx, quote_note=quote_note,
                                               check_limit_reached=discretionary)

    # ---- close / cancel -------------------------------------------------

    def _close_unknown(self, row: dict, now: datetime) -> S:
        """close_order/close_order_from_snapshot 共有 (broker 応答が
        'ok' でない場合の後処理)。"""
        transitions.transition(self.conn, row["id"], S.CLOSE_UNKNOWN, now)
        self.close_sent.discard(row["id"])
        self.activity.write(Category.TRADE, "close_unknown",
                            f"{row['pair']} — reconcile 待ち",
                            ref_id=str(row["id"]))
        self._notify(f"[agentic-fx] クローズ結果不明 #{row['id']}")
        return S.CLOSE_UNKNOWN

    def _finish_close(self, row: dict, price: float, contract_size: float,
                      rate: ConversionRate | None, degraded: bool,
                      reason: str, now: datetime,
                      degraded_reason: str | None = None) -> S:
        """broker が決済を受けた後の損益の計算・DB 遷移・activity 記録。
        決済と CLOSING の再試行が共有する。

        換算レートは今のレート → 最後の健全レート → 注文に保存した発注時の
        レートの順に使う (前の 2 つは `resolve_close_rate` が選ぶ)。どれも
        無ければ realized_pnl は NULL。

        `degraded_reason` は `resolve_close_rate` が吸収した例外の要旨
        (`safe_error_text` 済み)。degraded activity にだけ載せる —
        通知 (`_notify`) は汎用文言のまま (外部由来テキストを Discord に
        流さない既存規律)。"""
        if rate is not None:
            value = rate.value
            source = RATE_LAST_GOOD if degraded else RATE_CURRENT
        elif _usable_rate(row.get("entry_quote_rate")):
            value, source = row["entry_quote_rate"], RATE_ENTRY
        else:
            value = source = None
        pnl = compute_pnl(
            row, price, contract_size=contract_size,
            commission_per_lot=self.settings.risk.commission_per_lot,
            quote_to_account_rate=value) if value is not None else None
        transitions.transition(self.conn, row["id"], S.CLOSED, now,
                               close_price=price, realized_pnl=pnl,
                               closed_at=now.isoformat())
        self.close_sent.discard(row["id"])
        pnl_text = f"{pnl:.0f}" if pnl is not None else "degraded(unresolved)"
        self.activity.write(Category.TRADE, "order_closed",
                            f"{row['pair']} pnl={pnl_text} reason={reason} "
                            f"rate={source or 'none'}",
                            ref_id=str(row["id"]))
        if source != RATE_CURRENT:
            self.activity.write(
                Category.TRADE, "close_pnl_rate_degraded",
                f"{row['pair']}: 換算レート取得不能 — {_DEGRADED_RATE_TEXT[source]}"
                + (f" [cause: {degraded_reason}]"
                   if degraded_reason else ""),
                ref_id=str(row["id"]))
            self._notify(
                f"[agentic-fx] クローズ換算レート degraded #{row['id']}")
        return S.CLOSED

    def close_intent(self, intent: TradeIntent, iid: int) -> dict:
        now = self.clock.now()
        row = orders.get(self.conn, intent.order_id)
        if row is None or row["status"] != S.OPEN.value:
            reasons = [f"order {intent.order_id} is not open"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="execution")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": intent.order_id,
                    "reasons": reasons}
        rejected = self._reject_close_if_held(row, iid, now)
        if rejected is not None:
            return rejected
        intents_store.set_gate_result(self.conn, iid, accepted=True,
                                      reject_reason=None,
                                      reject_category=None)
        quote = self.quote_fn(row["pair"])
        price = exit_price(quote, row["direction"], self.settings.risk.pair_rules.get(row["pair"]),
                           self.spec_fn(row["pair"]))
        final = self.close_order(row, price, reason="llm_close")
        result = "closed" if final == S.CLOSED else "unknown"
        return {"result": result, "order_id": row["id"], "reasons": []}

    def close_order(self, row: dict, price: float, reason: str, *,
                    record: dict | None = None) -> S:
        """裁量クローズ・SL/TP・強制クローズ共通の決定論的クローズ経路
        (scheduler の SL/TP・day rollover 等が使う — lock 保持中に自前で
        spec_fn/resolve_close_rate を呼ぶ既存動作は不変。**snapshot 版は
        close_order_from_snapshot** — Mission の commit-core から使う)。
        結果不明は closed 扱いにしない (設計書 §12)。snapshot (mark-to-
        market) は scheduler が記録する。戻り値は遷移後の状態
        (S.CLOSED / S.CLOSE_UNKNOWN) — cancel_order と対称。

        `record` は規則による決済の証拠 (`order_protection` の列)。決済の開始と同時に確定し、
        再試行は保存した価格を使う。"""
        now = self.clock.now()
        spec = self.spec_fn(row["pair"])
        if record is None:
            record = {"close_price": price, "close_price_at": now,
                      "close_reason": reason, "close_basis": None}
        transitions.transition_with_record(
            self.conn, row["id"], [(S.CLOSING, {"close_reason": reason})], now,
            record=record)
        self.close_sent.add(row["id"])
        try:
            br = self.broker.close(row, price, reason)
        except Exception as e:  # noqa: BLE001 — 結果不明として扱う (codex 2)
            br = BrokerResult(status="unknown", message=safe_error_text(e))
        if br.status != "ok":
            return self._close_unknown(row, now)
        # 設計書 §5: クローズはレート欠損でも妨げない。現在レートが取れなければ
        # 最後に健全性検証を通ったレートへ degraded フォールバックする。
        rate, degraded, degraded_reason = self.resolve_close_rate(
            spec.quote_currency, now)
        return self._finish_close(row, price, spec.contract_size, rate,
                                  degraded, reason, now, degraded_reason)

    def gather_close_snapshot(self, row: dict) -> CloseSnapshot:
        """commit-pre 相専用 (裁定書 F-1 / CR-2 / P8-01) — **core_lock
        非保持で呼ぶこと**。CLOSE 実行に要る quote (成行価格) +
        instrument spec + 換算レートを 1 回で取得し timestamp 付き
        スナップショットにする。`row` は呼び出し元 (Task 15 の commit-pre
        相) が `conn_supervisor` (lock 外の読取専用接続) から読んだ現在の
        order 行 (`pair`/`direction` を参照するだけ)。

        **Task 6 (プラン9 束B): gather deadline。** OPEN と対称に予算を
        適用する — 初稿の「CLOSE には入れない」は誤りとして撤回された
        (改稿 I1): `close_from_snapshot` も同じ予算で stale を拒否する
        (`age_sec > max_snapshot_age_sec`) ため、待って得られるのは古い
        snapshot と拒否であって close ではない。早く失敗を確定して次の
        再試行機会に戻る方が資金保護に有利。
        """
        now = self.clock.now()
        budget = self.settings.worker.snapshot_max_age_sec
        check = self._make_deadline_checker(budget)
        pair = row["pair"]
        quote = self.quote_fn(pair)
        check(f"spec:{pair}")
        spec = self.spec_fn(pair)
        price = exit_price(quote, row["direction"], self.settings.risk.pair_rules.get(pair), spec)
        check(f"rate:{spec.quote_currency}")
        rate, degraded, degraded_reason = self.resolve_close_rate(
            spec.quote_currency, now, deadline_check=check)
        return CloseSnapshot(order_id=row["id"], pair=pair, price=price,
                             spec=spec, rate=rate,
                             rate_degraded=degraded, captured_at=now,
                             rate_degraded_reason=degraded_reason)

    def close_order_from_snapshot(self, row: dict, snapshot: CloseSnapshot,
                                  reason: str) -> S:
        """close_order の commit-core 専用版 (裁定書 F-1 / CR-2 / P8-01)
        — `spec_fn`/`resolve_close_rate` を一切呼ばない (外部 I/O ゼロ)。
        price/spec/rate は commit-pre で取得済みの `CloseSnapshot` を使う
        (`broker.close` は paper broker の DB 書込であり外部 I/O ではない
        ため commit-core に残す)。`_finish_close`/`_close_unknown` を
        `close_order` と共有 — 判定・記録ロジックは `close_order` と完全
        共有 (I/O 位置のみ移動)。"""
        # row と snapshot の同一性検査 (commit-core は取得済みの値しか
        # 使わないので、取り違えを検出できるのはここだけ)。
        # **order_id まで見る** — pair だけだと同一 pair の long/short を
        # 取り違えたときに素通りし、`snapshot.price` が反対側の気配
        # (bid/ask) のままクローズされて close_price/realized_pnl が
        # 恒久的に誤る (レビュー 3 周目)。
        if (snapshot.order_id != row["id"]
                or snapshot.pair != row["pair"]):
            raise SnapshotCoverageError(
                f"snapshot (order_id={snapshot.order_id}, "
                f"pair={snapshot.pair!r}) does not match row "
                f"(id={row['id']}, pair={row['pair']!r})")
        now = self.clock.now()
        transitions.transition_with_record(
            self.conn, row["id"], [(S.CLOSING, {"close_reason": reason})], now,
            record={"close_price": snapshot.price, "close_price_at": snapshot.captured_at or now,
                    "close_reason": reason, "close_basis": None})
        self.close_sent.add(row["id"])
        try:
            br = self.broker.close(row, snapshot.price, reason)
        except Exception as e:  # noqa: BLE001
            br = BrokerResult(status="unknown", message=safe_error_text(e))
        if br.status != "ok":
            return self._close_unknown(row, now)
        return self._finish_close(row, snapshot.price,
                                  snapshot.spec.contract_size, snapshot.rate,
                                  snapshot.rate_degraded, reason, now,
                                  snapshot.rate_degraded_reason)

    def close_from_snapshot(self, intent: TradeIntent, iid: int,
                            snapshot: "CloseSnapshot | None", *,
                            max_snapshot_age_sec: float) -> dict:
        """commit-core 相専用 (裁定書 F-1 / CR-2 / P8-01) — **core_lock
        保持中に呼ぶこと**。①DB 状態を読み直して row の現況を確定
        (commit-pre 後に状態が変わっていないか確認) ②`snapshot` が None
        (commit-pre 時点で row が OPEN でなく取得をスキップした場合、また
        は commit-pre 後に OPEN へ遷移した稀なケース) なら lock 内で
        取得し直さず reject する ③鮮度再検証 (lock 内での再取得はしない)
        ④`close_order_from_snapshot` へ委譲。"""
        now = self.clock.now()
        row = orders.get(self.conn, intent.order_id)
        if row is None or row["status"] != S.OPEN.value:
            reasons = [f"order {intent.order_id} is not open"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="execution")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": intent.order_id,
                    "reasons": reasons}
        if snapshot is None:
            reasons = [
                "close snapshot unavailable (order was not open at "
                "commit-pre time) — rejecting rather than re-fetching "
                "while holding core_lock (設計書 §3.1)"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="execution")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": intent.order_id,
                    "reasons": reasons}
        age_sec = (now - snapshot.captured_at).total_seconds()
        if age_sec > max_snapshot_age_sec:
            reasons = [
                f"close snapshot is stale ({age_sec:.1f}s > "
                f"{max_snapshot_age_sec}s) — rejecting rather than "
                "re-fetching while holding core_lock (設計書 §3.1)"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="execution")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": intent.order_id,
                    "reasons": reasons}
        rejected = self._reject_close_if_held(row, iid, now)
        if rejected is not None:
            return rejected
        intents_store.set_gate_result(self.conn, iid, accepted=True,
                                      reject_reason=None,
                                      reject_category=None)
        try:
            final = self.close_order_from_snapshot(row, snapshot, reason="llm_close")
        except SnapshotCoverageError as e:
            # A1: pair チェック失敗など、snapshot の同一性が確認できない
            reasons = [f"close snapshot coverage error: {e}"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="execution")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": intent.order_id,
                    "reasons": reasons}
        result = "closed" if final == S.CLOSED else "unknown"
        return {"result": result, "order_id": row["id"], "reasons": []}

    def cancel_order(self, row: dict, reason: str, *, note: str | None = None) -> S:
        """取消の共通経路 (LLM cancel / 期限切れ / 予約維持 / クローズ移行)。
        戻り値は遷移後の状態。"""
        now = self.clock.now()
        transitions.transition(self.conn, row["id"], S.CANCELLING, now)
        try:
            br = self.broker.cancel(row)
        except Exception as e:  # noqa: BLE001 — 結果不明として扱う (codex 2)
            br = BrokerResult(status="unknown",
                              message=safe_error_text(e))
        if br.status == "ok":
            transitions.transition(self.conn, row["id"], S.CANCELLED, now,
                                   close_reason=reason)
            self.activity.write(Category.TRADE, "limit_cancelled",
                                f"{row['pair']} ({reason})"
                                + (f" {note}" if note else ""),
                                ref_id=str(row["id"]))
            return S.CANCELLED
        if br.status == "rejected":
            # 既に約定済み等 — 取消/約定競合 (設計書 §5)
            transitions.transition(self.conn, row["id"], S.PROTECTION_PENDING,
                                   now)
            return S.PROTECTION_PENDING
        transitions.transition(self.conn, row["id"], S.CANCEL_UNKNOWN, now)
        self._notify(f"[agentic-fx] 取消結果不明 #{row['id']}")
        return S.CANCEL_UNKNOWN

    def cancel_intent(self, intent: TradeIntent, iid: int) -> dict:
        row = orders.get(self.conn, intent.order_id)
        if row is None or row["status"] != S.PENDING_FILL.value:
            reasons = [f"order {intent.order_id} is not pending_fill"]
            intents_store.set_gate_result(self.conn, iid, accepted=False,
                                          reject_reason=reasons[0],
                                          reject_category="execution")
            self.activity.write(Category.TRADE, "gate_rejected", reasons[0],
                                ref_id=str(iid))
            return {"result": "rejected", "order_id": intent.order_id,
                    "reasons": reasons}
        intents_store.set_gate_result(self.conn, iid, accepted=True,
                                      reject_reason=None,
                                      reject_category=None)
        final = self.cancel_order(row, reason="llm_cancel")
        result = "cancelled" if final == S.CANCELLED else "unknown"
        return {"result": result, "order_id": row["id"], "reasons": []}


def intent_payload(intent: TradeIntent, *,
                   reasoning_source: str | None = None) -> dict:
    """`reasoning_source` は reasoning の出所 (strategy / llm /
    llm_with_reactions)。振り返りへ reasoning を渡してよいかの判定に使う。
    None のときはキーを持たない。"""
    payload = {
        "action": intent.action.value, "origin": intent.origin.value,
        "pair": intent.pair,
        "direction": intent.direction.value if intent.direction else None,
        "entry_type": intent.entry_type.value if intent.entry_type else None,
        "horizon": intent.horizon.value if intent.horizon else None,
        "order_id": intent.order_id, "limit_price": intent.limit_price,
        "expires_in_h": intent.expires_in_h, "stop_loss": intent.stop_loss,
        "take_profit": intent.take_profit, "confidence": intent.confidence,
        "reasoning": intent.reasoning, "ref_price": intent.ref_price,
    }
    if reasoning_source is not None:
        payload["reasoning_source"] = reasoning_source
    return payload
