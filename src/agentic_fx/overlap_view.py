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
        return NO_RECORD, None
    periods, proposals, width = {}, [], 0
    for pair, run_id in run_ids["in_sample"].items():
        row = conn.execute(
            "SELECT timeframe, period_start, period_end, proposals_state FROM backtest_runs "
            "WHERE id=? AND pair=?", (run_id, pair)).fetchone()
        if row is None or row["proposals_state"] is None:
            return NO_RECORD, None
        if row["proposals_state"] != strategy_proposals.RECORDED:
            return DELETED, None
        saved = strategy_proposals.load(conn, run_id)
        if saved is None:
            return NO_RECORD, None
        minutes = TF_MINUTES.get(row["timeframe"])
        if minutes is None:
            minutes = 1440 if row["timeframe"] == "24h" else None
        if minutes is None:
            return NO_RECORD, None
        width = max(width, minutes * 60)
        periods[pair] = ((_epoch(row["period_start"]), _epoch(row["period_end"])),)
        proposals += [(pair, at, side) for at, side in saved]
    return OK, overlap_core.Series(width, periods, proposals)


def _evaluation_line(payload: dict) -> str:
    run_ids = _run_ids(payload)
    if run_ids is None:
        return NO_EVALUATION_LINE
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


def _approval_overlap(conn, payload: dict, plugins_root, now: datetime) -> list[str]:
    from agentic_fx.weekly_review import targets_as_of

    state, candidate = evaluation_series(conn, payload)
    if state == NO_RECORD:
        return [HEADER + ": この候補の提案の記録なし"]
    if state == DELETED:
        return [HEADER + ": この候補の提案は記録を消した"]
    if plugins_root is None:
        return [UNREADABLE_LINE]
    as_of = targets_as_of(collect_inputs(plugins_root, conn), now)
    found, missing, deleted, apart, unreadable = [], 0, 0, 0, 0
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
            if state == NO_RECORD:
                missing += 1
            elif state == DELETED:
                deleted += 1
            else:
                result = overlap_core.overlap(candidate, series)
                if result is None:
                    apart += 1
                else:
                    found.append((result, _name(target.name), int(latest["id"])))
        except Exception:  # noqa: BLE001 - 1 本の壊れた記録で他を落とさない
            _log.warning("strategy overlap failed", exc_info=True)
            unreadable += 1
    found.sort(key=lambda item: (item[0].rank, item[1]), reverse=True)
    lines = [HEADER]
    # 名前が伏せ字になる画面でも相手を引けるように、相手の承認の番号を添える
    lines += [f"  {name}: {_describe(result, '候補', '相手')}、相手の承認 #{approval_id}"
              for result, name, approval_id in found[:APPROVAL_PARTNERS]]
    for label, count in (("比べる記録が無い戦略", missing), ("記録を消した戦略", deleted),
                         ("期間が重ならない戦略", apart), ("読めない戦略", unreadable)):
        if count:
            lines.append(f"  {label}: {count}")
    if len(lines) == 1:
        lines.append(NO_PARTNER_LINE)
    return lines


# ------------------------------------------------------------ 配備中どうし (週次・監理)

@dataclass(frozen=True)
class Live:
    pairs: list          # [(Overlap, 名前, 名前)]、高い順
    uncomputed: list     # 比べられなかった戦略の名前
    approvals: dict = field(default_factory=dict)  # 名前 -> 配備中の版の最後の承認の番号


def _live_series(conn, inputs, target, end: datetime) -> overlap_core.Series | None:
    """配備の今の世代の、12 週の窓の signal。採否で落とした signal も含める。"""
    if target.started_at is None or target.reason is not None:
        return None
    meta = next((e.meta for e in inputs.live.entries
                 if e.meta is not None and e.meta.name == target.name
                 and e.meta.content_hash == target.content_hash), None)
    if meta is None or meta.timeframe not in TF_MINUTES:
        return None
    width = TF_MINUTES[meta.timeframe] * 60
    begin = target.started_at.astimezone(timezone.utc)
    start = max(begin, end - timedelta(weeks=signal_forward.WINDOW_WEEKS))
    proposals = []
    for row in conn.execute(
            "SELECT pair, bar_ts, payload_json, created_at FROM signals "
            "WHERE plugin=? AND content_hash=? AND kind='strategy'",
            (target.name, target.content_hash)):
        try:
            if _epoch(row["created_at"]) < begin.timestamp():
                continue
            side = {"long": 1, "short": -1}[json.loads(row["payload_json"])["direction"]]
            proposals.append((row["pair"], int(_epoch(row["bar_ts"])) + width, side))
        except (ValueError, TypeError, KeyError):
            continue
    span = ((start.timestamp(), end.timestamp()),)
    return overlap_core.Series(width, {pair: span for pair in meta.pairs}, proposals)


def live_overlaps(conn: sqlite3.Connection, inputs, targets, end: datetime,
                  check=lambda: None) -> Live:
    series, uncomputed, approvals = [], [], {}
    for target in targets:
        check()
        try:
            found = _live_series(conn, inputs, target, end)
        except sqlite3.OperationalError:
            raise
        except Exception:  # noqa: BLE001
            _log.warning("strategy overlap failed", exc_info=True)
            found = None
        if found is None:
            uncomputed.append(_name(target.name))
        else:
            series.append((_name(target.name), found))
            try:
                latest = approvals_store.latest_approved_for_identity(
                    conn, target.name, target.content_hash)
            except ValueError:
                latest = None
            if latest is not None:
                approvals[_name(target.name)] = int(latest["id"])
    pairs = []
    for index, (name_a, a) in enumerate(series):
        for name_b, b in series[index + 1:]:
            check()
            result = overlap_core.overlap(a, b)
            if result is not None:
                pairs.append((result, name_a, name_b))
    pairs.sort(key=lambda item: (item[0].rank, item[1], item[2]), reverse=True)
    return Live(pairs, uncomputed, approvals)


def weekly_lines(live: Live) -> list[str]:
    lines = [f"- {a} と {b}: {_describe(result, a, b)}"
             for result, a, b in live.pairs[:WEEKLY_PAIRS]]
    if not lines:
        lines = ["比べられる組はありません"]
    if live.uncomputed:
        lines.append(f"比べられない戦略: {len(live.uncomputed)}")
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


def strongest_partner(live: Live, name: str) -> str:
    """監理の 1 行。最も重なる相手 1 つ。"""
    if name in live.uncomputed:
        return "戦略の重なり: 比べられません"
    for result, a, b in live.pairs:
        if name not in (a, b):
            continue
        if a != name:
            result = overlap_core.Overlap(result.window_seconds, result.pairs, result.periods,
                                          result.b, result.a)
        other = b if a == name else a
        number = live.approvals.get(other)
        tail = "" if number is None else f"、相手の承認 #{number}"
        return (f"最も重なる相手 {other}: {_describe(result, 'この戦略', '相手')}{tail}"
                "、" + UNEXCLUDED_NOTE.strip())
    return "戦略の重なり: 比べる相手なし"
