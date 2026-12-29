"""戦略の重なりの入力の収集と文。承認の詳細・週次の報告・監理の 3 か所がここを使う。

表示だけで合否には使わない。読めないときは「読めない」の文にし、例外は外へ出さない。
改善 agent の材料には渡さない。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from agentic_fx.backtest.timeframes import TF_MINUTES
from agentic_fx.core import strategy_overlap as overlap_core
from agentic_fx.loops.approval_facts import display_text
from agentic_fx.plugin.loader import is_canonical_plugin_name
from agentic_fx.plugin.read_model_inputs import collect_inputs
from agentic_fx.store import approvals as approvals_store
from agentic_fx.store import signal_forward, strategy_proposals

_log = logging.getLogger("agentic_fx.overlap_view")

HEADER = "戦略の重なり (参考): 近い時刻に同じ向きの提案がある割合"
UNREADABLE_LINE = "戦略の重なり: 読めません"
NO_EVALUATION_LINE = "評価の番号の記録なし"
NO_PARTNER_LINE = "  比べる配備中の戦略なし"
UNEXCLUDED_NOTE = "  計算できなかった足までは記録が無いので、除いていません"
APPROVAL_PARTNERS = 3
WEEKLY_PAIRS = 5

OK, NO_RECORD, DELETED = "ok", "none", "deleted"
UNREADABLE, TOO_LARGE, NOT_COMPARABLE = "unreadable", "too_large", "not_comparable"
# 1 戦略が読む量の上限。超えたら数えず「計算できない」にする
MAX_SIGNAL_ROWS = 5_000
MAX_PROPOSAL_BYTES = 2 * 1024 * 1024


def omitted_line(count: int) -> str:
    return f"ほか {count} 行は省略。承認の詳細で確認"


def _name(value: object) -> str:
    if isinstance(value, str) and is_canonical_plugin_name(value):
        return value
    return "(名前を表示できません)"


def _epoch(value: str) -> float:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("naive timestamp")
    return parsed.timestamp()


def _day(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).date().isoformat()


def _width(seconds: int) -> str:
    return f"{seconds // 3600} 時間" if seconds % 3600 == 0 else f"{seconds // 60} 分"


def _percent(result, side) -> str:
    rate = result.rate(side)
    return "-" if rate is None else f"{round(rate * 100)}%"


def _describe(result, mine: str, theirs: str) -> str:
    a, b = result.a, result.b
    if result.rate(a) is None:
        head = (f"件数が {overlap_core.MIN_COUNT} 件未満があるので割合なし "
                f"({mine} {a.count} 件、{theirs} {b.count} 件)")
    else:
        head = (f"{mine}の {_percent(result, a)} ({a.hits}/{a.count} 件)、"
                f"{theirs}の {_percent(result, b)} ({b.hits}/{b.count} 件)")
    period = f"{_day(result.periods[0][0])}〜{_day(result.periods[-1][1])}"
    if len(result.periods) > 1:
        period += f" ({len(result.periods)} 区間)"
    return (f"{head}、買い/売り {mine} {a.long}/{a.short}・{theirs} {b.long}/{b.short}、"
            f"幅 前後 {_width(result.window_seconds)}、期間 {period}")


# ------------------------------------------------------------ gate の再生 (承認)

def _run_ids(payload: object) -> dict | None:
    """承認の payload の評価の番号 (段ごとに 通貨 -> id)。無い・読めない形は None。"""
    run_ids = payload.get("run_ids") if isinstance(payload, dict) else None
    if not isinstance(run_ids, dict) or not isinstance(run_ids.get("in_sample"), dict):
        return None
    if not run_ids["in_sample"] or not all(type(i) is int for i in run_ids["in_sample"].values()):
        return None
    return run_ids


def evaluation_series(conn: sqlite3.Connection, payload: object):
    """承認が使った in-sample の評価の提案。(状態, `Series` | None)。"""
    run_ids = _run_ids(payload)
    if run_ids is None:
        recorded = isinstance(payload, dict) and payload.get("run_ids") is not None
        return (UNREADABLE if recorded else NO_RECORD), None
    periods, proposals, width, budget = {}, [], 0, MAX_PROPOSAL_BYTES
    for pair, run_id in run_ids["in_sample"].items():
        row = conn.execute(
            "SELECT timeframe, period_start, period_end, proposals_state, proposals_count "
            "FROM backtest_runs WHERE id=? AND pair=?", (run_id, pair)).fetchone()
        if row is None:
            return UNREADABLE, None
        state = row["proposals_state"]
        if state is None:
            return NO_RECORD, None
        if state == strategy_proposals.DELETED:
            return DELETED, None
        minutes = TF_MINUTES.get(row["timeframe"])
        if minutes is None:
            minutes = 1440 if row["timeframe"] == "24h" else None
        try:
            found = strategy_proposals.load_sized(conn, run_id, max_bytes=budget)
            if (state != strategy_proposals.RECORDED or minutes is None or found is None
                    or len(found[0]) != row["proposals_count"]):
                return UNREADABLE, None
            periods[pair] = ((_epoch(row["period_start"]), _epoch(row["period_end"])),)
        except strategy_proposals.TooLarge:
            return TOO_LARGE, None
        except (strategy_proposals.Unreadable, ValueError, TypeError):
            return UNREADABLE, None
        budget -= found[1]
        width = max(width, minutes * 60)
        proposals += [(pair, at, side) for at, side in found[0]]
    return OK, overlap_core.Series(width, periods, proposals)


def _evaluation_line(payload: dict) -> str:
    run_ids = _run_ids(payload)
    if run_ids is None:
        return (NO_EVALUATION_LINE if payload.get("run_ids") is None
                else "評価の番号: 読めません")
    parts = []
    for label, key in (("in-sample", "in_sample"), ("holdout", "holdout")):
        ids = run_ids.get(key)
        if isinstance(ids, dict):
            parts += [f"{label} {display_text(pair)} #{int(run_id)}"
                      for pair, run_id in sorted(ids.items())]
    return "評価の番号: " + " / ".join(parts)


def approval_lines(conn: sqlite3.Connection, payload: object, plugins_root,
                   now: datetime) -> list[str]:
    """承認の詳細の行。strategy 以外の依頼には何も出さない。例外は出さない。"""
    try:
        if not isinstance(payload, dict) or payload.get("kind") != "strategy":
            return []
        lines = [_evaluation_line(payload)]
        if lines == [NO_EVALUATION_LINE]:
            return lines
    except Exception:  # noqa: BLE001 - 表示で詳細全体を落とさない
        return [UNREADABLE_LINE]
    try:
        return lines + _approval_overlap(conn, payload, plugins_root, now)
    except Exception:  # noqa: BLE001
        _log.warning("strategy overlap unreadable", exc_info=True)
        return lines + [UNREADABLE_LINE]


_CANDIDATE_STATES = {NO_RECORD: "の記録なし", DELETED: "は記録を消した",
                     UNREADABLE: "は読めません", TOO_LARGE: "は計算できません (件数が多い)"}


def _approval_overlap(conn, payload: dict, plugins_root, now: datetime) -> list[str]:
    from agentic_fx.weekly_review import targets_as_of

    state, candidate = evaluation_series(conn, payload)
    if state != OK:
        return [HEADER + ": この候補の提案" + _CANDIDATE_STATES[state]]
    if plugins_root is None:
        return [UNREADABLE_LINE]
    as_of = targets_as_of(collect_inputs(plugins_root, conn), now)
    found: list = []
    counts = dict.fromkeys((NO_RECORD, DELETED, "apart", UNREADABLE, TOO_LARGE), 0)
    for target in as_of.targets:
        # 同じ名前の配備は、この依頼が置き換える相手なので比べない
        if target.name == payload.get("name"):
            continue
        key = (target.name, target.content_hash)
        try:
            # 再評価は配備を切り替えないので、同じ版の最後の承認が使った評価を読む
            latest = approvals_store.latest_approved_for_identity(conn, *key)
            state, series = evaluation_series(
                conn, None if latest is None else json.loads(latest["payload_json"]))
            if state != OK:
                counts[state] += 1
                continue
            result = overlap_core.overlap(candidate, series)
            if result is None:
                counts["apart"] += 1
                continue
            found.append((result, _name(target.name), int(latest["id"])))
            found.sort(key=lambda item: (item[0].rank, item[1]), reverse=True)
            del found[APPROVAL_PARTNERS:]
        except Exception:  # noqa: BLE001 - 1 本の壊れた記録で他を落とさない
            _log.warning("strategy overlap failed", exc_info=True)
            counts[UNREADABLE] += 1
    lines = [HEADER]
    # 名前が伏せ字になる画面でも相手を引けるように、相手の承認の番号を添える
    lines += [f"  {name}: {_describe(result, '候補', '相手')}、相手の承認 #{approval_id}"
              for result, name, approval_id in found]
    for label, key in (("比べる記録が無い戦略", NO_RECORD), ("記録を消した戦略", DELETED),
                       ("期間が重ならない戦略", "apart"), ("読めない戦略", UNREADABLE),
                       ("件数が多く計算できない戦略", TOO_LARGE)):
        if counts[key]:
            lines.append(f"  {label}: {counts[key]}")
    if len(lines) == 1:
        lines.append(NO_PARTNER_LINE)
    return lines


# ------------------------------------------------------------ 配備中どうし (週次・監理)

@dataclass(frozen=True)
class Live:
    pairs: list          # 重なりの高い順の上位 [(Overlap, 名前, 名前)]
    uncomputed: dict     # 数えられなかった戦略の名前 -> 理由
    best: dict = field(default_factory=dict)       # 名前 -> その戦略から見た最上位の組
    approvals: dict = field(default_factory=dict)  # 名前 -> 配備中の版の最後の承認の番号


def _live_series(conn, inputs, target, end: datetime):
    """配備の今の世代の、12 週の窓の signal。採否で落とした signal も含める。(状態, `Series`)。"""
    if target.started_at is None or target.reason is not None:
        return NOT_COMPARABLE, None
    meta = next((e.meta for e in inputs.live.entries
                 if e.meta is not None and e.meta.name == target.name
                 and e.meta.content_hash == target.content_hash), None)
    if meta is None or meta.timeframe not in TF_MINUTES:
        return NOT_COMPARABLE, None
    width = TF_MINUTES[meta.timeframe] * 60
    begin = target.started_at.astimezone(timezone.utc)
    start = max(begin, end - timedelta(weeks=signal_forward.WINDOW_WEEKS))
    # 建てる時刻は bar_ts + 判断足。時刻を解釈できない行は落とさず「読めない」に回す
    rows = conn.execute(
        "SELECT pair, bar_ts, payload_json, created_at FROM signals "
        "WHERE plugin=? AND content_hash=? AND kind='strategy' "
        "AND COALESCE(julianday(created_at) >= julianday(?), 1) "
        "AND COALESCE(julianday(bar_ts) BETWEEN julianday(?) AND julianday(?), 1) LIMIT ?",
        (target.name, target.content_hash, begin.isoformat(),
         (start - timedelta(seconds=width)).isoformat(),
         (end - timedelta(seconds=width)).isoformat(), MAX_SIGNAL_ROWS + 1)).fetchall()
    if len(rows) > MAX_SIGNAL_ROWS:
        return TOO_LARGE, None
    proposals = []
    for row in rows:
        try:
            if _epoch(row["created_at"]) < begin.timestamp():
                continue
            side = {"long": 1, "short": -1}[json.loads(row["payload_json"])["direction"]]
            proposals.append((row["pair"], int(_epoch(row["bar_ts"])) + width, side))
        except (ValueError, TypeError, KeyError, RecursionError):
            return UNREADABLE, None
    span = ((start.timestamp(), end.timestamp()),)
    return OK, overlap_core.Series(width, {pair: span for pair in meta.pairs}, proposals)


def _order(item: tuple) -> tuple:
    return (item[0].rank, item[1], item[2])


def live_overlaps(conn: sqlite3.Connection, inputs, targets, end: datetime,
                  check=lambda: None) -> Live:
    series, uncomputed, approvals = [], {}, {}
    for target in targets:
        check()
        try:
            state, found = _live_series(conn, inputs, target, end)
        except sqlite3.OperationalError:
            raise
        except Exception:  # noqa: BLE001
            _log.warning("strategy overlap failed", exc_info=True)
            state, found = UNREADABLE, None
        if state != OK:
            uncomputed[_name(target.name)] = state
        else:
            series.append((_name(target.name), found))
            try:
                latest = approvals_store.latest_approved_for_identity(
                    conn, target.name, target.content_hash)
            except ValueError:
                latest = None
            if latest is not None:
                approvals[_name(target.name)] = int(latest["id"])
    top: list = []
    best: dict = {}
    for index, (name_a, a) in enumerate(series):
        for name_b, b in series[index + 1:]:
            check()
            result = overlap_core.overlap(a, b)
            if result is None:
                continue
            item = (result, name_a, name_b)
            top.append(item)
            top.sort(key=_order, reverse=True)
            del top[WEEKLY_PAIRS:]
            for name in (name_a, name_b):
                if name not in best or _order(item) > _order(best[name]):
                    best[name] = item
    return Live(top, uncomputed, best, approvals)


def weekly_lines(live: Live) -> list[str]:
    lines = [f"- {a} と {b}: {_describe(result, a, b)}"
             for result, a, b in live.pairs]
    if not lines:
        lines = ["比べられる組はありません"]
    for label, state in (("比べられない戦略", NOT_COMPARABLE), ("読めない戦略", UNREADABLE),
                         ("件数が多く計算できない戦略", TOO_LARGE)):
        count = sum(1 for found in live.uncomputed.values() if found == state)
        if count:
            lines.append(f"{label}: {count}")
    lines.append(UNEXCLUDED_NOTE.strip())
    return lines


def weekly_json(conn: sqlite3.Connection, inputs, end: datetime) -> str:
    """週の確定に残す行。計算できなくても週の確定は止めない。"""
    try:
        from agentic_fx.weekly_review import targets_as_of

        live = live_overlaps(conn, inputs, targets_as_of(inputs, end).targets, end)
        lines = weekly_lines(live)
    except Exception:  # noqa: BLE001
        _log.warning("weekly strategy overlap failed", exc_info=True)
        lines = ["重なりは計算できませんでした"]
    return json.dumps(lines, ensure_ascii=False)


_OWN_STATES = {NOT_COMPARABLE: "戦略の重なり: 比べられません",
               UNREADABLE: "戦略の重なり: この戦略の signal は読めません",
               TOO_LARGE: "戦略の重なり: 計算できません (件数が多い)"}


def strongest_partner(live: Live, name: str) -> str:
    """監理の 1 行。最も重なる相手 1 つ。"""
    if name in live.uncomputed:
        return _OWN_STATES[live.uncomputed[name]]
    missing = f"、比べられない相手 {len(live.uncomputed)}" if live.uncomputed else ""
    if name in live.best:
        result, a, b = live.best[name]
        if a != name:
            result = overlap_core.Overlap(result.window_seconds, result.pairs, result.periods,
                                          result.b, result.a)
        other = b if a == name else a
        number = live.approvals.get(other)
        tail = "" if number is None else f"、相手の承認 #{number}"
        return (f"最も重なる相手 {other}: {_describe(result, 'この戦略', '相手')}{tail}{missing}"
                "、" + UNEXCLUDED_NOTE.strip())
    return "戦略の重なり: 比べる相手なし" + missing
