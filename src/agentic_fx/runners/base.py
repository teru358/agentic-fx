"""AgentRunner 抽象 — 設計書 §4 の Mission/MissionResult をそのまま固定。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class Mission:
    """Agent mission specification (設計書 §4).

    Attributes:
        prompt: Task description for the agent.
        tools: Names of tools available to the agent.
        output_schema: JSON schema for expected output (dict[str, Any]).
        max_turns: Maximum number of turns. Runner-neutral definition:
            1 turn = 1 LLM request + response pair.
            Tool execution within that request/response is part of the same turn.
            JSON repair and schema re-output retries each consume a new turn
            (each retry is a new LLM request). Each retry type has a 2-retry limit;
            if exhausted, return status="failed". Retries count toward max_turns.
            timeout_sec always takes priority and may force termination before max_turns.

            Phase 2 ClaudeRunner (claude-agent-sdk) does not have native turn limits.
            It must count turns by this definition, force-terminate when max_turns
            is exceeded, and return status="max_turns" to notify the executor.
        timeout_sec: Wall-clock timeout in seconds. Always takes priority over max_turns.
    """

    prompt: str
    tools: list[str]
    output_schema: dict[str, Any]
    max_turns: int
    timeout_sec: float
    # 取引判断の手数制御 ("signal" / "cron")。既定 None は従来動作。local runner だけが解釈する。
    turn_policy: str | None = None

    def __post_init__(self) -> None:
        if self.turn_policy is not None and self.turn_policy not in ("signal", "cron"):
            raise ValueError(f"unknown turn_policy: {self.turn_policy!r}")


#: ツール予算 abort の reason prefix (runner が構築し、worker / improve_loop が判定)。
TOOL_BUDGET_ABORT_PREFIX = "tool_budget_abort:"


def is_tool_budget_abort(reason: str | None) -> bool:
    return bool(reason) and reason.startswith(TOOL_BUDGET_ABORT_PREFIX)


@dataclass
class MissionResult:
    status: Literal["completed", "failed", "timeout", "max_turns"]
    output: dict[str, Any] | None
    transcript: list[dict[str, Any]] = field(default_factory=list)
    # runner が診断できた失敗理由 (安全化済み・単一行・上限内)。既定 None —
    # 既存呼び出しは無変更 (設計書 2026-08-10-context-overflow-diagnosis-
    # design.md §4.2)。「なぜ失敗したか」の軸であり、`status` (「どの
    # 終端状態か」の軸) とは独立 — 新しい status 値は作らない (同 §4.1)。
    reason: str | None = None
    # M4 (2026-08-30、codex レビュー Major 4): timeout/no-output からの
    # session resume 追撃 (`CliRunner._recover_output`) で回収した出力
    # かどうかの provenance。既定 False — 既存呼び出しは無変更。
    # improve_loop はこれを見て report artifact を observation へ降格する
    # (plugin artifact は既存の決定論 gate が防衛線のため対象外)。
    recovered: bool = False
    # A4 10 回目 #71 観測 B (2026-09-11): improve mission 終端での
    # registry tool 呼び出し総数 (`MissionToolCounters.total_calls`)。
    # 既定 None — local backend の終端、および本規範の対象外
    # (trade mission、非対応 runner) では付与しない。改善ループはこれを
    # 見て「呼ばれなかったことが記録されない」欠落 (§7 観測 B) を塞ぐ。
    tool_calls: int | None = None
    # 同 観測 B: CLI backend (claude/codex/opencode) の stderr tail に
    # 既知の致命パターン (`CLI_STDERR_FATAL_PATTERNS`) が見つかったときの
    # 1 行要約。既定 None。runner (`CliRunner`) が埋め、improve_loop の
    # 終端で activity `cli_stderr_fatal` として書く。
    stderr_fatal: str | None = None
    market_tool_calls: dict[str, int] | None = None
    # 改善 CLI の隔離の判定 (admission) が mission を拒否した (CLI も worker も起こしていない)。
    # 拒否は固定 reason で決まり、同じ process で起こし直しても同じ結果になるので、improve の
    # supervisor は pre-ready 失敗の再試行に回さず終端する。既定 False。
    refused: bool = False
    # 失敗の固定分類 (`resource_exhausted` / `runner_fault` / なし)。`stderr_fatal` の
    # 自由文とは別に、検知したパターンの表から直接決める。
    failure_class: str | None = None
    # 取引判断の手数制御の終端要約 (本文を含まない集計)。policy 無効では None。
    turn_summary: dict[str, Any] | None = None


class AgentRunner(ABC):
    """Mission 実行を抽象化する runner インターフェース。

    **reason の規範** (設計書 docs/superpowers/specs/archive/2026-08-10-context-
    overflow-diagnosis-design.md §4.3): runner は `failed`/`timeout`/
    `max_turns` を返すとき、可能な限り安全化済みの `reason` を設定する。
    外部応答の本文を生で入れない — activity ログ・Discord 通知・worker
    の result frame をそのまま経由しうるため、秘密や長大なペイロードを
    漏らしてはならない。

    ツール予算による abort は新しい status を増やさず、`status="failed"`
    かつ `reason` が `TOOL_BUDGET_ABORT_PREFIX` (`tool_budget_abort:`) で
    始まる形で返す。abort 後の追撃 (session resume) で最終出力が回収できた
    場合は `status="completed"`, `recovered=True` のまま **同じ reason を
    保持する** (provenance を落とさない — /code-review 2 周目 #2)。
    判定は `is_tool_budget_abort(reason)` を使い、文字列を直書きしない。

    **現在の適用範囲**: 本規範を満たすのは `LocalRunner` (HTTP failure
    から解釈できた reason — プラン 9 Task 2) のみ。`WorkerRunner` が
    親側で生成する失敗 (起動 timeout・protocol error・EOF) と
    `ClaudeRunner` (未実装、プラン 10 スコープ) の理由付けはこの規範の
    対象外 — 予測実装しない (同 §4.3)。プラン 10 で `ClaudeRunner` を
    実装する task は、この docstring の規範を満たす契約テストを
    ブロッキングチェックリストに含めること。
    """

    @abstractmethod
    def run(self, mission: Mission) -> MissionResult: ...
