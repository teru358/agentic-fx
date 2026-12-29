"""改善 Mission への注入コンテキスト生成 (設計書 §3.2)。

親が決定論的に集計してプロンプトへ焼く。各節の出所は設計書 §3.2 の表
どおり: 成績レポート = trade_intents/orders、改善履歴 =
improvement_runs/improvement_backlog/backtest_runs、現行構成インベントリ
= registry/approved_plugins/news_sources/settings、バックログ =
improvement_backlog、ユーザー方針 = Policy.tail、参照 = RunContext
(サンプル plugin コピー・plugin 契約要約・パス・正規形・担当 backlog id)。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict, get_args

from agentic_fx.backtest.timeframes import PLUGIN_TIMEFRAMES
from agentic_fx.improve_notice_codes import (
    AGENT_WARNING_CODES, INDICATOR_LAST_RESULT_CODES)
from agentic_fx.plugin.logic_identity import (
    DEFAULT_FAMILY_TIMEFRAME, FamilyKeyTooLong, ParsedFamilyKey, checked_family_key,
    dependency_of, is_plain_name, is_plain_pair, parse_family_key,
    reference_family_key)
from agentic_fx._safe_error import safe_text
from agentic_fx.policy import Policy, directives_path
from agentic_fx.store import news_sources
from agentic_fx.store.candidate_archives import family_attempt_projection
from agentic_fx.tools.plugin_loader import approved_plugins

if TYPE_CHECKING:
    import sqlite3
    from agentic_fx.config import Settings

_PLUGIN_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"

# agent 面に出す非提出・降格の分類は固定の 3 語に限る。収益性・取引数・
# 比較不能の区別、他候補の hash / pair / 成績は渡さない。
NOT_SUBMITTED_LAST_RESULT = "observation:not_submitted"
DUPLICATE_LAST_RESULT = "observation:duplicate"
_FAMILY_REDIRECT_PREFIX = "observation:family_redirect:"
# `origin` 列に `not_submitted` を出す `origin_outcome` の値 (`unprofitable` は
# 移行前に書かれた旧値で、同じ語に畳む)。
NOT_SUBMITTED_ORIGINS = frozenset({"not_submitted", "unprofitable"})

# 移行前に書かれた `last_result` のうち、区別を漏らすもの (前方一致)。
_LEGACY_NOT_SUBMITTED_EXACT = frozenset({
    "unprofitable", "observation:unprofitable", "history_source_unconfigured"})
_LEGACY_NOT_SUBMITTED_PREFIX = (
    "insufficient_trades:", "observation:insufficient_trades:",
    "gate_failed:backtest_data_unavailable")
_LEGACY_DUPLICATE = ("duplicate_metrics_of:", "observation:duplicate_metrics_of:")


_APPROVAL_PENDING_PATTERN = re.compile(
    r"approval_pending:[0-9]{1,12};warn=([a-z_:0-9,]{1,1024})")
_FAMILY_MATCH = "family_match"


def approval_pending_last_result(approval_id: int,
                                 warnings: "tuple[str, ...] | list[str]" = (),
                                 family_name: str | None = None) -> str:
    """承認待ちの `last_result`。agent に返す警告の語 (固定語彙) だけを
    `;warn=<要素>,<要素>` で後ろに足す。要素は固定語か `family_match:<配備名>`
    で、順序は固定。"""
    elements: list[str] = []
    for code in AGENT_WARNING_CODES:
        if code not in warnings:
            continue
        if (code == _FAMILY_MATCH and family_name is not None
                and re.fullmatch(_PLUGIN_NAME_PATTERN, family_name)):
            elements.append(f"{code}:{family_name}")
        else:
            elements.append(code)
    base = f"approval_pending:{approval_id}"
    return f"{base};warn={','.join(elements)}" if elements else base


def _project_approval_pending(value: str, deployed_names) -> str | None:
    """`approval_pending:<id>;warn=…` の厳密な文法だけを読み、許可集合にある
    要素を重複なし・固定順で返す。文法に合わない値は `None` (呼び出し元が
    従来どおり畳む)。"""
    match = _APPROVAL_PENDING_PATTERN.fullmatch(value)
    if match is None:
        return None
    kept: dict[str, str] = {}
    for element in match.group(1).split(","):
        code, sep, name = element.partition(":")
        if code not in AGENT_WARNING_CODES or code in kept:
            continue
        if code == _FAMILY_MATCH and sep:
            # 名前が形式に合わない・配備名に無いときは、名前だけ落として語を残す
            valid = (re.fullmatch(_PLUGIN_NAME_PATTERN, name)
                     and name in deployed_names)
            kept[code] = element if valid else code
        elif not sep:
            kept[code] = element
    ordered = [kept[code] for code in AGENT_WARNING_CODES if code in kept]
    if not ordered:
        return "approval_pending"
    return f"approval_pending (警告: {', '.join(ordered)})"


def family_redirect_last_result(deployed_name: str) -> str:
    """配備済みの同族へ誘導する降格の固定文言 (名前だけ。優劣は含まない)。"""
    return f"observation:{family_redirect_reason(deployed_name)}"


def family_redirect_reason(deployed_name: str) -> str:
    """配備済みの同族へ誘導する、品質検査専用の reason。"""
    return f"family_redirect:{deployed_name}"


_FIXED_LAST_RESULTS = frozenset({
    NOT_SUBMITTED_LAST_RESULT, DUPLICATE_LAST_RESULT, "rejected_by_human",
    "expired", "invalidated", "commit_failed", "interrupted", "reported",
    "human_rejected", "human_noted", "human_reopened"})
# 動的な suffix (承認番号・候補名・hash) を持つ値は、suffix を落として
# この固定の語頭へ畳む。完全一致以外は通さない。
_FOLDED_LAST_RESULT_PREFIXES = (
    ("observation:family_redirect:", "observation:family_redirect"),
    ("gate_failed:noop_copy_of:", "gate_failed:noop_copy"),
    ("approval_pending:", "approval_pending"),
)
_FIXED_LAST_RESULTS = _FIXED_LAST_RESULTS | {
    "unsupported_in_plan10:risk_gate"}
# 自由文が続きうる語頭。語頭だけを残し、後ろは渡さない。
_LAST_RESULT_TAGS = frozenset({
    "gate_failed", "report_failed", "mission_failed", "report", "approved",
    "observation", "unsupported_in_plan10", "approval_pending"})
UNCLASSIFIED_LAST_RESULT = "unclassified"
# 失敗 mission の system note が持つ診断行。呼び出し回数だけを残し、
# 理由・最良候補の成績・archive 位置は渡さない。
_MISSION_DIAGNOSTIC = re.compile(
    r"mission #[0-9]+ status=[a-z_]+ reason=\S* "
    r"run_backtest=([0-9]{1,6}) analyze_corr=([0-9]{1,6})(?: |$)")


_GATE_FAILED_REASON_PREFIX = "observation:gate_failed:"
# 向きの不合格は in-sample だけで決まるので、理由と向きを agent に返す。
DIRECTION_LAST_RESULT_CODES = frozenset({
    "directions_required", "limit_not_scorable",
    "direction_undeclared:long", "direction_undeclared:short",
    "direction_missing:long", "direction_missing:short"})


def project_last_result(value: str | None, *,
                        deployed_names: frozenset[str] | set[str] = frozenset()
                        ) -> str | None:
    """agent 面に出す `last_result` を固定語彙だけに絞る (fail-closed)。

    移行前の値は区別を畳み、固定表現に一致しない値は語頭だけ、語頭も
    不明なら `unclassified` を返す。数値・自由文・成績は一切通さない。"""
    if value is None:
        return None
    if (value in _LEGACY_NOT_SUBMITTED_EXACT
            or value.startswith(_LEGACY_NOT_SUBMITTED_PREFIX)):
        return NOT_SUBMITTED_LAST_RESULT
    if value.startswith(_LEGACY_DUPLICATE):
        return DUPLICATE_LAST_RESULT
    if value.startswith(_FAMILY_REDIRECT_PREFIX):
        deployed_name = value[len(_FAMILY_REDIRECT_PREFIX):]
        if (re.fullmatch(_PLUGIN_NAME_PATTERN, deployed_name)
                and deployed_name in deployed_names):
            return value
        return "observation:family_redirect"
    if value.startswith(_GATE_FAILED_REASON_PREFIX):
        code = value[len(_GATE_FAILED_REASON_PREFIX):]
        if (code in INDICATOR_LAST_RESULT_CODES
                or code in DIRECTION_LAST_RESULT_CODES):
            return value
        return "observation:gate_failed"
    projected = _project_approval_pending(value, deployed_names)
    if projected is not None:
        return projected
    diag = _MISSION_DIAGNOSTIC.match(value)
    if diag is not None:
        return (f"mission_diagnostic run_backtest={diag.group(1)} "
                f"analyze_corr={diag.group(2)}")
    base = value.split(" ", 1)[0]
    if base in _FIXED_LAST_RESULTS:
        return base
    for prefix, folded in _FOLDED_LAST_RESULT_PREFIXES:
        if base.startswith(prefix):
            return folded
    tag = base.split(":", 1)[0]
    return tag if tag in _LAST_RESULT_TAGS else UNCLASSIFIED_LAST_RESULT


# 課題の表は優先の節を含めてこの件数まで。
BACKLOG_TABLE_MAX = 60
PRIORITY_SHOWN_MAX = 20
HANDOVER_MAX_CHARS = 300

# 履歴が足りず評価できなかった終端。利用者の課題はこれと失敗の後も優先に残すが、
# 原因が候補か afx かは終端の語では決まらないので、試した回数で区切る。
_UNEVALUATED_REASON_CODES = frozenset({
    "history_not_ready", "backtest_data_unavailable"})
_PRIORITY_ATTEMPTS_LIMIT = 3
# 人の開き直しだけが書く値。afx が `open` に戻すときは空にする。
_HUMAN_REOPENED_RESULTS = frozenset({"reopened", "human_reopened"})
# 改善履歴に出す終端の理由。成績と関係しない語だけ。
_HISTORY_REASON_CODES = frozenset({
    "runner_failed", "source_rejected", "loader_rejected", "output_not_finite"})

# 申し送りの成績値を伏せる。回をまたいで同じ区間の成績を追い込む探し方を防ぐ
# ための整形で、取りこぼしはあり得る (遮断の保証ではない)。
_METRIC_WORD = (
    r"(?:(?<![A-Za-z])(?:pf|profit[ _-]?factor|avg[ _-]?r|win[ _-]?rate|"
    r"(?:n_|num_)?trades?(?:[ _]count)?|expectancy|sharpe|(?:max[ _-]?)?dd|"
    r"drawdown|pnl)(?![A-Za-z])|プロフィットファクター|平均 ?R|勝率|期待値|"
    r"取引(?:回数|件数|数)?|損益)")
_METRIC_LINK = (
    r"(?:\([^()0-9]{0,30}\)|（[^（）0-9]{0,30}）|"
    r"[\s=:：<>≤≥≒≈~〜(（\[「*`]|は|が|も|の|を|で|約|およそ){0,8}")
_NUMBER = (
    r"[-+−]?\d+(?:[.,]\d+)*(?: ?[%％]|R(?![A-Za-z]))?"
    r"(?![0-9A-Za-z_]|分|時|日|足)")
_METRIC_AFTER_RE = re.compile(
    rf"({_METRIC_WORD}{_METRIC_LINK})"
    rf"({_NUMBER}(?:\s*(?:/|、|,|→|->|~|〜)\s*{_NUMBER})*)", re.IGNORECASE)
# 符号の無い数は数字列の途中から始めない。始めると、一致しない長い数字列を
# 位置ごとに読み直して、長さの 2 乗の時間がかかる。
_NUMBER_START = r"(?:(?=[-+−])|(?<!\d)(?<!\d[.,]))"
_METRIC_BEFORE_RE = re.compile(
    rf"{_NUMBER_START}{_NUMBER}(?=\s?(?:件|回|本)?\s?(?:の\s?)?"
    r"(?:取引|trades?(?![A-Za-z])|勝|敗))", re.IGNORECASE)


def project_handover(text: object) -> str:
    """前回の申し送り (agent が書いた観察文) を prompt に出す形にする。
    秘密を伏せてから成績値を伏せ、最後に切る (先に切ると鍵の一部が残る)。"""
    if not isinstance(text, str):
        return ""
    shown = " ".join(safe_text(text).split())
    shown = _METRIC_AFTER_RE.sub(r"\1***", shown)
    shown = _METRIC_BEFORE_RE.sub("***", shown)
    return shown[:HANDOVER_MAX_CHARS]


def _last_run_notice(conn: "sqlite3.Connection", backlog_id: int):
    """その課題を最後に扱った終端済みの回の通知。回が無ければ None、回に通知が
    無ければ各列が NULL。前の回へは遡らない。"""
    return conn.execute(
        "SELECT n.result_code, n.reason_code, n.observation_text "
        "FROM improvement_runs r LEFT JOIN improve_run_notices n "
        "ON n.mission_id = r.mission_id "
        "WHERE r.backlog_id = ? AND r.finished_at IS NOT NULL "
        "ORDER BY r.finished_at DESC, r.id DESC LIMIT 1",
        (backlog_id,)).fetchone()


def _awaits_result(conn: "sqlite3.Connection", row: dict) -> bool:
    is_open = row["status"] == "open"
    if is_open and row["last_result"] in _HUMAN_REOPENED_RESULTS:
        return True
    notice = _last_run_notice(conn, row["id"])
    unevaluated = notice is not None and (
        notice["result_code"] == "failed" or (
            notice["result_code"] == "gate_failed"
            and notice["reason_code"] in _UNEVALUATED_REASON_CODES))
    if row["attempts"] >= _PRIORITY_ATTEMPTS_LIMIT:
        return is_open and not unevaluated
    return is_open or unevaluated


def priority_user_ids(conn: "sqlite3.Connection",
                      allowed_backlog_ids: "frozenset[int] | None"
                      ) -> frozenset[int]:
    """先に扱う利用者の課題。定期は担当の中だけ、手動 (None) は全体。"""
    from agentic_fx.store import backlog as backlog_mod
    return frozenset(
        row["id"] for row in backlog_mod.list_open(conn)
        if row["source"] == "user"
        and (allowed_backlog_ids is None or row["id"] in allowed_backlog_ids)
        and _awaits_result(conn, row))


def _performance_report(conn: "sqlite3.Connection", now: datetime) -> dict:
    # 集計は直近 90 日の窓だけ。
    since_90 = (now - timedelta(days=90)).isoformat()
    # 専用の signal 採否 mission の intent は裁量判断ではないので hold 率の母集団に
    # 入れない。mission を持たない intent は裁量側に数える。指標回避帯の却下
    # (econ_window) も却下内訳と同じく母数に入れない。
    rows_90 = conn.execute(
        "SELECT i.payload_json, i.action, i.gate_result, i.reject_category, "
        "i.created_at FROM trade_intents i LEFT JOIN missions m "
        "ON m.id = i.mission_id WHERE i.created_at >= ? "
        "AND (m.trigger IS NULL OR (m.trigger != 'signal' "
        "AND m.trigger NOT LIKE 'signal:%')) "
        "AND NOT (COALESCE(i.gate_result, '') = 'rejected' "
        "AND COALESCE(i.reject_category, '') = 'econ_window')",
        (since_90,)).fetchall()
    closed_orders = conn.execute(
        "SELECT pair, realized_pnl, created_at FROM orders "
        "WHERE status='closed' AND created_at >= ?", (since_90,)).fetchall()
    wins = sum(1 for o in closed_orders if (o["realized_pnl"] or 0) > 0)
    total = len(closed_orders)
    gross_profit = sum(o["realized_pnl"] for o in closed_orders
                       if (o["realized_pnl"] or 0) > 0)
    gross_loss = abs(sum(o["realized_pnl"] for o in closed_orders
                         if (o["realized_pnl"] or 0) < 0))
    by_pair: dict[str, dict] = {}
    for o in closed_orders:
        d = by_pair.setdefault(o["pair"], {"count": 0, "pnl": 0.0})
        d["count"] += 1
        d["pnl"] += o["realized_pnl"] or 0
    by_hour: dict[int, int] = {}
    for o in closed_orders:
        hour = datetime.fromisoformat(o["created_at"]).hour
        by_hour[hour] = by_hour.get(hour, 0) + 1
    reject_breakdown: dict[str, int] = {}
    hold_count = 0
    for r in rows_90:
        if r["action"] == "hold":
            hold_count += 1
        if (r["gate_result"] == "rejected" and r["reject_category"]
                and r["reject_category"] != "econ_window"):
            reject_breakdown[r["reject_category"]] = (
                reject_breakdown.get(r["reject_category"], 0) + 1)
    return {
        "window_days": 90,
        "win_rate": (wins / total) if total else None,
        "profit_factor": (gross_profit / gross_loss) if gross_loss else None,
        "by_pair": by_pair,
        "by_hour": by_hour,
        "reject_breakdown": reject_breakdown,
        "hold_rate": (hold_count / len(rows_90)) if rows_90 else None,
    }


def _improvement_history(conn: "sqlite3.Connection", *,
                         deployed_names: frozenset[str] = frozenset()) -> dict:
    rows = conn.execute(
        "SELECT ir.id, ir.backlog_id, ir.result, ir.started_at, ir.finished_at, "
        "ib.idea, ib.attempts, ib.last_result, n.result_code, n.reason_code "
        "FROM improvement_runs ir LEFT JOIN improvement_backlog ib "
        "ON ib.id = ir.backlog_id LEFT JOIN improve_run_notices n "
        "ON n.mission_id = ir.mission_id ORDER BY ir.id DESC LIMIT 50").fetchall()
    runs = [dict(r) for r in rows]
    for r in runs:
        code, reason = r.pop("result_code"), r.pop("reason_code")
        if r["result"] is None and code is not None:
            r["result"] = (f"{code}:{reason}"
                           if reason in _HISTORY_REASON_CODES else code)
        r["last_result"] = project_last_result(
            r["last_result"], deployed_names=deployed_names)
    return {"recent_runs": runs}


PublicOutcome = Literal[
    "not_submitted", "duplicate", "pending", "approved",
    "rejected_by_human", "expired", "invalidated", "revoked",
    "unclassified"]
# 公開語彙の正本は `PublicOutcome` 1 つ。表示順は宣言順。
PUBLIC_OUTCOMES: tuple[str, ...] = get_args(PublicOutcome)
# 保存値 -> 公開値。表に無い値は `unclassified` (fail-closed)。3 内部状態
# (unprofitable / insufficient_trades / gate_failed) は同じ語に畳む。
_OUTCOME_PROJECTION: dict[str, PublicOutcome] = {
    "not_submitted": "not_submitted", "unprofitable": "not_submitted",
    "insufficient_trades": "not_submitted", "gate_failed": "not_submitted",
    "noop_copy": "not_submitted", "family_redirect": "not_submitted",
    "duplicate_logic": "duplicate", "duplicate_metrics": "duplicate",
    "pending": "pending", "approved": "approved",
    "rejected_by_human": "rejected_by_human", "expired": "expired",
    "invalidated": "invalidated", "revoked": "revoked"}
UNCLASSIFIED_OUTCOME: PublicOutcome = "unclassified"

UNKNOWN_FAMILY_LABEL = "族不明"
UNDEPLOYED_DEPENDENCY_LABEL = "未配備指標"
_UNKNOWN_PAIR = "不明"
FAMILY_SECTION_MAX_ENTRIES = 50
FAMILY_SECTION_MAX_BYTES = 16 * 1024
_FAMILY_SECTION_HEADING = "## 仮説族の試行状況"
_FAMILY_PLACEHOLDER = "{family_attempts}"


_TEMPLATE_PATH = (Path(__file__).resolve().parent / "prompts"
                  / "improve_mission.md")


@lru_cache(maxsize=1)
def mission_template() -> str:
    """改善 mission の prompt template。process 内で 1 回だけ読み、族別節の
    固定 byte 数の計算と prompt の描画が同じ文字列を使う。"""
    return _TEMPLATE_PATH.read_text()


_mission_template = mission_template


def family_section_fixed_bytes_of(template: str) -> int:
    """template の族別節のうち、動的な表を除く固定部分 (見出し・基準文面・
    改行) の byte 数。節の開始見出し、`{family_attempts}`、次の節見出しの
    すべてが揃わなければ ValueError。"""
    start = template.find(_FAMILY_SECTION_HEADING)
    if start == -1:
        raise ValueError("族別節の見出しが template に無い")
    end = template.find("\n## ", start + 1)
    if end == -1:
        raise ValueError("族別節の次の見出しが template に無い")
    body = template[start:end]
    if _FAMILY_PLACEHOLDER not in body:
        raise ValueError("族別節に差し込み位置が無い")
    return len(body.replace(_FAMILY_PLACEHOLDER, "").encode("utf-8"))


def family_section_fixed_bytes() -> int:
    return family_section_fixed_bytes_of(_mission_template())


class FamilyAttemptSummary(TypedDict):
    family_key: str
    attempts: int
    outcomes: dict[str, int]
    last_attempt_month: str | None
    deployed: Literal["yes", "no"]
    deployed_names: list[str]
    relations: list[str]


class UnkeyedDeployedSummary(TypedDict):
    name: str
    kind: str
    timeframe: str | None
    pairs: list[str]
    indicators: list[str]


class FamilyAttemptSection(TypedDict):
    rows: list[FamilyAttemptSummary]
    unkeyed_deployed: list[UnkeyedDeployedSummary]
    entries_omitted: int
    invalid_name_count: int


def project_outcome(raw: object) -> PublicOutcome:
    """台帳の `outcome_class` を公開語彙の 1 語に投影する。"""
    if not isinstance(raw, str):
        return UNCLASSIFIED_OUTCOME
    return _OUTCOME_PROJECTION.get(raw, UNCLASSIFIED_OUTCOME)


def _attempt_month(raw: object) -> str | None:
    """ISO datetime の年月 (UTC) だけを返す。解釈できない値は None。"""
    if not isinstance(raw, str):
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    return f"{moment.year:04d}-{moment.month:02d}"


def project_family_label(parsed: ParsedFamilyKey,
                         deployed_indicators: "frozenset[str] | set[str]"
                         ) -> str:
    """既知族の表示 key。配備されていない indicator の名前は固定語へ置き換える。"""
    if parsed.kind == "indicator":
        name = parsed.names[0]
        if name in deployed_indicators:
            return f"indicator:{name}@{parsed.timeframe}"
        return f"indicator (未配備) @{parsed.timeframe}"
    known = [n for n in parsed.names if n in deployed_indicators]
    if len(known) != len(parsed.names):
        known.append(UNDEPLOYED_DEPENDENCY_LABEL)
    head = "strategy-v2" if parsed.version == "v2" else "strategy"
    return (f"{head}:{','.join(known)}@{parsed.timeframe}"
            f"@{','.join(parsed.pairs)}")


def _deployed_view(families: list[dict], allowed_pairs: "set[str]"
                   ) -> tuple[dict[str, list[str]], list[UnkeyedDeployedSummary],
                              int, frozenset[str]]:
    """配備済み plugin を (表示 key -> 配備名, key なしの残余, 除外数,
    配備済み indicator 名) に分ける。"""
    deployed_indicators = frozenset(
        f["name"] for f in families
        if f["kind"] == "indicator" and is_plain_name(f["name"]))
    keyed: dict[str, list[str]] = {}
    unkeyed: list[UnkeyedDeployedSummary] = []
    skipped = 0
    for family in families:
        name = family["name"]
        if not is_plain_name(name):
            skipped += 1
            continue
        if family.get("dependencies"):
            strategy_tf = family["timeframe"] or DEFAULT_FAMILY_TIMEFRAME
            try:
                key = reference_family_key(strategy_tf, family["pairs"], [
                    dependency_of(d["alias"], d["plugin"], d["symbol"], d["timeframe"],
                                  strategy_tf) for d in family["dependencies"]])
            except FamilyKeyTooLong:
                key = None  # listed among the strategies without a family key
        else:
            key = checked_family_key(
                family["kind"], name, family["timeframe"], family["pairs"],
                family["indicators"], allowed_pairs=allowed_pairs)
        parsed = (parse_family_key(key, allowed_pairs=allowed_pairs)
                  if key is not None else None)
        if parsed is not None:
            label = project_family_label(parsed, deployed_indicators)
            keyed.setdefault(label, []).append(name)
            continue
        timeframe = family["timeframe"]
        unkeyed.append({
            "name": name, "kind": family["kind"],
            "timeframe": (timeframe if timeframe in PLUGIN_TIMEFRAMES
                          else None),
            "pairs": [p if is_plain_pair(p, allowed_pairs) else _UNKNOWN_PAIR
                      for p in family["pairs"]],
            "indicators": sorted(n for n in family["indicators"]
                                 if is_plain_name(n))})
    unkeyed.sort(key=lambda u: (u["kind"], u["name"]))
    return ({label: sorted(set(names)) for label, names in keyed.items()},
            unkeyed, skipped, deployed_indicators)


_RELATION_LABELS = {"duplicate": "同等", "monotone": "単調変換",
                    "overlap": "一部重複", "similar": "類似"}
_RELATION_ORDER = tuple(_RELATION_LABELS)
FAMILY_RELATION_MAX = 3


def project_relations(raw: object, deployed_indicators: "frozenset[str] | set[str]"
                      ) -> list[tuple[str, str]]:
    """台帳の relation 列 (JSON) から (kind, 配備済みの名前) だけを取り出す。
    形の違うもの・語彙外の kind・配備されていない名前は黙って落とす。"""
    if not isinstance(raw, str):
        return []
    try:
        rows = json.loads(raw)
    except ValueError:
        return []
    found: list[tuple[str, str]] = []
    if not isinstance(rows, list):
        return found
    for row in rows:
        if (isinstance(row, dict) and isinstance(row.get("kind"), str)
                and row["kind"] in _RELATION_LABELS
                and isinstance(row.get("name"), str)
                and re.fullmatch(_PLUGIN_NAME_PATTERN, row["name"])
                and row["name"] in deployed_indicators):
            found.append((row["kind"], row["name"]))
    return found


def _relation_labels(counts: dict[tuple[str, str], int]) -> list[str]:
    """kind の強い順 (同じ kind は件数の多い順、名前順) に最大 3 本。"""
    ordered = sorted(counts, key=lambda kn: (_RELATION_ORDER.index(kn[0]),
                                             -counts[kn], kn[1]))
    return [f"{_RELATION_LABELS[k]} {n}" for k, n in ordered[:FAMILY_RELATION_MAX]]


def _deployed_cell(row: FamilyAttemptSummary) -> str:
    if row["deployed"] != "yes":
        return "no"
    names = row["deployed_names"]
    shown = names[:5]
    if len(names) > 5:
        shown = shown + [f"他 {len(names) - 5}"]
    return f"yes ({', '.join(shown)})"


def _family_row_line(row: FamilyAttemptSummary,
                     with_relations: bool = False) -> str:
    outcomes = ", ".join(f"{label}={count}"
                         for label, count in row["outcomes"].items()) or "-"
    line = (f"| {row['family_key']} | {row['attempts']} | {outcomes} | "
            f"{row['last_attempt_month'] or '-'} | {_deployed_cell(row)} |")
    if with_relations:
        line += f" {', '.join(row['relations']) or '-'} |"
    return line


def _unkeyed_line(entry: UnkeyedDeployedSummary) -> str:
    line = (f"- {entry['name']} ({entry['kind']}): "
            f"timeframe={entry['timeframe'] or '-'}, "
            f"pairs={', '.join(entry['pairs']) or '-'}")
    if entry["kind"] == "strategy":
        line += f", indicators=[{', '.join(entry['indicators']) or '(なし)'}]"
    return line


def render_family_attempts(section: FamilyAttemptSection) -> str:
    """prompt に差し込む族別の試行状況 (表と key なしの残余一覧)。
    relation (配備済みとの重複・類似) が 1 件でもあれば列を足す。"""
    rows = section["rows"]
    with_relations = any(r["relations"] for r in rows)
    deployed_rows = [r for r in rows if r["deployed"] == "yes"]
    other_rows = [r for r in rows if r["deployed"] != "yes"]
    header = ("| family_key | attempts | outcomes | last_attempt_month | "
              "deployed |" + (" relation |" if with_relations else "")
              + "\n|---|---:|---|---|---|" + ("---|" if with_relations else ""))
    blocks: list[str] = []
    if deployed_rows:
        blocks.append(header + "\n" + "\n".join(
            _family_row_line(r, with_relations) for r in deployed_rows))
    if section["unkeyed_deployed"]:
        blocks.append(
            "family key なしの配備済み plugin:\n"
            + "\n".join(_unkeyed_line(u) for u in section["unkeyed_deployed"]))
    if other_rows:
        blocks.append(header + "\n" + "\n".join(
            _family_row_line(r, with_relations) for r in other_rows))
    if section["entries_omitted"]:
        blocks.append(f"他 {section['entries_omitted']} 件を省略")
    if section["invalid_name_count"]:
        blocks.append(f"規則外の配備名 {section['invalid_name_count']} 件")
    return "\n\n".join(blocks) if blocks else "(なし)"


def project_attempt(record: dict, *, allowed_pairs: "set[str]",
                    deployed_indicators: "frozenset[str] | set[str]"
                    ) -> tuple[str | None, PublicOutcome, str | None,
                               list[tuple[str, str]]]:
    """台帳の 1 行を、族別試行結果が数える 1 件に投影する。戻り値は
    (表示 key、公開の結末、試行の年月、配備済みとの relation)。族を読めない
    行の表示 key は None。族別試行結果と終端時の申し送りが同じ投影を通る。"""
    parsed = parse_family_key(record["family_key"],
                              allowed_pairs=allowed_pairs)
    outcome = project_outcome(record["outcome_class"])
    month = _attempt_month(record["created_at"])
    relations = project_relations(
        record.get("relation"), deployed_indicators)
    if parsed is None:
        return None, outcome, month, relations
    return (project_family_label(parsed, deployed_indicators), outcome, month,
            relations)


class FamilyTally(TypedDict):
    family_key: str
    attempts: int
    outcomes: dict[str, int]


def family_tally(conn: "sqlite3.Connection", *, allowed_pairs: "set[str]",
                 families: list[dict], family_key: str) -> FamilyTally:
    """`family_key` の族が、いまの台帳と配備の集合で族別試行結果にどう見えるか
    (表示 key、試行行数、公開の結末の内訳)。台帳を 1 行ずつ
    `project_attempt` で投影して数えるので、同じ入力なら族別試行結果の
    同じ表示 key の行と同じ値になる (表示件数の打ち切りは掛けない)。"""
    deployed_indicators = _deployed_view(families, allowed_pairs)[3]
    parsed = parse_family_key(family_key, allowed_pairs=allowed_pairs)
    wanted = (project_family_label(parsed, deployed_indicators)
              if parsed is not None else None)
    outcomes: dict[str, int] = {}
    attempts = 0
    for record in family_attempt_projection(conn):
        label, outcome, _month, _relations = project_attempt(
            record, allowed_pairs=allowed_pairs,
            deployed_indicators=deployed_indicators)
        if label != wanted:
            continue
        attempts += 1
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    return {"family_key": wanted if wanted is not None else UNKNOWN_FAMILY_LABEL,
            "attempts": attempts,
            "outcomes": {o: outcomes[o] for o in PUBLIC_OUTCOMES
                         if outcomes.get(o)}}


def _family_attempts(conn: "sqlite3.Connection", settings: "Settings",
                     families: list[dict]) -> FamilyAttemptSection:
    allowed_pairs = set(settings.pairs)
    deployed_by_label, unkeyed, skipped, deployed_indicators = _deployed_view(
        families, allowed_pairs)

    groups: dict[str, dict] = {}
    unknown = {"attempts": 0, "outcomes": {}, "month": None, "relations": {}}

    def _count(group: dict, outcome: str, month: str | None,
               relations: list[tuple[str, str]] = ()) -> None:
        group["attempts"] += 1
        counts = group.setdefault("relations", {})
        for pair in relations:
            counts[pair] = counts.get(pair, 0) + 1
        group["outcomes"][outcome] = group["outcomes"].get(outcome, 0) + 1
        if month is not None and (group["month"] is None
                                  or month > group["month"]):
            group["month"] = month

    for record in family_attempt_projection(conn):
        label, outcome, month, relations = project_attempt(
            record, allowed_pairs=allowed_pairs,
            deployed_indicators=deployed_indicators)
        if label is None:
            _count(unknown, outcome, month, relations)
            continue
        _count(groups.setdefault(
            label, {"attempts": 0, "outcomes": {}, "month": None,
                    "relations": {}}),
            outcome, month, relations)

    def _summary(label: str, group: dict, names: list[str]
                 ) -> FamilyAttemptSummary:
        return {
            "family_key": label, "attempts": group["attempts"],
            "outcomes": {o: group["outcomes"][o] for o in PUBLIC_OUTCOMES
                         if group["outcomes"].get(o)},
            "last_attempt_month": group["month"],
            "deployed": "yes" if names else "no",
            "deployed_names": names,
            "relations": _relation_labels(group.get("relations", {}))}

    empty = {"attempts": 0, "outcomes": {}, "month": None, "relations": {}}
    deployed_rows = [
        _summary(label, groups.get(label, empty), names)
        for label, names in sorted(deployed_by_label.items())]
    # label 昇順 -> 月降順 -> 件数降順を、安定ソートの重ね掛けで作る。
    undeployed = sorted(
        (label for label in groups if label not in deployed_by_label),
        key=lambda label: label)
    undeployed.sort(key=lambda label: groups[label]["month"] or "",
                    reverse=True)
    undeployed.sort(key=lambda label: groups[label]["attempts"], reverse=True)
    undeployed_rows = [_summary(label, groups[label], [])
                       for label in undeployed]

    ordered: list[tuple[str, Any]] = (
        [("row", r) for r in deployed_rows]
        + [("unkeyed", u) for u in unkeyed]
        + [("row", r) for r in undeployed_rows])
    unknown_row = (_summary(UNKNOWN_FAMILY_LABEL, unknown, [])
                   if unknown["attempts"] else None)
    total = len(ordered) + (1 if unknown_row else 0)

    def _assemble(picked: list[tuple[str, Any]]) -> FamilyAttemptSection:
        rows = [item for tag, item in picked if tag == "row"]
        if unknown_row is not None:
            rows.append(unknown_row)
        shown = len(picked) + (1 if unknown_row else 0)
        return {"rows": rows,
                "unkeyed_deployed": [item for tag, item in picked
                                     if tag == "unkeyed"],
                "entries_omitted": total - shown,
                "invalid_name_count": skipped}

    budget = FAMILY_SECTION_MAX_BYTES - family_section_fixed_bytes()
    picked: list[tuple[str, Any]] = []
    reserved = 1 if unknown_row else 0
    for entry in ordered:
        if len(picked) + 1 + reserved > FAMILY_SECTION_MAX_ENTRIES:
            break
        trial = _assemble(picked + [entry])
        if len(render_family_attempts(trial).encode("utf-8")) > budget:
            break
        picked.append(entry)
    return _assemble(picked)


def deployed_families(metas: "list[Any]") -> list[dict]:
    """配備済み plugin の仮説族 (名前と構成だけ。成績は含まない)。

    strategy は依存 indicator の組・足・pair、indicator は名前と足。"""
    out = []
    for m in metas:
        family = {
            "name": m.name, "kind": m.kind,
            "timeframe": m.timeframe,
            "pairs": (list(m.pairs) if m.kind in ("strategy", "signal")
                      else []),
            "indicators": (sorted({r.plugin for r in m.indicators})
                           if m.kind == "strategy" else [])}
        if m.kind == "strategy" and any(r.symbol != "self" for r in m.indicators):
            family["dependencies"] = [
                {"alias": r.alias, "plugin": r.plugin, "symbol": r.symbol,
                 "timeframe": r.timeframe} for r in m.indicators]
        out.append(family)
    return sorted(out, key=lambda f: (f["kind"], f["name"]))


def _current_inventory(conn: "sqlite3.Connection", settings: "Settings",
                       root: Path, *,
                       inventory_view: dict | None = None,
                       inventory_metas: "list[Any] | None" = None) -> dict:
    """[indicator-consumption-wiring] §2.9(a): prompt の
    `current_inventory.approved_plugins` は **mission の inventory view**
    から作る (prepare 後に live `plugins/` を差し替えても不変、P3)。
    `inventory_view` が渡されない経路 (CLI 表示等) は従来どおり
    `approved_plugins` を呼ぶ。

    載せるのは name / kind / pairs / params / outputs / content_hash のみ —
    成績・期間・段名は載せない (遮断 8)。"""
    if inventory_view is not None:
        plugin_summaries = [
            {"name": p["name"], "kind": p["kind"], "pairs": p["pairs"],
             "params": p["params"], "outputs": p["outputs"],
             "content_hash": p["content_hash"]}
            for p in inventory_view["plugins"]]
        plugins = None
    else:
        plugins = approved_plugins(conn, root / "plugins",
                                   settings=settings).inventory.metas
        plugin_summaries = [
            {"name": p.name, "kind": p.kind, "pairs": list(p.pairs),
             "params": p.params,
             "outputs": (list(p.outputs) if p.outputs is not None else None),
             "content_hash": p.content_hash} for p in plugins]
    if inventory_metas is None:
        # 配備済み族の源。view の plugin には足と依存が無いので、metas が
        # 渡されない経路は承認済み plugin から作る。
        inventory_metas = list(
            plugins if plugins is not None
            else approved_plugins(conn, root / "plugins",
                                  settings=settings).inventory.metas)
    sources = news_sources.list_all(conn)
    return {
        "approved_plugins": plugin_summaries,
        "deployed_families": deployed_families(inventory_metas),
        "news_sources": [{"name": s["name"], "enabled": s["enabled"]}
                         for s in sources],
        "risk_gate": settings.risk.model_dump(),
    }


def _pick_backlog_rows(rows: list[dict], limit: int) -> list[dict]:
    """表に載せる行。3 分の 2 を最近更新した順、残りを長く触れていない順。"""
    ordered = sorted(rows, key=lambda r: (r["updated_at"], r["id"]),
                     reverse=True)
    recent_count = (limit * 2 + 2) // 3
    recent, others = ordered[:recent_count], ordered[recent_count:]
    return recent + others[::-1][:limit - len(recent)]


def _backlog_section(conn: "sqlite3.Connection",
                     allowed_backlog_ids: "frozenset[int] | None", *,
                     deployed_names: frozenset[str],
                     priority_ids: frozenset[int] = frozenset()) -> dict:
    from agentic_fx.store import backlog as backlog_mod

    def _item(row: dict) -> dict:
        return {"id": row["id"], "idea": row["idea"], "status": row["status"],
                "attempts": row["attempts"],
                "last_result": project_last_result(
                    row["last_result"], deployed_names=deployed_names),
                "origin_outcome": row["origin_outcome"]}

    def _open_item(row: dict) -> dict:
        notice = _last_run_notice(conn, row["id"])
        item = _item(row)
        item["handover"] = project_handover(
            notice["observation_text"] if notice is not None else None)
        if allowed_backlog_ids is not None:
            item["assigned"] = True
        return item

    pool = [row for row in backlog_mod.list_open(conn)
            if allowed_backlog_ids is None or row["id"] in allowed_backlog_ids]
    priority_rows = [row for row in pool
                     if row["id"] in priority_ids][:PRIORITY_SHOWN_MAX]
    shown_ids = {row["id"] for row in priority_rows}
    rest = [row for row in pool if row["id"] not in shown_ids]
    picked = _pick_backlog_rows(rest, BACKLOG_TABLE_MAX - len(priority_rows))
    all_notes = list(reversed(backlog_mod.list_notes(conn)))
    notes = [{**_item(row), "source": row["source"]} for row in all_notes[:20]]
    return {"priority": [_open_item(row) for row in priority_rows],
            "items": [_open_item(row) for row in picked],
            "items_omitted": len(rest) - len(picked),
            "no_assigned": allowed_backlog_ids is not None and not pool,
            "notes": notes,
            "notes_omitted": max(0, len(all_notes) - len(notes))}


def _user_policy_section(root: Path) -> dict:
    policy = Policy(directives_path(root))
    return {"tail": policy.tail(4000)}


def _references_section() -> dict:
    return {
        "plugin_name_pattern": _PLUGIN_NAME_PATTERN,
        "plugin_contract_summary": (
            "plugin.py / config.yaml / test_plugin.py の 3 本。kind は "
            "indicator|signal|strategy。config.yaml は既存 _validate_config "
            "の検証を通る形式。"),
    }


def build_improve_context(
        conn: "sqlite3.Connection", *, settings: "Settings", now: datetime,
        root: Path,
        allowed_backlog_ids: "frozenset[int] | None",
        inventory_view: dict | None = None,
        inventory_metas: "list[Any] | None" = None,
        priority_ids: frozenset[int] = frozenset()) -> dict[str, Any]:
    current_inventory = _current_inventory(
        conn, settings, root, inventory_view=inventory_view,
        inventory_metas=inventory_metas)
    deployed_names = frozenset(
        family["name"] for family in current_inventory["deployed_families"])
    improvement_history = _improvement_history(
        conn, deployed_names=deployed_names)
    improvement_history["family_attempts"] = _family_attempts(
        conn, settings, current_inventory["deployed_families"])
    return {
        "performance_report": _performance_report(conn, now),
        "improvement_history": improvement_history,
        "current_inventory": current_inventory,
        "backlog": _backlog_section(
            conn, allowed_backlog_ids, deployed_names=deployed_names,
            priority_ids=priority_ids),
        "user_policy": _user_policy_section(root),
        "references": _references_section(),
    }
