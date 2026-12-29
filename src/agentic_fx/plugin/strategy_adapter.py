"""strategy 評価アダプタ — plugin (`evaluate`) を `IntentSource` へ変換する
(プラン 7 Task 5、設計書 §6)。

`IntentSource = Callable[[Bar], dict | None]` (backtest/runner.py) は
「評価 timeframe の確定バーを受け取り、LLM 出力と同形の intent dict (または
提案なし = None) を返す」契約。本モジュールはこれを strategy kind の
plugin (`evaluate(df, indicators, signals, params)`) で実装する。

**発火条件 (コントローラ裁定)**: `closed_bar.ts + eval_tf 幅` が plugin
宣言 timeframe のバケット境界 (epoch 錨、`timeframes.floor_to_bucket`) に
一致する tick のみ評価する。eval_tf 幅は `closed_bar.interval` から導出
する (`runner._aggregate_bucket` が `interval=eval_timeframe` を設定する
ため、アダプタ側に新引数を足さない — brief 明記)。`closed_bar.interval`
が未知の timeframe なら `ValueError` (fail closed)。発火格子に乗らない
tick は素通しで None を返す。

**幅導出 (レビュー fix round 1 F1 — codex Medium)**: 幅は
`timeframes.TF_MINUTES` ではなく `runner.parse_timeframe` を再利用して
導出する。`TF_MINUTES` は plugin 宣言 timeframe (`PLUGIN_TIMEFRAMES` —
15m/1h/4h/1d) 専用の列挙であり、`run_replay` が実際に受理する任意の
eval_timeframe (`_TF_RE` = 任意の `Nm`/`Nh`、例: 30m/90m/2h) を含まない。
`TF_MINUTES` で幅を引いていた旧実装は、CLI から到達可能な合法な
`--timeframe` (30m 等) で最初の評価が必ず `ValueError` になるバグを持って
いた。新しい写像テーブルは作らず、runner が `run_replay` 自身の駆動に
使っているパーサをそのまま import して使う (二重実装回避)。

**データ供給**: `load_resampled_frame(..., until=bucket_end,
max_bars=meta.max_bars)` — until 排他でも完成判定は
`bucket_end <= until` なので、ちょうど閉じた宣言 tf バケットは含まれる
(Task 0 の契約)。df が空なら評価せず None を返す (発火格子に乗っていても
データが無ければ評価しない — fail closed。source のタイプミスや履歴欠損を
「hold の連続」に読み替えてしまわないための判断)。

**セッション所有権 (コントローラ裁定)**: `session=None` (既定) では初回
発火時に `PluginSession` を lazy 生成して保持し、`close()` で閉じる。
worker サブプロセスは呼び出し `_CALLS_PER_WORKER` 回ごとに作り直す —
CPU 上限は worker 1 つごとに掛かるので、上限が再生の長さでなく 1 回の
重さに掛かるようになる。再生 1 本の合計には `_REPLAY_CPU_LIMIT_SEC` を
別に掛ける。plugin がモジュールの変数に貯めた状態は作り直しで消える
(本番は 1 周ごとに worker を閉じる)。作り直しの時点で前の worker が異常に終わっていたら、次を起こさず失敗にする。`session` が注入された場合は作り直さず、
`close()` もそれを閉じない (所有権は注入者にある — テストでの fake session 差し替え、
将来の producer 等での外部管理セッション共有を壊さないため)。

**SandboxError は捕まえず、呼び出し元へそのまま貫通させる** (fail closed —
plugin の実行時エラーは「評価そのものの失敗」であり、hold へ読み替えたり
run_replay を続行させたりしない)。
"""
from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Callable, Protocol

