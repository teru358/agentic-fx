"""settings.yaml のロードと検証 (1 ファイル、3 分割しない — 設計書 §12)。"""
from __future__ import annotations

import logging
import os
import re
from datetime import time, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from dotenv import load_dotenv
from pydantic import (
    BaseModel, ConfigDict, Field, SecretStr, StrictBool, StrictInt, ValidationError,
    field_validator, model_validator,
)

from agentic_fx.core.fx_time import FRIDAY_SWING_CUTOFF_LIMIT_NY
from agentic_fx.datafeed.user_agent import user_agent

_log = logging.getLogger("agentic_fx.config")

# round2 裁定B (2026-08-29): drawdown_kill_pct > この値は「到達可能性は
# あるが常識的な運用値ではない」ことの起動時 WARN しきい値。上限
# (le=100、下記 RiskSettings) と役割が違う — le=100 は「equity>=0 の全域で
# ラッチ可能」という穴塞ぎ (到達可能性の保証)、20 超 WARN は妥当性の可視化。
_DRAWDOWN_KILL_PCT_WARN_THRESHOLD = 20
MAX_STORED_DECISION_INTERVAL_MIN = 240


class ConfigError(Exception):
    def __init__(self, message, *, validation_errors=None):
        super().__init__(message)
        self.validation_errors = validation_errors


def find_duplicate_keys(text: str) -> dict[str, list[int]]:
    """Return repeated YAML mapping paths and their one-based source lines."""
    try:
        root = yaml.compose(text)
    except yaml.YAMLError:
        return {}
    found: dict[tuple[str, ...], list[int]] = {}
    visited: set[int] = set()

    def signature(node: yaml.Node, active: set[int]) -> tuple:
        if id(node) in active:
            return (node.tag, "recursive", id(node))
        if isinstance(node, yaml.ScalarNode):
            return (node.tag, node.value)
        active = active | {id(node)}
        if isinstance(node, yaml.SequenceNode):
            return (node.tag, tuple(signature(item, active) for item in node.value))
        return (node.tag, tuple((signature(k, active), signature(v, active))
                                for k, v in node.value))

    def visit(node: yaml.Node, path: tuple[str, ...]) -> None:
        if id(node) in visited:
            return
        visited.add(id(node))
        if not isinstance(node, yaml.MappingNode):
            return
        keys: dict[tuple, tuple[str, list[int]]] = {}
        for key_node, value_node in node.value:
            key = key_node.value if isinstance(key_node, yaml.ScalarNode) else repr(signature(key_node, set()))
            identity = signature(key_node, set())
            keys.setdefault(identity, (key, []))[1].append(key_node.start_mark.line + 1)
            visit(value_node, path + (key,))
        for key, lines in keys.values():
            if len(lines) > 1:
                found[path + (key,)] = lines

    if root is not None:
        visit(root, ())
    return {".".join(path): lines for path, lines in found.items() if len(lines) > 1}


class _Strict(BaseModel):
    # 無限大と非数は `gt` などの下限を通り、上限の検査を無効にする
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


#: day の建玉を 1 日の区切りの何分前に精算するかの既定。
DEFAULT_DAY_CLOSE_BEFORE_MIN = 15
MIN_DAY_CLOSE_BEFORE_MIN = 5
MAX_DAY_CLOSE_BEFORE_MIN = 45


class PairRule(_Strict):
    sl_distance_min_pips: float = Field(gt=0)
    sl_distance_max_pips: float = Field(gt=0)
    assumed_spread_pips: float = Field(ge=0)
    # 再生が 5 分足なので 5 の倍数。上限は 1 時間足の 16:00 の signal を期限の外にしないため
    day_close_before_min: int = Field(default=DEFAULT_DAY_CLOSE_BEFORE_MIN,
                                      ge=MIN_DAY_CLOSE_BEFORE_MIN, le=MAX_DAY_CLOSE_BEFORE_MIN,
                                      multiple_of=5)

    @model_validator(mode="after")
    def _min_lt_max(self) -> "PairRule":
        if self.sl_distance_min_pips >= self.sl_distance_max_pips:
            raise ValueError("sl_distance_min_pips must be < sl_distance_max_pips")
        return self


def day_close_before(rule: "PairRule | None") -> timedelta:
    """銘柄の規則から精算の時刻 (区切りの何分前か) を引く。規則の無い銘柄は既定。"""
    return timedelta(minutes=DEFAULT_DAY_CLOSE_BEFORE_MIN if rule is None
                     else rule.day_close_before_min)


def day_close_on_grid(rule: "PairRule | None", width: timedelta) -> bool:
    """日次の精算の期限が、再生の足の境目に来るか。足の途中に来ると、再生はその足の
    SL・TP を見ず、本番と食い違う。"""
    return not day_close_before(rule) % width


class RiskSettings(_Strict):
    rr_min: float = Field(gt=0)
    risk_per_trade_pct: float = Field(gt=0, le=5)
    swing_risk_factor: float = Field(gt=0, le=1)
    max_positions: int = Field(ge=1)
    max_total_risk_pct: float = Field(gt=0)
    max_leverage: float = Field(gt=0)
    daily_loss_limit_pct: float = Field(gt=0)
    # round2 #1 是正 (裁定B、2026-08-29): 上限が無いと `9999`/`1e9` 等の
    # 到達不能な値を `Settings.model_validate` が受理し、drawdown kill
    # switch (CLAUDE.md 絶対制約) が de facto 無効化できてしまう
    # (probe 実測)。`accounting.drawdown_pct` は `max(0, (hwm-equity)/hwm*100)`
    # で equity<0 のとき 100 を超えうるため equity>=0 の全域を境界にする
    # には `le=100` が要る (equity=0 で drawdown_pct==100.0)。
    drawdown_kill_pct: float = Field(gt=0, le=100)
    limit_deviation_pct: float = Field(gt=0)
    limit_expiry_max_h: float = Field(gt=0, le=24)
    max_slippage_pct: float = Field(gt=0)
    # NY 現地時間。市場クローズは NY 17:00 (夏 21:00 UTC / 冬 22:00 UTC)。
    # cutoff は fx_time.FRIDAY_SWING_CUTOFF_LIMIT_NY (クローズの余裕を引いた時刻) 未満に限る。
    friday_swing_cutoff_ny: str = "14:00"
    commission_per_lot: float = Field(ge=0)
    pair_rules: dict[str, PairRule]

    @field_validator("friday_swing_cutoff_ny")
    @classmethod
    def _friday_swing_cutoff_before_close(cls, value: str) -> str:
        limit = FRIDAY_SWING_CUTOFF_LIMIT_NY.strftime("%H:%M")
        message = ("friday_swing_cutoff_ny must be ASCII HH:MM in range "
                   f"00:00 <= cutoff < {limit}; got {value!r}")
        if not re.fullmatch(r"\d{2}:\d{2}", value, flags=re.ASCII):
            raise ValueError(message)
        hour, minute = map(int, value.split(":"))
        if hour > 23 or minute > 59 or time(hour, minute) >= FRIDAY_SWING_CUTOFF_LIMIT_NY:
            raise ValueError(message)
        return value


