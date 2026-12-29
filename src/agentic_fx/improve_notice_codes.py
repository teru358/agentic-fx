"""改善 mission の終端通知に使う固定語の定義。

終端の各 site は分岐ごとの定数 (`NOTICE_*`) をそのまま渡す。語は
ここに列挙されたものに限り、例外の文面・数値・`last_result` から作らない。
終端 snapshot の書込みと event の検査は、このモジュールの検査関数を通す。
"""
from __future__ import annotations

from dataclasses import dataclass

RESULT_CODES = ("submitted", "observation", "report", "gate_failed", "failed")
STATES = ("started", "finished")
TRIGGERS = ("manual", "scheduled")
TRIGGER_MANUAL = "manual"
TRIGGER_SCHEDULED = "scheduled"

TOOL_CALLS_MAX = 1_000_000
OBSERVATION_TEXT_MAX = 2000

INDICATOR_GATE_REJECT_CODES = frozenset({
    "symbol_in_name", "param_price_unit", "fixture_run_failed",
    "output_not_finite", "output_constant", "indicator_duplicate",
})
# 旧記録に残る語。単調変換は今は常に警告として扱う。
INDICATOR_GATE_MODE_CODES = frozenset({"indicator_monotone_duplicate"})
INDICATOR_GATE_WARNING_CODES = frozenset({
    "scale_dependent", "indicator_similar",
    "indicator_output_overlap", "sparse_output", "output_constant_suspect",
    "legacy_symbol_name", "indicator_redefined", "duplicate_unavailable",
})
INDICATOR_FIXTURE_FAILURE_DETAILS = frozenset({
    "cpu_limit", "timeout", "exception", "outputs_mismatch", "probe_timeout",
    "probe_exception",
})


@dataclass(frozen=True)
class NoticeCode:
    result_code: str
    reason_code: str | None


class UnknownNoticeCode(ValueError):
    """閉じた辞書に無い語を引いた。"""


NOTICE_SUBMITTED = NoticeCode("submitted", None)

NOTICE_OBSERVATION = NoticeCode("observation", None)
NOTICE_OBSERVATION_NOT_SUBMITTED = NoticeCode("observation", "not_submitted")
NOTICE_DEMOTED_RECOVERED = NoticeCode("observation", "demoted_recovered")
NOTICE_RISK_GATE_UNSUPPORTED = NoticeCode("observation", "risk_gate_unsupported")
NOTICE_DUPLICATE_LOGIC = NoticeCode("observation", "duplicate_logic")
NOTICE_DUPLICATE_METRICS = NoticeCode("observation", "duplicate_metrics")
NOTICE_FAMILY_REDIRECT = NoticeCode("observation", "family_redirect")

NOTICE_REPORT_PUBLISHED = NoticeCode("report", None)
NOTICE_DUPLICATE_SKIPPED = NoticeCode("report", "duplicate_skipped")

NOTICE_UNPROFITABLE = NoticeCode("gate_failed", "unprofitable")
NOTICE_INSUFFICIENT_TRADES = NoticeCode("gate_failed", "insufficient_trades")
NOTICE_HISTORY_SOURCE_UNCONFIGURED = NoticeCode(
    "gate_failed", "history_source_unconfigured")
NOTICE_BACKTEST_DATA_UNAVAILABLE = NoticeCode(
    "gate_failed", "backtest_data_unavailable")
# 評価用履歴の鮮度・充足を満たさず提出しなかった (人間向け通知だけ。agent 面は
# 他の非提出と同じ中立な `not_submitted`)。
NOTICE_HISTORY_NOT_READY = NoticeCode("gate_failed", "history_not_ready")
NOTICE_COMPARISON_BASE_UNAVAILABLE = NoticeCode(
    "gate_failed", "comparison_base_unavailable")
NOTICE_NOT_IMPROVED = NoticeCode("gate_failed", "not_improved")
NOTICE_SAME_NAME_CONTRACT_CHANGED = NoticeCode(
    "gate_failed", "same_name_contract_changed")