from agentic_fx.backtest.runner import parse_timeframe, raise_if_abandoned
from agentic_fx.backtest.timeframes import TF_MINUTES, floor_to_bucket, load_resampled_frame
from agentic_fx.core.contracts import Bar
from agentic_fx.core.plugin_files import PluginFileTooLarge
from agentic_fx.plugin.loader import PluginMeta, content_hash
from agentic_fx.plugin.reference import runtime_reference_window_reason
from agentic_fx.plugin.reference_frames import (
    actual_bars_for, history_reference_frame, judge_reference,
    load_history_native_frame, window_bars_for, window_lower,
)
from agentic_fx.plugin.sandbox import PluginSession, REFERENCE_ERROR_CODES, SandboxError
from agentic_fx.symbols import readable_symbols

if TYPE_CHECKING:
    from agentic_fx.config import Settings
    from agentic_fx.plugin.resolve import ResolvedIndicatorSet


_FRAME_CACHE_SPAN = timedelta(days=30)

# worker を作り直すまでの呼び出し回数。時間でなく回数で区切るのは、同じ入力なら
# 同じ所で作り直され、結果が再現するから
_CALLS_PER_WORKER = 2000
# 再生 1 本で全 worker が使える CPU の合計 (秒)。RPC の時間切れが掛からない
# 提出・承認の gate と CLI にも、終わらない再生が無いようにする
_REPLAY_CPU_LIMIT_SEC = 600
# worker の起動に要る CPU (秒)。残りがこれ未満の上限で起こすと起動の途中で死に、
# 環境の障害 (sandbox_unavailable) と区別できない
_WORKER_STARTUP_CPU_SEC = 5


class _SessionLike(Protocol):
    """`session` 注入シームが満たすべき最小契約 (`PluginSession.call` と
    同じ形)。fake session (テスト) はこれだけを実装すればよい — `close`/
    `__enter__` は「アダプタが lazy 生成する場合」にだけ要求される
    (`PluginSession` 自身が満たす)。"""

    def call(self, payload: dict[str, Any]) -> dict[str, Any]: ...


class PairNotDeclaredError(ValueError):
    """plugin が宣言していない pair を指定した。"""


