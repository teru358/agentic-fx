"""再評価の依頼の表示。承認の詳細 (ctl / shell / web / 承認カード) の材料と固定文言。

web と承認カードは afx-ops (別 package) が応答の `reevaluation` から描く。ここで作る
view は数値だけの構造で、文字列は持たない。表示の文言 (却下の結果の 5 形など) の
正本はこの module で、shell と ctl はここから読む。
"""
from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable

from agentic_fx.backtest.timeframes import TF_MINUTES
from agentic_fx.loops import approval_facts
from agentic_fx import metric_words
from agentic_fx.backtest.metrics import (FREQUENCY_DISPLAY_KEYS, SPREAD_METRIC_KEYS,
                                          SPREAD_TIME_KEYS)

ORIGIN = "reevaluation"
SOURCES = ("payload", "run", "unknown")
SCOPES = ("in_sample", "holdout")
METRIC_KEYS = ("pf", "trades", "avg_r", "max_drawdown")

STALE_TEXT = ("依頼が古いため無効にしました。配備は変えていません。"
              "再評価をやり直してください")
EPOCH_TEXT = "履歴が変わったため決定していません"
CONFIRMED_TEXT = "再評価の結果で承認の根拠を差し替えました (配備は変わりません)"
REJECT_TEXT = {
    "done": "却下し、配備を停止しました",
    "needs_retry": ("却下しました。取引は止まりましたが symlink を外せていません。"
                    "`afx plugin disable {name}` で完了してください"),
    "foreign": ("却下しました。取引は止まりましたが plugins/{name} が想定と違うため"
                "外していません。確認してください"),
}
STOP_HINT = "配備を止めるなら `afx plugin disable {name}`"
STALE_STOP_TEXT = STALE_TEXT + "。" + STOP_HINT
EPOCH_STOP_TEXT = EPOCH_TEXT + "。" + STOP_HINT
RULES_NOTE = "規則が違う比較です (前回は今と違う再生の規則で評価)"
PERIOD_SAME, PERIOD_DIFFERS, PERIOD_UNKNOWN = "same", "differs", "unknown"
PERIOD_NOTE = {PERIOD_DIFFERS: "(期間が違う比較です)", PERIOD_UNKNOWN: "(期間は比べられません)"}
_DB_SCOPES = {"in_sample": "in_sample", "holdout": "holdout_gate"}
_SOURCE_TEXT = {"payload": "承認時の記録", "unknown": "不明"}


def reject_warning(name: str, verb: str = "却下") -> str:
    """再評価の依頼を却下する前に見せる文。"""
    return f"{verb}すると strategy {name} の配備を停止します (position は保護を続けます)"


def deploy_phase(conn: sqlite3.Connection, payload: dict, decided_at: str | None) -> str | None:
    """却下が作った配備停止の op の今の段階 (intent / done / needs_retry / foreign)。
    op は却下と同じ tx・同じ時刻で作られるので、決定時刻と作成時刻の一致で結ぶ。"""
    if decided_at is None:
        return None
    row = conn.execute(
        "SELECT phase FROM plugin_deploy_ops WHERE op_kind='disable_symlink' AND name=? "
        "AND subject_content_hash=? AND subject_artifact_hash=? AND approval_id IS ? "
        "AND created_at=? ORDER BY op_id DESC LIMIT 1",
        (payload.get("name"), payload.get("content_hash"), payload.get("artifact_hash"),
         payload.get("reevaluates_approval_id"), decided_at)).fetchone()
    return None if row is None else row[0]


def reject_text(name: str, deploy_phase: str | None) -> str | None:
    """却下の結果 (停止の段階) の文言。知らない段階は None。"""
    tail = REJECT_TEXT.get(deploy_phase)
    return None if tail is None else tail.format(name=name)


def _number(value: object) -> bool:
    return (type(value) is int) or (type(value) is float and math.isfinite(value))


def _pick(metrics: object) -> dict | None:
    if not isinstance(metrics, dict):
        return None
    picked = {key: metrics[key] for key in METRIC_KEYS if _number(metrics.get(key))}
    picked.update({key: metrics[key] for key in SPREAD_METRIC_KEYS
                   if _number(metrics.get(key))
                   or (key in SPREAD_TIME_KEYS and isinstance(metrics.get(key), str))})
    picked.update({key: metrics[key] for key in FREQUENCY_DISPLAY_KEYS
                   if type(metrics.get(key)) is int and metrics[key] >= 0})
    return picked