class ClaudeCliSettings(_Strict):
    bin: str = "claude"
    credentials_file: str = "~/.claude/.credentials.json"


class CodexCliSettings(_Strict):
    bin: str
    provider: str = "chatgpt"
    auth_file: str = "~/.codex/auth.json"

    @field_validator("provider")
    @classmethod
    def _chatgpt_only(cls, value: str) -> str:
        if value != "chatgpt":
            raise ValueError(
                "codex は namespace tools のため llama.cpp と不成立 "
                "(2026-08-30 裁定)。ローカルは opencode backend を使う")
        return value


class OpencodeCliSettings(_Strict):
    bin: str = "~/.opencode/bin/opencode"
    context_limit: int = 0


class RunnerChoice(_Strict):
    backend: str = Field(pattern="^(local|claude|codex|opencode)$")
    model: str


class RunnerSettings(_Strict):
    trade: RunnerChoice
    improve: RunnerChoice
    claude: ClaudeCliSettings = Field(default_factory=ClaudeCliSettings)
    codex: CodexCliSettings
    opencode: OpencodeCliSettings = Field(default_factory=OpencodeCliSettings)
    cli_terminate_grace_sec: float = Field(gt=0, default=10.0)

    @model_validator(mode="after")
    def _trade_backend_not_codex(self) -> "RunnerSettings":
        if self.trade.backend in ("codex", "opencode"):
            raise ValueError(
                f"runner.trade.backend={self.trade.backend!r} is not allowed "
                "(CLI backend cannot drop shell; trade worker has no Landlock)")
        return self

    @model_validator(mode="after")
    def _opencode_context_limit_required(self) -> "RunnerSettings":
        if (self.improve.backend == "opencode"
                and self.opencode.context_limit <= 0):
            raise ValueError(
                "runner.opencode.context_limit must be >0 when "
                "runner.improve.backend='opencode' (set it equal to "
                "llama-swap --ctx-size for the model)")
        return self


class LlamaSwapSettings(_Strict):
    base_url: str
    timeout_sec: float = Field(gt=0)
    max_turns: int = Field(ge=1)


class SourceToggle(_Strict):
    enabled: bool = False