class PluginStrategyIntentSource:
    """strategy plugin を 1 pair 分の `IntentSource` として振る舞わせる
    アダプタ (1 インスタンス = 1 pair — brief 明記)。`build_intent_source`
    経由で構築する。"""

    def __init__(self, meta: PluginMeta, *, conn: sqlite3.Connection,
                pair: str, dataset, settings: "Settings",
                resolved: "ResolvedIndicatorSet",
                session: _SessionLike | None = None,
                decision_sink: "Callable[[datetime, dict], None] | None" = None,
                should_stop: "Callable[[], bool] | None" = None,
                ) -> None:
        """`should_stop` は worker の作り直しの途中で見る (再生の loop が見るのと
        同じ関数を渡す)。

        `resolved` は**必須** ([indicator-consumption-wiring] §2.3) —
        依存なしでも `ResolvedIndicatorSet.empty(inventory_root)` を渡す。
        アダプタは**内部で再解決しない**: 解決は composition root で 1 回、
        同じオブジェクトがここと `PluginSession` を通って worker まで届く。

        `decision_sink` は**テスト専用の観測面** (設計書 §6、codex r7 I2)。
        `backtest_runs` は metrics しか持たず `orders` は open しか表せない
        ため、hold を含む全時点の照合はこの sink でしか取れない。本番経路は
        常に `None` (既定) — 呼び出し元は渡さない。
        """
        # プラン 8 B 束 (Fable M-1): producer 側 (settings.pairs 外は
        # warning + skip) と対称の検証。adapter は 1 インスタンス = 1 pair
        # の明示的構築であり、meta.pairs に無い pair は「呼び出し側の
        # 取り違え」であって producer のように複数 pair を反復して一部
        # だけ諦める構造ではないため、即座に拒否する (fail closed)。
        if pair not in meta.pairs:
            raise PairNotDeclaredError(
                f"pair {pair!r} is not in plugin {meta.name!r}'s declared "
                f"pairs {meta.pairs!r}")
        self._meta = meta
        self._conn = conn
        self._pair = pair
        self._dataset = dataset
        self._settings = settings
        self._resolved = resolved
        self._session = session
        self._decision_sink = decision_sink
        # session を注入した呼び出し元がその所有者 (close の責務も持つ)。
        # 既定 (None) はこのアダプタ自身が lazy 生成し、自分で閉じる。
        self._owns_session = session is None
        # (symbol, reference timeframe) -> (lower, upper, native rows): a replay reads
        # each reference once per chunk instead of once per strategy bar.
        self._native_cache: dict[tuple[str, str], tuple] = {}
        self._readable: frozenset[str] | None = None
        self._should_stop = should_stop
        # 回収し終えた worker の CPU の合計。1 つでも取れなければ合計は出さない
        self._cpu_sum: float | None = None
        self._cpu_unknown = False
        # 合計の上限の勘定。取れなかった worker は、掛けた上限を使い切ったものと数える
        self._cpu_charged = 0.0
        self._session_cpu_cap = 0
        self._session_calls = 0
        #: 起動した worker の数
        self.workers = 0
        # 親が観測した worker の終了状態。session 参照を消す前に取り込む
        # (close 応答の自己申告ではなく親の wait4 が出所)。
        self.worker_returncode: int | None = None
        self.worker_signal: int | None = None
        # `sandbox_unavailable` の固定 reason、または load 後の SIGSYS の
        # `sigsys_unattributed` (人間向けの activity にだけ出す)
        self.sandbox_reason: str | None = None
        self.worker_pid: int | None = None
        # worker の起動を試みた時点で True。評価前の失敗 (pair 未宣言・履歴なし)
        # と、worker に触れた後の失敗を呼び出し側が区別する。
        self.evaluation_started = False
        # 観測性用カウンタ (brief 上書き節 6): 発火格子に乗り、かつ df が
        # 非空で実際に plugin を評価した回数。CLI はバックテスト完走後に
        # これが 0 なら「plugin が一度も発火しなかった」警告を出せる。
        self.eval_count = 0
        # 発火格子に乗り df が非空なのに strategy を評価しなかった足の数を、
        # 固定 reason ごとに数える (日時・値は持たない)。backtest の応答に出る。
        self.skip_counts: dict[str, int] = {}

    def evaluation_inputs(self) -> dict:
        """結果を変える plugin 側の入力 (版・params・参照する銘柄と足)。"""
        dependencies = [
            {key: value for key, value in item.items() if key != "plugin_py"}
            | {"content_hash": resolved.content_hash}
            for item, resolved in zip(self._resolved.handshake_items(), self._resolved.items)]
        return {"content_hash": self._meta.content_hash, "params": self._meta.params,
                "timeframe": self._meta.timeframe, "max_bars": self._meta.max_bars,
                "pairs": list(self._meta.pairs), "indicator_deps": dependencies,
                "readable_symbols": sorted(readable_symbols(self._settings))}

    @property
    def cpu_sec(self) -> float | None:
        """自分が生成した全 worker の累積 CPU 秒の合計 (`close()` 後に確定)。
        親の `wait4` で回収できた worker は、親が kill した場合も値を持つ。
        注入セッション・未評価と、1 つでも回収できなかった場合は `None`。"""
        if self._cpu_unknown or (self._owns_session and self._session is not None):
            return None
        return self._cpu_sum

    def __call__(self, closed_bar: Bar) -> dict | None:
        # F1 (レビュー fix round 1): TF_MINUTES ではなく runner の
        # parse_timeframe を再利用する (docstring 参照)。パース不能な
        # interval は parse_timeframe 自身が ValueError を送出する
        # (fail closed — 独自メッセージへの包み直しはしない)。
        width = parse_timeframe(closed_bar.interval)
        bucket_end = closed_bar.ts + width
        if floor_to_bucket(bucket_end, self._meta.timeframe) != bucket_end:
            return None  # plugin 宣言 timeframe の境界に乗っていない tick

        df = load_resampled_frame(
            self._conn, self._pair, self._meta.timeframe,
            source=self._dataset.source,
            base_interval=self._dataset.base_interval,
            until=bucket_end, max_bars=self._meta.max_bars)
        if df.empty:
            return None  # 発火格子に乗っていてもデータが無ければ評価しない

        payload: dict[str, Any] = {"df": df, "params": self._meta.params}
        frames, skip_reason = self._reference_frames(df)
        if frames is None:
            # 参照 frame が使えない足は live と同じく strategy skip
            self._count_skip(skip_reason)
            return None
        if frames:
            payload["frames"] = frames

        self.evaluation_started = True
        if (self._owns_session and self._session is not None
                and self._session_calls >= _CALLS_PER_WORKER):
            self._retire_session()
        session = self._ensure_session()
        self.eval_count += 1
        self._session_calls += 1
        try:
            result = session.call(payload)
        except SandboxError as exc:
            if exc.code in REFERENCE_ERROR_CODES:
                self._count_skip("indicator_unavailable")
                return None
            raise
        if self._decision_sink is not None:
            self._decision_sink(bucket_end, result)
        return normalize_strategy_result(result, self._pair)

    def _count_skip(self, reason: str) -> None:
        self.skip_counts[reason] = self.skip_counts.get(reason, 0) + 1

    def _reference_frames(self, df) -> "tuple[dict | None, str]":
        """live の producer と同じ整列規則で参照 frame を作る。

        使えない参照 (窓超過・行なし・age 超過) があれば ``(None, reason)``
        (skip)。reason は live と同じ固定語彙。参照を宣言しない strategy では
        常に空 dict で、payload は変わらない。
        """
        items = [item for item in self._resolved.items if item.frame_id is not None]
        if not items:
            return {}, ""
        if self._readable is None:
            self._readable = frozenset(readable_symbols(self._settings))
        readable = self._readable
        tf = timedelta(minutes=TF_MINUTES[self._meta.timeframe])
        bucket_start = df.index[-1]
        d_last = bucket_start + tf
        frames: dict = {}
        for item in items:
            symbol = self._pair if item.symbol_mode == "self" else item.literal_symbol
            if item.frame_id not in frames:
                if item.symbol_mode != "self" and symbol not in readable:
                    return None, "missing"
                lookback = actual_bars_for(df.index, self._meta.timeframe, item.timeframe)
                frame = self._frame(symbol, item, d_last, lookback)
                aligned = judge_reference(
                    frame, bucket_start=bucket_start,
                    strategy_timeframe=self._meta.timeframe,
                    reference_timeframe=item.timeframe,
                    max_age_seconds=item.max_age_seconds)
                if aligned.row_start is None:
                    return None, "missing"
                if not aligned.fresh:
                    return None, "age_exceeded"
                frames[item.frame_id] = frame
            window = window_bars_for(frames[item.frame_id].index, df.index,
                                     self._meta.timeframe, item.timeframe)
            reason = runtime_reference_window_reason(window, max_bars=item.max_bars)
            if reason:
                return None, reason
        return frames, ""

    def _frame(self, symbol: str, item, d_last, actual: int):
        d_last_dt = d_last.to_pydatetime()
        lower = window_lower(d_last_dt, item.timeframe, actual, item.max_age_seconds)
        key = (symbol, item.timeframe)
        cached = self._native_cache.get(key)
        if cached is None or lower < cached[0] or d_last_dt > cached[1]:
            upper = d_last_dt + _FRAME_CACHE_SPAN
            native = load_history_native_frame(
                self._conn, symbol, reference_timeframe=item.timeframe,
                source=self._dataset.source, base_interval=self._dataset.base_interval,
                since=lower, until=upper)
            cached = (lower, upper, native)
            self._native_cache[key] = cached
        return history_reference_frame(
            cached[2], symbol=symbol, reference_timeframe=item.timeframe,
            lower=lower, d_last=d_last)

    def _ensure_session(self) -> _SessionLike:
        if self._session is None:
            plugin_settings = self._settings.plugin
            remaining = _REPLAY_CPU_LIMIT_SEC - self._cpu_charged
            if remaining < _WORKER_STARTUP_CPU_SEC:
                raise SandboxError(
                    "replay used up its total CPU limit", code="cpu_limit")
            # 残りが worker 1 つの上限より少なければ、残りを OS の上限にする
            cap = min(plugin_settings.sandbox_session_cpu_sec, math.ceil(remaining))
            if cap != plugin_settings.sandbox_session_cpu_sec:
                plugin_settings = plugin_settings.model_copy(
                    update={"sandbox_session_cpu_sec": cap})
            session = PluginSession(self._meta, settings=plugin_settings,
                                    resolved=self._resolved)
            self._session_cpu_cap = cap
            self._session_calls = 0
            try:
                session.__enter__()
            except BaseException as exc:
                # 起動失敗でも親が見た死因は診断として残す。
                self._take_diagnostics(session)
                if (isinstance(exc, SandboxError) and self.eval_count
                        and self._candidate_changed()):
                    raise SandboxError("実行中に候補が変わった",
                                       code="candidate_changed") from exc
                raise
            self._session = session
        return self._session

    def _retire_session(self) -> None:
        """次の worker を起こす前に、今の worker を閉じて回収する。"""
        session = self._session
        if self._close_session():
            raise SandboxError("plugin worker could not be reaped", code="crashed")
        # 応答の後に死んでいた worker は、次を起こすと異常が消えるのでここで失敗にする
        error = getattr(session, "exit_error", lambda: None)()
        if error is not None:
            self.sandbox_reason = error.sandbox_reason
            raise error
        # 閉じる処理と起動の間でも、待つ側が諦めていないかを見る
        raise_if_abandoned(self._should_stop)

    def _candidate_changed(self) -> bool:
        try:
            return content_hash(self._meta.path) != self._meta.content_hash
        except (OSError, PluginFileTooLarge):
            return True

    def _take_diagnostics(self, session: Any) -> None:
        # 親が wait4 で回収した rusage を使う (親が timeout で kill した worker も
        # 回収時に累積 CPU が分かる)。worker 自己申告の値へはフォールバックしない。
        cpu = getattr(session, "worker_cpu_sec", None)
        returncode = getattr(session, "worker_returncode", None)
        pid = getattr(session, "pid", None)
        self.sandbox_reason = getattr(session, "sandbox_reason", None)
        if pid is None and cpu is None and returncode is None:
            return  # worker を起こす前の失敗。勘定にも終了状態にも入れない
        self.workers += 1
        if cpu is None:
            self._cpu_unknown = True
            self._cpu_charged += self._session_cpu_cap
        else:
            self._cpu_sum = (self._cpu_sum or 0.0) + cpu
            self._cpu_charged += cpu
        self.worker_returncode = returncode
        self.worker_signal = getattr(session, "worker_signal", None)
        # 運用者向け診断 (SIGSYS の kernel log を引く) 用の Popen.pid
        self.worker_pid = pid

    def _close_session(self) -> bool:
        """自分の worker を閉じて診断を取り込む。回収できなかったら True。"""
        session = self._session
        if not self._owns_session or session is None:
            return False
        try:
            session.close()
        finally:
            # close が例外で終わっても、session 参照を消す前に親観測を取り込む。
            self._take_diagnostics(session)
            self._session = None
        return bool(getattr(session, "worker_unreaped", False))

    def close(self) -> None:
        """自分が生成したセッションのみ閉じる (注入されたセッションは
        呼び出し元の所有物 — close しない。コントローラ裁定)。`cpu_sec` は
        close 完了後に確定する。"""
        self._close_session()


