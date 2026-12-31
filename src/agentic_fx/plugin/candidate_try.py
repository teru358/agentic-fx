"""人の戦略の候補を、提出の前に in-sample の期間だけで試す。

期間は指定できない。holdout の再生は呼ばず、記録は人の backtest の行
(`params` の `try`) として残す。plugin の lock は取らず、走らせた後に候補と指標の版を
取り直して、途中で変わっていれば何も記録しない。
"""
from __future__ import annotations

import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from agentic_fx.backtest import eval_input as eval_inputs
from agentic_fx.backtest import excess, history_evidence, holdout
from agentic_fx.backtest.metrics import sample_floor
from agentic_fx.backtest.runner import ReplayAbandoned
from agentic_fx.plugin import (
    excess_payload, loader, strategy_adapter, strategy_gate, switch,
)
from agentic_fx.plugin.resolve import IndicatorResolutionError, resolve_indicator_deps
from agentic_fx.plugin.sandbox import SandboxError
from agentic_fx.store import backtest_runs
from agentic_fx.tools import plugin_loader as tools_plugin_loader

TRY_SECONDS = 600

_METRIC_KEYS = ("trades", "win_rate", "pf", "avg_r", "max_drawdown")


class TryRefused(Exception):
    """試さない、または試した結果を出さない。文は利用者にそのまま見せる。"""


class TryNotEvaluated(Exception):
    """環境が原因で候補を評価していない。"""


class TryAborted(Exception):
    """期限切れか中断。何も記録していない。"""


_CHANGED = ("試している間に候補か指標の版が変わりました。もう一度実行してください "
            "(記録していません)")


def run_try(conn: sqlite3.Connection, *, root: Path, name: str, settings,
            now: datetime, deadline: float,
            interrupted: Callable[[], bool] = lambda: False,
            clock: Callable[[], float] = time.monotonic) -> dict:
    """`plugins/_human/<name>` の戦略を宣言した全 pair で試し、出力の dict を返す。

    `deadline` は `clock` の値。失敗したときは `backtest_runs` に何も書かない。"""

    def should_stop() -> bool:
        return interrupted() or clock() >= deadline

    def check_stop() -> None:
        if interrupted():
            raise TryAborted("中断しました (記録していません)")
        if clock() >= deadline:
            raise TryAborted(
                f"期限 ({TRY_SECONDS // 60} 分) を過ぎたので止めました (記録していません)")

    # path を組む前に確かめる。文は submit の名前の拒否と同じにする
    if not loader.is_canonical_plugin_name(name):
        raise TryRefused(f"invalid plugin name for lock: {name!r}")
    plugins_dir = root / "plugins"
    candidate_dir = plugins_dir / "_human" / name
    meta, content_hash, artifact_hash = switch.inspect_candidate(
        candidate_dir, name=name, settings=settings, enter_stage=lambda _stage: None)
    if meta.kind != "strategy":
        raise TryRefused(
            f"plugin {name!r} の kind は {meta.kind!r} です。try は kind=strategy だけが"
            f"対象です。指標は `afx plugin submit --from _human {name}` を使ってください")

    # 取引できない pair の再生は注文が全部断られ、取引 0 と区別できない
    untradable = [pair for pair in meta.pairs if pair not in settings.pairs]
    if untradable:
        raise TryRefused(
            f"plugin {name!r}: pair {', '.join(untradable)} は取引できません "
            f"(取引できる pair: {', '.join(settings.pairs)})。"
            "config.yaml の pairs を直してください")

    def resolve():
        inventory = tools_plugin_loader.approved_plugins(
            conn, plugins_dir, settings=settings)
        return resolve_indicator_deps(
            meta, inventory.inventory, settings=settings, pin_mode="require")

    def unchanged() -> bool:
        try:
            return (switch.hashes_of(candidate_dir) == (content_hash, artifact_hash)
                    and resolve() == resolved)
        except Exception:  # 読み直せない候補も、始めと同じとは言えない
            return False

    try:
        resolved = resolve()
    except IndicatorResolutionError as exc:
        raise TryRefused(str(exc)) from exc
    dataset = settings.backtest.dataset()
    if dataset.unconfigured:
        raise TryRefused(
            f"plugin {name!r}: 履歴源が設定されていません "
            "(backtest.eval_source を mt5 か対応履歴源にしてください)")

    check_stop()
    try:
        rows, pairs, history_epoch = _replay(
            conn, root=root, name=name, meta=meta, resolved=resolved,
            dataset=dataset, settings=settings, now=now,
            should_stop=should_stop, check_stop=check_stop)
        check_stop()
        if not unchanged():
            raise TryRefused(_CHANGED)
    except (TryRefused, TryNotEvaluated, TryAborted):
        raise
    except (ReplayAbandoned, excess.MeasureAbandoned):
        check_stop()
        raise
    except Exception as exc:
        check_stop()
        if not unchanged():
            raise TryRefused(_CHANGED) from exc
        if isinstance(exc, SandboxError):
            if exc.code == "sandbox_unavailable":
                raise TryNotEvaluated(f"plugin {name!r}: {exc}") from exc
            raise TryRefused(f"plugin {name!r}: {exc}") from exc
        if isinstance(exc, holdout.ReferenceHistoryMissingError):
            raise TryRefused(
                f"plugin {name!r}: strategy not evaluable ({exc})") from exc
        if isinstance(exc, eval_inputs.CAPTURE_ERRORS):
            raise TryNotEvaluated(str(exc)) from exc
        raise

    try:
        _save(conn, rows, check_stop)
    except (sqlite3.Error, OSError) as exc:
        raise TryNotEvaluated(f"記録できませんでした: {exc}") from exc

    eval_timeframe = strategy_gate._eval_timeframe(meta.timeframe)
    declared = strategy_gate.declared_directions(meta)
    return excess_payload.json_safe({
        "name": name,
        "content_hash": content_hash,
        "timeframe": eval_timeframe,
        "directions": declared,
        "pairs": pairs,
        "tried_versions": excess_payload._tried_versions(
            conn, pairs=list(meta.pairs), timeframe=eval_timeframe,
            content_hash=content_hash, pending_rows=()),
        "holdout_seen": holdout_seen(conn, name),
        "period": {row["pair"]: {"start": row["period"][0].isoformat(),
                                 "end": row["period"][1].isoformat()}
                   for row in rows},
        "history_epoch": history_epoch,
        "settings_hash": rows[0]["settings_hash"],
    })