NOTICE_SNAPSHOT_REJECTED = NoticeCode("gate_failed", "snapshot_rejected")
NOTICE_SOURCE_REJECTED = NoticeCode("gate_failed", "source_rejected")
NOTICE_LOADER_REJECTED = NoticeCode("gate_failed", "loader_rejected")
NOTICE_SYNTAX_ERROR = NoticeCode("gate_failed", "syntax_error")
NOTICE_NOOP_COPY = NoticeCode("gate_failed", "noop_copy")
NOTICE_SELF_TEST_MISSING = NoticeCode("gate_failed", "self_test_missing")
NOTICE_PYTEST_FAILED = NoticeCode("gate_failed", "pytest_failed")
NOTICE_SELF_TEST_TOO_THIN = NoticeCode("gate_failed", "self_test_too_thin")
NOTICE_SELF_TEST_MUTATED = NoticeCode("gate_failed", "self_test_mutated")
NOTICE_UNVERIFIED = NoticeCode("gate_failed", "unverified")
NOTICE_MAX_BARS_LIMIT = NoticeCode("gate_failed", "max_bars_limit")
NOTICE_KIND_UNSUPPORTED = NoticeCode("gate_failed", "kind_unsupported")
NOTICE_PAIR_NOT_TRADABLE = NoticeCode("gate_failed", "pair_not_tradable")
NOTICE_OUTPUTS_REQUIRED = NoticeCode("gate_failed", "outputs_required")
NOTICE_INDICATOR_UNRESOLVED = NoticeCode("gate_failed", "indicator_unresolved")
NOTICE_SYMBOL_IN_NAME = NoticeCode("gate_failed", "symbol_in_name")
NOTICE_PARAM_PRICE_UNIT = NoticeCode("gate_failed", "param_price_unit")
NOTICE_FIXTURE_RUN_FAILED = NoticeCode("gate_failed", "fixture_run_failed")
NOTICE_OUTPUT_NOT_FINITE = NoticeCode("gate_failed", "output_not_finite")
NOTICE_OUTPUT_CONSTANT = NoticeCode("gate_failed", "output_constant")
NOTICE_INDICATOR_DUPLICATE = NoticeCode("gate_failed", "indicator_duplicate")
NOTICE_INDICATOR_MONOTONE_DUPLICATE = NoticeCode(
    "gate_failed", "indicator_monotone_duplicate")
# warning 語は承認依頼 payload の gate_warnings に載る閉じた語彙で、Discord の
# 終了通知の reason_code にはならない (提出通知に warning を出さない)。
# そのため NoticeCode は作らず、ALLOWED_PAIRS にも入れない。

# plugin gate の Landlock 不可。backlog を消費する点が strategy gate の
# failed/sandbox_unavailable (backlog を open に戻す) と異なるため別の語にする。
NOTICE_GATE_SANDBOX_UNAVAILABLE = NoticeCode(
    "gate_failed", "gate_sandbox_unavailable")

NOTICE_REPORT_WRITE_FAILED = NoticeCode("failed", "report_write_failed")
NOTICE_SANDBOX_UNAVAILABLE = NoticeCode("failed", "sandbox_unavailable")
NOTICE_TIMEOUT = NoticeCode("failed", "timeout")
NOTICE_MAX_TURNS = NoticeCode("failed", "max_turns")
NOTICE_RUNNER_FAILED = NoticeCode("failed", "runner_failed")
NOTICE_TOOL_BUDGET_ABORT = NoticeCode("failed", "tool_budget_abort")
NOTICE_OUTPUT_INVALID = NoticeCode("failed", "output_invalid")
NOTICE_APPROVAL_TX_FAILED = NoticeCode("failed", "approval_tx_failed")
NOTICE_COMMIT_CRASHED = NoticeCode("failed", "commit_crashed")
NOTICE_LAUNCH_CRASHED = NoticeCode("failed", "launch_crashed")
NOTICE_PREPARE_FAILED = NoticeCode("failed", "prepare_failed")
NOTICE_INTERRUPTED = NoticeCode("failed", "interrupted")

