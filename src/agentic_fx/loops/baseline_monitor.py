"""親専有の baseline comparison 集計。"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import PurePosixPath
from statistics import fmean


def _direction(previous: dict, current: dict) -> int:
    """pf と avg_r が両方とも厳密に増えれば +1、両方とも厳密に減れば -1、それ以外は 0。"""
    try:
        pf0, ar0 = float(previous["pf"]), float(previous["avg_r"])
        pf1, ar1 = float(current["pf"]), float(current["avg_r"])
    except (KeyError, TypeError, ValueError):
        return 0
    if pf1 > pf0 and ar1 > ar0:
        return 1
    if pf1 < pf0 and ar1 < ar0:
        return -1
    return 0


def _extend_run(series: dict, pair: str | None, current: dict) -> int:
    """1 つの系列に指標を足し、単調に動き続けた長さを返す。"""
    prior = series.get(pair)
    # 再生の規則 (replay_rules。印の無い旧結果は None) が変わった所で数え直す
    same_rules = (prior is not None
                  and prior[0].get("replay_rules") == current.get("replay_rules"))
    step = _direction(prior[0], current) if same_rules else 0
    if step != 0 and (prior[2] == 0 or prior[2] == step):
        length, heading = prior[1] + 1, step
    elif step != 0:
        # 逆向きに動いた 1 歩は、直前の行と今の行の 2 行からなる新しい系列の起点。
        length, heading = 2, step
    else:
        length, heading = 1, 0
    series[pair] = (current, length, heading)
    return length


def summarize_comparisons(records: list[dict]) -> list[dict]:
    """比較 record を仕様固定の親向け schema に射影する純関数。"""
    groups: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        if isinstance(record.get("strategy"), str):
            groups[record["strategy"]].append(record)
    output = []
    for strategy in sorted(groups):
        rows = groups[strategy]
        # 版ごと・銘柄ごとの系列。銘柄を混ぜると、片方の悪化がもう片方に隠れる
        runs: dict[str, dict[str | None, tuple[dict, int, int]]] = {}
        hashes = []
        for row in rows:
            base = row.get("base") if isinstance(row.get("base"), str) else ""
            series = runs.setdefault(base, {})
            pairs = row.get("pairs")
            if pairs:
                # この試行に無い銘柄の系列は切る (離れた試行どうしを続きと数えない)
                for key in [key for key in series if key not in pairs]:
                    del series[key]
                lengths = {pair: _extend_run(series, pair, pairs[pair]) for pair in sorted(pairs)}
            else:
                # 銘柄ごとの指標が無い試行は、どの銘柄の系列も切る
                lengths = {None: _extend_run(series, None, row)}
                for pair in [key for key in series if key is not None]:
                    del series[pair]
            entry = {"candidate": str(row.get("candidate") or "")[:12],
                     "base": base[:12], "verdict": str(row.get("verdict") or ""),
                     "monotone_run": max(lengths.values())}
            if len(lengths) > 1:
                entry["pair_runs"] = lengths
            hashes.append(entry)
        overlaps = [float(r["window_overlap"]) for r in rows
                    if type(r.get("window_overlap")) in (int, float)]
        attempts = len(rows)
        output.append({"strategy": strategy, "attempts": attempts,
                       "by_candidate_hash": hashes,
                       "not_submitted_share": (sum(bool(r.get("not_submitted")) for r in rows)
                                               / attempts if attempts else 0.0),
                       "unavailable_rate": (sum(r.get("verdict") == "unavailable" for r in rows)
                                            / attempts if attempts else 0.0),
                       "window_overlap": {"mean": fmean(overlaps) if overlaps else None,
                                          "n": len(overlaps)}})
    return output


def monitor_summary(conn: sqlite3.Connection) -> list[dict]:
    """baseline / candidate 行と approval の比較 snapshot から親専有の schema を作る。"""
    approvals = []
    for row in conn.execute("SELECT id,status,payload_json FROM approval_requests ORDER BY id"):
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError, RecursionError):
            continue
        if isinstance(payload, dict) and isinstance(payload.get("content_hash"), str):
            approvals.append((row["id"], row["status"], payload))
    by_candidate = {}
    approved = set()
    for approval_id, status, payload in approvals:
        baseline = payload.get("baseline")
        if isinstance(baseline, dict) and isinstance(baseline.get("comparison"), dict):
            by_candidate[payload["content_hash"]] = (payload, baseline["comparison"])
        if status == "approved":
            approved.add(payload["content_hash"])

    records = []
    seen = set()
    rows = conn.execute(
        "SELECT b.plugin_ref,b.content_hash,b.ref_content_hash,b.mission_id,b.mission_outcome,"
        "b.pair,b.period_start,b.period_end,c.metrics_json FROM backtest_runs b "
        "LEFT JOIN backtest_runs c ON c.mission_id=b.mission_id "
        "AND c.variant='candidate' AND c.scope='holdout_gate' "
        "AND c.content_hash=b.ref_content_hash AND c.pair=b.pair "
        "WHERE b.variant='baseline' AND b.scope='holdout_gate' "
        "ORDER BY b.mission_id,b.id").fetchall()
    keyed = {}
    for row in rows:
        key = (row["mission_id"], row["ref_content_hash"])
        keyed.setdefault(key, []).append(row)
    windows = _adoption_windows(conn, {row["content_hash"] for row in rows
                                       if row["content_hash"] in approved})
    for key, group in keyed.items():
        first = group[0]
        payload, comparison = by_candidate.get(first["ref_content_hash"], ({}, {}))
        verdict = comparison.get("verdict") if comparison else first["mission_outcome"]
        pairs: dict[str, dict] = {}
        for row in group:
            pairs.setdefault(row["pair"], _metric_values(row["metrics_json"]))
        overlaps = []
        for row in group:
            window = windows.get((row["content_hash"], row["pair"]))
            overlap = _window_overlap(row["period_start"], row["period_end"], window)
            if overlap is not None:
                overlaps.append(overlap)
        seen.add(first["ref_content_hash"])
        records.append((first["mission_id"] or 0, {
            "strategy": _strategy_name(first["plugin_ref"]),
            "candidate": first["ref_content_hash"], "base": first["content_hash"],
            "verdict": verdict, "not_submitted": not payload,
            "pairs": pairs,
            "window_overlap": fmean(overlaps) if overlaps else None}))
    for approval_id, _status, payload in approvals:
        candidate = payload["content_hash"]
        baseline = payload.get("baseline")
        comparison = baseline.get("comparison") if isinstance(baseline, dict) else None
        if (candidate in seen or not isinstance(comparison, dict)
                or comparison.get("verdict") != "unavailable"
                or not isinstance(payload.get("name"), str)):
            continue
        seen.add(candidate)
        base = baseline.get("base_content_hash")
        records.append((payload["mission_id"] if type(payload.get("mission_id")) is int
                        else approval_id, {
            "strategy": payload["name"], "candidate": candidate,
            "base": base if isinstance(base, str) else "", "verdict": "unavailable",
            "not_submitted": False, "pf": None, "avg_r": None, "window_overlap": None}))
    records.sort(key=lambda item: item[0])
    return summarize_comparisons([record for _order, record in records])


def _metric_values(metrics_json: object) -> dict:
    try:
        metrics = json.loads(metrics_json) if metrics_json else {}
    except (TypeError, ValueError):
        metrics = {}
    if not isinstance(metrics, dict):
        metrics = {}
    return {key: metrics.get(key) for key in ("pf", "avg_r", "replay_rules")}


def _strategy_name(plugin_ref: object) -> str | None:
    return PurePosixPath(plugin_ref).name if isinstance(plugin_ref, str) else None


_ADOPTION_CHUNK = 500


def _adoption_windows(conn: sqlite3.Connection, hashes: set[str]
                      ) -> dict[tuple[str, str], tuple[datetime, datetime]]:
    """承認済みの版が採用時に通った holdout の期間を (版, pair) ごとに一括で読む。
    記録が無い、または期間が読めない組は含めない。同じ組が複数あれば最新の行。
    再評価の行 (採用後に別の期間で評価し直したもの) は採用時の期間ではないので読まない。"""
    ordered = sorted(hashes)
    found: dict[tuple[str, str], tuple[datetime, datetime]] = {}
    for start in range(0, len(ordered), _ADOPTION_CHUNK):
        chunk = ordered[start:start + _ADOPTION_CHUNK]
        marks = ",".join("?" * len(chunk))
        rows = conn.execute(
            "SELECT content_hash,pair,period_start,period_end FROM backtest_runs "
            "WHERE variant='candidate' AND scope='holdout_gate' "
            "AND (mission_outcome IS NULL OR mission_outcome <> 'reevaluation') "
            f"AND content_hash IN ({marks}) ORDER BY id", chunk).fetchall()
        for row in rows:
            try:
                found[(row["content_hash"], row["pair"])] = (
                    datetime.fromisoformat(row["period_start"]),
                    datetime.fromisoformat(row["period_end"]))
            except (TypeError, ValueError):
                # 最新の行が読めない組は、古い行にさかのぼらず記録なしとして扱う。
                found.pop((row["content_hash"], row["pair"]), None)
    return found


def _window_overlap(start: object, end: object,
                    adopted: tuple[datetime, datetime] | None) -> float | None:
    """比較に使った holdout 期間のうち、配備中の版の採用時 holdout 期間と重なる割合。"""
    if adopted is None or not isinstance(start, str) or not isinstance(end, str):
        return None
    try:
        current = (datetime.fromisoformat(start), datetime.fromisoformat(end))
        total = (current[1] - current[0]).total_seconds()
        overlap = (min(current[1], adopted[1]) - max(current[0], adopted[0])).total_seconds()
    except (TypeError, ValueError):
        return None
    return max(0.0, overlap) / total if total > 0 else None


MONITOR_SECTION_TITLE = "Baseline monitoring"
_MONITOR_MAX_STRATEGIES = 20
_MONITOR_MAX_HASHES = 20


def render_monitor_section(rows: list[dict]) -> str:
    """親専有レポートの末尾節の本文。この mission 自身は含まない (終端 tx の前に読むため)。"""
    lines = ["Counts cover missions committed before this one.", ""]
    if not rows:
        lines.append("No comparison attempts recorded.")
    for row in rows[:_MONITOR_MAX_STRATEGIES]:
        overlap = row["window_overlap"]
        mean = "null" if overlap["mean"] is None else f"{overlap['mean']:.3f}"
        lines.append(
            f"- {row['strategy']}: attempts={row['attempts']} "
            f"not_submitted_share={row['not_submitted_share']:.3f} "
            f"unavailable_rate={row['unavailable_rate']:.3f} "
            f"window_overlap mean={mean} n={overlap['n']}")
        for item in row["by_candidate_hash"][-_MONITOR_MAX_HASHES:]:
            by_pair = " ".join(f"{pair}={n}" for pair, n in item.get("pair_runs", {}).items())
            lines.append(f"  - candidate={item['candidate']} base={item['base']} "
                         f"verdict={item['verdict']} monotone_run={item['monotone_run']}"
                         + (f" ({by_pair})" if by_pair else ""))
    return "\n".join(lines)