def build_intent_source(meta: PluginMeta, *, conn: sqlite3.Connection,
                        pair: str, dataset, settings: "Settings",
                        resolved: "ResolvedIndicatorSet",
                        session: _SessionLike | None = None,
                        decision_sink: "Callable[[datetime, dict], None] | None" = None,
                        should_stop: "Callable[[], bool] | None" = None,
                        ) -> PluginStrategyIntentSource:
    """`meta` (kind="strategy") から `pair` 用の `IntentSource` を組み立てる。

    呼び出し元 (CLI 等) は `run_replay` 実行後、必ず `close()` を呼ぶこと
    (try/finally — brief 明記。サンドボックスプロセスのリーク防止)。
    `resolved` は必須 — 依存なしでも空 set を渡す。履歴源が未設定の dataset は
    `HistorySourceUnconfiguredError` で拒否する。"""
    dataset.require_configured()
    return PluginStrategyIntentSource(
        meta, conn=conn, pair=pair, dataset=dataset, settings=settings,
        resolved=resolved, session=session, decision_sink=decision_sink,
        should_stop=should_stop)


def _require_validated_open(result: dict[str, Any]) -> None:
    """検証済み入力だけを受ける契約の番人。未検証の形は ValueError。"""
    def positive(v: Any) -> bool:
        return (isinstance(v, (int, float)) and not isinstance(v, bool)
                and math.isfinite(v) and v > 0)

    if result.get("action") != "open":
        raise ValueError(f"unvalidated action: {result.get('action')!r}")
    if result.get("direction") not in ("long", "short"):
        raise ValueError("unvalidated direction")
    if result.get("entry_type") not in ("market", "limit"):
        raise ValueError("unvalidated entry_type")
    if not positive(result.get("stop_loss")):
        raise ValueError("unvalidated stop_loss")
    if result.get("take_profit") is not None and not positive(result["take_profit"]):
        raise ValueError("unvalidated take_profit")
    if result["entry_type"] == "limit" and not positive(result.get("limit_price")):
        raise ValueError("unvalidated limit_price")