_ALL_NOTICES = (
    NOTICE_SUBMITTED,
    NOTICE_OBSERVATION, NOTICE_OBSERVATION_NOT_SUBMITTED,
    NOTICE_DEMOTED_RECOVERED, NOTICE_RISK_GATE_UNSUPPORTED,
    NOTICE_DUPLICATE_LOGIC, NOTICE_DUPLICATE_METRICS, NOTICE_FAMILY_REDIRECT,
    NOTICE_REPORT_PUBLISHED, NOTICE_DUPLICATE_SKIPPED,
    NOTICE_UNPROFITABLE, NOTICE_INSUFFICIENT_TRADES,
    NOTICE_HISTORY_SOURCE_UNCONFIGURED, NOTICE_BACKTEST_DATA_UNAVAILABLE,
    NOTICE_HISTORY_NOT_READY,
    NOTICE_COMPARISON_BASE_UNAVAILABLE, NOTICE_NOT_IMPROVED,
    NOTICE_SAME_NAME_CONTRACT_CHANGED, NOTICE_SNAPSHOT_REJECTED,
    NOTICE_SOURCE_REJECTED, NOTICE_LOADER_REJECTED, NOTICE_SYNTAX_ERROR,
    NOTICE_NOOP_COPY, NOTICE_SELF_TEST_MISSING, NOTICE_PYTEST_FAILED,
    NOTICE_SELF_TEST_TOO_THIN, NOTICE_SELF_TEST_MUTATED, NOTICE_UNVERIFIED,
    NOTICE_MAX_BARS_LIMIT, NOTICE_KIND_UNSUPPORTED, NOTICE_PAIR_NOT_TRADABLE,
    NOTICE_OUTPUTS_REQUIRED, NOTICE_INDICATOR_UNRESOLVED, NOTICE_GATE_SANDBOX_UNAVAILABLE,
    NOTICE_SYMBOL_IN_NAME, NOTICE_PARAM_PRICE_UNIT, NOTICE_FIXTURE_RUN_FAILED,
    NOTICE_OUTPUT_NOT_FINITE, NOTICE_OUTPUT_CONSTANT, NOTICE_INDICATOR_DUPLICATE,
    NOTICE_INDICATOR_MONOTONE_DUPLICATE,
    NOTICE_REPORT_WRITE_FAILED, NOTICE_SANDBOX_UNAVAILABLE, NOTICE_TIMEOUT,
    NOTICE_MAX_TURNS, NOTICE_RUNNER_FAILED, NOTICE_TOOL_BUDGET_ABORT,
    NOTICE_OUTPUT_INVALID, NOTICE_APPROVAL_TX_FAILED, NOTICE_COMMIT_CRASHED,
    NOTICE_LAUNCH_CRASHED, NOTICE_PREPARE_FAILED, NOTICE_INTERRUPTED,
)

# 新規には出さず、旧記録の表示のためだけに定義を残す語。
RETIRED_NOTICES = (NOTICE_NOT_IMPROVED,)

ALLOWED_PAIRS = frozenset((n.result_code, n.reason_code) for n in _ALL_NOTICES)

# 専用の見出しを持つ対 (通知本文の見出しの表に専用の行があるもの)。
# これ以外の許可対は汎用の見出しに reason を添えて出す。
PAIRS_WITH_DEDICATED_HEADING = frozenset((n.result_code, n.reason_code) for n in (
    NOTICE_SUBMITTED,
    NOTICE_OBSERVATION, NOTICE_OBSERVATION_NOT_SUBMITTED,
    NOTICE_DEMOTED_RECOVERED, NOTICE_RISK_GATE_UNSUPPORTED,
    NOTICE_DUPLICATE_LOGIC, NOTICE_DUPLICATE_METRICS, NOTICE_FAMILY_REDIRECT,
    NOTICE_UNPROFITABLE, NOTICE_NOT_IMPROVED, NOTICE_SAME_NAME_CONTRACT_CHANGED,
    NOTICE_HISTORY_NOT_READY,
    NOTICE_REPORT_PUBLISHED, NOTICE_DUPLICATE_SKIPPED,
))

_PLUGIN_GATE_NOTICES = {
    "snapshot_rejected": NOTICE_SNAPSHOT_REJECTED,
    "source_rejected": NOTICE_SOURCE_REJECTED,
    "loader_rejected": NOTICE_LOADER_REJECTED,
    "syntax_error": NOTICE_SYNTAX_ERROR,
    "noop_copy": NOTICE_NOOP_COPY,
    "self_test_missing": NOTICE_SELF_TEST_MISSING,
    "pytest_failed": NOTICE_PYTEST_FAILED,
    "self_test_too_thin": NOTICE_SELF_TEST_TOO_THIN,
    "self_test_mutated": NOTICE_SELF_TEST_MUTATED,
    "sandbox_unavailable": NOTICE_GATE_SANDBOX_UNAVAILABLE,
    "max_bars_limit": NOTICE_MAX_BARS_LIMIT,
    "kind_unsupported": NOTICE_KIND_UNSUPPORTED,
    "pair_not_tradable": NOTICE_PAIR_NOT_TRADABLE,
    "outputs_required": NOTICE_OUTPUTS_REQUIRED,
    "symbol_in_name": NOTICE_SYMBOL_IN_NAME,
    "param_price_unit": NOTICE_PARAM_PRICE_UNIT,
    "fixture_run_failed": NOTICE_FIXTURE_RUN_FAILED,
    "output_not_finite": NOTICE_OUTPUT_NOT_FINITE,
    "output_constant": NOTICE_OUTPUT_CONSTANT,
    "indicator_duplicate": NOTICE_INDICATOR_DUPLICATE,
    "indicator_monotone_duplicate": NOTICE_INDICATOR_MONOTONE_DUPLICATE,
}
PLUGIN_GATE_CODES = frozenset(_PLUGIN_GATE_NOTICES)

