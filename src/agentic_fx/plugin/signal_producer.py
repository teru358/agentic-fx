"""シグナル生産 — 承認済み signal/strategy plugin を評価し signals キューへ
詰める (プラン 7 Task 8、設計書 §6)。

**バケット進行検出 (opus R2 C2)**: 本番の ``now`` は非分格子 (秒・マイクロ
秒を含む) なので「今が丁度バケット境界」という一致判定は永久に成立しない。
代わりに「前回評価したバケットより後、かつ現在のバケット (未確定なので
含まない) より前に開始する確定バケット」を評価対象とする — 各 tick で
``floor = floor_to_bucket(now, meta.timeframe)`` を計算し、``cursor < b <
floor`` かつ ``b >= now − tf幅 × signal_freshness_bars`` を満たすバケット
開始時刻 ``b`` を古い順に評価する。

**評価 cursor はメモリ辞書のみ** (``(plugin.name, content_hash, pair)`` →
評価成功済みバケット開始時刻。テーブル追加なし)。この規則が 3 つの障害を
同時に有界回復する (codex R3 I1):

1. **再起動 (cursor 喪失)**: 鮮度窓内の確定バケットを再評価する。hold
   だったバケットも再評価される。同じ版の重複挿入は signals の UNIQUE が
   防ぐ。版が替わると UNIQUE には掛からないので、採否済みの足は
   ``signals.add`` が版を問わず追加しない。再評価コストは窓幅で有界。
2. **複数バケット停止**: 窓を超えた分は評価しない (鮮度ゲートと同じ裁定
   — 古い判断を今さら起こさない)。窓外の古いバケットは評価せずそのまま
   cursor を進める (自然放棄)。
3. **plugin 失敗**: sandbox 呼び出しが失敗したバケットで catch-up を打ち
   切る (cursor をそのバケットの手前で止める) — 次 tick で同じバケットを
   再試行する。同じ理由でデータ欠損 (df 空) も同じ扱いにする — 「本番
   source にまだ取り込まれていないだけ」を fail-open で捌く。

**source** は本番運用の data source (``settings.datafeed.primary``、
既定 "yfinance") — 承認バックテスト (Task 6) の eval source とは意図的に
異なる (承認 payload の "live_source" に差異を記載済み)。

**評価対象**: 承認済み signal/strategy plugin × 宣言 pairs ∩
settings.pairs (交差の外は warning でスキップ)。signal の ``detect`` は
各出力を ``kind="signal"`` の行にする。strategy の ``evaluate`` は
``action="open"`` の結果だけを ``kind="strategy"`` の行にする
(``"hold"`` は保存しない)。行の ``bar_ts`` は評価対象バケットの開始時刻を
ハーネス (このモジュール) が設定する — plugin 出力からは受け取らない
(sandbox.py の signal 経路は ``bar_ts`` キーそのものを reject する)。

**セッション償却**: ``sandbox_run`` 省略時 (既定 None) は plugin ごとに
``PluginSession`` を 1 個だけ開き、``evaluate_due_plugins`` 呼び出し全体
(複数 pair・複数バケットの catch-up を含む) で使い回す — 1 回の producer
tick で plugin×pair×bucket の数だけ worker サブプロセスを起動しては
性能が成立しない (sandbox.py 自身が明記する設計方針と同じ)。
``sandbox_run`` が注入された場合 (テスト) はセッション管理をバイパスし、
``market_tools.build``/``signal_eval.py`` と同じ呼び出し規約
``sandbox_run(meta, payload, settings=settings.plugin)`` で毎回呼ぶ。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Callable

from agentic_fx.backtest.timeframes import TF_MINUTES, floor_to_bucket, load_closed_frame
from agentic_fx.activity import Category
from agentic_fx.core import market_hours
from agentic_fx.plugin import sandbox as plugin_sandbox
from agentic_fx.plugin.sandbox import REFERENCE_ERROR_CODES
from agentic_fx.plugin.loader import PluginMeta
from agentic_fx.plugin import switch
from agentic_fx.plugin.strategy_adapter import normalize_strategy_payload
from agentic_fx.plugin.deploy_ops import acquire_name_locks
from agentic_fx.plugin.reference_frames import (
    FETCH_STATE_REASONS, RUNTIME_WINDOW_REASON,
    actual_bars_for, judge_reference, latest_native_end, load_reference_frame,
    window_bars_for,
    native_interval,
)
from agentic_fx.plugin.reference import runtime_reference_window_reason
from agentic_fx.plugin.source_state import live_mismatch, source_state
from agentic_fx.store import signals
from agentic_fx.symbols import readable_symbols

if TYPE_CHECKING:
    import sqlite3

    from agentic_fx.config import Settings
    from agentic_fx.plugin.resolve import ResolvedIndicatorSet

_log = logging.getLogger("agentic_fx.plugin.signal_producer")


# 世代を決められないとき (記録が読めない・時刻が壊れている・読取が競合した) の印。
# 保存は版の照合だけで行う。
_UNKNOWN_GENERATION = object()


# 配備を変えた操作の識別子 (切替の決定の最後の番号、完了した配備操作の最後の番号と件数。
# 古い番号の配備操作が後から完了することがある)。name lock の中でも引くので、
# どちらも name の索引だけで辿れる形にする。
_OPERATION_MARKER_SQL = (
    "SELECT (SELECT MAX(op_id) FROM plugin_switch_journal "
    "WHERE name=? AND phase='decided' AND switch_required=1), "
    "(SELECT MAX(op_id) FROM plugin_deploy_ops WHERE name=? AND phase='done'), "
    "(SELECT COUNT(*) FROM plugin_deploy_ops WHERE name=? AND phase='done')")


def _operation_marker(conn, name):
    """配備の操作の識別子。読めなければ ``_UNKNOWN_GENERATION``。"""
    try:
        return tuple(conn.execute(_OPERATION_MARKER_SQL, (name, name, name)).fetchone())
    except Exception:  # noqa: BLE001 — 読取の失敗で signal を止めない
        _log.debug("plugin %s: deployment marker unavailable", name, exc_info=True)
        return _UNKNOWN_GENERATION


def _restored_generation(conn, name):
    """週次の判定と同じ数え方で復元した現世代の (版の content_hash, 始まり)。配備の記録が
    無ければ (None, None)、決められなければ None。読む行は name に絞る。"""
    from agentic_fx import weekly_review
    from agentic_fx.plugin.read_model import ReadInputs
    from agentic_fx.plugin.read_model_inputs import read_db_inputs

    try:
        inputs = ReadInputs(**read_db_inputs(conn, name=name, raise_retryable=True))
        targets = weekly_review.targets_as_of(
            inputs, datetime.max.replace(tzinfo=timezone.utc))
    except Exception:  # noqa: BLE001 — 世代の読取の失敗で signal を止めない
        _log.debug("plugin %s: deployment generation unavailable", name, exc_info=True)
        return None
    target = next((item for item in targets.targets if item.name == name), None)
    if target is None:
        return None, None
    if target.reason is not None:
        return None
    return target.content_hash, target.started_at

# market_tools.build / signal_eval.py と同じ注入シグネチャ規約:
# (meta, payload, *, settings) -> dict。
SandboxRunFn = Callable[..., dict]

# 評価失敗 (sandbox 例外・データ欠損) を catch-up ループ内で統一的に扱う
# ための内部呼び出し規約: (meta, payload) -> dict。
_CallFn = Callable[[PluginMeta, dict], dict]


@dataclass(frozen=True)
class EvaluationStatus:
    """戦略 1 版 × 通貨の、最後に判定した時刻と今判定できない理由 (固定の語)。

    ``reason`` が無ければ直近の判定はできている。signal が出なくても判定に数える。
    """

    last_evaluated_at: datetime | None = None
    last_bar_time: datetime | None = None
    reason: str | None = None
    detail: str | None = None
    required_bars: int | None = None
    available_bars: int | None = None


class SignalProducer:
    """評価 cursor (メモリのみ) を保持する signal/strategy plugin 評価器。

    1 インスタンス = 1 cursor 集合。service が再起動して producer を作り
    直せば cursor は失われ、鮮度窓内の確定バケットが catch-up 再評価される
    (重複挿入は ``signals.add`` が防ぐ)。
    """

    def __init__(self, reference_state: Callable[[tuple[str, str]], str | None] | None = None,
                 *, clock: Callable[[], datetime] | None = None) -> None:
        # 今の時計。配備の記録の時刻がこれより先なら、時計が戻っている。
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        # (symbol, native interval) -> ingest が最後に観測した取得の状態
        # (source_unavailable / fetch_failed / budget_deferred / ok)。
        self.reference_state = reference_state
        # 評価 1 本・session の後始末 1 本が終わるたびに呼ぶ (停滞の見張り用)。
        self.progress: Callable[[], None] = lambda: None
        # Membership of readable symbols is invariant per settings object.
        self._readable: frozenset[str] = frozenset()
        self._readable_for = None
        # (plugin.name, content_hash, pair) -> 最後に評価成功したバケット開始時刻
        self._cursor: dict[tuple[str, str, str], datetime] = {}
        # The set is deliberately in-memory like the cursor: an outage should
        # yield one diagnostic per unchanged shortage, then recover silently.
        self._insufficient_closed: set[tuple[str, str, str, str]] = set()
        # 評価失敗の通知間引き: (plugin, content_hash, pair, bucket, result)
        # -> 同じ失敗を観測した回数。メモリのみ (再起動で初回通知に戻る)。
        self._failure_notices: dict[
            tuple[str, str, str, datetime, str], int] = {}
        self._paused = False
        # (plugin, content_hash, pair) -> 状態。一覧を作る thread が読むので、
        # 書き換えずに mapping ごと差し替える。メモリのみ。
        self._status: dict[tuple[str, str, str], EvaluationStatus] = {}
        self._source_notices: dict[tuple[str, str, str], str] = {}
        # reference_unavailable は判断足ごとに 1 回。key ごとに最後に記録した bucket だけ持つ。
        self._reference_notices: dict[tuple[str, str, str], date] = {}
        # (strategy, pair, symbol, timeframe) -> 直近に記録した reason。None なら使える。
        self._reference_states: dict[tuple[str, str, str, str], str] = {}

    def evaluation_status(self, name: str, content_hash: str,
                          pair: str) -> EvaluationStatus | None:
        """起動してから一度も判定を試みていなければ None。"""
        return self._status.get((name, content_hash, pair))

    def _note_judged(self, key: tuple[str, str, str], now: datetime,
                     bar_time: datetime) -> None:
        self._note_status(key, last_evaluated_at=now, last_bar_time=bar_time,
                          reason=None)

    def _note_status(self, key: tuple[str, str, str], *, reason: str | None,
                     detail: str | None = None, required_bars: int | None = None,
                     available_bars: int | None = None, **judged) -> None:
        try:
            record = replace(
                self._status.get(key) or EvaluationStatus(), reason=reason,
                detail=detail, required_bars=required_bars,
                available_bars=available_bars, **judged)
            self._status = {**self._status, key: record}
        except Exception:  # noqa: BLE001 — 記録の失敗で判定を止めない
            _log.warning("plugin %s: failed to record evaluation status", key[0])

    def evaluate_due_plugins(self, conn: "sqlite3.Connection", *,
                             plugins: list[PluginMeta], now: datetime,
                             source: str, sandbox_run: SandboxRunFn | None = None,
                             settings: "Settings",
                             resolved_by_identity: (
                                 "dict[tuple[str, str], ResolvedIndicatorSet]"),
                             activity=None, plugins_root: Path | None = None,
                             ) -> int:
        """承認済み signal/strategy plugin のうち評価期限が来たバケットを
        評価し、新規挿入した signals 行の総数を返す。

        ``plugins`` は ``plugin_loader.approved_plugins()`` の戻り値
        (承認済み・任意 kind 混在) をそのまま渡してよい — kind が
        signal/strategy 以外の要素はここで無視する。

        [indicator-consumption-wiring] §2.3 (codex plan r2 束2 Critical 是正):
        `resolved_by_identity` は `InventoryBuildResult.resolved` をそのまま
        (キー `(name, content_hash)`) 渡したもの。**strategy は解決済みの
        ものしか評価しない** — 未解決の strategy は warning + skip
        (fail closed。producer には再解決の責務を持たせない)。

        `resolved` の取得キーは `(meta.name, meta.content_hash)` (Global
        Constraints の既存 identity と同じ) — `content_hash` だけでは、
        同一 content_hash (= `plugin.py` + `config.yaml` が完全に同一バイト
        列) を持つ別名 strategy が存在したとき、どちらの `ResolvedIndicatorSet`
        を渡すべきか一意に決まらない。

        **session cache のキーは `content_hash` 単独のまま変えない**
        (codex plan r2 束2 Critical への回答、根拠 3 点):
        (1) content_hash は plugin.py + config.yaml のバイト列そのものの
        hash であり、config.yaml には依存宣言 (`indicators:` ブロックと
        pin) も含まれる — content_hash が一致する 2 つの strategy は
        依存宣言も含めてバイト単位で同一なので、同じ inventory 構築の中で
        解決された `ResolvedIndicatorSet` は値として等価になる。
        (2) resolved の**受け渡し**は `(name, hash)` 単位に保つ (上記) ため、
        「渡す値の identity 保証」と「subprocess 再利用の単位」を分離できる。
        (3) `(name, hash)` を session cache キーに含めると、同一コードの
        strategy を改名しただけで無駄に subprocess が増える退行を生む。
        """
        if not market_hours.is_market_open(now):
            if not self._paused:
                next_open = market_hours.next_expected_trading_time(
                    now, timedelta(minutes=1))
                _log.info(
                    "market closed — signal evaluation paused until %s",
                    next_open.isoformat())
                self._paused = True
            return 0
        if self._paused:
            _log.info("market open — signal evaluation resumed")
            self._paused = False

        inserted = 0
        sessions: dict[str, plugin_sandbox.PluginSession] = {}

        def _call(meta: PluginMeta, payload: dict) -> dict:
            if sandbox_run is not None:
                return sandbox_run(meta, payload, settings=settings.plugin)
            session = sessions.get(meta.content_hash)
            if session is None:
                session = plugin_sandbox.PluginSession(
                    meta, settings=settings.plugin,
                    resolved=resolved_by_identity.get(
                        (meta.name, meta.content_hash)))
                session.__enter__()
                sessions[meta.content_hash] = session
            return session.call(payload)

        # 今回評価する (plugin, pair)。対象から外れた plugin・pair や旧 hash の
        # 失敗記録を残すと、plugin の更新のたびに増え続けるので先に落とす。
        work: list[tuple[PluginMeta, str]] = []
        for meta in plugins:
            if meta.kind not in ("signal", "strategy"):
                continue
            if (meta.kind == "strategy"
                    and (meta.name, meta.content_hash)
                    not in resolved_by_identity):
                _log.warning(
                    "plugin %s: indicator dependencies are unresolved — "
                    "skipping (fail closed)", meta.name)
                continue
            for pair in meta.pairs:
                if pair not in settings.pairs:
                    _log.warning(
                        "plugin %s: pair %s is not in settings.pairs — "
                        "skipping", meta.name, pair)
                    self._note_status((meta.name, meta.content_hash, pair),
                                      reason="pair_not_configured")
                    continue
                work.append((meta, pair))
        live = {(m.name, m.content_hash, p) for m, p in work}
        for k in [k for k in self._failure_notices if k[:3] not in live]:
            del self._failure_notices[k]

        try:
            for meta, pair in work:
                inserted += self._evaluate_one(
                    conn, meta, pair, now=now, source=source, call=_call,
                    settings=settings, activity=activity,
                    resolved=resolved_by_identity.get((meta.name, meta.content_hash)),
                    plugins_root=plugins_root, reference_state=self.reference_state)
        finally:
            # 1 本の close の失敗で後続の session の後始末を飛ばさない
            for session in sessions.values():
                try:
                    session.close()
                except Exception:  # noqa: BLE001
                    _log.warning("plugin session close failed", exc_info=True)
                self.progress()
        return inserted

    def _evaluate_one(self, conn: "sqlite3.Connection", meta: PluginMeta,
                      pair: str, *, now: datetime, source: str,
                      call: _CallFn, settings: "Settings", activity=None,
                      resolved=None, plugins_root: Path | None = None,
                      reference_state=None) -> int:
        """1 plugin × 1 pair 分の catch-up 評価。古いバケットから順に評価し、
        失敗したバケットの手前で打ち切る (cursor はそこまでしか進めない)。
        """
        tf = meta.timeframe
        width = timedelta(minutes=TF_MINUTES[tf])
        floor = floor_to_bucket(now, tf)
        freshness_cutoff = now - width * settings.plugin.signal_freshness_bars
        freshness_bucket = floor_to_bucket(freshness_cutoff, tf)
        key = (meta.name, meta.content_hash, pair)
        # 鮮度窓を過ぎて評価されなくなった (自然放棄された) バケットの失敗記録。
        # cursor が無いまま窓が進んだ場合はループに入らないので、ここで落とす。
        self._release_failures(meta.name, pair, older_than=freshness_cutoff)
        cursor = self._cursor.get(key)
        start = (cursor + width if cursor is not None
                 else freshness_bucket)

        inserted = 0
        b = start
        while b < floor:
            if b < freshness_cutoff:
                # 窓外の古いバケット — 評価せず自然放棄 (cursor だけ進める)
                self._cursor[key] = b
                b += width
                continue
            try:
                inserted += self._evaluate_bucket(
                    conn, meta, pair, b, now=now, width=width, source=source,
                    call=call, settings=settings, resolved=resolved,
                    plugins_root=plugins_root, activity=activity,
                    reference_state=reference_state)
            except _ReferenceUnavailable as e:
                # plugin の失敗ではない。cursor は進めず、参照が戻れば次 tick で同じ
                # bucket を評価する (鮮度窓を過ぎれば自然に放棄される)。
                self._note_status(key, reason="reference_unavailable", detail=e.reason)
                self._report_reference_unavailable(meta, pair, b, e, activity)
                break
            except _SourceLockTimeout:
                self._note_status(key, reason="plugin_lock_busy")
                self._report_source_state(meta, pair, "lock_timeout", activity)
                break
            except _GenerationChanged as e:
                self._note_status(key, reason=e.reason)
                self._report_source_state(meta, pair, e.reason, activity)
                break
            except _SourceNotLive as e:
                self._note_status(key, reason="not_deployed_version", detail=e.reason)
                self._report_source_state(meta, pair, e.reason, activity)
                break
            except _InsufficientClosedBars as e:
                self._note_status(key, reason="insufficient_bars",
                                  required_bars=meta.max_bars,
                                  available_bars=e.available)
                shortage = (meta.name, pair, source, meta.timeframe)
                if shortage not in self._insufficient_closed:
                    self._insufficient_closed.add(shortage)
                    _write_activity(
                        activity, "plugin_insufficient_closed_bars",
                        "consumer=%s source=%s interval=%s required=%d available=%d"
                        % (meta.name, source, meta.timeframe,
                           meta.max_bars, e.available),
                        meta.name)
                break
            except _BucketDataMissing as e:
                # 取り込みラグ等でデータが無いだけで plugin の失敗ではない。
                # 人間向けの activity にはせず、技術ログだけに残す。
                # 確定の猶予の間は足がまだ無くて当たり前なので、理由にしない。
                # 丸ごと閉場だった足も同じ (開場直後に閉場中の足を見にいく)。
                if (now >= b + width + timedelta(
                        seconds=settings.datafeed.closed_bar_grace_sec)
                        and (market_hours.is_market_open(b)
                             or market_hours.is_market_open(
                                 b + width - timedelta(seconds=1)))):
                    self._note_status(key, reason="bars_missing_or_stale")
                _log.warning(
                    "plugin %s (%s): evaluation failed at bucket %s (%s) — "
                    "cursor not advanced, retry next tick",
                    meta.name, pair, b.isoformat(), e)
                break
            except Exception as e:  # noqa: BLE001 — plugin 単位で fail-open
                self._note_status(key, reason="worker_failed", detail=_failure_result(e))
                self._report_failure(meta, pair, b, e, activity)
                break
            finally:
                self.progress()
            self._cursor[key] = b
            self._note_judged(key, now, b)
            self._source_notices.pop(key, None)
            # 成功したら、この plugin × pair の失敗の間引き状態は解除する。
            self._release_failures(meta.name, pair, hash_=meta.content_hash)
            b += width
        return inserted

    def _report_source_state(self, meta: PluginMeta, pair: str, reason: str,
                             activity) -> None:
        key = (meta.name, meta.content_hash, pair)
        if self._source_notices.get(key) == reason:
            return
        self._source_notices[key] = reason
        event = ("plugin_skipped_lock_timeout" if reason == "lock_timeout"
                 else "plugin_skipped_generation"
                 if reason in (_DEPLOYMENT_CHANGED, _TICK_BEFORE_DEPLOYMENT)
                 else "plugin_skipped_not_live")
        _write_activity(activity, event,
                        "name=%s reason=%s" % (meta.name, reason), meta.name)

    def _release_failures(self, name: str, pair: str, *,
                          hash_: str | None = None,
                          older_than: datetime | None = None) -> None:
        """間引き状態を解除する。`hash_` は「その hash」、`older_than` は
        「それより古いバケット」を対象に絞る。"""
        for k in list(self._failure_notices):
            if k[0] != name or k[2] != pair:
                continue
            if hash_ is not None and k[1] != hash_:
                continue
            if older_than is not None and k[3] >= older_than:
                continue
            del self._failure_notices[k]

    def _report_failure(self, meta: PluginMeta, pair: str, bucket: datetime,
                        exc: Exception, activity) -> None:
        """評価失敗を固定分類にし、初回と 61・121…回目だけ activity と
        warning に出す。同じ失敗を毎 tick 出すと、人間の読む面が埋まる。"""
        result = _failure_result(exc)
        key = (meta.name, meta.content_hash, pair, bucket, result)
        count = self._failure_notices.get(key, 0) + 1
        self._failure_notices[key] = count
        if count % _NOTICE_INTERVAL != 1:
            return
        suffix = _sandbox_reason_suffix(result, exc)
        suffix += (f" suppressed_count={_NOTICE_INTERVAL}" if count > 1 else "")
        _log.warning(
            "plugin %s (%s): evaluation failed at bucket %s (%s) result=%s — "
            "cursor not advanced, retry next tick",
            meta.name, pair, bucket.isoformat(), exc, result)
        # 本文は固定分類だけ (例外文字列・stderr・パスは技術ログにのみ残す)。
        _write_activity(
            activity, "plugin_eval_failed",
            "consumer=%s pair=%s interval=%s bucket=%s result=%s%s"
            % (meta.name, pair, meta.timeframe, bucket.isoformat(),
               result, suffix),
            meta.name)

    def _evaluate_bucket(self, conn: "sqlite3.Connection", meta: PluginMeta,
                         pair: str, bucket_start: datetime, *, now: datetime,
                         width: timedelta, source: str, call: _CallFn,
                         settings: "Settings", resolved=None,
                         plugins_root: Path | None = None, activity=None,
                         reference_state=None) -> int:
        if plugins_root is not None:
            # worker を起動する前の安い検査。正しさは lock 内の再検証が担う。
            reason = live_mismatch(
                plugins_root, name=meta.name, content_hash=meta.content_hash,
                artifact_hash=meta.artifact_hash)
            if reason is not None:
                raise _SourceNotLive(reason)
        bucket_end = bucket_start + width
        df = load_closed_frame(
            conn, pair, meta.timeframe, source, meta.max_bars, now,
            grace=timedelta(seconds=settings.datafeed.closed_bar_grace_sec),
        )
        # fix round 1 F3 (codex): df が非空でも「末尾行 = 対象バケット」と
        # は限らない — 取り込みラグ/欠損で対象バケット分の 1m 行が 1 本も
        # 無い場合、resample はそのバケットの行を生成せず、df の末尾は
        # それより古い (既に評価済みの) バケットのままになる。この状態を
        # 「評価完了」として扱い bar_ts=bucket_start の signal を偽造して
        # cursor を進めてしまうと、後から本物のバーが取り込まれても二度と
        # 再評価されない (cursor はバケット単位の単調増加のみ)。空 df と
        # 同じ扱い (fail-open・cursor を進めず次 tick 再試行) にする。
        if df.empty or df.index[-1] != bucket_start:
            raise _BucketDataMissing(
                f"target bucket not yet present in {source} data for "
                f"{pair} {meta.timeframe} bucket starting "
                f"{bucket_start.isoformat()}")

        # `load_resampled_frame` は「在る分だけ」を返すので、要求 max_bars に
        # 満たない窓でも上の fail-open 分岐には入らない (末尾バケットは
        # 存在する)。切り詰められた系列で指標が計算され signal がそのまま
        # 出るため、無音のまま品質が落ちる。承認時は削除されない履歴
        # テーブルで評価するので、この劣化は本番でしか現れない。窓が
        # 足りない主因はキャッシュ保持期間なので、設定名を出して知らせる。
        if len(df) < meta.max_bars:
            raise _InsufficientClosedBars(len(df))
        self._insufficient_closed.discard((meta.name, pair, source, meta.timeframe))

        # 足がそろって計算に入る直前に読む (足を待つ間は読まない)
        generation = _UNKNOWN_GENERATION
        if plugins_root is not None and meta.kind == "strategy":
            try:
                generation = self._generation_at_start(conn, meta, plugins_root, now)
            except _GenerationChanged:
                raise
            except Exception:  # noqa: BLE001 — 世代を決められないときは版の照合だけ
                _log.debug("plugin %s: deployment generation unavailable", meta.name,
                           exc_info=True)

        bar_ts = bucket_start.isoformat()
        native_interval = "1h" if meta.timeframe in ("4h", "1d") else meta.timeframe
        provenance = {"live_source": source, "source": source,
                      "interval": meta.timeframe, "bar_time": bar_ts,
                      "bars_origin": f"{source}:{native_interval}"}
        if meta.kind == "signal":
            result = call(meta, {"df": df, "params": meta.params})
            def insert() -> int:
                inserted = 0
                for i, sig in enumerate(result["signals"]):
                    row_id = signals.add(
                        conn, plugin=meta.name, content_hash=meta.content_hash,
                        pair=pair, timeframe=meta.timeframe, bar_ts=bar_ts,
                        kind="signal", payload={**sig, **provenance}, now=now)
                    if row_id is not None:
                        inserted += 1
                    elif i > 0:
                        # UNIQUE (plugin, content_hash, pair, timeframe, bar_ts)
                        # は同一バケットで 1 出力しか保持できない。2 出力目以降が
                        # dedupe で音もなく消えることはログに残す。
                        _log.warning(
                            "plugin %s (%s): signal[%d] at bar_ts=%s was "
                            "dropped by the (plugin, content_hash, pair, "
                            "timeframe, bar_ts) UNIQUE constraint — only the "
                            "first signal per bucket is stored",
                            meta.name, pair, i, bar_ts)
                return inserted
            return self._insert_while_live(
                conn, meta, resolved, plugins_root, settings, insert)

        # strategy: action="open" のみ保存 ("hold" は非保存)
        payload = {"df": df, "params": meta.params}
        references = self._reference_frames(
            conn, meta, pair, df, now=now, source=source, settings=settings,
            resolved=resolved, activity=activity, reference_state=reference_state)
        if references.frames:
            payload["frames"] = references.frames
        try:
            result = call(meta, payload)
        except plugin_sandbox.SandboxError as exc:
            if getattr(exc, "code", None) in REFERENCE_ERROR_CODES:
                reason = ("indicator_unavailable"
                          if exc.code == "indicator_unavailable" else "missing")
                for symbol, timeframe in references.coordinates:
                    self._note_reference_state(
                        meta, pair, symbol, timeframe, reason, None, activity)
                raise _ReferenceUnavailable(reason) from exc
            raise
        for symbol, timeframe in references.coordinates:
            self._note_reference_state(meta, pair, symbol, timeframe, None, None, activity)
        if result.get("action") != "open":
            return 0
        def insert_strategy() -> int:
            executable = normalize_strategy_payload(result, pair, provenance)
            if executable is None:
                raise ValueError("strategy open result normalized to no payload")
            row_id = signals.add(
                conn, plugin=meta.name, content_hash=meta.content_hash,
                pair=pair, timeframe=meta.timeframe, bar_ts=bar_ts,
                kind="strategy", payload=executable,
                contract_version="executable_v1", now=now)
            if row_id is None and signals.decided_by_other_version(
                    conn, plugin=meta.name, content_hash=meta.content_hash,
                    pair=pair, timeframe=meta.timeframe, bar_ts=bar_ts):
                # cursor はこの足を越えるので、記録は足ごとに 1 回
                _write_activity(
                    activity, "signal_bar_already_decided",
                    "consumer=%s pair=%s interval=%s bucket=%s"
                    % (meta.name, pair, meta.timeframe, bar_ts), meta.name)
            return 1 if row_id is not None else 0
        return self._insert_while_live(
            conn, meta, resolved, plugins_root, settings, insert_strategy,
            generation=generation)

    def _generation_at_start(self, conn, meta: PluginMeta, plugins_root: Path,
                             now: datetime):
        """保存直前に比べる操作の識別子を返す。tick が配備より前なら次の tick に回す。
        記録が時計や実際の配備と食い違うときは世代不明 (版の照合だけで保存する)。"""
        marker = _operation_marker(conn, meta.name)
        restored = _restored_generation(conn, meta.name)
        if restored is None:
            return _UNKNOWN_GENERATION
        content_hash, started_at = restored
        if started_at is None:
            return marker
        if started_at > self._clock():
            return _UNKNOWN_GENERATION
        # 配備中の版が meta のままなのに、復元した版が違う
        if (content_hash != meta.content_hash and live_mismatch(
                plugins_root, name=meta.name, content_hash=meta.content_hash,
                artifact_hash=meta.artifact_hash) is None):
            return _UNKNOWN_GENERATION
        if now < started_at:
            raise _GenerationChanged(_TICK_BEFORE_DEPLOYMENT)
        return marker

    def _reference_frames(self, conn, meta: PluginMeta, pair: str, df, *,
                          now: datetime, source: str, settings, resolved,
                          activity, reference_state) -> "_References":
        """strategy の参照 frame を作り、使えないものがあれば呼出し前に skip する。

        既存の self・同一 timeframe dependency (frame_id なし) は main df を使うので
        何も作らない。frame は ``frame_id`` で 1 回だけ作る。
        """
        items = [item for item in (resolved.items if resolved is not None else ())
                 if item.frame_id is not None]
        if not items:
            return _References({}, ())
        grace = timedelta(seconds=settings.datafeed.closed_bar_grace_sec)
        if self._readable_for is not settings:
            self._readable = frozenset(readable_symbols(settings))
            self._readable_for = settings
        readable = self._readable
        tf = timedelta(minutes=TF_MINUTES[meta.timeframe])
        bucket_start = df.index[-1]
        d_last = df.index[-1] + tf
        frames: dict = {}
        coordinates: list[tuple[str, str]] = []
        for item in items:
            symbol = pair if item.symbol_mode == "self" else item.literal_symbol
            ref_tf = item.timeframe
            actual = actual_bars_for(df.index, meta.timeframe, ref_tf)
            if item.frame_id not in frames:
                fetch_state = (reference_state((symbol, native_interval(ref_tf)))
                               if reference_state is not None else None)
                frame = None
                if item.symbol_mode == "self" or symbol in readable:
                    frame = load_reference_frame(
                        conn, symbol, reference_timeframe=ref_tf, source=source,
                        d_last=d_last, now=now, grace=grace,
                        actual_bars=actual, max_age_seconds=item.max_age_seconds)
                if frame is None:
                    aligned = None
                else:
                    aligned = judge_reference(
                        frame, bucket_start=bucket_start, strategy_timeframe=meta.timeframe,
                        reference_timeframe=ref_tf, max_age_seconds=item.max_age_seconds)
                usable = aligned is not None and aligned.row_start is not None and aligned.fresh
                if not usable:
                    age = (None if aligned is None or aligned.age is None
                           else int(aligned.age.total_seconds()))
                    if fetch_state in FETCH_STATE_REASONS:
                        reason = fetch_state
                    elif aligned is not None and aligned.row_start is not None:
                        reason = "age_exceeded"
                    else:
                        # 窓の中に行が無い。窓より古い行があれば古すぎる、無ければ missing。
                        newest = (latest_native_end(
                            conn, symbol, reference_timeframe=ref_tf, source=source,
                            d_last=d_last) if frame is not None else None)
                        reason = "missing" if newest is None else "age_exceeded"
                        if newest is not None:
                            age = int((d_last - newest).total_seconds())
                    self._note_reference_state(meta, pair, symbol, ref_tf, reason, age, activity)
                    raise _ReferenceUnavailable(reason)
                frames[item.frame_id] = frame
                coordinates.append((symbol, ref_tf))
            window = window_bars_for(frames[item.frame_id].index, df.index,
                                     meta.timeframe, ref_tf)
            if runtime_reference_window_reason(window, max_bars=item.max_bars):
                raise _ReferenceUnavailable(RUNTIME_WINDOW_REASON)
        return _References(frames, tuple(coordinates))

    def _note_reference_state(self, meta: PluginMeta, pair: str, symbol: str, timeframe: str,
                              reason: str | None, age: int | None, activity) -> None:
        """参照 frame の状態が変わったときだけ activity に出す。"""
        key = (meta.name, pair, symbol, timeframe)
        previous = self._reference_states.get(key)
        if reason == previous:
            return
        if reason is None:
            del self._reference_states[key]
            _write_activity(
                activity, "reference_recovered",
                "strategy=%s pair=%s symbol=%s timeframe=%s recovered_from=%s"
                % (meta.name, pair, symbol, timeframe, previous), meta.name)
            return
        self._reference_states[key] = reason
        _write_activity(
            activity, "reference_stale",
            "strategy=%s pair=%s symbol=%s timeframe=%s reason=%s age=%s"
            % (meta.name, pair, symbol, timeframe, reason,
               "-" if age is None else age), meta.name)

    def _report_reference_unavailable(self, meta: PluginMeta, pair: str,
                                      bucket: datetime, exc: "_ReferenceUnavailable",
                                      activity) -> None:
        key = (meta.name, meta.content_hash, exc.reason)
        day = bucket.astimezone(timezone.utc).date()
        if self._reference_notices.get(key) == day:
            return
        self._reference_notices[key] = day
        _write_activity(
            activity, "reference_unavailable",
            "strategy=%s pair=%s bucket=%s reason=%s"
            % (meta.name, pair, bucket.isoformat(), exc.reason), meta.name)

    def _insert_while_live(self, conn, meta: PluginMeta, resolved,
                           plugins_root: Path | None, settings, insert,
                           *, generation=_UNKNOWN_GENERATION) -> int:
        if plugins_root is None:
            return insert()
        names = {meta.name}
        if resolved is not None:
            names.update(item.plugin_name for item in resolved.items)
        deadline = monotonic() + settings.worker.plugin_lock_timeout_sec
        try:
            with acquire_name_locks(plugins_root, names, deadline=deadline):
                reason = source_state(
                    conn, plugins_root, name=meta.name,
                    content_hash=meta.content_hash,
                    artifact_hash=meta.artifact_hash,
                    indicators=resolved.items if resolved is not None else None)
                if reason is not None:
                    raise _SourceNotLive(reason)
                if generation is not _UNKNOWN_GENERATION:
                    current = _operation_marker(conn, meta.name)
                    if current is not _UNKNOWN_GENERATION and current != generation:
                        raise _GenerationChanged(_DEPLOYMENT_CHANGED)
                return insert()
        except switch.PluginBusyError as exc:
            raise _SourceLockTimeout() from exc


class _SourceLockTimeout(Exception):
    pass


_DEPLOYMENT_CHANGED = "deployment_changed"
_TICK_BEFORE_DEPLOYMENT = "tick_before_deployment"


class _GenerationChanged(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _ReferenceUnavailable(Exception):
    """必要な参照 frame が使えない。plugin の失敗ではなく strategy 単位の skip。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _References:
    __slots__ = ("frames", "coordinates")

    def __init__(self, frames: dict, coordinates: tuple) -> None:
        self.frames = frames
        self.coordinates = coordinates


