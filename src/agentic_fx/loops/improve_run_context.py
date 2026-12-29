"""ImproveRunContext — improve Mission 1 回分の不変コンテキスト
(設計書 §4 prepare、プラン §8.1-6)。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from agentic_fx.core.rpc_call import RpcSlot
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.loops.improve_run_summary import SummaryMaterial
from agentic_fx.plugin.resolve import ApprovedInventory, InventoryBuildResult

if TYPE_CHECKING:
    from agentic_fx.backtest.eval_input import EvalInput
    from agentic_fx.core.improve_run_check import RunSelection


def _empty_inventory_result() -> InventoryBuildResult:
    """[indicator-consumption-wiring] T5b 逸脱是正: `commit()` (Step 5-5)
    が `ctx.inventory.inventory` を無条件で読むようになったため、
    `ImproveRunContext` を直組みする既存テスト (T5a/T4b 以前からの多数の
    `ImproveRunContext(...)` 呼び出し、`inventory=` を省略) が
    `AttributeError` で退行した (実測で確認)。`prepare()` 経由の本番経路は
    T5a Step 5-1 以降常に非空の `InventoryBuildResult` を書き込むので、
    直組みの既定値も「未設定 (`None`)」ではなく「空の inventory」にする方が
    実態に合う — `meta.indicators` が空 (依存なし strategy) のテストは
    この空 inventory のままで `resolve_indicator_deps` が素通りする。"""
    return InventoryBuildResult(
        inventory=ApprovedInventory(root=Path(".").resolve(), metas=()),
        phase1_metas=(), resolved={}, rejected_strategies=())


@dataclass
class AgentSubmission:
    """agent が候補か report を出し、loop がそれを処理したか。`commit` が書く。None は不明。"""

    made: bool | None = None


@dataclass(frozen=True)
class ImproveRunContext:
    mission_id: int
    run_id: int
    staging_dir: Path
    source_snapshot_dir: Path
    allowed_backlog_ids: frozenset[int] | None
    slot_key: tuple[str, int] | None   # wave 起動なら (period_key, k)。手動は None
                                        # (レビュー1周目 C2)
    ledger: ImproveRpcLedger
    rpc_handlers: dict[str, Callable[[dict], dict]]
    # [indicator-consumption-wiring] codex plan r2 束3 Critical: T5a Step
    # 5-1 の C4 フィールド追加を T4b へ前倒し (既存 8 フィールドは無変更)。
    # `prepare()` が非空の値を書き込む実配線は T5a の仕事 (完了済み)。
    inventory: InventoryBuildResult = field(default_factory=_empty_inventory_result)
    inventory_view: dict = field(default_factory=dict)
    # prepare 時点の settings を写した値。mission 実行中に settings が書き換わっても
    # この mission の挙動は変わらない。直組みの既定 `off` は比較しない。
    baseline_gate_mode: str = "off"
    baseline_replay_wall_clock_max_sec: float = 300.0
    # indicator の単調変換の扱い。mission 開始時の settings を写す。
    indicator_duplicate_mode: str = "warn"
    # 空回りの判定の材料。mission ごとに新しく作る
    submission: AgentSubmission = field(default_factory=AgentSubmission)
    # 終端の要約の材料入れ。frozen な ctx の中の可変の値で、mission ごとに
    # 新しく作る (ctx の間で共有しない)。commit の各段が書き足し、commit の外の
    # 補償 (`compensate_commit_failure`) も同じ ctx から読む。
    summary_material: SummaryMaterial = field(default_factory=SummaryMaterial)
    # 親の RPC の実行枠。handler と WorkerRunner が同じものを見る
    rpc_slot: RpcSlot = field(default_factory=RpcSlot)
    # 先に扱う利用者の課題。prepare で決め、prompt と選択後の記録が同じ集合を見る
    priority_user_ids: frozenset[int] = frozenset()
    # この回だけの backend とモデル。None なら起動時の設定で走る
    selection: "RunSelection | None" = None
    # この回の評価が読む固定した履歴。prepare で 1 度だけ作り、終端で放す
    eval_input: "EvalInput | None" = None
    held_input: dict = field(default_factory=dict)