# agent 面の last_result (`observation:gate_failed:<固定語>`) に通す語。
INDICATOR_LAST_RESULT_CODES = (
    INDICATOR_GATE_REJECT_CODES | INDICATOR_GATE_MODE_CODES)
# 出力の完全一致と、比較・類似の検査で見つかった事実は拒否でなく警告にする。
# bless (人間回廊) は政策検査も警告にするので、承認 payload の gate_warnings が取る
# 語はこの全体になる (`duplicate_at_approve` は承認時の再判定が足す語)。
# 比較の検査 (`duplicate_logic` / `duplicate_metrics` / `family_match` /
# `comparison_unavailable`) は strategy・indicator の両方の payload が使う。
QUALITY_WARNING_CODES = (
    "duplicate_logic", "duplicate_metrics", "family_match",
    "comparison_unavailable")
INDICATOR_PAYLOAD_WARNING_CODES = (
    INDICATOR_GATE_WARNING_CODES | INDICATOR_GATE_MODE_CODES
    | frozenset({"symbol_in_name", "param_price_unit", "duplicate_at_approve",
                 "indicator_duplicate", *QUALITY_WARNING_CODES}))
# 次の mission で agent に返す警告の語 (固定順)。それ以外の語は返さない。
AGENT_WARNING_CODES = ("indicator_duplicate", *QUALITY_WARNING_CODES)

# 承認詳細に出す警告文。語 -> 1 行の固定文で、表示の 4 面 (CLI / 対話シェル / ops
# client / web) が同じ表を読む。web は daemon が組んだ `gate_lines` を表示するだけで、
# 表の写しは持たない。数値 (相関値・出力値) は文に入れない。
INDICATOR_WARNING_TEXT = {
    "scale_dependent":
        "警告: 価格または出来高のスケールに依存する出力 (別銘柄で挙動が変わる可能性)",
    "indicator_similar": "警告: 配備済みの指標と類似した出力があります",
    "indicator_monotone_duplicate":
        "警告: 配備済みの指標の単調変換にあたる出力があります (同じ情報の言い換えの可能性)",
    "indicator_output_overlap": "警告: 配備済みの指標と一部の出力が重複しています",
    "sparse_output": "警告: 有限値が少ない出力があります (契約 run で 30 本未満)",
    "output_constant_suspect":
        "警告: 定数に見える出力があります (契約 run と解析 run の片方で値が変わりません)",
    "legacy_symbol_name":
        "警告: 銘柄名を含む配備済み指標の同名更新です (名前は遡って改めていません)",
    "indicator_redefined": "警告: 同名の配備済み指標から出力の意味が変わっています",
    "duplicate_unavailable":
        "警告: 配備済みの一部と比較できませんでした (その指標は比較から外れています)",
    "duplicate_at_approve": "警告: 提出後に配備された指標と同じ式になっています",
    "indicator_duplicate": "警告: 配備済みまたは承認待ちの指標と出力が完全に一致します",
    "duplicate_logic": "警告: 既存の plugin と論理が一致します (数値の違いだけの可能性)",
    "duplicate_metrics": "警告: 過去の候補と評価成績が一致します",
    "family_match": "警告: 配備済みの別名の plugin と同じ仮説族です",
    "comparison_unavailable": "警告: 既存との比較の一部ができませんでした",
    "symbol_in_name": "警告: 名前または設定に銘柄名を含みます (人の提出なので警告で通りました)",
    "param_price_unit": "警告: params に価格の単位を持つ項目があります (人の提出なので警告で通りました)",
}
# similar_to の kind -> 相手との関係の言い方。行は
# 「警告: 配備済み `<name>` <関係>」(承認待ちの候補が相手なら「警告: 承認待ち #<id> <関係>」)。
INDICATOR_RELATION_TEXT = {
    "duplicate": "と同等",
    "monotone": "の単調変換",
    "overlap": "と一部重複",
    "similar": "と類似",
}
INDICATOR_DEPLOYED_PARTNER_TEXT = "警告: 配備済み `{name}` {relation}"
INDICATOR_PENDING_PARTNER_TEXT = "警告: 承認待ち #{id} {relation}"
INDICATOR_COLUMN_TEXT = " (列: {columns})"
# 承認の直前の再判定で待ちへ戻したときの組 (payload の rejudge_findings)。
REJUDGE_PARTNER_TEXT = "警告: 承認直前の再判定: `{name}` {relation}"
REJUDGE_UNJUDGED_RELATION = "とは比較できませんでした"
REJUDGE_CANDIDATE_TEXT = "警告: 承認直前の再判定: 候補の出力を使えず、重複を判定できませんでした"
# 承認依頼 payload の gate_warnings / similar_to / scale_columns / quality_matches
# の上限。警告の語は固定語彙なので、重複を除いた語彙の全件が入る数にする。
INDICATOR_MAX_WARNINGS = len(INDICATOR_PAYLOAD_WARNING_CODES)
INDICATOR_MAX_SIMILAR = 3
INDICATOR_MAX_SCALE_COLUMNS = 8
QUALITY_MAX_MATCHES = 16
# 照合行 (quality_matches) の kind -> 相手との関係の言い方。
QUALITY_MATCH_TEXT = {
    "logic": "と論理が一致",
    "family": "と同じ仮説族",
    "metrics": "と評価成績が一致",
}
QUALITY_MATCH_SOURCE_TEXT = {
    "deployed": "配備済み",
    "example": "同梱 example",
    "archive": "過去の候補",
}
QUALITY_MATCH_LINE_TEXT = "照合: {source} {target} {relation}"
QUALITY_MATCH_MORE_TEXT = "照合: ほか {count} 件"