def _pair_metrics(value: object, pair: str, pair_count: int) -> object:
    if not isinstance(value, dict) or not value:
        return None
    if "trades" in value:
        return value if pair_count == 1 else None
    return value.get(pair)


def _run_period(conn: sqlite3.Connection, run_id: object) -> tuple | None:
    """記録された評価期間。端は評価時刻とともに分単位で動くので、UTC の日付で比べる。"""
    if type(run_id) is not int:
        return None
    row = conn.execute("SELECT period_start, period_end FROM backtest_runs WHERE id=?",
                       (run_id,)).fetchone()
    return None if row is None else (str(row[0])[:10], str(row[1])[:10])


def _previous_run_id(conn: sqlite3.Connection, payload: dict, approval, pair: str,
                     scope: str) -> object:
    """前回の承認が根拠にした行の id。前回が再評価なら payload の記録、通常の承認なら
    承認時の gate の行のうち、依頼より前に書かれた最後の 1 行。"""
    if approval is None:
        return None
    try:
        before = json.loads(approval["payload_json"])
        if "run_ids" in before:
            return before["run_ids"][scope][pair]
        row = conn.execute(
            "SELECT id FROM backtest_runs WHERE scope=? AND variant='candidate' "
            "AND mission_outcome='approval' AND issued_by='harness' AND content_hash=? "
            "AND pair=? AND source=? AND base_interval=? "
            "AND julianday(created_at)<=julianday(?) ORDER BY id DESC LIMIT 1",
            (_DB_SCOPES[scope], before.get("content_hash"), pair,
             before.get("eval_source") or payload.get("eval_source"),
             before.get("base_interval") or payload.get("base_interval"),
             approval["created_at"])).fetchone()
    except (TypeError, ValueError, KeyError):
        return None
    return None if row is None else row[0]


def _compare_periods(conn: sqlite3.Connection, payload: dict, approval, pairs: list) -> str:
    """どれか 1 つでも違えば違う。全部を比べられて同じときだけ同じ。"""
    run_ids = payload.get("run_ids")
    found = []
    for pair in pairs:
        for scope in SCOPES:
            try:
                current = _run_period(conn, run_ids[scope][pair])
            except (TypeError, KeyError):
                current = None
            before = _run_period(conn, _previous_run_id(conn, payload, approval, pair, scope))
            found.append(None if current is None or before is None else current != before)
    if any(found):
        return PERIOD_DIFFERS
    return PERIOD_SAME if found and None not in found else PERIOD_UNKNOWN


def build_view(conn: sqlite3.Connection, payload: dict) -> dict | None:
    """再評価の依頼の payload から、表示の材料を作る。再評価でなければ None。"""
    if payload.get("candidate_origin") != ORIGIN:
        return None
    pairs = payload.get("pairs")
    if not (isinstance(pairs, list) and all(isinstance(p, str) for p in pairs)):
        pairs = []
    previous = payload.get("previous") if isinstance(payload.get("previous"), dict) else {}
    previous_id = previous.get("approval_id")
    if type(previous_id) is not int:
        previous_id = payload.get("reevaluates_approval_id")
    previous_id = previous_id if type(previous_id) is int else None
    previous_at = None
    row = None
    if previous_id is not None:
        row = conn.execute(
            "SELECT decided_at, created_at, payload_json FROM approval_requests WHERE id=?",
            (previous_id,)).fetchone()
        if row is not None:
            previous_at = row["decided_at"] or row["created_at"]
    rows = []
    previous_rules = set()
    for pair in pairs:
        for scope in SCOPES:
            before = (previous.get(scope) or {}).get(pair) if isinstance(
                previous.get(scope), dict) else None
            before = before if isinstance(before, dict) else {}
            metrics = _pick(before.get("metrics"))
            if isinstance(before.get("metrics"), dict):
                previous_rules.add(before["metrics"].get("replay_rules"))
            source = before.get("source") if before.get("source") in SOURCES else "unknown"
            run_id = before.get("run_id")
            rows.append({
                "pair": pair, "scope": scope,
                "previous": {"metrics": metrics,
                             "source": source if metrics is not None else "unknown",
                             "run_id": (run_id if type(run_id) is int and metrics is not None
                                        and source == "run" else None)},
                "current": _pick(_pair_metrics(payload.get(scope), pair, len(pairs)))})
    name = payload.get("name")
    eval_now = payload.get("eval_now")
    timeframe = payload.get("eval_timeframe")
    return {
        "name": name if isinstance(name, str) else None,
        "reevaluates_approval_id": previous_id,
        "previous_at": previous_at if isinstance(previous_at, str) else None,
        "eval_now": eval_now if isinstance(eval_now, str) else None,
        # 前回の指標の再生の規則 (印なしは旧規則) が今回と違うか
        "rules_differ": bool(previous_rules - {payload.get("replay_rules")}),
        "period": _compare_periods(conn, payload, row, pairs),
        # 古い成績の期間を足の数から概算するために使う
        **({"eval_timeframe": timeframe}
           if type(timeframe) is str and timeframe in TF_MINUTES else {}),
        "rows": rows}