class _SourceNotLive(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


# 失敗通知の再通知間隔 (初回の次は 61・121… 回目)。内部定数。
_NOTICE_INTERVAL = 60

# SandboxError.code → live の固定分類。ここに無い code (検証失敗など
# 既定の backtest_failed を含む) は plugin 側の失敗として plugin_error にする。
_SANDBOX_CODE_TO_RESULT = {
    "timeout": "timeout",
    "cpu_limit": "cpu_limit",
    "crashed": "crashed",
    "plugin_error": "plugin_error",
    "protocol_error": "plugin_error",
    "sandbox_unavailable": "sandbox_unavailable",
}


def _write_activity(activity, event: str, summary: str, ref_id: str) -> None:
    """activity への書き込みの失敗で scheduler tick を落とさない。例外文字列は
    人間向けの面に出さないので、技術ログにも固定の文言だけ残す。"""
    if activity is None:
        return
    try:
        activity.write(Category.TECH, event, summary, ref_id=ref_id)
    except Exception:  # noqa: BLE001 — 記録の失敗で評価を止めない
        _log.warning("plugin %s: failed to write %s activity", ref_id, event)


def _sandbox_reason_suffix(result: str, exc: Exception) -> str:
    """`sandbox_unavailable` と SIGSYS による `crashed` にだけ固定 enum の reason を足す。"""
    reason = getattr(exc, "sandbox_reason", None)
    if not isinstance(exc, plugin_sandbox.SandboxError) or not isinstance(reason, str):
        return ""
    if result == "sandbox_unavailable" or (
            result == "crashed" and reason == "sigsys_unattributed"):
        return f" sandbox_reason={reason}"
    return ""


def _failure_result(exc: Exception) -> str:
    if isinstance(exc, plugin_sandbox.SandboxError):
        return _SANDBOX_CODE_TO_RESULT.get(
            getattr(exc, "code", None), "plugin_error")
    return "internal_error"


class _BucketDataMissing(ValueError):
    """対象バケットの確定足がまだ cache に無い (plugin の失敗ではない)。"""


class _InsufficientClosedBars(Exception):
    def __init__(self, available: int) -> None:
        self.available = available