def _replay(conn, *, root: Path, name: str, meta, resolved, dataset, settings,
            now: datetime, should_stop, check_stop) -> "tuple[list[dict], dict, str]":
    """固定した履歴で pair ごとに再生して比べる。

    保存する行・出力の `pairs`・履歴の修復の世代を返す。"""
    eval_timeframe = strategy_gate._eval_timeframe(meta.timeframe)
    rows: list[dict] = []
    metrics: dict[str, dict] = {}
    directions: dict[str, dict] = {}
    comparisons: dict[str, dict] = {}
    with eval_inputs.capture(
            conn, eval_now=now,
            no_bars_path=history_evidence.no_bars_path(root)) as fixed:
        history = fixed.connect()
        try:
            check_stop()
            holdout.require_reference_history(history, dataset, resolved)
            # in-sample の終わりが提出の検査と同じになるよう、評価の時刻は同じ関数で決める
            _evidence, _failure, eval_now = strategy_gate._check_history(
                history, dataset=dataset, pairs=list(meta.pairs), now=now,
                settings=settings, fn=None, no_bars_path=fixed.no_bars_path)
            for pair in meta.pairs:
                check_stop()
                proposals: list[dict] = []
                saved: list[dict] = []
                by_direction: list[dict] = []
                source = strategy_gate.ProposalRecorder(
                    strategy_adapter.build_intent_source(
                        meta, conn=history, pair=pair, dataset=dataset,
                        settings=settings, resolved=resolved,
                        should_stop=should_stop),
                    pair=pair, sink=proposals)
                try:
                    metrics[pair] = holdout.run_in_sample(
                        settings, history_conn=history, symbol=pair, dataset=dataset,
                        intent_source=source, eval_timeframe=eval_timeframe,
                        plugin_ref=f"plugins/_human/{name}",
                        content_hash=meta.content_hash, kind="strategy", now=eval_now,
                        record_fn=saved.append,
                        direction_metrics_fn=by_direction.append,
                        should_stop=should_stop)
                finally:
                    source.close()
                directions[pair] = by_direction[0]
                comparisons[pair] = strategy_gate.measure_in_sample_excess(
                    proposals, history_conn=history, settings=settings,
                    dataset=dataset, pair=pair, eval_timeframe=eval_timeframe,
                    eval_now=eval_now, content_hash=meta.content_hash,
                    should_stop=should_stop)
                row = dict(saved[0])
                del row["scope"]
                row["params"] = {**row["params"], "try": 1}
                rows.append(row)
        finally:
            history.close()
        epoch = fixed.repair_generation

    short = dict(sample_floor(metrics, meta.pairs).short)
    failed = strategy_gate.floor_fail_items(metrics, settings=settings, scope="in_sample")
    pairs = {}
    for pair in meta.pairs:
        conditions = [item.message for item in failed if item.pair == pair]
        if pair in short:
            floor = "few_trades"
            conditions = [f"insufficient_trades:{short[pair]}", *conditions]
        else:
            floor = "not_met" if conditions else "met"
        pairs[pair] = {
            **{key: metrics[pair].get(key) for key in _METRIC_KEYS},
            "by_direction": directions[pair],
            "floor": floor,
            "floor_conditions": conditions,
            "vs_unconditional": comparisons[pair],
        }
    return rows, pairs, epoch


def _save(conn: sqlite3.Connection, rows: list[dict], check_stop) -> None:
    """全部の pair の行を 1 つの transaction で書く。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 書き込みの lock を待つ間に期限が過ぎることがある
        check_stop()
        for row in rows:
            backtest_runs.save_human_run(conn, commit=False, **row)
        check_stop()
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def holdout_seen(conn: sqlite3.Connection, name: str) -> int:
    """この名前で提出の検査が holdout まで進んだ版の数。再評価は数えない。"""
    return conn.execute(
        "SELECT COUNT(DISTINCT content_hash) FROM backtest_runs "
        "WHERE scope='holdout_gate' AND variant='candidate' AND mission_id IS NULL "
        "AND plugin_ref=? AND COALESCE(mission_outcome,'')!='reevaluation'",
        (f"plugins/{name}",)).fetchone()[0]