def _rounded(value: object) -> str | None:
    """int はそのまま、有限の float は有効 4 桁。数でなければ None。"""
    if type(value) is int:
        return str(value)
    if type(value) is float and math.isfinite(value):
        return f"{value:.4g}"
    return None


def _cells(metrics: dict | None, eval_timeframe: object = None, *,
           frequency: bool = True) -> str:
    if metrics is None:
        return "不明"
    cells = [f"{key}={approval_facts.num_text(_rounded(metrics.get(key)))}"
             for key in METRIC_KEYS]
    coverage = metric_words.spread_short(metrics)
    if coverage is not None:
        cells.append(coverage)
    if frequency:
        cells += metric_words.frequency_items(metrics, eval_timeframe)
    return " ".join(cells)


def row_text(row: dict, eval_timeframe: object = None, *, frequency: bool = True) -> str:
    before = row.get("previous") if isinstance(row.get("previous"), dict) else {}
    metrics = before.get("metrics") if isinstance(before.get("metrics"), dict) else None
    if metrics is None:
        before_text = "不明"
    else:
        origin = (f"run #{before['run_id']}"
                  if before.get("source") == "run" and type(before.get("run_id")) is int
                  else _SOURCE_TEXT.get(before.get("source"), "不明"))
        before_text = f"{_cells(metrics, eval_timeframe, frequency=frequency)} ({origin})"
    current = row.get("current")
    now = (_cells(current, eval_timeframe, frequency=frequency)
           if isinstance(current, dict) else "-")
    return (f"{approval_facts.display_text(row.get('pair'))} "
            f"{approval_facts.display_text(row.get('scope'))}: "
            f"前回 {before_text} → 今回 {now}")


def lines(view: object, when: Callable[[str], str], *, frequency: bool = True) -> list[str]:
    """承認の詳細に足す行。`when` は ISO の時刻を利用者 tz の表記にする。
    `frequency` を偽にすると、比較の行から取引の頻度と偏りを外す (画面の数に上限がある面)。"""
    if not isinstance(view, dict):
        return []
    previous_id = view.get("reevaluates_approval_id")
    head = "再評価" + (f" (前回の承認 #{previous_id})" if type(previous_id) is int else "")
    previous_at, eval_now = view.get("previous_at"), view.get("eval_now")
    out = [head, "コード変更なし。承認すると承認の根拠だけを差し替え、配備は変わりません"]
    name = view.get("name")
    if isinstance(name, str):
        out.append(reject_warning(approval_facts.display_text(name)))
    out.append("評価時点: 前回 "
               + (when(previous_at) if isinstance(previous_at, str) else "-")
               + " / 今回 " + (when(eval_now) if isinstance(eval_now, str) else "-")
               + (" " + note if (note := PERIOD_NOTE.get(view.get("period"))) else ""))
    if view.get("rules_differ") is True:
        out.append(RULES_NOTE)
    for row in view.get("rows") or []:
        if isinstance(row, dict):
            out.append(row_text(row, view.get("eval_timeframe"), frequency=frequency))
    return out
