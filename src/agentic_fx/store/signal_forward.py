"""戦略ごとの前方成績 (機械採点) の集計。

signal の採否ごとに作る仮想約定 (shadow) の数値終端を、採否時点からの仮想成績として
R で集計する。実約定を含まず、採否に至らなかった signal は成績に含めない (穴として
件数だけ数える)。読取専用の接続と純関数だけを使い、何も書かない。agent に渡す面を
持たない。
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agentic_fx._safe_error import safe_error_text
from agentic_fx.core import market_hours
from agentic_fx.core.paper_fills import day_close_deadline
from agentic_fx.store import signal_shadow
from agentic_fx.store import signals as signal_store
from agentic_fx.store.ohlcv_slices import FINALIZE_GRACE

_log = logging.getLogger(__name__)

WINDOW_WEEKS = 12
RECENT_WEEKS = 4
MIN_COUNT = 5
REFERENCE_COUNT = 30

STATE_OK = "ok"
STATE_UNDETERMINED = "undetermined"
STATE_FAILED = "failed"

# 配備世代 (source, op_id) の source の番号と、応答に出す名前。番号の出所はここ 1 か所
GENERATION_SOURCE_JOURNAL = 0
GENERATION_SOURCE_DEPLOY_OP = 1
GENERATION_SOURCE_NAMES = {GENERATION_SOURCE_JOURNAL: "journal",
                           GENERATION_SOURCE_DEPLOY_OP: "deploy_op"}

LEVEL_NONE = "none"
LEVEL_REFERENCE = "reference"
LEVEL_NORMAL = "normal"

PF_COMPUTED = "computed"
PF_NO_LOSSES = "no_losses"
PF_UNKNOWN = "unknown"

_NUMERIC = ("sl", "tp", "day_close")
_OUTCOMES = (*_NUMERIC, "data_insufficient", "no_fill")
_WEEK = timedelta(weeks=1)
RECENT_DECISION_WEEKS = 2
_LIMIT_WINDOW = timedelta(hours=4)

# データ不足の理由。記録が無いものと、知らない語はまとめる
REASON_UNRECORDED = "unrecorded"
REASON_OTHER = "other"
DATA_REASON_KEYS = (*signal_shadow.INSUFFICIENT_REASONS, REASON_UNRECORDED, REASON_OTHER)


@dataclass(frozen=True, slots=True)
class ForwardTarget:
    """集計の対象 1 件。配備中の戦略の (名前, 内容 hash, 配備世代)。

    世代の開始時刻が読めない対象は `reason` を持ち、数値を出さない。"""
    name: str
    content_hash: str
    started_at: datetime | None
    generation: tuple[int, int] | None    # (source, op_id)
    reason: str | None = None


class ForwardTargets(list):
    """対象の一覧 (名前の順)。`unreadable_entries` は、種別を読めず戦略かどうか決められない
    配備の entry の数で、あれば一覧に載らない戦略があるかもしれない。"""

    def __init__(self, items=(), *, unreadable_entries: int = 0) -> None:
        super().__init__(items)
        self.unreadable_entries = unreadable_entries


def r_multiple(pnl_pips: object, *, entry: object, stop_loss: object,
               pip_size: object) -> float | None:
    """`pnl_pips ÷ (|entry − SL| ÷ pip_size)`。分母が 0 以下・非有限・欠落は None。"""
    values = (pnl_pips, entry, stop_loss, pip_size)
    if any(type(v) not in (int, float) for v in values):
        return None
    if not all(math.isfinite(v) for v in values) or pip_size <= 0:
        return None
    width = abs(entry - stop_loss) / pip_size
    if not width > 0 or not math.isfinite(width):
        return None
    value = pnl_pips / width
    return value if math.isfinite(value) else None


def _level(n: int) -> str:
    if n < MIN_COUNT:
        return LEVEL_NONE
    return LEVEL_NORMAL if n >= REFERENCE_COUNT else LEVEL_REFERENCE


def data_reason_key(value: object) -> str:
    if value is None or value == "":
        return REASON_UNRECORDED
    return value if value in signal_shadow.INSUFFICIENT_REASONS else REASON_OTHER


def _is_scored(row: dict) -> bool:
    """成績と合否に入れるのは、今の版の数値終端だけ。"""
    return (row["result_code"] in _NUMERIC
            and row.get("rule_version") == signal_shadow.RULE_VERSION)


def _old_terminals(rows: list[dict]) -> int:
    return sum(1 for row in rows if row["result_code"] is not None
               and row.get("rule_version") != signal_shadow.RULE_VERSION)


def _gap_split(scored: list[dict]) -> dict | None:
    """欠けを飛ばした採点と欠けの無い採点。飛ばした本数の記録が無い行はどちらにも入れない。"""
    with_gap = [row for row in scored if (row.get("gap_bars") or 0) > 0]
    if not with_gap:
        return None
    out = {}
    for key, rows in (("with", with_gap),
                      ("without", [row for row in scored if row.get("gap_bars") == 0])):
        rs = [row["r"] for row in rows if row["r"] is not None]
        avg = sum(rs) / len(rs) if rs else None
        out[key] = {"n": len(rows), "level": _level(len(rs)),
                    "avg_r": avg if avg is not None and math.isfinite(avg) else None}
    return out


def _series(rows: list[dict]) -> dict:
    """今の版の数値終端の行から、R の値 (既知の行だけ) と pips を集計する。"""
    scored = [row for row in rows if _is_scored(row)]
    rs = [row["r"] for row in scored if row["r"] is not None]
    wins = sum(1 for r in rs if r > 0)
    losses = sum(1 for r in rs if r < 0)
    profit = sum(r for r in rs if r > 0)
    loss = -sum(r for r in rs if r < 0)
    if not rs or not math.isfinite(profit) or not math.isfinite(loss):
        pf, pf_state = None, PF_UNKNOWN
    elif losses == 0:
        pf, pf_state = (None, PF_NO_LOSSES) if profit > 0 else (None, PF_UNKNOWN)
    else:
        pf, pf_state = profit / loss, PF_COMPUTED
    avg = sum(rs) / len(rs) if rs else None
    old = _old_terminals(rows)
    # `legacy_excluded` は、保存済みの週のうち前の版を成績に含めたものと区別する印
    legacy = {"legacy_rule_count": old, "legacy_excluded": True} if old else {}
    return {**legacy, "n": len(rs), "scored": len(scored), "r_unknown": len(scored) - len(rs),
            "wins": wins, "losses": losses, "flats": len(rs) - wins - losses,
            "avg_r": avg if avg is not None and math.isfinite(avg) else None,
            "pf": pf, "pf_state": pf_state,
            "r_profit": profit if math.isfinite(profit) else 0.0,
            "r_loss": loss if math.isfinite(loss) else 0.0,
            "pips_sum": float(sum(row["pnl_pips"] for row in scored)),
            "level": _level(len(rs))}


def _rate(population: list[dict]) -> dict:
    decided = sum(1 for row in population if row["decided"])
    total = len(population)
    return {"signals": total, "decided": decided, "rate": decided / total if total else None}


def _parse(value: object) -> datetime | None:
    if type(value) is not str:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def shadow_deadline(kind: object, decided_at: datetime, entry_at: datetime | None) -> datetime:
    """終端していない shadow の、確定猶予を足した期限。成行は採否後の day close、指値は
    約定済みなら約定の足の day close。約定の時刻が未保存の指値は、有効時間のうちに約定して
    その後の day close を待つ場合があるので、有効時間の終わりを含む足の day close を上限に
    する (正常な待ちを期限超過にしない)。"""
    t0 = signal_shadow.observation_start(decided_at)
    if kind == "limit":
        if entry_at is None:
            first_end = t0 + _LIMIT_WINDOW
            return max(day_close_deadline(first_end), first_end) + FINALIZE_GRACE
        return max(day_close_deadline(entry_at), entry_at + timedelta(minutes=1)) + FINALIZE_GRACE
    return day_close_deadline(t0) + FINALIZE_GRACE


def summarize(decided: list[dict], population: list[dict], *, target: ForwardTarget,
              start: datetime, end: datetime, time_unreadable: int = 0,
              evaluated_at: datetime | None = None, judgement_inputs: bool = False) -> dict:
    """集計の純関数。`decided` は窓内の採否 1 行ずつ、`population` は窓内に出た signal。
    `time_unreadable` は時刻を読めず、窓に入るか決められなかった行の数 (穴として数える)。
    `evaluated_at` は shadow の終端を数える時刻で、窓の終端以後。省略すると窓の終端。
    `judgement_inputs` は、週次の判定が使う項目 (採点できない件数・直近の採否・短期表示) も返す。
    最初の採否は窓の外も見るので、`forward_summary` が足す。"""
    evaluated = end if evaluated_at is None else evaluated_at
    scored = [row for row in decided if _is_scored(row)]
    shortage = Counter(data_reason_key(row.get("insufficient_reason")) for row in decided
                       if row["result_code"] == signal_shadow.RESULT_DATA_INSUFFICIENT)
    abandoned = Counter(row["abandon_reason"] for row in population
                        if row["status"] == "abandoned" and not row["abandon_unknown"])
    abandon_unknown = sum(1 for row in population if row["abandon_unknown"])
    unknown = [row for row in decided if row["as_of_unknown"]]
    unterminated = [row for row in decided
                    if row["result_code"] is None and not row["as_of_unknown"]]
    days = Counter(market_hours.trading_date(row["decided_at"]) for row in scored)
    top = max(days.values(), default=0)
    recent_from = max(start, end - RECENT_WEEKS * _WEEK)
    previous_from = max(start, end - 2 * RECENT_WEEKS * _WEEK)
    recent = _rate([row for row in population if recent_from <= row["created_at"] <= end])
    previous = _rate([row for row in population
                      if previous_from <= row["created_at"] < recent_from])
    accepts = [row for row in decided if row["decision"] == "accept"]
    two_weeks = end - RECENT_DECISION_WEEKS * _WEEK
    out = {
        "name": target.name, "content_hash": target.content_hash,
        "state": STATE_OK, "reason": None,
        "generation": {"started_at": target.started_at.isoformat(),
                       "source": GENERATION_SOURCE_NAMES.get(target.generation[0], "unknown"),
                       "op_id": target.generation[1]},
        "window": {"start": start.isoformat(), "end": end.isoformat(),
                   "weeks": WINDOW_WEEKS},
        "thresholds": {"min_count": MIN_COUNT, "reference_count": REFERENCE_COUNT},
        "series": {"all": _series(decided),
                   "accept": _series(accepts),
                   "reject": _series([r for r in decided if r["decision"] == "reject"])},
        "decisions": {"total": len(decided), "accept": len(accepts),
                      "reject": len(decided) - len(accepts),
                      "gate_passed": sum(1 for r in accepts
                                         if r["gate_result"] == "accepted")},
        "outcomes": {**{code: sum(1 for r in decided if r["result_code"] == code)
                        for code in _OUTCOMES},
                     "unterminated": len(unterminated)},
        "holes": {
            "abandoned": dict(sorted(abandoned.items())),
            "no_fill": sum(1 for r in decided if r["result_code"] == "no_fill"),
            "data_insufficient": sum(1 for r in decided
                                     if r["result_code"] == "data_insufficient"),
            "unterminated": len(unterminated),
            "as_of_unknown": len(unknown) + abandon_unknown,
            "oldest_unterminated_sec": max(
                ((evaluated - r["decided_at"]).total_seconds() for r in unterminated),
                default=None),
            "overdue_unterminated": sum(
                1 for r in unterminated
                if r["deadline"] is not None and evaluated > r["deadline"]),
            "deadline_unknown": sum(1 for r in unterminated if r["deadline"] is None),
            "r_unknown": sum(1 for r in scored if r["r"] is None),
            "time_unreadable": time_unreadable},
        "reach": _rate(population),
        "concentration": {"days": len(days), "max_day_count": top,
                          "max_day_share": top / len(scored) if scored else None},
        "comparison": {"recent": recent, "previous": previous,
                       "comparable": recent["rate"] is not None
                       and previous["rate"] is not None},
    }
    if _old_terminals(decided):
        out["legacy_rule_count"] = _old_terminals(decided)
    gap = _gap_split(scored)
    if gap is not None:
        out["series"]["all"]["gap"] = gap
    if shortage:
        out["holes"]["data_insufficient_reasons"] = dict(sorted(shortage.items()))
    if judgement_inputs:
        unscored = total = 0
        for row in decided:
            if row.get("old_terminal"):
                continue
            if row["as_of_unknown"]:
                unscored += 1
            elif row["result_code"] in (None, "no_fill"):
                continue
            elif row["result_code"] == "data_insufficient" or row["r"] is None:
                unscored += 1
            total += 1
        out["unscored_share"] = {"unscored": unscored, "total": total}
        out["recent_decisions"] = sum(1 for r in decided if r["decided_at"] > two_weeks)
        short = _series([r for r in decided if r["decided_at"] > recent_from])
        out["short_term"] = {"weeks": RECENT_WEEKS,
                             **{key: short[key] for key in ("n", "wins", "losses", "avg_r")}}
    return out


def _undetermined(target: ForwardTarget) -> dict:
    return {"name": target.name, "content_hash": target.content_hash,
            "state": STATE_UNDETERMINED, "reason": target.reason or "no_generation_record",
            "thresholds": {"min_count": MIN_COUNT, "reference_count": REFERENCE_COUNT}}


def _payload_stop(payload_json: object) -> object:
    try:
        body = json.loads(payload_json)
    except (TypeError, ValueError):
        return None
    return body.get("stop_loss") if isinstance(body, dict) else None


def forward_summary(conn: sqlite3.Connection, target: ForwardTarget, *,
                    now: datetime, evaluated_at: datetime | None = None,
                    judgement_inputs: bool = False) -> dict:
    """配備中の戦略 1 本の、現世代内・最大 12 週の機械採点。

    `now` は評価時刻で、窓の終端であり、採否・abandon・shadow の終端のうち、これより
    後に起きたものは「まだ起きていない」ものとして数える。同じ DB を別の時刻で評価すると
    その時点の姿になる (後から確定する集計も同じ関数を使う)。`evaluated_at` を渡すと、
    採否・signal・abandon は窓の終端 (`now`) で切ったまま、shadow の終端だけをその時刻までに
    起きたものとして数える。世代の開始時刻が読めない対象は数値を持たない (「判定不能」)。"""
    if target.started_at is None or target.generation is None or target.reason is not None:
        return _undetermined(target)
    end = now.astimezone(timezone.utc)
    evaluated = end if evaluated_at is None else max(end, evaluated_at.astimezone(timezone.utc))
    begin = target.started_at.astimezone(timezone.utc)
    start = max(begin, end - WINDOW_WEEKS * _WEEK)
    # 期間は SQL で絞らない。SQLite は時差のない日時も解釈するが、ここの規則 (時差つき ISO)
    # は読めないものとして数えるので、SQL で先に除くと穴に入らず消える。対象は 1 本の
    # 戦略 (名前 + 内容 hash) の行だけなので、全部読んで Python で決める。
    args = {"name": target.name, "hash": target.content_hash}
    decided = []
    generation_decided = []
    unreadable: set[tuple[str, int]] = set()     # 時刻を読めない signal / 採否 (重複して数えない)
    for row in conn.execute(
            "SELECT d.id AS decision_id, s.id AS signal_id, d.decision, d.decided_at, "
            "ti.gate_result, sh.result_code, sh.entry_price, sh.pnl_pips, sh.pip_size, "
            "sh.resolved_at, sh.updated_at, sh.entry_at, sh.rule_version, sh.insufficient_reason, "
            "sh.gap_bars, sh.revision_id, s.created_at, s.payload_json, s.pair, s.timeframe, "
            "s.bar_ts "
            "FROM signal_decisions d JOIN signals s ON s.id = d.signal_id "
            "LEFT JOIN signal_scores sh ON sh.decision_id = d.id "
            "LEFT JOIN trade_intents ti ON ti.id = d.trade_intent_id "
            "WHERE s.plugin = :name AND s.content_hash = :hash "
            "ORDER BY d.decided_at, d.id", args):
        when = _parse(row["decided_at"])
        created = _parse(row["created_at"])
        if created is None:
            unreadable.add(("signal", row["signal_id"]))
            continue
        if when is None:
            unreadable.add(("decision", row["decision_id"]))
            continue
        when = when.astimezone(timezone.utc)
        if not (when <= end) or created.astimezone(timezone.utc) < begin:
            continue
        if when < start and not judgement_inputs:
            continue
        result, known = _result_as_of(row, evaluated)
        pips = row["pnl_pips"] if result in _NUMERIC else None
        item = {
            "decision": row["decision"], "decided_at": when, "gate_result": row["gate_result"],
            "result_code": result, "pnl_pips": pips, "as_of_unknown": not known,
            "rule_version": row["rule_version"], "gap_bars": row["gap_bars"],
            "insufficient_reason": row["insufficient_reason"],
            "old_terminal": (row["result_code"] is not None
                             and row["rule_version"] != signal_shadow.RULE_VERSION),
            "deadline": _deadline(row, when) if result is None and known else None,
            "r": (r_multiple(pips, entry=row["entry_price"],
                             stop_loss=_payload_stop(row["payload_json"]),
                             pip_size=row["pip_size"]) if result in _NUMERIC else None)}
        if judgement_inputs:
            item["signal"] = {key: row[key]
                              for key in ("pair", "timeframe", "bar_ts", "payload_json")}
        if judgement_inputs:
            generation_decided.append(item)
        if when >= start:
            decided.append(item)
    population = []
    for row in conn.execute(
            "SELECT s.id AS signal_id, s.created_at, s.status, s.abandon_reason, s.abandoned_at, "
            "d.decided_at AS decided_at "
            "FROM signals s LEFT JOIN signal_decisions d ON d.signal_id = s.id "
            "WHERE s.plugin = :name AND s.content_hash = :hash "
            f"AND ({signal_store.eligibility_case('s.')}) IN ('eligible', 'normalization_failed') "
            "ORDER BY s.id", args):
        created = _parse(row["created_at"])
        if created is None:
            unreadable.add(("signal", row["signal_id"]))
            continue
        created = created.astimezone(timezone.utc)
        if not (start <= created <= end):
            continue
        decided_at = _parse(row["decided_at"])
        status, reason, abandon_unknown = row["status"], row["abandon_reason"], False
        if status == "abandoned":
            abandoned_at = _parse(row["abandoned_at"])
            if abandoned_at is None:
                abandon_unknown = True       # 評価時刻に abandon 済みかを断定できない
            elif abandoned_at.astimezone(timezone.utc) > end:
                status, reason = "pending", None
        population.append({
            "created_at": created, "status": status, "abandon_reason": reason,
            "abandon_unknown": abandon_unknown,
            "decided": decided_at is not None
            and decided_at.astimezone(timezone.utc) <= end})
    out = summarize(decided, population, target=target, start=start, end=end,
                    time_unreadable=len(unreadable), evaluated_at=evaluated,
                    judgement_inputs=judgement_inputs)
    if judgement_inputs:
        # 期間を測る起点は、窓でなく世代全体の採否で決める。前の版の終端は標本に入らないので
        # 起点にもしない
        first = min((r["decided_at"] for r in generation_decided), default=None)
        sample = min((r["decided_at"] for r in generation_decided if not r["old_terminal"]),
                     default=None)
        # 成績の件数 (R を持つ今の版の数値終端) と同じ signal
        out["scored_signals"] = [r["signal"] for r in decided
                                 if _is_scored(r) and r["r"] is not None]
        out["first_decided_at"] = first.isoformat() if first else None
        out["sample_since"] = sample.isoformat() if sample else None
    return out


def _deadline(row: sqlite3.Row, decided: datetime) -> datetime | None:
    """終端していない採否の期限。読めない値があれば None (期限超えと断定しない)。"""
    try:
        body = json.loads(row["payload_json"])
    except (TypeError, ValueError):
        return None
    kind = body.get("entry_type") if isinstance(body, dict) else None
    if kind not in ("market", "limit"):
        return None
    entry = _parse(row["entry_at"])
    if entry is None and row["entry_at"] is not None:
        return None
    try:
        return shadow_deadline(kind, decided,
                               entry.astimezone(timezone.utc) if entry is not None else None)
    except (ValueError, OverflowError):
        return None


def _result_as_of(row: sqlite3.Row, end: datetime) -> tuple[str | None, bool]:
    """shadow の終端を、評価時刻の時点の姿にする。(結果, 時点を決められたか)。

    終端が評価時刻より後なら、その時点ではまだ終端していない (結果なし)。終端の時刻が
    読めないものは時点に戻せないので、結果なし・時点不明にする。やり直した採点は、元の
    採点の時刻だけで決める (やり直した決済の時刻で、過去の標本の数を変えない)。"""
    result = row["result_code"]
    if result is None:
        return None, True
    updated = _parse(row["updated_at"])
    resolved = _parse(row["resolved_at"])
    # 結果の時点は、終端時刻の遅い方で決まる。updated_at は必ず要る。resolved_at は
    # 値があるのに読めないときだけ不明 (no_fill などは持たない)。数値終端は両方要る。
    if updated is None or (resolved is None and (
            row["resolved_at"] is not None or result in _NUMERIC)):
        return None, False
    if row["revision_id"] is not None:
        resolved = None
    stamps = [s.astimezone(timezone.utc) for s in (updated, resolved) if s is not None]
    return (result if max(stamps) <= end else None), True


def summary_or_failed(conn: sqlite3.Connection, target: ForwardTarget, *, now: datetime,
                      on_error: Callable[[Exception], None] | None = None,
                      evaluated_at: datetime | None = None,
                      judgement_inputs: bool = False) -> dict:
    """1 本の集計。失敗してもほかの戦略を隠さないよう、失敗は `failed` の行にする。

    `on_error` は失敗を握りつぶす前に呼ばれ、送出すれば失敗は呼び出し元へ伝わる (中断・
    busy など、行の不明にしてはいけないもの)。"""
    try:
        extra: dict = {}
        if evaluated_at is not None:
            extra["evaluated_at"] = evaluated_at
        if judgement_inputs:
            extra["judgement_inputs"] = True
        return forward_summary(conn, target, now=now, **extra)
    except Exception as exc:  # noqa: BLE001 - 1 本の失敗でほかの戦略を隠さない
        if on_error is not None:
            on_error(exc)
        _log.warning("forward summary unavailable: %s", safe_error_text(exc))
        return {"name": target.name, "content_hash": target.content_hash,
                "state": STATE_FAILED, "reason": "summary_failed",
                "thresholds": {"min_count": MIN_COUNT, "reference_count": REFERENCE_COUNT}}
