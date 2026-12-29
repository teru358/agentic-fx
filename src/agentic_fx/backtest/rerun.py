"""`afx backtest rerun` — run に残した入力で回し直し、前の結果と並べて出す。

本番の DB は読取だけに開き、何も保存しない。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from agentic_fx._safe_error import safe_error_text
from agentic_fx.backtest import eval_input as eval_inputs
from agentic_fx.backtest.dataset import HistoryDataset
from agentic_fx.backtest.metrics import REPLAY_RULES, compute_metrics
from agentic_fx.backtest.runner import ReplayAccountError, run_replay
from agentic_fx.config import ConfigError, Settings, load_settings
from agentic_fx.plugin import loader as plugin_loader
from agentic_fx.plugin import sandbox as plugin_sandbox
from agentic_fx.plugin import strategy_adapter
from agentic_fx.plugin.resolve import ResolvedIndicator, ResolvedIndicatorSet, freeze_params
from agentic_fx.store.db import connect_observer_readonly


class Refused(Exception):
    """回し直せない理由 (利用者に出す文)。"""


def run_command(root: Path, run_id: int) -> int:
    try:
        return _rerun(Path(root), run_id)
    except Refused as exc:
        print(f"エラー: {exc}", file=sys.stderr)
    except ConfigError:
        print("エラー: config/settings.yaml を読めません (`afx check` で確かめてください)",
              file=sys.stderr)
    except plugin_sandbox.SandboxError as exc:
        print(f"エラー: plugin の実行に失敗しました (code={exc.code})", file=sys.stderr)
    except ReplayAccountError:
        print("エラー: 再生の口座状態が不正になりました", file=sys.stderr)
    except (ValueError, KeyError, OSError, sqlite3.Error,
            eval_inputs.HistorySnapshotError) as exc:
        print(f"エラー: {safe_error_text(exc)}", file=sys.stderr)
    return 1


def _rerun(root: Path, run_id: int) -> int:
    db_path = root / "data" / "agentic.db"
    if not db_path.is_file():
        raise Refused("DB がありません")
    conn = connect_observer_readonly(db_path)
    try:
        conn.row_factory = sqlite3.Row
        columns = {r[1] for r in conn.execute("PRAGMA table_info(backtest_runs)")}
        if "inputs_json" not in columns:
            raise Refused("この DB には入力の記録がありません (daemon を再起動して移行してください)")
        row = conn.execute("SELECT * FROM backtest_runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise Refused(f"run {run_id} はありません")
        if row["snapshot_id"] is None or row["inputs_json"] is None:
            raise Refused(f"run {run_id} は入力の記録なしです")
        if row["variant"] == "no_strategy":
            raise Refused("戦略なしの基準の行は再生していないので、回し直せません")
        inputs = json.loads(row["inputs_json"])
        settings = _recorded_settings(root, inputs["settings"])
        build = _intent_factory(root, row, inputs, settings)
        with eval_inputs.restore_saved(
                conn, row["snapshot_id"], data_dir=root / "data",
                eval_now=datetime.fromisoformat(inputs["eval_now"])) as fixed:
            history = fixed.connect()
            try:
                results = [_replay(row, settings, build, history) for _ in range(2)]
            finally:
                history.close()
        previous = json.loads(row["metrics_json"])
    finally:
        conn.close()
    return _report(run_id, inputs, previous, results)


def _recorded_settings(root: Path, recorded: dict) -> Settings:
    """今の設定の上に、記録した値を重ねる。"""
    values = load_settings(root / "config" / "settings.yaml").model_dump()
    for key, value in recorded.items():
        if key == "worker":
            values[key] = {**values[key], **value}
        else:
            values[key] = value
    values["datafeed"] = eval_inputs.loadable_datafeed(values["datafeed"])
    return Settings.model_validate(values)


def _plugin_dirs(root: Path):
    plugins = root / "plugins"
    for pattern in ("*", ".versions/*/*", "_archive/*/*", "_human/*", "_staging/*/*"):
        yield from (path for path in sorted(plugins.glob(pattern)) if path.is_dir())


def _find_plugin(root: Path, name: str, content_hash: str):
    for path in _plugin_dirs(root):
        try:
            meta = plugin_loader._discover_one(path, name)
        except (OSError, ValueError):
            continue
        if meta is not None and meta.content_hash == content_hash:
            return meta
    return None


def _intent_factory(root: Path, row, inputs: dict, settings):
    """再生 1 回ごとの intent source を作る関数を返す。"""
    if row["kind"] == "proposals":
        from agentic_fx.backtest.cli import _load_proposals, _ProposalIntentSource

        path = Path(row["plugin_ref"])
        if not path.is_file() or hashlib.sha256(
                path.read_bytes()).hexdigest() != row["content_hash"]:
            raise Refused("提案ファイルが残っていないか、中身が変わっています")
        proposals = _load_proposals(path)
        return lambda history: _ProposalIntentSource(proposals)
    name = row["plugin_ref"].rsplit("/", 1)[-1]
    meta = _find_plugin(root, name, row["content_hash"])
    if meta is None:
        raise Refused(f"候補 '{name}' の当時の版が残っていません")
    plugin_sandbox.check_source(meta.path / "plugin.py")
    items = []
    for dep in (inputs.get("intent") or {}).get("indicator_deps", []):
        found = _find_plugin(root, dep["plugin_name"], dep["content_hash"])
        if found is None:
            raise Refused(f"指標 '{dep['plugin_name']}' の当時の版が残っていません")
        plugin_sandbox.check_source(found.path / "plugin.py")
        items.append(ResolvedIndicator(
            alias=dep["alias"], plugin_name=dep["plugin_name"],
            plugin_py=found.path / "plugin.py", content_hash=dep["content_hash"],
            params=freeze_params(dep["params"]), max_bars=dep["max_bars"],
            outputs=tuple(dep["outputs"]), pinned=False, symbol_mode=dep["symbol_mode"],
            literal_symbol=dep["symbol"], timeframe=dep["timeframe"],
            max_age_seconds=dep["max_age_seconds"], frame_id=dep["frame_id"]))
    resolved = ResolvedIndicatorSet(
        inventory_root=root / "plugins", items=tuple(items), all_pinned=False)
    dataset = HistoryDataset(row["source"], row["base_interval"])
    return lambda history: strategy_adapter.build_intent_source(
        meta, conn=history, pair=row["pair"], dataset=dataset, settings=settings,
        resolved=resolved)


def _replay(row, settings, build, history) -> dict:
    source = build(history)
    try:
        result = run_replay(
            settings, symbol=row["pair"],
            dataset=HistoryDataset(row["source"], row["base_interval"]),
            start=datetime.fromisoformat(row["period_start"]),
            end=datetime.fromisoformat(row["period_end"]),
            intent_source=source, eval_timeframe=row["timeframe"], history_conn=history)
    finally:
        close = getattr(source, "close", None)
        if close is not None:
            close()
    return json.loads(json.dumps(compute_metrics(result)))


def _report(run_id: int, inputs: dict, previous: dict, results: list[dict]) -> int:
    first, second = results
    then, now = inputs.get("env", {}), eval_inputs.environment()
    for key, value in now.items():
        if then.get(key) != value:
            print(f"違い: {key} 当時={then.get(key)} 今={value}")
    if inputs.get("replay_rules") != REPLAY_RULES:
        print(f"違い: replay_rules 当時={inputs.get('replay_rules')} 今={REPLAY_RULES}")
    print(f"run {run_id} の再実行")
    print("項目\t前\t今回")
    for key in sorted(set(previous) | set(first)):
        mark = "" if previous.get(key) == first.get(key) else "\t*"
        print(f"{key}\t{previous.get(key)}\t{first.get(key)}{mark}")
    if first != second:
        print("警告: 同じ入力の 2 回の結果が食い違います (入力だけでは決まらない plugin)")
        return 1
    return 0