class Mt5Settings(SourceToggle):
    """MT5。`history_executor_url` は履歴取得専用の別 bridge の URL (既定 null)。

    URL は秘密として扱い、表示・ログ・repr・dump (worker への handshake を含む) に出さない。`bridge_url` への
    fallback はしない: 未設定なら履歴取得の実行先は無い。"""
    model_config = ConfigDict(hide_input_in_errors=True)

    bridge_url: str | None = None

    history_executor_url: SecretStr | None = Field(default=None, exclude=True)

    @field_validator("history_executor_url")
    @classmethod
    def _http_url(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value().strip()
        if not raw.startswith(("http://", "https://")):
            raise ValueError("datafeed.mt5.history_executor_url must be an http(s) URL")
        return SecretStr(raw)

    def history_executor(self) -> str | None:
        """履歴取得の実行先 URL。未設定なら None (`bridge_url` で代替しない)。"""
        url = self.history_executor_url
        return None if url is None else url.get_secret_value()


MARKET_MAP_CURRENCIES = ("EUR", "JPY", "GBP", "AUD", "NZD", "CAD", "CHF")
# ドルが後ろの銘柄になる通貨 (EURUSD の形)。ほかはドルが前 (USDJPY の形)
_DOLLAR_IS_QUOTE = frozenset({"EUR", "GBP", "AUD", "NZD"})


class MarketMapSettings(_Strict):
    """相場の見取り図の価格。通貨ごとに、bridge (MT5) の対ドル銘柄の raw 名を指定する。

    空なら取得しない。取引する銘柄 (`pairs`) と重なってよい (価格は専用の表に取る)。"""
    symbols: dict[Literal["EUR", "JPY", "GBP", "AUD", "NZD", "CAD", "CHF"], str] = Field(
        default_factory=dict)

    @field_validator("symbols")
    @classmethod
    def _one_usd_symbol_per_currency(cls, value: dict[str, str]) -> dict[str, str]:
        for currency, name in value.items():
            # 向きが逆の銘柄は強弱の符号が逆になる。前後の業者の文字は許す
            pair = currency + "USD" if currency in _DOLLAR_IS_QUOTE else "USD" + currency
            if pair not in name.upper() or len(name.encode("utf-8")) > 32:
                raise ValueError("market_map_symbol_mismatch")
        if len(set(value.values())) != len(value):
            raise ValueError("market_map_symbols_duplicate")
        return value


class DatafeedSettings(_Strict):
    yfinance: SourceToggle
    mt5: Mt5Settings
    twelvedata: SourceToggle
    primary: str
    # primary が不通のときだけ、この順に試す明示 fallback。既定は無し
    # (2026-09 裁定 [writable-provider-quote-chain-ignores-primary]:
    # enabled であることは接続資格であって選択順ではない。無言の切替は
    # しない — 利用者が明示したときだけ)。
    fallbacks: list[str] = Field(default_factory=list)
    ingest_budget_sec: float = Field(default=10, gt=0)
    freshness_max_min: float = Field(gt=0)
    # ソース時刻の遅延・境界丸めを吸収するための暫定猶予秒。
    closed_bar_grace_sec: int = Field(default=30, ge=0)
    # 換算レート (ConversionRate) の skew 許容 (設計書 §5): ①各脚の鮮度は
    # freshness_max_min で検証済みなのでここでは見ない。②クロス2脚間の
    # 時刻差 ③判断内スナップショット全体 (reference_ts) との時刻差、の
    # 2 つを検証する専用の閾値。**freshness_max_min の使い回しは禁止**
    # (レビュー指摘 F1): reference_ts が判断開始時の now、各脚の quote が
    # 同じ clock の freshness_max_min 以内という構成では、2 つの検証に
    # 同じ値を使うと「脚が freshness の範囲内である」ことと「skew が
    # 閾値以内である」ことが数学的に同値になり、skew 超過が構造的に
    # 発火しなくなる (fail closed が空文になる)。freshness_max_min より
    # 十分小さい独立した値にすること — 検証 (`_skew_tighter_than_freshness`)
    # で強制する。
    conversion_skew_max_min: float = Field(gt=0)
    # 取引の時間軸は固定しない (設計書 §5)。扱う足と、判断が依存する足
    intervals: list[str] = Field(default_factory=lambda: ["1m", "1h"],
                                 min_length=1)
    decision_timeframes: list[str] = Field(default_factory=lambda: ["1h"])
    context_timeframes: list[str] = Field(default_factory=list)
    context_daily_call_budget: int | None = Field(default=1000, ge=1)
    primary_intervals: list[str] = Field(default_factory=lambda: ["1h"],
                                         min_length=1)
    # 取引不可・分析専用。pair enum には入らない (§6)
    watch_symbols: list[str] = Field(default_factory=list)

    @field_validator("watch_symbols")
    @classmethod
    def _watch_symbols_are_bounded_raw_names(cls, values: list[str]) -> list[str]:
        for symbol in values:
            if len(symbol.encode("utf-8")) > 32:
                raise ValueError("watch_symbol_too_long")
        return values
    # プラン 9 Task 16: ohlcv_cache の保持期間 (日)。起動時検証
    # (service.py:_validate_cache_retention — _validate_startup から呼ばれる)
    # が、構成済み intervals × **既知チェーン source 全部** の要求日数
    # (live_window_days) と突き合わせる。source を disable しても要求は
    # 緩まない — 後から有効化した瞬間にキャッシュフォールバックが黙って
    # 壊れるのを防ぐため、enabled に関わらず検証する。
    # ここでは正値検証のみ (interval との整合はキャッシュ窓計算
    # (cache_window) を import する必要があり、config.py を datafeed 層に
    # 依存させない方針を保つため service.py 側に置く)。
    cache_retention_days: int = Field(default=30, gt=0)
    retention: dict[str, dict[str, str]] | None = None

    @model_validator(mode="before")
    @classmethod
    def _retention_modes_do_not_mix(cls, raw):
        if (isinstance(raw, dict) and raw.get("retention") is not None
                and "cache_retention_days" in raw):
            raise ValueError("datafeed.retention and cache_retention_days cannot coexist")
        return raw

    @model_validator(mode="after")
    def _one_decision_timeframe(self) -> "DatafeedSettings":
        count = len(self.decision_timeframes)
        if count != 1:
            if count > 1:
                raise ValueError(
                    "decision_timeframes must contain exactly one value "
                    f"(got {self.decision_timeframes}); "
                    "[multi-decision-timeframes] is not implemented")
            raise ValueError("decision_timeframes must contain exactly one value")
        return self

    @model_validator(mode="after")
    def _decision_timeframe_is_stored(self) -> "DatafeedSettings":
        # 4h 以上は registry が 1h 保存へ正規化する派生専用の足で、判断足の
        # 確定 watermark が永久に空になり cron が発火しない。換算はしない。
        from agentic_fx.datafeed.sources import INTERVAL_MIN
        timeframe = self.decision_timeframes[0]
        if INTERVAL_MIN.get(timeframe, 0) >= MAX_STORED_DECISION_INTERVAL_MIN:
            raise ValueError(
                f"decision_timeframes=[{timeframe}] は派生専用の足です "
                "(保存は 1h に正規化されるため判断足の cron が発火しません)。"
                "判断足には [1h] か [15m] を指定してください")
        return self

    @property
    def decision_timeframe(self) -> str:
        return self.decision_timeframes[0]

    @property
    def decision_timeframe_width(self) -> timedelta:
        from agentic_fx.datafeed.sources import INTERVAL_MIN
        return timedelta(minutes=INTERVAL_MIN[self.decision_timeframe])

    @model_validator(mode="after")
    def _check_intervals(self) -> "DatafeedSettings":
        # INTERVAL_MIN は関数内 import。モジュールトップだと
        # config → datafeed.sources → (yfinance/httpx) の重い依存が
        # 設定読み込みに巻き込まれ、循環 import の温床にもなる
        from agentic_fx.datafeed.sources import INTERVAL_MIN
        unknown = [i for i in (self.intervals + self.decision_timeframes
                                + self.context_timeframes
                                + self.primary_intervals)
                   if i not in INTERVAL_MIN]
        if unknown:
            raise ValueError(f"unknown interval(s): {unknown}")
        if "1m" not in self.intervals:
            # ペーパー約定判定が 1 分足に依存する構造的要件
            raise ValueError("datafeed.intervals must include '1m'")
        missing = set(self.primary_intervals) - set(self.intervals)
        if missing:
            raise ValueError(
                f"primary_intervals must be a subset of intervals: {missing}")
        if len(set(self.context_timeframes)) != len(self.context_timeframes):
            raise ValueError("context_timeframes must not contain duplicates")
        decision_context = set(self.context_timeframes) & set(self.decision_timeframes)
        if decision_context:
            raise ValueError(
                "context_timeframes must not include the decision timeframe: "
                f"{decision_context}")
        missing_context = set(self.context_timeframes) - set(self.intervals)
        if missing_context:
            raise ValueError(
                "context_timeframes must be a subset of intervals: "
                f"{missing_context}")
        return self

    @model_validator(mode="after")
    def _skew_tighter_than_freshness(self) -> "DatafeedSettings":
        # レビュー指摘 F1: conversion_skew_max_min が freshness_max_min 以上
        # だと、通常の (処理が速い) 判断では skew 検証が原理的に発火しない
        # 設定に戻ってしまう。誤設定を起動時に弾く。
        if self.conversion_skew_max_min >= self.freshness_max_min:
            raise ValueError(
                "datafeed.conversion_skew_max_min must be < freshness_max_min "
                f"(got {self.conversion_skew_max_min} >= "
                f"{self.freshness_max_min}) — 同じか大きいと skew 検証が "
                "freshness 検証に埋没して発火しなくなる (設計書 §5)")
        return self


class ReflectionSettings(_Strict):
    max_attempts: int = Field(ge=1, default=2)


class AlertSettings(_Strict):
    consecutive_gate_reject: int = Field(ge=1, default=10)


class NotifySettings(_Strict):
    """event の発行。false にすると daemon は該当する event を一切出さない。"""
    trade_events: StrictBool = True
    improve_events: StrictBool = True


class EconWindowSettings(_Strict):
    """経済指標の回避帯。event `ts` の帯は inclusive な
    `[ts - before_min, ts + after_min]`。"""
    importance_min: StrictInt = Field(ge=1, le=3, default=3)
    before_min: StrictInt = Field(ge=0, default=30)
    after_min: StrictInt = Field(ge=0, default=15)


class EconSettings(_Strict):
    """省略時は回避帯を既定値で使う。`signal_capacity_daily_max` は signal /
    shadow の保存容量の日次上限の上書きで、省略時は承認済み strategy から
    導く値を使う (ここでは 1 以上の整数であることだけを検査する)。"""
    window: EconWindowSettings = Field(default_factory=EconWindowSettings)
    signal_capacity_daily_max: StrictInt | None = Field(default=None, ge=1)


class ResearchSettings(_Strict):
    max_searches: int = Field(ge=1, default=20)
    max_fetches: int = Field(ge=1, default=30)
    min_interval_sec: float = Field(gt=0, default=2.0)
    max_per_host: int = Field(ge=1, default=5)
    fetch_max_bytes: int = Field(ge=1, default=2_097_152)
    user_agent: str = Field(default_factory=user_agent)


class ImproveGateSettings(_Strict):
    """Execution-free plugin gate thresholds applied before pytest."""
    min_test_functions: int = Field(ge=0, default=3)
    # [floor-config] T3 (2026-09-12、設計書 §6 T3): 収益性フロアの判定
    # 閾値。「採用判断の品質基準」であり、drawdown kill switch の無効化
    # 不可制約 (risk.*) とは別物 — 緩めても実資金は動かない
    # (承認は人間の最終判断を通る)。T1 の `_check_profitability_floor`
    # が参照する (この束では未実装、config の読み出しまで)。
    min_pf: float = Field(ge=0.0, default=1.0)
    require_positive_avg_r: bool = True
    require_holdout_evaluable: bool = False
    max_drawdown: float | None = Field(
        default=0.20, gt=0, le=1, strict=True, allow_inf_nan=False)
    max_trades_per_eval_bar: float | None = Field(
        default=0.25, gt=0, le=1, strict=True, allow_inf_nan=False)

    def snapshot(self) -> dict:
        """[profitability-floor] codex 2 周目レビュー CR4 (2026-09-13):
        approval payload の `profitability_floor` snapshot を作る唯一の
        場所。以前は `switch.py::submit_candidate`/`bless_candidate` /
        `loops/improve_loop.py::_build_approval_payload` の 3 箇所が
        この 3 キー dict を手書きで複製しており、閾値フィールドを
        追加するたびに 3 箇所を手で揃える必要があった (1 箇所を忘れると
        approval payload の snapshot が実際に適用されたゲートと
        サイレントに食い違う — 本機能が防ぎたい監査ログの欠陥そのもの)。
        """
        return {
            "min_pf": self.min_pf,
            "require_positive_avg_r": self.require_positive_avg_r,
            "require_holdout_evaluable": self.require_holdout_evaluable,
            "max_drawdown": self.max_drawdown,
            "max_trades_per_eval_bar": self.max_trades_per_eval_bar,
        }


class ImproveToolBudgetSettings(_Strict):
    self_test_warn_after: int = Field(ge=1, default=3)
    max_self_test_runs: int = Field(ge=1, default=12)
    max_self_tests_before_backtest: int = Field(ge=1, default=3)
    max_writes: int = Field(ge=1, default=30)
    max_backtests_per_candidate: int = Field(ge=1, default=6)
    max_tool_calls: int = Field(ge=1, default=300)
    max_refusal_streak: int = Field(ge=1, default=10)

    @model_validator(mode="after")
    def _thresholds_fit_self_test_budget(self) -> "ImproveToolBudgetSettings":
        if self.self_test_warn_after > self.max_self_test_runs:
            raise ValueError("self_test_warn_after must be <= max_self_test_runs")
        if self.max_self_tests_before_backtest > self.max_self_test_runs:
            raise ValueError(
                "max_self_tests_before_backtest must be <= max_self_test_runs")
        return self


class ImproveSettings(_Strict):
    parallel: int = Field(ge=1, le=4, default=1)
    mission_max_turns: int = Field(ge=1, default=200)
    mission_timeout_sec: float = Field(ge=60, default=3600)
    llama_swap_verified: bool = False
    backtest_rpc_timeout_sec: float = Field(gt=0, default=600)
    accept_drain_sec: float = Field(ge=0, default=30.0)
    # plugins/_archive の総量の警告の目安 (bytes)。起動時に数えて超えたら警告する。
    # 候補台帳に行のある写しは容量を理由に消さない。
    archive_max_bytes: int = Field(ge=0, default=200 * 1024 * 1024)
    # 同名で更新する候補を配備中の版と比べる。比較は記録と表示だけで、
    # enforce は廃止 (shadow と同じ扱い)。反映は daemon の再起動後。
    baseline_replay_wall_clock_max_sec: float = Field(
        gt=0, allow_inf_nan=False, strict=True, default=300)
    indicator_similar_corr: float = Field(
        ge=0, le=1, allow_inf_nan=False, strict=True, default=0.98)
    indicator_fixture_wall_clock_max_sec: float = Field(
        gt=0, allow_inf_nan=False, strict=True, default=60)
    research: ResearchSettings = Field(default_factory=ResearchSettings)
    gate: ImproveGateSettings = Field(default_factory=ImproveGateSettings)
    tool_budget: ImproveToolBudgetSettings = ImproveToolBudgetSettings()


class ScheduleSettings(_Strict):
    improve: str = Field(pattern="^(weekly|daily)$")
    improve_at: str = "Sat 03:00"

    # round2 #3 是正 (2026-08-29、verified-round2.md #3): `improve_at` に
    # 形式検証が無いと (probe 実測: `"Saturday 03:00"`/`""`/`"xx"`/
    # `"Sat 25:00"` を全て受理)、`ImproveSupervisor.tick` が毎 tick
    # `latest_scheduled_occurrence` → `ValueError` (scheduler.py) を投げ、
    # `scheduler_thread` の `except Exception: _log.exception("tick failed")`
    # に飲まれる — activity にも notifier にも出ないまま改善ループが
    # 恒久沈黙する (取引レーンは影響を受けない)。`improve` の値に応じて
    # 既存の `DAILY_AT_RE`/`WEEKLY_AT_RE` (scheduler.py — 正規表現を
    # ここに複製しない) で照合する。`fullmatch` を使う (M1 是正と同じ
    # 末尾改行の穴を新設しない — `$` は MULTILINE 無しでも文字列末尾の
    # 直前の改行にマッチしうるため `.match`/`$` だけでは不十分)。
    @model_validator(mode="after")
    def _check_improve_at(self) -> "ScheduleSettings":
        from agentic_fx.core.scheduler import DAILY_AT_RE, WEEKLY_AT_RE
        rx = DAILY_AT_RE if self.improve == "daily" else WEEKLY_AT_RE
        if not rx.fullmatch(self.improve_at):
            raise ValueError(
                f"invalid improve_at for cadence {self.improve!r}: "
                f"{self.improve_at!r}")
        return self


class LoggingSettings(_Strict):
    level: str = "INFO"


class ServiceSettings(_Strict):
    secret_env_allowlist: list[str] = Field(default_factory=list)


class ApiSettings(_Strict):
    """操作 API (UDS)。TCP listener は作らない。

    常駐運用の前提。無効でも起動は拒否せず警告だけ。
    """
    enabled: bool = True
    socket_path: str = "data/run/api.sock"
    max_connections: int = Field(default=4, ge=1, le=64)
    max_body_bytes: int = Field(default=65536, ge=1024, le=1048576)
    request_deadline_sec: float = Field(default=5.0, gt=0, le=60)
    ops_lock_wait_sec: float = Field(default=10.0, gt=0)
    # 決定 job の期限は plugin flock 30 秒 + 実行時間 (実測 p99 22 ms) を覆う。
    decision_deadline_sec: float = Field(default=35.0, ge=35.0)
    plugin_lock_wait_sec: float = Field(default=30.0, gt=0)
    ask_deadline_sec: float = Field(default=900.0, gt=0)
    improve_start_deadline_sec: float = Field(default=35.0, gt=0)
    shutdown_join_sec: float = Field(default=5.0, gt=0)


class HistorySyncSettings(_Strict):
    """評価用履歴の同期。省略時はこの既定で動く (旧 settings にキー行を足さない)。

    `lookback_days` は手動同期の後ろ窓の長さ (日数、始端は E - lookback_days 日)。
    """
    auto_enabled: bool = True
    lookback_days: int = Field(default=7, ge=2, le=31)


class BacktestSettings(_Strict):
    holdout_months: int = Field(ge=1)
    initial_balance: float = Field(gt=0)
    eval_source: str = "none"
    base_interval: str = "1m"
    history_sync: HistorySyncSettings = Field(default_factory=HistorySyncSettings)

    @model_validator(mode="after")
    def _history_dataset_is_valid(self):
        from agentic_fx.backtest.dataset import DatasetError, HistoryDataset
        try:
            HistoryDataset(self.eval_source, self.base_interval)
        except DatasetError as exc:
            raise ValueError(str(exc)) from exc
        return self

    def dataset(self):
        from agentic_fx.backtest.dataset import HistoryDataset
        return HistoryDataset(self.eval_source, self.base_interval)

class AnalysisSettings(_Strict):
    max_watch_symbols: int = Field(ge=1)


class DiscordSettings(_Strict):
    enabled: bool = False


class PaperSettings(_Strict):
    starting_balance: float = Field(gt=0)


class PluginSettings(_Strict):
    """plugin サンドボックス (プラン 7 Task 2) の resource limit・IPC 設定。
    既定値のみで動く (`Settings.plugin` は default_factory を持つ) ため、
    このセクションを持たない既存 settings.yaml も無変更でロードできる。
    """
    # 1 回の call() (indicator/signal/strategy 呼び出し) の待ち上限。
    # セッション起動 (import plugin.py) の待ちには使わない (別枠の固定
    # 起動タイムアウトを sandbox.py 側に持つ — pandas 初回 import の遅延
    # と暴走 plugin を区別するため)。
    sandbox_timeout_sec: float = Field(gt=0, default=10.0)
    # RLIMIT_CPU — worker プロセス 1 個 (= 1 セッション) の寿命に対する
    # 累積 CPU 秒数上限。
    sandbox_session_cpu_sec: int = Field(ge=1, default=60)
    # RLIMIT_AS (仮想アドレス空間) の上限 MiB。
    sandbox_memory_mb: int = Field(ge=1, default=512)
    # 1 応答行の生バイト数上限。無制限バッファを避けるため読み取り中に
    # この上限を超えた時点で打ち切る。
    sandbox_output_max_bytes: int = Field(ge=1, default=1_048_576)
    # RLIMIT_NOFILE — worker プロセスが同時に開けるファイル記述子数の上限。
    # plugin コードは check_source の denylist によりファイルを開けない
    # ため、想定外の大量オープン (fd リーク) を検知する多層防御。
    sandbox_nofile: int = Field(ge=1, default=128)
    # RLIMIT_FSIZE (MiB) — 1 ファイルあたりの書き込みサイズ上限。plugin
    # コードは denylist により意図的な書き込みができないため、想定外の
    # 大量書き込みを小さく抑える多層防御。pytest サブプロセス (approval.py
    # の test_plugin.py 実行) にも同じ 2 値を流用する。
    sandbox_fsize_mb: int = Field(ge=1, default=8)
    # plugin に渡す DataFrame の末尾最大本数の上限 (config.yaml の
    # max_bars はこれ以下でなければならない — 照合は消費側の責務)。
    max_bars_limit: int = Field(ge=1, default=1000)
    # signals テーブル (プラン 7 Task 7) の requeue 上限。この回数以上
    # requeue_count が溜まると reclaim/requeue で abandoned に終端する。
    signal_requeue_max: int = Field(ge=0, default=2)
    # claim の lease 時間 (分)。この分数だけ claimed のまま経過すると
    # reclaim_expired の回収対象になる。
    signal_lease_min: int = Field(gt=0, default=15)
    # 鮮度ゲート (D4): 宣言 timeframe の何バー分まで新鮮とみなすか。
    signal_freshness_bars: int = Field(ge=1, default=2)
    # signal トリガー取引判断 Mission の最短起動間隔 (分)。
    # missions.signals_rate_ok (プラン 7 Task 8) が missions.trigger LIKE
    # 'signal%' の行 (DB 永続カウンタそのもの) で判定する。
    signal_min_interval_min: int = Field(gt=0, default=10)
    # signal トリガー取引判断 Mission の日次上限 (trading_day_start 境界)。
    signal_daily_max: int = Field(ge=1, default=12)
    # get_signals ツール (プラン 7 Task 9) の lookback 上限 (時間)。
    # since_hours はこの値を超えてはならない (ToolDef スキーマの maximum
    # + 関数側クランプの二重防御 — 詳細は tools/signal_tools.py)。
    signals_max_lookback_hours: int = Field(ge=1, default=24)
    # gate pytest (プラン10 Task 6) の待ち上限。既存 approval.py の
    # `_PYTEST_TIMEOUT_SEC = 300.0` と同じ既定値を config 化する
    # (submit/bless の pytest 実行と改善ループの候補ゲートが共有)。
    pytest_timeout_sec: float = Field(gt=0, default=300.0)


class WorkerSettings(_Strict):
    """mission worker (プラン8) の壁時計監視・resource limit・IPC 設定。
    既定値のみで動く (`Settings.worker` は default_factory を持つ)。
    """
    # 子プロセス側 resource limit (§12 申し送り② — 実測に基づく確定値。
    # 上記実測手順のコメント参照)。
    child_as_mb: int = Field(ge=1, default=4096)
    child_nofile: int = Field(ge=1, default=128)
    child_fsize_mb: int = Field(ge=1, default=8)
    # 親側の preemption エスカレーション (設計書 §4.7)。
    worker_grace_sec: float = Field(gt=0, default=30.0)
    worker_terminate_grace_sec: float = Field(gt=0, default=10.0)
    worker_startup_timeout_sec: float = Field(gt=0, default=30.0)
    # Mission 累積 transcript 上限 (設計書 §4.3 codex M-3)。
    transcript_max_bytes: int = Field(ge=1, default=1_048_576)
    # tick 内データ hooks が内部で使う全ネットワーククライアントの
    # timeout 上限 (設計書 §3.2 codex I2-1 — wall-clock 保証ではない)。
    data_hook_timeout_sec: float = Field(gt=0, default=30.0)
    # RAG RPC の親側応答待ち上限 (設計書 §4.3/§4.4)。
    rpc_timeout_sec: float = Field(gt=0, default=15.0)
    # 停止シーケンスの join 上限 (設計書 §5)。
    # commit-pre で取得したスナップショットの許容鮮度 (秒)。commit-core
    # 開始時にこれを超えていれば発注拒否する (lock 内での再取得はしない
    # — 設計書 §3.1)。
    snapshot_max_age_sec: float = Field(gt=0, default=10.0)
    plugin_lock_timeout_sec: float = Field(gt=0, default=2.0)
    reconcile_lock_timeout_sec: float = Field(gt=0, default=30.0)
    # watchdog と停止時 join 予算が共有する dispatch 上限 (秒)。未設定なら
    # Cd (trade 1 + reflection 最大 3 の worker 上限 + 余白) + 60 を自動導出する。
    # 明示する場合は Cd 未満だと起動拒否 (正常な dispatch の途中で watchdog が
    # サービスを止め得るため)。
    dispatch_ceiling_sec: float | None = Field(default=None, gt=0)


class Settings(_Strict):
    schema_version: int = 0
    # ログ・status 表示に使う (保存は常に UTC、市場境界は NY 固定で変更不可)
    display_timezone: str = "UTC"
    # 利用者の基準通貨。損益・リスク・エクイティの表現に使う (取引可能ペアを
    # 制限するものではない)。実取引では MT5 口座通貨と照合する (設計書 §5)
    account_currency: str = Field(default="JPY", pattern="^[A-Z]{3}$")
    pairs: list[str] = Field(min_length=1)
    risk: RiskSettings
    runner: RunnerSettings
    llama_swap: LlamaSwapSettings
    backtest: BacktestSettings
    datafeed: DatafeedSettings
    schedule: ScheduleSettings
    improve: ImproveSettings = Field(default_factory=ImproveSettings)
    logging: LoggingSettings
    api: ApiSettings = Field(default_factory=ApiSettings)
    service: ServiceSettings = Field(default_factory=ServiceSettings)
    discord: DiscordSettings
    analysis: AnalysisSettings
    paper: PaperSettings
    plugin: PluginSettings = Field(default_factory=PluginSettings)
    worker: WorkerSettings = Field(default_factory=WorkerSettings)
    reflection: ReflectionSettings = Field(default_factory=ReflectionSettings)
    alert: AlertSettings = Field(default_factory=AlertSettings)
    notify: NotifySettings = Field(default_factory=NotifySettings)
    econ: EconSettings = Field(default_factory=EconSettings)
    market_map: MarketMapSettings = Field(default_factory=MarketMapSettings)

    @model_validator(mode="before")
    @classmethod
    def _resolve_primary_source(cls, values):
        if not isinstance(values, dict):
            return values
        datafeed = values.get("datafeed")
        plugin = values.get("plugin")
        if not isinstance(datafeed, dict):
            return values
        plugin = plugin if isinstance(plugin, dict) else {}
        has_primary = "primary" in datafeed
        has_legacy = "producer_source" in plugin
        if has_primary and has_legacy:
            raise ValueError("ambiguous_primary_source")
        enabled = [name for name in ("yfinance", "mt5", "twelvedata")
                   if isinstance(datafeed.get(name), dict)
                   and datafeed[name].get("enabled") is True]
        if has_primary:
            primary = datafeed["primary"]
        elif has_legacy:
            primary = plugin["producer_source"]
            _log.warning("plugin.producer_source is deprecated; use datafeed.primary")
        elif len(enabled) == 1:
            primary = enabled[0]
        elif len(enabled) > 1:
            raise ValueError(
                "primary_source_required: datafeed.primary を明記してください（enabled source が複数です）")
        else:
            raise ValueError("primary_source_required: no enabled source")
        if primary not in {"yfinance", "mt5", "twelvedata"}:
            raise ValueError("unknown_primary_source")
        if primary not in enabled:
            raise ValueError("primary_source_disabled")
        if primary == "twelvedata" and not os.environ.get("TWELVEDATA_API_KEY"):
            raise ValueError("primary_source_unusable")
        resolved_datafeed = dict(datafeed)
        resolved_datafeed["primary"] = primary
        fallbacks = resolved_datafeed.get("fallbacks", [])
        if fallbacks:
            if not isinstance(fallbacks, list):
                raise ValueError("datafeed.fallbacks must be a list")
            valid_names = {"yfinance", "mt5", "twelvedata"}
            if len(set(fallbacks)) != len(fallbacks):
                raise ValueError("datafeed.fallbacks must not contain duplicates")
            for name in fallbacks:
                if name not in valid_names:
                    raise ValueError(f"unknown_fallback_source: {name}")
                if name == primary:
                    raise ValueError(
                        f"fallback_duplicates_primary: {name} is already "
                        "datafeed.primary")
                if name not in enabled:
                    raise ValueError(f"fallback_source_disabled: {name}")
                if name == "twelvedata" and not os.environ.get("TWELVEDATA_API_KEY"):
                    raise ValueError(f"fallback_source_unusable: {name}")
        def canonical_interval(value):
            return "1h" if value == "60m" else value

        raw_decision = resolved_datafeed.get("decision_timeframes", ["1h"])
        if isinstance(raw_decision, list) and len(raw_decision) == 1:
            decision = [canonical_interval(raw_decision[0])]
            if "primary_intervals" in datafeed:
                raw_primary = datafeed["primary_intervals"]
                if not isinstance(raw_primary, list):
                    raise ValueError("datafeed.primary_intervals must not contain duplicates")
                primary = [canonical_interval(interval) for interval in raw_primary]
                if len(set(primary)) != len(primary):
                    raise ValueError("datafeed.primary_intervals must not contain duplicates")
                from agentic_fx.datafeed.sources import INTERVAL_MIN
                unknown_configured = [interval for interval in datafeed.get("intervals", [])
                                      if interval not in INTERVAL_MIN]
                if unknown_configured:
                    raise ValueError(f"unknown interval(s): {unknown_configured}")
                unknown = [interval for interval in primary
                           if interval not in INTERVAL_MIN]
                if unknown:
                    raise ValueError(f"unknown interval(s): {unknown}")
                configured_intervals = {
                    canonical_interval(interval)
                    for interval in datafeed.get("intervals", [])
                }
                missing = set(primary) - configured_intervals
                if missing:
                    raise ValueError(
                        f"primary_intervals must be a subset of intervals: {missing}")
                if set(primary) != set(decision):
                    raise ValueError(
                        "datafeed.primary_intervals must match "
                        "datafeed.decision_timeframes")
                _log.warning(
                    "datafeed.primary_intervals is deprecated; it is derived "
                    "from datafeed.decision_timeframes")
            resolved_datafeed["decision_timeframes"] = decision
            resolved_datafeed["primary_intervals"] = decision
        resolved_plugin = dict(plugin)
        resolved_plugin.pop("producer_source", None)
        resolved_values = dict(values)
        resolved_values["datafeed"] = resolved_datafeed
        if "plugin" in values:
            resolved_values["plugin"] = resolved_plugin
        return resolved_values

    @field_validator("display_timezone")
    @classmethod
    def _valid_display_timezone(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except ZoneInfoNotFoundError as e:
            raise ValueError(f"invalid display_timezone: {v!r} is not a "
                             f"known IANA timezone") from e
        return v

    @model_validator(mode="after")
    def _pair_rules_cover_pairs(self) -> "Settings":
        missing = [p for p in self.pairs if p not in self.risk.pair_rules]
        if missing:
            raise ValueError(f"risk.pair_rules missing for pairs: {missing}")
        return self

    @model_validator(mode="after")
    def _day_close_on_replay_bar_boundary(self) -> "Settings":
        base = self.backtest.base_interval
        width = self.backtest.dataset().width
        for pair in sorted({*self.pairs, *self.risk.pair_rules}):
            rule = self.risk.pair_rules.get(pair)
            if not day_close_on_grid(rule, width):
                minutes = int(width.total_seconds() // 60)
                raise ValueError(
                    f"risk.pair_rules.{pair}.day_close_before_min "
                    f"({int(day_close_before(rule).total_seconds() // 60)}) が backtest.base_interval "
                    f"({base}) の幅で割り切れません。day_close_before_min を {minutes} の倍数にするか、"
                    "backtest.base_interval を 5m か 1m にしてください")
        return self

    @model_validator(mode="after")
    def _watch_symbols_capped(self) -> "Settings":
        watch = self.datafeed.watch_symbols
        if len(set(watch)) != len(watch):
            raise ValueError("watch_symbols_duplicate")
        if set(watch) & set(self.pairs):
            raise ValueError("watch_symbols_overlap")
        if watch and self.datafeed.primary != "mt5":
            raise ValueError("watch_symbols_require_mt5_primary")
        if len(watch) > self.analysis.max_watch_symbols:
            raise ValueError(
                f"datafeed.watch_symbols ({len(self.datafeed.watch_symbols)}) "
                f"exceeds analysis.max_watch_symbols ({self.analysis.max_watch_symbols})")
        return self

    @model_validator(mode="after")
    def _tool_budget_covers_all_pairs(self) -> "Settings":
        # [floor-config] T3 (2026-09-12、設計書 §6 T3、codex I10):
        # 候補の plugin `pairs` は `Settings.pairs` の部分集合に制限
        # されるので、`max_backtests_per_candidate >= len(pairs)` を
        # 保証すれば「宣言全 pair を 1 回ずつ確認する枠」が担保できる。
        # 境界 (`==`) は通す。fail closed (ValueError)。
        max_backtests = self.improve.tool_budget.max_backtests_per_candidate
        if max_backtests < len(self.pairs):
            raise ValueError(
                "improve.tool_budget.max_backtests_per_candidate "
                f"({max_backtests}) must be >= len(pairs) ({len(self.pairs)})")
        return self

    @model_validator(mode="after")
    def _warn_high_drawdown_kill_pct(self) -> "Settings":
        # round2 #1 残余 (裁定B): `le=100` は到達可能性の保証止まりで、
        # `99.99` のような「実質無効化」に近い値は妥当。raise しない
        # (config で無効化不可の絶対制約は上限で担保済み、ここは可観測性)。
        if self.risk.drawdown_kill_pct > _DRAWDOWN_KILL_PCT_WARN_THRESHOLD:
            _log.warning(
                "risk.drawdown_kill_pct=%s is above the sanity threshold "
                "(%s%%) — the drawdown kill switch may rarely or never "
                "latch in practice",
                self.risk.drawdown_kill_pct, _DRAWDOWN_KILL_PCT_WARN_THRESHOLD)
        return self


def warn_surplus_pair_rules(settings: "Settings") -> list[str]:
    """`pairs` に無い pair の `risk.pair_rules` を技術ログに 1 行で警告する。

    拒否はしない。発注の境界は `pairs` の membership で、余剰の規則は取引対象を
    増やさない。daemon の起動経路だけが呼ぶ (CLI の各設定読込では出さない)。
    """
    surplus = sorted(p for p in settings.risk.pair_rules if p not in settings.pairs)
    if surplus:
        _log.warning(
            "risk.pair_rules has rules for pairs not in `pairs` "
            "(they do not make the pair tradable): %s", surplus)
    return surplus


def load_env_file(path: Path) -> None:
    """`.env` を `os.environ` へ読み込む唯一の関数 (既存の環境変数は上書きしない)。

    設定の検証 (`load_settings`) は環境を変えない。起動経路 (service・設定を要する
    CLI) だけがここを明示的に呼ぶ。探索はせず、渡された path だけを読む。
    """
    load_dotenv(dotenv_path=path, override=False)


def load_settings(path: Path) -> Settings:
    if not path.exists():
        raise ConfigError(f"settings file not found: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeError as error:
        raise ConfigError(f"settings file is not valid UTF-8: {path}") from error
    return load_settings_text(text)


def format_settings_validation_error(error: ValidationError, raw: object) -> str:
    """Format settings errors without exposing a configured history executor URL."""
    datafeed = raw.get("datafeed") if isinstance(raw, dict) else None
    mt5 = datafeed.get("mt5") if isinstance(datafeed, dict) else None
    if not isinstance(mt5, dict) or mt5.get("history_executor_url") is None:
        return str(error)
    return "\n".join(
        f"{'.'.join(map(str, item['loc'])) or '<root>'}: {item['msg']}"
        for item in error.errors(include_input=False))


def load_settings_text(text: str) -> Settings:
    """Validate settings already read from a stable source snapshot."""
    duplicates = find_duplicate_keys(text)
    if duplicates:
        detail = "; ".join(
            f"{key} (行 {', '.join(map(str, lines))})"
            for key, lines in sorted(duplicates.items()))
        raise ConfigError(f"duplicate settings keys: {detail}")
    try:
        raw = yaml.safe_load(text) or {}
        return Settings.model_validate(raw)
    except ValidationError as e:
        message = format_settings_validation_error(e, raw)
        details = e.errors(include_input=False)
        errors = tuple((item["loc"], item["msg"], item["type"]) for item in details)
        datafeed = raw.get("datafeed") if isinstance(raw, dict) else None
        mt5 = datafeed.get("mt5") if isinstance(datafeed, dict) else None
        if not isinstance(mt5, dict) or mt5.get("history_executor_url") is None:
            raise ConfigError(message, validation_errors=errors) from e
    except yaml.YAMLError as e:
        raise ConfigError(f"invalid YAML: {e}") from e
    raise ConfigError(message, validation_errors=errors) from None
