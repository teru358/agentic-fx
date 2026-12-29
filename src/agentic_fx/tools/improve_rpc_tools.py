"""improve registry の RPC ツール — run_backtest / analyze_corr。

子 tooldef は従来どおり子 ledger へ記録する。親 wrapper は公開／非公開 payload
を分離し、受理期限を所有する WorkerRunner callback に記録を委ねる。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from agentic_fx.backtest import analysis as _analysis
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.plugin import loader as plugin_loader
from agentic_fx.plugin.sandbox import SourceViolation, check_source_preflight, source_violation_response
from agentic_fx.tools.improve_staging_tools import (
    _safe_join, loader_rejection_fault,
)
from agentic_fx.tools.registry import (
    FAULT_ARGUMENTS, FAULT_BUDGET, FAULT_CANDIDATE, ToolDef, available_names,
)

if TYPE_CHECKING:
    from agentic_fx.config import ImproveToolBudgetSettings
    from agentic_fx.tools.mission_counters import MissionToolCounters

_CORR_PAIR_DESC = (
    "list_deployed_plugins() の reference_symbols のいずれか、a ≠ b")


def _corr_request_schema() -> dict:
    """analyze_corr の request 形。親の検証表 (`_REQUEST_SCHEMA`) から作るので、
    受理される形と agent に見せる形が食い違わない。"""
    field_schema = {
        "timeframe": {"type": "string", "enum": list(_analysis.TIMEFRAMES)},
        "window": {"type": "integer", "enum": list(_analysis.WINDOWS)},
        "a": {"type": "string", "description": _CORR_PAIR_DESC},
        "b": {"type": "string", "description": _CORR_PAIR_DESC},
    }
    branches = []
    for kind, keys in _analysis._REQUEST_SCHEMA.items():
        props = {"kind": {"type": "string", "enum": [kind]}}
        props.update({k: field_schema[k] for k in sorted(keys - {"kind"})})
        branches.append({"type": "object", "properties": props,
                         "required": sorted(keys),
                         "additionalProperties": False})
    return {"anyOf": branches}


_RUN_BACKTEST_KIND_HINT = (
    "indicator/signal plugin はバックテストできません "
    "(決済規則を持たないため、設計 §6)。self-test (run_plugin_tests) で検証し、"
    "そのまま最終出力へ進んでください。strategy を作る場合は config.yaml に "
    "kind: strategy / timeframe / pairs / exit_mode / max_bars を書きます "
    '(read_example_plugin(name="sma_cross") 参照)')

# 同じ (内容, pair) で実測 CPU 上限が 2 回続いたあとの拒否。固定文言で、
# 回数・上限・計測値は載せない。
_REPEATED_CPU_LIMIT_ERROR = "repeated_worker_cpu_limit"
_REPEATED_CPU_LIMIT_HINT = (
    "同じ候補を同じ pair で評価すると CPU 上限に達する結果が続いたため、"
    "この組み合わせはこれ以上実行しません。評価の呼び出しごとの計算が重いか、"
    "評価する足が多く再生の合計が上限に達しています。依存や計算の削減、より粗い "
    "timeframe、または人間への報告を検討してください")
_CPU_LIMIT_THRESHOLD = 2

_FORBIDDEN_KEYS = frozenset({
    "period_start", "period_end", "start", "end", "window", "timestamps",
    # `period`/`now` (10.9 節 Step 11 追記): `_build_rpc_handlers` の
    # run_backtest handler は `_run_scope` の save_kwargs (`period=
    # (period_start, period_end)` タプル、`now` datetime) をそのまま
    # 戻り値へ混ぜて ledger.record の result_summary に載せる (10.10 節
    # `_persist_ledger_rows` が読むための契約)。この 2 キーを剥がさないと
    # `period_start`/`period_end` という平坦キーは無くても `period` タプル
    # 経由・`now` 経由で期間端点/日時が agent へ漏れ、遮断7 の趣旨
    # (「返却 schema に日時・期間端点…が無い」) に反する。
    "period", "now",
    # `in_sample_until` (Task 7 検収 B2 是正): `analyze_for_agent(persist=
    # False)` (`backtest/analysis.py`) は `save_params = {"params": {
    # "request": ..., "in_sample_until": <ISO 文字列>}, "trial_count": ...,
    # "source": ...}` をそのまま `payload_body` にマージして返す
    # (`persist=False` の分岐)。`params` はトップレベルの禁止キーではなく、
    # `in_sample_until` はその**入れ子**にしか現れないため、剥がすキーの
    # 集合を平坦に列挙するだけでは足りない — `_strip_forbidden` 自体を
    # 再帰化し、`in_sample_until` を禁止キーに加える。
    "in_sample_until",
    # 代用した足の時刻は、評価した期間の端点が分かる。
    "spread_fallback_first_at", "spread_fallback_last_at"})


class RpcPublicError(RuntimeError):
    """文面を agent に見せてよい RPC の失敗。例外文は混ぜず、固定語と
    検証済みの値だけから組み立てる。"""


@dataclass(frozen=True)
class RpcOutcome:
    public: dict
    private: dict | None = None


class _RpcToolResult(dict):
    """dict 互換の公開応答に、親 dispatcher 専用 payload を添える。"""

    def __init__(self, public: dict, *, save_kwargs: dict | None = None) -> None:
        super().__init__(public)
        self.save_kwargs = save_kwargs


def _strip_forbidden(value: object) -> object:
    """§遮断7: 禁止キーを dict/list の任意の深さから剥がして投影する
    (Task 7 検収 B2 是正 — 元は浅い (トップレベルのみ) 実装で、
    `analyze_corr` (persist=False 経路) の `params.in_sample_until` を
    見落としていた)。

    **台帳は痩せない**: `build_improve_rpc_tooldefs` 内の `ledger.record`
    呼び出しは strip **前**の `result` をそのまま渡す (10.10 節
    `_persist_ledger_rows` の契約) — ここでの再帰化は agent への戻り値の
    投影にのみ影響し、台帳の記録内容は変えない。"""
    if isinstance(value, dict):
        return {k: _strip_forbidden(v) for k, v in value.items()
                if k not in _FORBIDDEN_KEYS}
    if isinstance(value, (list, tuple)):
        # L21: tuple 要素も list と同じく再帰する (型は保存する)。
        stripped = [_strip_forbidden(v) for v in value]
        return tuple(stripped) if isinstance(value, tuple) else stripped
    return value


def _strip_analyze_public(result: object) -> object:
    """analyze_corr の agent 向け投影。`trial_count` は台帳の分母 (呼び出しで
    計算した相関値の個数) で標本数ではないため、agent には返さない
    (lead_lag は `lags_tested` / `n_obs` を返す)。台帳は strip 前を読む。"""
    stripped = _strip_forbidden(result)
    if isinstance(stripped, dict):
        stripped.pop("trial_count", None)
    return stripped


def _is_successful_backtest(result: object) -> bool:
    """設計 v4 Tier B の「成功した run_backtest」= error が無く、metrics の
    **trades が 1 以上** (実データで trade が出た) 応答。空 dict / metrics 欠落
    (codex 1 周目 Important 1) に加え、trades=0 の空振り backtest も成功に数えない
    — run7 #63 (2026-09-08) で空振り 1 本により Tier B が恒久解除され、モデルが
    self-test 修正ループへ復帰した ([tier-b-release-requires-evaluable-backtest])。
    directive「実データで trade が出れば plugin は正しい」と一致させる。

    `metrics.evaluable` は使わない — それは gate 用の「trades ≥ EVALUABLE_MIN_TRADES
    (30)」で、Tier B の問い「plugin は実データで動くか」とは別 (codex 是正束
    レビュー Important: evaluable を使うと 1〜29 trade の正しい低頻度戦略が候補
    あたり backtest 予算 6 を使い切るまで self-test に戻れない)。
    正しい plugin でも期間次第で trades=0 になりうるが、その場合の次の一手は
    パラメータを変えた backtest であってテストの修正ではない。"""
    if not (isinstance(result, dict) and "error" not in result):
        return False
    metrics = result.get("metrics")
    if not isinstance(metrics, dict):
        return False
    trades = metrics.get("trades")
    return isinstance(trades, int) and not isinstance(trades, bool) and trades > 0


def _candidate_names(staging_dir: Path) -> list[str]:
    try:
        return available_names(
            d.name for d in staging_dir.iterdir()
            if d.is_dir() and not d.is_symlink()
            and plugin_loader._PLUGIN_NAME_RE.fullmatch(d.name))
    except OSError:
        return []


def build_improve_rpc_tooldefs(
        *, ledger: ImproveRpcLedger,
        run_backtest_handler: Callable[[dict], dict],
        analyze_corr_handler: Callable[[dict], dict],
        staging_dir: Path | None = None,
        counters: "MissionToolCounters | None" = None,
        budget: "ImproveToolBudgetSettings | None" = None,
        public_loader_reason: bool = True) -> list[ToolDef]:
    if (counters is None) != (budget is None):
        raise ValueError("counters と budget は両方渡すか両方省く")

    def run_backtest(name: str, pair: str) -> dict:
        cpu_key: tuple[str, str] | None = None
        if staging_dir is not None:
            candidate_dir = _safe_join(staging_dir, name)
            if candidate_dir is None:
                return {"error": "invalid candidate name", "candidate_kind": None,
                        "fault": FAULT_ARGUMENTS, "hint": _RUN_BACKTEST_KIND_HINT}
            # 違反の詳細を返すのは隔離の中だけ (親は loader の固定語を返す)
            if public_loader_reason and candidate_dir.is_dir():
                try:
                    check_source_preflight(candidate_dir / "plugin.py")
                except SourceViolation as exc:
                    return {"started": False, **source_violation_response(exc)}
            meta, reason = plugin_loader.discover_one_with_reason(candidate_dir, name)
            if meta is None:
                if not public_loader_reason:
                    # 親は隔離の外で読むので、理由には内部の例外文が入り得る。
                    # 子は同じ検査を先に自分の隔離の中で行い、理由を受け取っている
                    return {"started": False, "error": "loader_rejected",
                            "candidate_kind": None,
                            "hint": _RUN_BACKTEST_KIND_HINT}
                if not candidate_dir.is_dir():
                    explanation = {"fault": FAULT_ARGUMENTS,
                                   "available": _candidate_names(staging_dir)}
                else:
                    explanation = loader_rejection_fault(reason)
                return {"error": f"loader_rejected: {reason}", "candidate_kind": None,
                        "hint": _RUN_BACKTEST_KIND_HINT, **explanation}
            if meta.kind != "strategy":
                return {"error": "run_backtest is only for kind=strategy candidates",
                        "candidate_kind": meta.kind, "fault": FAULT_ARGUMENTS,
                        "hint": _RUN_BACKTEST_KIND_HINT}
            cpu_key = (meta.content_hash, pair)
        # 同じ (内容, pair) で実測 CPU 上限が続いた評価は、候補枠を reserve する
        # **前**に事前拒否する。handler は呼ばず、枠も消費しない。拒否は専用の
        # 台帳行として残る (`error` を持つので永続化と trial 集計の対象外)。
        admitted = False
        if counters is not None and cpu_key is not None:
            admitted = counters.admit_cpu_limit_candidate(
                cpu_key, _CPU_LIMIT_THRESHOLD)
            if not admitted:
                refusal = {"started": False, "error": _REPEATED_CPU_LIMIT_ERROR,
                           "fault": FAULT_CANDIDATE,
                           "hint": _REPEATED_CPU_LIMIT_HINT}
                ledger.record(opaque_ref=f"run_backtest:{name}:{pair}",
                              kind="run_backtest",
                              params={"name": name, "pair": pair},
                              result_summary=refusal, trial_count=0)
                response = _RpcToolResult(refusal)
                response["remaining_budget"] = {
                    "backtests_for_candidate": max(
                        budget.max_backtests_per_candidate
                        - counters.backtest_calls[name], 0)}
                return response
        observed = False
        try:
            # codex 1 周目 Important 2 (2026-09-07): 予算の消費は候補名・loader・kind
            # 検証の **後**。誤呼び出し (名前不正 / loader 拒否 / indicator) で候補
            # あたり枠を減らさない — 設計 v4 Tier C の目的は「実 backtest の修正
            # ループ」の上限であって、検証エラーは対象外。
            if counters is not None and not counters.reserve_backtest(
                        name, budget.max_backtests_per_candidate):
                from agentic_fx.tools.improve_staging_tools import BUDGET_EXHAUSTED_DIRECTIVE
                counters.record_terminal_refusal()
                return {"error": "budget exhausted",
                        "budget": "max_backtests_per_candidate",
                        "fault": FAULT_BUDGET,
                        "directive": BUDGET_EXHAUSTED_DIRECTIVE}
            result = run_backtest_handler({"name": name, "pair": pair})
            # [indicator-consumption-wiring] §2.9(c): 予約 (子) → 親 RPC →
            # **未開始なら解放**。`started` が明示的に False のときだけ戻す —
            # キーが無い応答 (旧形式・RPC 失敗) では戻さない (fail closed:
            # 予算は消費されたまま)。
            #
            # /code-review 2 周目 CR5 (2026-09-18、却下 = 設計既定):
            # `run_backtest_handler` が**応答を返さず例外を投げた**場合
            # (`_make_rpc_client` の `RuntimeError`/`ProtocolError`、seq 不一致、
            # パイプ切断) も同じ扱い — 例外は `reserve_backtest` の予約を
            # 素通りし、`ToolRegistry.execute` の外側 `except Exception` が
            # 受けるだけで counters には触らない。これは設計書 §2.9c / §6 F4 の
            # 「RPC 失敗では解放しない (fail closed)」の**より全面的な**ケース
            # であり、意図どおり。上の「キーが無い応答」という言い方が
            # 「例外は別扱い」と読めるので明示しておく。
            # `error` キーがあるので registry の
            # `on_result` が `errors` と recoverable refusal streak に自動計上し、
            # 同じ未解決を繰り返す agent は既存規律で abort する。
            # `max_tool_calls` は常に +1 (`record_call` は registry 側)。
            # 前の結果を返した応答は計算していないので、枠を戻して結果にも数えない
            cached = result.get("cached") is True
            if counters is not None and (result.get("started") is False or cached):
                counters.release_backtest(name)
            if counters is not None and result.get("started") is not False and not cached:
                backtest_ok = _is_successful_backtest(result)
                counters.record_backtest_result(name, ok=backtest_ok)
                if backtest_ok:
                    counters.record_progress(name, "backtest_ok")
            if (counters is not None and cpu_key is not None
                    and result.get("started") is True
                    and result.get("error") == "worker_cpu_limit"):
                observed = True
            # 台帳は永続化用 save_kwargs (period/now 込み) を読む契約 —
            # agent 向け応答 (JSON-safe、期間端点なし) とは別物として受け取る。
            ledger_result = getattr(result, "save_kwargs", result)
            if not cached:
                ledger.record(opaque_ref=f"run_backtest:{name}:{pair}",
                              kind="run_backtest", params={"name": name, "pair": pair},
                              result_summary=ledger_result,
                              trial_count=result.get("trial_count", 1))
            response = _RpcToolResult(
                _strip_forbidden(result), save_kwargs=getattr(result, "save_kwargs", None))
            if counters is not None:
                response["remaining_budget"] = {
                    "backtests_for_candidate": max(
                        budget.max_backtests_per_candidate
                        - counters.backtest_calls[name], 0)}
            return response
        finally:
            if admitted:
                counters.finish_cpu_limit_candidate(cpu_key, observed=observed)

    def analyze_corr(request: dict) -> dict:
        result = analyze_corr_handler(request)
        ledger.record(opaque_ref=f"analyze_corr:{id(request)}",
                      kind="analyze_corr", params=request,
                      result_summary=result,
                      trial_count=result.get("trial_count", 1))
        return _RpcToolResult(
            _strip_analyze_public(result),
            save_kwargs=getattr(result, "save_kwargs", None))

    return [
        ToolDef(name="run_backtest", description=(
                    "kind=strategy の候補専用。親が in-sample バックテストを回す。"
                    "実行前に sandbox 検査の違反を返す。"),
                parameters={"type": "object",
                            "properties": {"name": {"type": "string"},
                                          "pair": {"type": "string"}},
                            "required": ["name", "pair"]},
                func=run_backtest),
        ToolDef(name="analyze_corr", description=(
                    "親が相関分析を回す。request は corr_matrix / "
                    "rolling_corr_summary / lead_lag の 3 形のいずれかで、"
                    "キーは形と過不足なく一致させる。"),
                parameters={"type": "object",
                            "properties": {"request": _corr_request_schema()},
                            "required": ["request"]},
                func=analyze_corr),
    ]


def build_rpc_handlers(
        rpc_handlers: dict[str, Callable],
        staging_dir: Path | None = None) -> dict[str, Callable[[dict], RpcOutcome]]:
    """親 (WorkerRunner) が子からの tool_rpc を受ける側の handler 表。

    生 handler を tooldef 層で包んで遮断 7 を適用するが、親 ledger には
    記録しない。記録は期限内応答だけを知る dispatcher callback が行う。
    子側 tooldef の ledger 契約は変更しない。

    **RPC 契約** (run8 是正、2026-09-09): 引数 `args` は tooldef 関数の
    **キーワード引数 dict** で、ここで `func(**args)` に展開する。子の RPC
    handler (`mission_worker._build_improve_registry`) はこの形で送る責務を持つ
    (`run_backtest` → `{"name", "pair"}`、`analyze_corr` → `{"request": …}`)。"""
    class _NoopLedger:
        def record(self, **_kwargs) -> None:
            return None

    tools = build_improve_rpc_tooldefs(
        ledger=_NoopLedger(),
        run_backtest_handler=rpc_handlers["run_backtest"],
        analyze_corr_handler=rpc_handlers["analyze_corr"],
        staging_dir=staging_dir, public_loader_reason=False)

    def wrap(func: Callable, strip: Callable = _strip_forbidden,
             ) -> Callable[[dict], RpcOutcome]:
        def call(args: dict) -> RpcOutcome:
            result = func(**args)
            return RpcOutcome(
                public=strip(result),
                private=getattr(result, "save_kwargs", None),
            )
        return call

    return {tool.name: wrap(tool.func, _strip_analyze_public
                            if tool.name == "analyze_corr" else _strip_forbidden)
            for tool in tools}


def build_ledger_wrapped_rpc_handlers(
        *, ledger: ImproveRpcLedger, rpc_handlers: dict[str, Callable],
        staging_dir: Path | None = None) -> dict[str, Callable]:
    """後方互換 alias。親側 ledger 引数は受理境界移動後は使用しない。"""
    del ledger
    return build_rpc_handlers(rpc_handlers, staging_dir)