def normalize_strategy_result(result: dict[str, Any], pair: str) -> dict | None:
    """`sandbox._validate_strategy_result` が返す検証済み dict
    (`{"action", "rationale", "direction", "entry_type", "limit_price",
    "stop_loss", "take_profit"}`) を LLM 出力と同形の intent dict へ写像
    する。action="hold" は None。

    `take_profit`: `None` なら省略する (コントローラ裁定 —
    `TradeIntent.from_llm_dict` は `d.get("take_profit")` で読むため、
    キー自体を省略しても値 `None` を明示的に含めても同値。省略側を選ぶ)。
    `limit_price`/`expires_in` は `entry_type == "limit"` のときのみ含める
    (brief 逐語)。`expires_in` は固定 "4h"。`confidence` は固定 0.5
    (brief 逐語 — plugin は確信度を返さない語彙のため)。
    """
    if result["action"] == "hold":
        return None
    _require_validated_open(result)

    intent: dict[str, Any] = {
        "action": "open",
        "pair": pair,
        "direction": result["direction"],
        "entry_type": result["entry_type"],
        "horizon": "day",
        "stop_loss": result["stop_loss"],
        "confidence": 0.5,
        "reasoning": result["rationale"],
    }
    if result["take_profit"] is not None:
        intent["take_profit"] = result["take_profit"]
    if result["entry_type"] == "limit":
        intent["limit_price"] = result["limit_price"]
        intent["expires_in"] = "4h"
    return intent


def normalize_strategy_payload(result: dict[str, Any], pair: str,
                               provenance: dict[str, Any]) -> dict | None:
    """Return the executable stored payload shared by live and deployment paths."""
    intent = normalize_strategy_result(result, pair)
    if intent is None:
        return None
    return {
        **intent,
        "live_source": provenance["live_source"],
        "source": provenance["source"],
        "interval": provenance["interval"],
        "bar_time": provenance["bar_time"],
        "bars_origin": provenance["bars_origin"],
    }