_QUALITY_NOTICES = {
    "duplicate_logic": NOTICE_DUPLICATE_LOGIC,
    "duplicate_metrics": NOTICE_DUPLICATE_METRICS,
    "family_redirect": NOTICE_FAMILY_REDIRECT,
    "comparison_base_unavailable": NOTICE_COMPARISON_BASE_UNAVAILABLE,
    "candidate_identity_unavailable": NOTICE_UNVERIFIED,
    "history_repaired": NOTICE_HISTORY_NOT_READY,
}
QUALITY_CODES = frozenset(_QUALITY_NOTICES)

_UNEVALUABLE_NOTICES = {
    "insufficient_trades": NOTICE_INSUFFICIENT_TRADES,
    "history_source_unconfigured": NOTICE_HISTORY_SOURCE_UNCONFIGURED,
    "reference_history_missing": NOTICE_BACKTEST_DATA_UNAVAILABLE,
    "history_stale": NOTICE_HISTORY_NOT_READY,
    "history_gap": NOTICE_HISTORY_NOT_READY,
    "history_check_unavailable": NOTICE_HISTORY_NOT_READY,
}


def _closed_lookup(table: dict[str, NoticeCode], code: object,
                   what: str) -> NoticeCode:
    if not isinstance(code, str) or code not in table:
        raise UnknownNoticeCode(f"unknown {what} code")
    return table[code]


def notice_for_plugin_gate(code: str) -> NoticeCode:
    return _closed_lookup(_PLUGIN_GATE_NOTICES, code, "plugin gate")


def notice_for_quality(code: str) -> NoticeCode:
    return _closed_lookup(_QUALITY_NOTICES, code, "quality")


def notice_for_unevaluable_kind(kind: str) -> NoticeCode:
    return _closed_lookup(_UNEVALUABLE_NOTICES, kind, "unevaluable kind")


def validate_pair(result_code: object, reason_code: object) -> None:
    """(result_code, reason_code) が許可対であることを確かめる。"""
    if not isinstance(result_code, str) or result_code not in RESULT_CODES:
        raise ValueError("result_code is not an allowed value")
    if reason_code is not None and not isinstance(reason_code, str):
        raise ValueError("reason_code must be a string or null")
    if (result_code, reason_code) not in ALLOWED_PAIRS:
        raise ValueError("(result_code, reason_code) is not an allowed pair")


def validate_tool_calls(tool_calls: object) -> None:
    if tool_calls is None:
        return
    if (isinstance(tool_calls, bool) or not isinstance(tool_calls, int)
            or not 0 <= tool_calls <= TOOL_CALLS_MAX):
        raise ValueError(
            f"tool_calls must be an integer in 0..{TOOL_CALLS_MAX} or null")


def validate_notice_fields(result_code: object, reason_code: object,
                           tool_calls: object) -> None:
    validate_pair(result_code, reason_code)
    validate_tool_calls(tool_calls)


def validate_state(state: object) -> None:
    if not isinstance(state, str) or state not in STATES:
        raise ValueError("state is not an allowed value")


def validate_trigger(trigger: object) -> None:
    if not isinstance(trigger, str) or trigger not in TRIGGERS:
        raise ValueError("trigger is not an allowed value")


def truncate_observation_text(text: str) -> str:
    """保存する観察文をコードポイント単位で上限へ切り詰める (拒否はしない)。"""
    return text[:OBSERVATION_TEXT_MAX]
