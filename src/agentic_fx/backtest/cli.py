"""人間 CLI — history import/compare/coverage、backtest run、analyze corr
(プラン 6 Task 11)。

Task 4-10 で実装済みの importer / runner / metrics / analysis 関数を配線
するだけの薄いアダプタ。発注系ロジックはここに書かない。

DB 解決契約 (レビュー裁定 codex M5): root は ``Path.cwd()`` (entry.py が渡す)、
DB は ``root / "data" / "agentic.db"`` (init 済みを要求 — 無ければ
``ensure_initialized`` が案内して ``SystemExit(2)``)。CLI が触るのは
この実 DB のみ — in-memory 再生 DB は ``run_replay`` 内部に閉じる。
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import signal
import sqlite3
import sys
import threading
import time
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from agentic_fx._safe_error import safe_error_text
from agentic_fx.loops.approval_facts import display_text
from agentic_fx.activity import ActivityLog
from agentic_fx.backtest import eval_input as eval_inputs
from agentic_fx.store import history_lease
from agentic_fx.backtest import history_evidence
from agentic_fx.backtest.analysis import coverage_report, corr_matrix
from agentic_fx.backtest.dataset import (
    UNCONFIGURED_SOURCE, ConversionHistoryMissingError, HistoryDataset,
    require_conversion_coverage)
from agentic_fx.backtest.holdout import (
    ReferenceHistoryMissingError, require_reference_history,
)
from agentic_fx.backtest.importer import import_dukascopy
from agentic_fx.backtest.metrics import compute_metrics
from agentic_fx.backtest.mt5_import import (
    _is_grid_aligned, check_import_size, compare_sources, effective_import_end, import_mt5)
from agentic_fx.store.history_import import (
    ImportOutcome, ImportTooLargeError, SeriesOutcome, summarize)
from agentic_fx.backtest import history_sync_cli
from agentic_fx.backtest import plugin_deploy_cli
from agentic_fx.backtest import rerun as backtest_rerun
from agentic_fx.backtest import time_repair
from agentic_fx.backtest.runner import ReplayAccountError, run_replay
from agentic_fx.config import ConfigError, load_env_file, load_settings
from agentic_fx.cli_surface import (HelpFormatter, argument_help, leaf_help, parser_description, parser_help,
                                    render_epilog, wrapped_choices_usage)
from agentic_fx.core import market_hours
from agentic_fx.core.contracts import Bar, Origin, TradeIntent
from agentic_fx.datafeed import history_request
from agentic_fx.datafeed.price_provider import history_symbols
from agentic_fx.datafeed.sources import BridgeTimeRuleMismatch, BridgeTimeUnverified
from agentic_fx.loops.verify_backend import VerifyBackendGateError
from agentic_fx.plugin.gate_pytest import GateEnvironmentError
from agentic_fx.plugin.history_git import HistoryGitError
from agentic_fx.plugin import candidate_try
from agentic_fx.plugin import loader as plugin_loader
from agentic_fx.plugin import sandbox as plugin_sandbox
from agentic_fx.plugin import strategy_adapter
from agentic_fx.plugin import strategy_gate
from agentic_fx.plugin import switch as plugin_switch
from agentic_fx.plugin import resolve as plugin_resolve
from agentic_fx.plugin.resolve import (
    IndicatorResolutionError, resolve_indicator_deps,
)
from agentic_fx.service import ensure_initialized
from agentic_fx.store import backtest_runs, history_import, ohlcv, signal_rescore
from agentic_fx.ops import approval_warnings, excess_view
from agentic_fx.store.db import connect, connect_existing_rw, connect_observer_readonly, init_db
from agentic_fx.store.history_fetch_lock import HistoryFetchBusy, history_fetch_lock
from agentic_fx.tools import plugin_loader as tools_plugin_loader

# analyze corr で --to 未指定時の in_sample_until (aware far-future 定数 —
# 上書き節 D 逐語)。人間の探索は期間自由なので実質「上限なし」を表す。
_NO_LIMIT = datetime(9999, 12, 28, tzinfo=timezone.utc)


def _surface_parser_kw(command: str, *, leaf: bool = False) -> dict:
    return {
        "help": leaf_help(command) if leaf else parser_help(command),
        "description": parser_description(command),
        "epilog": render_epilog(command),
        "formatter_class": HelpFormatter,
    }


def _parse_date(v: str) -> datetime:
    """``YYYY-MM-DD`` (時刻付き ISO も可) を aware UTC に変換する。

    日付のみ・時差なしの ISO 日時は UTC として解釈する。``Z`` / ``+00:00`` は
    aware UTC として受ける。それ以外の時差は黙って捨てず、UTC での指定を
    案内して拒否する。
    """
    parsed = datetime.fromisoformat(v)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    if parsed.utcoffset() != timedelta(0):
        raise argparse.ArgumentTypeError(
            f"{v!r} は UTC 以外の時差付きです。UTC (例: 2026-11-04T00:00 または "
            "2026-11-04T00:00Z) で指定してください")
    return parsed.astimezone(timezone.utc)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def register_subparsers(sub: "argparse._SubParsersAction") -> None:
    """entry.py の ``sub`` (top-level subparsers) に history/backtest/analyze
    を登録する。"""
    history = sub.add_parser("history", **_surface_parser_kw("history"))
    history_sub = history.add_subparsers(dest="history_command", required=True)

    imp = history_sub.add_parser("import", **_surface_parser_kw("history import", leaf=True))
    imp.add_argument("--source", choices=["dukascopy", "mt5"])
    imp.add_argument("--fill-spread", action="store_true", help="mt5 履歴の空の spread を埋める")
    imp.add_argument("--symbol", required=True,
                     help=argument_help("history import", "--symbol"))
    imp.add_argument("--from", dest="from_", type=_parse_date, required=True)
    imp.add_argument("--to", dest="to", type=_parse_date, required=True)
    imp.add_argument("--interval", choices=("1m", "5m", "15m"), default="1m")
    imp.add_argument("--max-requests", type=int, default=None,
                     help="dukascopy: 1 回で投げるリクエスト上限 (既定 500)。"
                          "相手は無料公開サービスなので 1 秒間隔で投げる — "
                          "長期取得は範囲を分けるか、この値を明示的に上げること")

    comp = history_sub.add_parser("compare", **_surface_parser_kw("history compare", leaf=True))
    comp.add_argument("--symbol", required=True)
    comp.add_argument("--interval", choices=("1m", "5m", "15m"), required=True)

    cov = history_sub.add_parser("coverage", **_surface_parser_kw("history coverage", leaf=True))
    cov.add_argument("--symbol", required=True,
                     help=argument_help("history coverage", "--symbol"))
    cov.add_argument("--timeframe", required=True)
    cov.add_argument("--source", required=True, choices=sorted(ohlcv.IMPORT_SOURCES))
    cov.add_argument("--base-interval", default="1m", choices=("1m", "5m", "15m"))
    cov.add_argument("--from", dest="from_", type=_parse_date, required=True)
    cov.add_argument("--to", dest="to", type=_parse_date, required=True)

    repair = history_sub.add_parser("repair-time", **_surface_parser_kw("history repair-time", leaf=True))
    repair.add_argument("--indicator-pending", choices=("keep", "invalidate"))
    repair.add_argument("--out", type=Path)
    repair.add_argument("--apply", action="store_true")
    repair.add_argument("--plan", type=Path)
    repair.add_argument("--confirm")

    rescore = history_sub.add_parser("rescore", **_surface_parser_kw("history rescore", leaf=True))
    rescore.add_argument("--yes", action="store_true", help="採点をやり直して保存する")

    history_sync_cli.register(history_sub, _surface_parser_kw)

    news = sub.add_parser("news", **_surface_parser_kw("news"))
    news_sub = news.add_subparsers(dest="news_command", required=True)
    news_sub.add_parser("list", **_surface_parser_kw("news list", leaf=True))
    add = news_sub.add_parser("add", **_surface_parser_kw("news add", leaf=True))
    add.add_argument("name", help="源の名前 (小文字・数字・ハイフン、先頭は小文字か数字、40 文字まで)")
    add.add_argument("url", help="取得先の URL。鍵を含む URL は `-` を渡して標準入力から読む")
    add.add_argument("--fetcher", choices=("feed", "web"), default="feed",
                     help="取得方式 (feed = RSS/Atom、web = ページ本文)")
    add.add_argument("--yes", action="store_true",
                     help="0 件のときの確認を省く (取得の失敗は越えない)")
    enable = news_sub.add_parser("enable", **_surface_parser_kw("news enable", leaf=True))
    enable.add_argument("name", help="源の名前")
    disable = news_sub.add_parser("disable", **_surface_parser_kw("news disable", leaf=True))
    disable.add_argument("name", help="源の名前")
    test = news_sub.add_parser("test", **_surface_parser_kw("news test", leaf=True))
    test.add_argument("name", help="源の名前")

    backtest = sub.add_parser("backtest", **_surface_parser_kw("backtest"))
    backtest_sub = backtest.add_subparsers(dest="backtest_command",
                                           required=True)
    run = backtest_sub.add_parser("run", **_surface_parser_kw("backtest run", leaf=True))
    run.add_argument("--symbol", required=True)
    run.add_argument("--source", required=True, choices=sorted(ohlcv.IMPORT_SOURCES))
    run.add_argument("--base-interval", default="1m", choices=("1m", "5m", "15m"))
    run.add_argument("--from", dest="from_", type=_parse_date, required=True)
    run.add_argument("--to", dest="to", type=_parse_date, required=True)
    # opus R2 M6: --proposal-file (既存の JSONL 提案列経路) と --plugin
    # (プラン 7 — strategy plugin を IntentSource として評価する経路) は
    # 相互排他 (どちらか一方が必須)。既存の proposal 経路の動作・保存契約
    # (kind="proposals") は変えない。
    source_group = run.add_mutually_exclusive_group(required=True)
    source_group.add_argument("--proposal-file")
    source_group.add_argument("--plugin", help="評価する strategy plugin の名前 "
                              "(<cwd>/plugins/<name>/)")
    run.add_argument("--timeframe", default=None)
    again = backtest_sub.add_parser("rerun", **_surface_parser_kw("backtest rerun", leaf=True))
    again.add_argument("run_id", type=int, help="backtest_runs の番号")

    analyze = sub.add_parser("analyze", **_surface_parser_kw("analyze"))
    analyze_sub = analyze.add_subparsers(dest="analyze_command",
                                         required=True)
    corr = analyze_sub.add_parser("corr", **_surface_parser_kw("analyze corr", leaf=True))
    corr.add_argument("--a", required=True,
                      help=argument_help("analyze corr", "--a"))
    corr.add_argument("--b", required=True,
                      help=argument_help("analyze corr", "--b"))
    corr.add_argument("--timeframe", required=True)
    corr.add_argument("--source", required=True, choices=sorted(ohlcv.IMPORT_SOURCES))
    corr.add_argument("--from", dest="from_", type=_parse_date, default=None)
    corr.add_argument("--to", dest="to", type=_parse_date, default=None)

    # plugin 承認フロー (プラン 7 Task 6): submit は pending 行を作るだけ、
    # bless は検証 + 即時承認 (人間 CLI からのみ — 改善ループには非露出)。
    plugin = sub.add_parser("plugin", **_surface_parser_kw("plugin"))
    plugin_sub = plugin.add_subparsers(dest="plugin_command", required=True)
    submit = plugin_sub.add_parser("submit", **_surface_parser_kw("plugin submit", leaf=True))
    submit.add_argument("name")
    submit.add_argument(
        "--from", dest="from_kind", choices=["_human"], default=None,
        help="'_human' なら plugins/_human/<name> の候補を submit する "
             "(P1 candidate_origin=human、プラン10 Task11)")
    try_parser = plugin_sub.add_parser("try", **_surface_parser_kw("plugin try", leaf=True))
    try_parser.add_argument("name")
    try_parser.add_argument(
        "--from", dest="from_kind", choices=["_human"], default=None,
        help="'_human' 必須 (plugins/_human/<name> の戦略を試す)")
    bless_parser = plugin_sub.add_parser("bless", **_surface_parser_kw("plugin bless", leaf=True))
    bless_parser.add_argument("name")
    bless_parser.add_argument(
        "--from", dest="from_kind", choices=["_human"], default=None,
        help="'_human' 必須 (裁定3: 指定なしは常に拒否 — materialize を案内)")
    materialize_parser = plugin_sub.add_parser(
        "materialize", **_surface_parser_kw("plugin materialize", leaf=True))
    materialize_parser.add_argument("name")
    lock_parser = plugin_sub.add_parser("lock", **_surface_parser_kw("plugin lock", leaf=True))
    lock_parser.add_argument("name")
    lock_parser.add_argument(
        "--from", dest="from_kind", choices=["_human"], default=None,
        help="'_human' 必須 (submit/bless と同じ --from 規約)")
    retire_parser = plugin_sub.add_parser("retire", **_surface_parser_kw("plugin retire", leaf=True))
    retire_parser.add_argument("name")
    retire_parser.add_argument("--force", action="store_true")
    retire_parser.add_argument("--dry-run", action="store_true")
    retire_parser.add_argument("--yes", action="store_true", help="確認を省略する")
    disable_parser = plugin_sub.add_parser("disable", **_surface_parser_kw("plugin disable", leaf=True))
    disable_parser.add_argument("name")
    disable_parser.add_argument("--revoke", action="store_true",
                                help="外す版の承認を取り消す (rejected を追記)")
    disable_parser.add_argument("--force", action="store_true",
                                help="依存 strategy を止めてでも続行する")
    disable_parser.add_argument("--dry-run", action="store_true")
    disable_parser.add_argument("--yes", action="store_true", help="確認を省略する")
    rollback_parser = plugin_sub.add_parser("rollback", **_surface_parser_kw("plugin rollback", leaf=True))
    rollback_parser.add_argument("name")
    rollback_parser.add_argument("--to", default=None, metavar="HASH",
                                 help="戻り先の版 (前方一致可。省略時は直前の版)")
    rollback_parser.add_argument("--revoke", action="store_true",
                                 help="外す版の承認を取り消す")
    rollback_parser.add_argument("--force", action="store_true",
                                 help="依存 strategy を止めてでも続行する")
    rollback_parser.add_argument(
        "--force-history-guard", action="store_true",
        help="履歴証跡の拒否だけを人間の判断で迂回する (--to に完全長 hash と --reason が必須。"
             "実行は監査記録に残る)")
    rollback_parser.add_argument("--reason", default=None, metavar="TEXT",
                                 help="--force-history-guard の理由 (人間が記入する)")
    rollback_parser.add_argument("--dry-run", action="store_true")
    rollback_parser.add_argument("--yes", action="store_true", help="確認を省略する")
    revoke_parser = plugin_sub.add_parser("revoke", **_surface_parser_kw("plugin revoke", leaf=True))
    revoke_parser.add_argument("name")
    revoke_parser.add_argument("--version", required=True, metavar="HASH",
                               help="取り消す版の content hash (`versions` の content=。前方一致可)")
    revoke_parser.add_argument("--dry-run", action="store_true")
    revoke_parser.add_argument("--yes", action="store_true", help="確認を省略する")
    reevaluate_parser = plugin_sub.add_parser(
        "reevaluate", **_surface_parser_kw("plugin reevaluate", leaf=True))
    reevaluate_parser.add_argument("name", nargs="?", default=None)
    reevaluate_parser.add_argument(
        "--all-deployed", action="store_true",
        help="配備中の strategy を名前順に全部評価し直す (<name> とは同時に指定できない)")
    reevaluate_parser.add_argument("--yes", action="store_true", help="確認を省略する")
    versions_parser = plugin_sub.add_parser("versions", **_surface_parser_kw("plugin versions", leaf=True))
    versions_parser.add_argument("name")
    list_parser = plugin_sub.add_parser("list", **_surface_parser_kw("plugin list", leaf=True))
    list_parser.add_argument("--kind", choices=("indicator", "strategy"), default=None)
    list_parser.add_argument(
        "--unused", action="store_true",
        help="使われていない指標だけを、停止の提案にできるかと一緒に表示する")
    plugin.usage = wrapped_choices_usage(plugin.prog, list(plugin_sub.choices))


# ---- history import ------------------------------------------------------


def _make_dukascopy_progress():
    """時間単位の進捗コールバック — 件数を間引いて表示する。"""
    state = {"n": 0}

    def _cb(_current: datetime) -> None:
        state["n"] += 1
        if state["n"] % 100 == 0:
            print(f"import: {state['n']} 時間分処理済み")

    return _cb


def _import_source(settings, args: argparse.Namespace) -> str:
    return args.source if args.source is not None else settings.backtest.eval_source


def _refuse_import(settings, args: argparse.Namespace) -> int | None:
    """引数・設定・時刻だけで分かる断り。理由を出して rc を返し、問題なければ None。"""
    source = _import_source(settings, args)
    if source == UNCONFIGURED_SOURCE:
        print("履歴源が設定されていません。--source を指定するか "
              "settings.yaml の backtest.eval_source を設定してください",
              file=sys.stderr)
        return 1
    if getattr(args, "fill_spread", False) and source != "mt5":
        print("--fill-spread は mt5 の履歴にのみ使えます", file=sys.stderr)
        return 1
    if source == "dukascopy" and args.interval != "1m":
        print("エラー: dukascopy import は interval=1m のみ対応しています",
              file=sys.stderr)
        return 2
    width_sec = {"1m": 60, "5m": 300, "15m": 900}[args.interval]
    if args.from_ >= args.to:
        print("エラー: --from は --to より前でなければなりません",
              file=sys.stderr)
        return 2
    if (not _is_grid_aligned(args.from_, width_sec)
            or not _is_grid_aligned(args.to, width_sec)):
        print(f"エラー: --from/--to は {args.interval} 格子に整列が必要です",
              file=sys.stderr)
        return 2
    if source == "mt5":
        if settings.datafeed.mt5.bridge_url is None:
            print("datafeed.mt5.bridge_url が未設定です", file=sys.stderr)
            return 1
        end = effective_import_end(
            args.to, _utc_now(), interval=args.interval,
            grace=timedelta(seconds=settings.datafeed.closed_bar_grace_sec))
        try:
            check_import_size(args.from_, end, interval=args.interval)
        except ImportTooLargeError as exc:
            print(f"エラー: {exc}", file=sys.stderr)
            return 2
    return None


def _history_import(conn, settings, args: argparse.Namespace, *,
                    ready_check: Callable[[], bool] | None = None) -> int:
    """一括取り込み。他の history / backtest サブコマンドと違い ``--source`` は
    省略でき、省略時は ``backtest.eval_source`` を使う。それが未設定 (``none``) の
    ときは取り込み元を推測せず rc=1 で止まる。"""
    refused = _refuse_import(settings, args)
    if refused is not None:
        return refused
    source = _import_source(settings, args)
    fill_spread = getattr(args, "fill_spread", False)
    if fill_spread and ohlcv.replay_v6_exists(conn):
        print("版 6 以降の評価結果があるため spread を補完できません", file=sys.stderr)
        return 1
    try:
        if source == "dukascopy":
            kw = {} if args.max_requests is None else {
                "max_requests": args.max_requests}
            series = import_dukascopy(conn, args.symbol, args.from_, args.to,
                                      progress=_make_dukascopy_progress(),
                                      **history_import.MANUAL_WRITE_KW, **kw)
        else:  # mt5
            bridge_url = settings.datafeed.mt5.bridge_url
            grace = timedelta(seconds=settings.datafeed.closed_bar_grace_sec)
            now = _utc_now()
            effective_end = effective_import_end(
                args.to, now, grace=grace, interval=args.interval)
            print(f"要求終端={args.to.isoformat()} 実効終端={effective_end.isoformat()} "
                  f"(確定済みの直近 1 本分は時計差の余裕として取り込みません)")
            if args.from_ >= effective_end:
                print("確定済みの取り込み対象なし (何も取得・書込みしていません)")
                print("inserted=0 unchanged=0 conflicted=0")
                if fill_spread:
                    print("spread 補完=0 空のまま=0")
                return 0
            gate = _import_gate(ready_check)
            series = import_mt5(conn, args.symbol, args.from_, args.to,
                                base_url=bridge_url, interval=args.interval,
                                clock=lambda: now, grace=grace, fetch=gate,
                                reread_wait=gate.reread_wait, fill_spread=fill_spread, **history_import.MANUAL_WRITE_KW)
    except ImportTooLargeError as exc:
        print(f"エラー: {exc}", file=sys.stderr)
        return 2
    outcome = summarize([series])
    _print_import_outcome(outcome)
    if fill_spread:
        missing = [datetime.fromisoformat(row[0]) for row in conn.execute(
            "SELECT bar_time FROM ohlcv_history WHERE source='mt5' AND symbol=? AND interval=? AND bar_time>=? AND bar_time<? AND spread IS NULL ORDER BY bar_time",
            (args.symbol, args.interval, args.from_.isoformat(), effective_end.isoformat()))]
        # 衝突の記録がある足は補完されないので、ほかの空と分けて数える
        conflicted = {row[0] for row in conn.execute(
            "SELECT DISTINCT bar_time FROM history_conflicts WHERE source='mt5' AND symbol=? AND interval=? AND state IN ('open','kept')",
            (args.symbol, args.interval))}
        print(f"spread 補完={series.spread_filled} 空のまま={len(missing)}"
              f" (うち衝突の記録あり={sum(t.isoformat() in conflicted for t in missing)})")
        width = timedelta(seconds={"1m": 60, "5m": 300, "15m": 900}[args.interval])
        if missing:
            start = previous = missing[0]
            for current in missing[1:]:
                if not market_hours.continues_run(previous, current, width):
                    print(f"空の区間 [{start.isoformat()}, {(previous + width).isoformat()})")
                    start = current
                previous = current
            print(f"空の区間 [{start.isoformat()}, {(previous + width).isoformat()})")
    return outcome.rc


def _import_gate(ready_check):
    """手動の mt5 取込の bridge 要求 (履歴用の枠・間隔 1 秒以上・timeout 10 秒)。"""
    return history_request.RequestGate(
        history_request.history_fetch, spacing=history_request.IMPORT_SPACING_SEC,
        ready_check=ready_check)


def _history_import_locked(settings, args: argparse.Namespace, root: Path) -> int:
    """mt5 は取得の前に fetch lock を取る。DB は `open_history_db` で開く (afx が動いていても実行できる)。"""
    refused = _refuse_import(settings, args)          # 断るなら、lock を待つ前に断る
    if refused is not None:
        return refused
    source = _import_source(settings, args)
    with ExitStack() as stack:
        if source == "mt5" and not history_sync_cli.hold_fetch_lock(stack, root):
            return 1
        try:
            db = stack.enter_context(history_sync_cli.open_history_db(root))
        except history_sync_cli.HistoryDbRefused as exc:
            print(exc.text, file=sys.stderr)
            return 1
        if source != "mt5":
            return _history_import(db.conn, settings, args)
        ready_check = history_sync_cli.ready_check_for(db)
        if ready_check is not None and not ready_check():
            print(history_sync_cli.NOT_READY_TEXT, file=sys.stderr)
            return 1
        return _history_import(db.conn, settings, args, ready_check=ready_check)


#: 通常の衝突を表示する上限 / 遮断時に表示する上限 (表示の省略は記録の省略ではない)
CONFLICT_DISPLAY_LIMIT = 20
CIRCUIT_DISPLAY_LIMIT = 5

_FAILURE_MESSAGES = {
    "replay_rules_v6_exists": "版 6 以降の評価結果があるため spread を補完できません",
    "time_rule_mismatch": "bridge の時刻規則が broker の時計と一致しません (time_rule_mismatch)。"
                          "取り込みを中止しました。この系列は何も書き込んでいません (0 行)。"
                          "元の --from から取り直してください",
    "time_rule_unverified": "bridge の時刻規則を検査できていません (time_rule_unverified)。"
                            "開場中にもう一度実行してください。取り込みを中止しました。"
                            "この系列は何も書き込んでいません (0 行)。元の --from から取り直してください",
    "timeout": "bridge が 10 秒以内に応答しませんでした (timeout)。要求を打ち切りました。"
               "この系列は何も書き込んでいません (0 行)。しばらくしてから元の --from から取り直してください",
    "bridge_unreachable": "bridge に接続できませんでした (bridge_unreachable)。要求を打ち切りました。"
                          "この系列は何も書き込んでいません (0 行)。元の --from から取り直してください",
    "bridge_unavailable": "bridge が 503 を返しました (bridge_unavailable)。要求を打ち切りました。"
                          "この系列は何も書き込んでいません (0 行)。元の --from から取り直してください",
    "bridge_busy": "bridge が履歴の要求で 1 分以上ふさがっていました (bridge_busy)。要求を打ち切りました。"
                   "この系列は何も書き込んでいません (0 行)。元の --from から取り直してください",
    "not_ready": "データ取得が ready でなくなりました (not_ready)。要求を打ち切りました。"
                 "この系列は何も書き込んでいません (0 行)。`afx status` を確認してください",
    "lease_budget": "履歴の書込み lease を持つ時間 (8 秒) に達したため、新しい batch を始めずに"
                    "放しました (lease_budget)。確定した行は残っています。打ち直すと残りが入ります",
}


def _fmt_values(values) -> str:
    return "(" + ", ".join("None" if v is None else repr(v) for v in values) + ")"


def _series_label(s: SeriesOutcome) -> str:
    return f"source={s.source} symbol={s.symbol} interval={s.interval}"


def _conflict_line(s: SeriesOutcome, line) -> str:
    return (f"conflict id={line.id} state={line.state} "
            f"{'known' if line.known else 'new'} {_series_label(s)} "
            f"bar_time={line.bar_time} epoch={line.epoch} "
            f"existing={_fmt_values(line.existing)} incoming={_fmt_values(line.incoming)}")


def _print_series(s: SeriesOutcome) -> None:
    err = sys.stderr
    if s.status == "conflict_circuit_open":
        total = s.conflicted_new + s.conflicted_known
        shown = s.conflict_lines[:CIRCUIT_DISPLAY_LIMIT]
        ratio = (f"{100 * s.conflicted_new / s.n_test:.2f}%" if s.n_test else "算出不能")
        print(f"conflict_circuit_open {_series_label(s)} N_overlap={s.n_overlap} "
              f"N_test={s.n_test} C_new={s.conflicted_new} C_known={s.conflicted_known} "
              f"new_ratio={ratio} threshold=1% (C_new>20 または C_new>=2 かつ 1% 超) "
              f"omitted={total - len(shown)} persisted=false", file=err)
        for line in shown:
            print(f"conflict {'known' if line.known else 'new'} {_series_label(s)} "
                  f"bar_time={line.bar_time} epoch={line.epoch} "
                  f"existing={_fmt_values(line.existing)} "
                  f"incoming={_fmt_values(line.incoming)}", file=err)
        print("この系列は履歴・衝突記録とも 0 件です。遮断を迂回して再実行しないでください。"
              "同じ範囲を取り直して値を比較し、ずれの原因 (時刻規則・broker 側の改訂・"
              "取得元の差) を確かめてください", file=err)
        return
    if s.status in ("partial", "failed"):
        msg = _FAILURE_MESSAGES.get(s.failure or "", "")
        print(f"{s.status} {_series_label(s)} reason={s.failure} "
              f"error_type={s.error_type} last_committed_bar_time={s.last_committed_bar_time} "
              f"remaining=[{s.resume_from},{s.effective_end})", file=err)
        if msg:
            print(msg, file=err)
        elif s.detail:
            print(s.detail, file=err)
        if s.status == "partial":
            print(f"確定済みは残っています (inserted={s.inserted} unchanged={s.unchanged} "
                  f"conflicted={s.conflicted})。元の同じ範囲を最初から再実行してください "
                  "(確定済みの行は unchanged、既知の衝突は再観測として数えます)", file=err)
        else:
            print("この系列は何も書き込んでいません (0 行)。元の --from から取り直してください",
                  file=err)
        return
    print(f"processed=[{s.requested_start},{s.effective_end}) "
          f"requested_end={s.requested_end} effective_end={s.effective_end} "
          f"{_series_label(s)}")
    lines = s.conflict_lines
    for line in lines[:CONFLICT_DISPLAY_LIMIT]:
        print(_conflict_line(s, line), file=err)
    if len(lines) > CONFLICT_DISPLAY_LIMIT:
        print(f"omitted={len(lines) - CONFLICT_DISPLAY_LIMIT} (C_new={s.conflicted_new} "
              f"C_known={s.conflicted_known})", file=err)
    if s.conflicted:
        print(f"conflicts {_series_label(s)} C_new={s.conflicted_new} "
              f"C_known={s.conflicted_known}", file=err)


def _print_import_outcome(outcome: ImportOutcome) -> None:
    for s in outcome.series:
        _print_series(s)
    print(f"result={outcome.result} rc={outcome.rc}")
    if outcome.result != "failed":
        print(f"inserted={outcome.inserted} unchanged={outcome.unchanged} "
              f"conflicted={outcome.conflicted}")


def _history_compare(conn, settings, args: argparse.Namespace) -> int:
    result = compare_sources(conn, args.symbol, settings,
                             base_interval=args.interval)
    print(result)
    if result["count"] == 0:
        print("警告: 比較対象となる重複データがありません", file=sys.stderr)
        return 2
    return 0


def _history_coverage(conn, args: argparse.Namespace) -> int:
    dataset = HistoryDataset(args.source, args.base_interval)
    result = coverage_report(conn, args.symbol, timeframe=args.timeframe,
                             dataset=dataset, start=args.from_,
                             end=args.to)
    print(result)
    return 0


def _refuse_plan_path_over_db(out: Path, db_path: Path) -> None:
    """plan の出力先が DB 本体・WAL・SHM・修復の manifest や backup と同じファイルなら拒否する。"""
    target = out.resolve()
    protected = [db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm"),
                 Path(f"{db_path}.time-repair.manifest.json")]
    for path in protected:
        if target == path.resolve():
            raise time_repair.RepairError("plan output path collides with the database", 2)
        if out.exists() and path.exists() and os.path.samefile(out, path):
            raise time_repair.RepairError("plan output path collides with the database", 2)
    if target.name.startswith(db_path.name + ".bak-"):
        raise time_repair.RepairError("plan output path collides with the database", 2)


def _history_repair_time(conn, args: argparse.Namespace, root: Path, settings) -> int:
    if args.apply:
        if args.out is not None or args.plan is None or args.confirm is None:
            raise time_repair.RepairError("--apply requires --plan and --confirm", 2)
        try:
            plan = json.loads(args.plan.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise time_repair.RepairError(f"cannot read plan: {exc}", 2) from exc
        bridge = plan.get("bridge_check") if isinstance(plan, dict) else None
        if not isinstance(bridge, dict) or len(bridge.get("windows") or []) != 24:
            raise time_repair.RepairError("plan has no bridge verification", 4)
        db_path = root / "data" / "agentic.db"
        from agentic_fx.store.instance_lock import InstanceAlreadyRunning, acquire_instance_lock
        try:
            lock = acquire_instance_lock(db_path.parent)
        except InstanceAlreadyRunning as exc:
            raise time_repair.RepairError(str(exc), 1) from exc
        # 手動の同期・mt5 取込・参照銘柄や見取り図の自動取得とは重ならない (待たずに断る)。
        fetch_stack = ExitStack()
        try:
            fetch_stack.enter_context(history_fetch_lock(db_path.parent))
        except HistoryFetchBusy as exc:
            lock.close()
            raise time_repair.RepairError(history_sync_cli.FETCH_BUSY_TEXT, 1) from exc
        except BaseException:
            lock.close()
            raise
        opened_here = conn is None
        if opened_here:
            try:
                conn = connect_existing_rw(db_path)
            except BaseException:
                fetch_stack.close()
                lock.close()
                raise
        try:
            time_repair.apply_plan(conn, db_path, plan, confirm=args.confirm, root=root,
                                   instance_lock=lock)
        finally:
            if opened_here:
                conn.close()
            fetch_stack.close()
            lock.close()
        print("time repair applied")
        return 0
    if not settings.datafeed.mt5.bridge_url:
        raise time_repair.RepairError("bridge url is not configured", 1)
    db_path = root / "data" / "agentic.db"
    out = args.out or root / "data" / "time-repair" / f"plan-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    _refuse_plan_path_over_db(out, db_path)
    plan = time_repair.build_plan(conn, indicator_pending=args.indicator_pending,
                                  bridge_url=settings.datafeed.mt5.bridge_url,
                                  db_path=db_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    # 既存のファイルは上書きしない (DB や別の plan を誤って潰さない)。
    try:
        fh = open(out, "x", encoding="utf-8")
    except FileExistsError as exc:
        raise time_repair.RepairError("plan output file already exists", 2) from exc
    with fh:
        fh.write(json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"plan": str(out), "plan_hash": plan["plan_hash"], "targets": plan["targets"]}, ensure_ascii=False))
    return 0


# ---- backtest run ----------------------------------------------------------


def _load_proposals(path: Path) -> list[tuple[datetime, dict]]:
    """proposal-file (JSONL) を全行 parse し、ts 昇順に整列して返す。

    ts が欠落・parse 不能・naive なら ``ValueError`` (fail closed、部分実行
    しない — 上書き節 F 逐語)。

    Fix Round 1 F3 (sonnet I-4 = codex Important): ts だけでなく intent 本体
    の形状も **副作用 (run_replay 実行) の前に全行** 検証する。検証は
    ``runner.py`` の実呼び出し (``TradeIntent.from_llm_dict(pending_proposal,
    origin=Origin.SCHEDULER)``) と同じ形で行い、1 行でも不正なら
    ``ValueError`` (fail closed、何も実行しない)。許容 action は ``open``
    のみ (brief 「OPEN_INTENT 形」の裁定 — hold/close/cancel は proposal-file
    としては不正)。
    """
    proposals: list[tuple[datetime, dict]] = []
    text = path.read_text(encoding="utf-8")
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as e:
            raise ValueError(f"line {lineno}: invalid JSON ({e})") from e
        if not isinstance(obj, dict) or "ts" not in obj:
            raise ValueError(f"line {lineno}: missing 'ts'")
        ts_raw = obj["ts"]
        try:
            ts = datetime.fromisoformat(ts_raw)
        except (TypeError, ValueError) as e:
            raise ValueError(f"line {lineno}: unparsable ts {ts_raw!r} ({e})") from e
        if ts.tzinfo is None:
            raise ValueError(f"line {lineno}: ts must be timezone-aware")
        ts = ts.astimezone(timezone.utc)
        intent = {k: v for k, v in obj.items() if k != "ts"}
        if intent.get("action") != "open":
            raise ValueError(
                f"line {lineno}: only action='open' is supported in "
                f"proposal-file, got {intent.get('action')!r}")
        # IntentParseError は ValueError のサブクラスなのでそのまま伝播させる
        # (ここで捕まえて包み直す必要はない — 呼び出し元は ValueError を見る)。
        TradeIntent.from_llm_dict(intent, origin=Origin.SCHEDULER)
        proposals.append((ts, intent))
    proposals.sort(key=lambda p: p[0])
    return proposals


class _ProposalIntentSource:
    """JSONL 提案列を ``IntentSource`` (Bar -> dict | None) に変換する薄い
    アダプタ (プラン 7 Task 5 で ``--plugin`` 経路が追加されたが、置き換え
    ではなく相互排他で共存する — コントローラ裁定)。

    ``closed_bar.ts >= ts`` の最古の未消費提案を 1 件返す。1 呼び出し
    (1 バー) で 1 件のみ消費し、残りは次バー以降に持ち越す。この「1 バー
    1 件」契約は ``run_replay`` が 1 closed bar につき本アダプタを最大 1 回
    しか呼ばない前提 (runner.py の評価バケット確定処理) に依存する —
    同一 ``Bar`` で 2 回呼ばれると 2 件消費してしまう (codex Minor 裁定)。
    """

    def __init__(self, proposals: list[tuple[datetime, dict]]) -> None:
        self._proposals = proposals
        self._idx = 0

    def __call__(self, closed_bar: Bar) -> dict | None:
        if self._idx >= len(self._proposals):
            return None
        ts, intent = self._proposals[self._idx]
        if closed_bar.ts >= ts:
            self._idx += 1
            return intent
        return None


def _empty_history_guard(conn, args: argparse.Namespace) -> bool:
    """F4 (最終レビュー opus I-4): 対象 source/期間に 1m 履歴が 0 行なら
    run_replay を呼ばずに fail closed する。run_replay 自体は空バー窓
    (市場クローズ期間等) の再生を前提にした既存テストと衝突しないよう
    変更しない (裁定) — CLI 側で先に検査する。0 行のまま黙って完走すると
    正常系と見分けのつかない human_custom 行が残る (--source のタイプミス
    等を検出できない)。真偽値で「履歴あり (続行可)」を返す — 無ければ
    ここで診断メッセージを出す。
    """
    n_bars = conn.execute(
        "SELECT COUNT(*) FROM ohlcv_history WHERE symbol=? AND interval=? "
        "AND source=? AND bar_time >= ? AND bar_time < ?",
        (args.symbol, args.base_interval, args.source, args.from_.isoformat(),
         args.to.isoformat())).fetchone()[0]
    if n_bars == 0:
        print(f"エラー: symbol={args.symbol} source={args.source} の指定期間に "
             f"{args.base_interval} 履歴が 0 件です (source のタイプミスや未インポート期間の "
             "可能性があります)", file=sys.stderr)
        return False
    return True


def _conversion_history_guard(conn, settings, args: argparse.Namespace) -> bool:
    """指定した期間を換算の足が覆わなければ、期間を縮めずに断る。

    換算の足が 1 本も無いときは、銘柄を名指しする。真偽値で続行できるかを返す。"""
    for symbol in history_symbols([args.symbol], settings.account_currency):
        if symbol == args.symbol:
            continue
        oldest = conn.execute(
            "SELECT MIN(bar_time) FROM ohlcv_history WHERE symbol=? AND interval=? "
            "AND source=?", (symbol, args.base_interval, args.source)).fetchone()[0]
        if oldest is None:
            print(f"エラー: 換算に使う symbol={symbol} source={args.source} の "
                  f"{args.base_interval} 履歴がありません", file=sys.stderr)
            return False
        if datetime.fromisoformat(oldest) > args.from_:
            print(f"エラー: 換算に使う symbol={symbol} source={args.source} の "
                  f"{args.base_interval} 履歴は {oldest} からで、指定した期間の始まりを"
                  "覆いません (--from を遅らせるか、履歴を取り込んでください)",
                  file=sys.stderr)
            return False
        try:
            require_conversion_coverage(
                conn, HistoryDataset(args.source, args.base_interval), args.symbol,
                [symbol], args.from_, args.to)
        except ConversionHistoryMissingError:
            print(f"エラー: 換算に使う symbol={symbol} source={args.source} の "
                  f"{args.base_interval} 履歴が、指定した期間に足りません "
                  "(期間を狭めるか、履歴を取り込んでください)", file=sys.stderr)
            return False
    return True


def _backtest_run_proposal(conn, settings, args: argparse.Namespace) -> int:
    proposal_path = Path(args.proposal_file).resolve()
    try:
        proposals = _load_proposals(proposal_path)
    except ValueError as e:
        print(f"提案ファイルの読み込みに失敗しました: {e}", file=sys.stderr)
        return 1

    intent_source = _ProposalIntentSource(proposals)
    content_hash = hashlib.sha256(proposal_path.read_bytes()).hexdigest()

    dataset = HistoryDataset(args.source, args.base_interval)
    timeframe = args.timeframe or "1h"
    with _fixed_history(conn) as (fixed, history):
        if not (_empty_history_guard(history, args)
                and _conversion_history_guard(history, settings, args)):
            return 1
        result = run_replay(settings, symbol=args.symbol, dataset=dataset,
                            start=args.from_, end=args.to,
                            intent_source=intent_source,
                            eval_timeframe=timeframe, history_conn=history)
        recorded = _recorded_inputs(
            fixed, settings, args, dataset, timeframe, intent_source)
    metrics = compute_metrics(result)
    run_id = backtest_runs.save_human_run(
        conn, plugin_ref=str(proposal_path), content_hash=content_hash,
        kind="proposals", pair=args.symbol, timeframe=timeframe,
        source=dataset.source, base_interval=dataset.base_interval,
        period=(args.from_, args.to), metrics=metrics,
        settings_hash=backtest_runs.settings_snapshot_hash(settings),
        core_commit=backtest_runs.core_commit(),
        initial_balance=settings.backtest.initial_balance,
        now=datetime.now(timezone.utc), params={"stale_skips": result.stale_skips},
        **recorded)
    print(f"backtest run id={run_id}")
    print(metrics)
    return 0


@contextmanager
def _fixed_history(conn):
    """backtest 1 件の間、始めに写した履歴の (入力, 読取接続) を貸す。"""
    with eval_inputs.capture(conn, eval_now=datetime.now(timezone.utc),
                             no_bars_path=history_evidence.no_bars_path()) as fixed:
        history = fixed.connect()
        try:
            yield fixed, history
        finally:
            history.close()


def _recorded_inputs(fixed, settings, args: argparse.Namespace, dataset, timeframe: str,
                     intent_source) -> dict:
    conversion = [name for name in history_symbols([args.symbol], settings.account_currency)
                  if name != args.symbol]
    return {"snapshot_id": fixed.snapshot_id,
            "inputs_json": eval_inputs.canonical_json(eval_inputs.run_inputs(
                fixed, settings, symbol=args.symbol, dataset=dataset,
                conversion=conversion, eval_timeframe=timeframe, now=fixed.eval_now,
                intent_source=intent_source))}


def _sandbox_failure_text(plugin: str, e: "plugin_sandbox.SandboxError",
                          intent_source) -> str:
    """`backtest run --plugin` の SandboxError を人間向けの固定文にする。

    隔離できない環境 (`sandbox_unavailable`) は plugin の問題ではないことを、load 後の
    SIGSYS は原因未確定であることと kernel log の読み方を示す。それ以外は従来どおり
    例外文字列 (worker 由来の部分は sandbox 側で整形済み) を出す。"""
    head = (f"エラー: plugin '{plugin}' の評価がサンドボックスエラーで停止しました "
            "(backtest_runs 行は残しません): ")
    reason = getattr(e, "sandbox_reason", None)
    if e.code == "sandbox_unavailable":
        return (head + "この環境では plugin を隔離して実行できないため、plugin を読み込んで"
                "いません (plugin の問題ではありません)。sandbox_reason="
                f"{reason}。対処は docs/operations/backtest-failure-readable.md を参照")
    if e.code == "crashed" and reason == "sigsys_unattributed":
        pid = getattr(intent_source, "worker_pid", None)
        hint = (plugin_sandbox.seccomp.sigsys_diagnostic_line(pid) if pid is not None
                else "kernel log: journalctl -k -g 'type=1326'")
        return (head + "worker が SIGSYS で終了しました。許可していない syscall か外部からの"
                f"signal で、原因は確定していません。{hint} (strace -f で再現できます)")
    return head + safe_error_text(e)


def _backtest_run_plugin(conn, settings, args: argparse.Namespace,
                         root: Path) -> int:
    """`--plugin <name>` 経路 (プラン 7 Task 5)。discover + check_source は
    通す (承認 (approval_requests) は要求しない — 手元評価は承認前が自然)。
    plugins_dir 規約はアプリ全体で確立済みの ``root / "plugins"``
    (= 実行時の ``Path.cwd()``、service.py の承認済み plugin ロードと同じ)。
    """
    plugins_dir = root / "plugins"
    metas = plugin_loader.discover(plugins_dir) if plugins_dir.is_dir() else []
    meta = next((m for m in metas if m.name == args.plugin), None)
    if meta is None:
        print(f"エラー: plugin '{args.plugin}' が {plugins_dir} に見つかりません "
             "(discover で検出できる 3 ファイル構成か確認してください)",
             file=sys.stderr)
        return 1
    if meta.kind != "strategy":
        print(f"エラー: plugin '{args.plugin}' の kind は {meta.kind!r} です "
             "(backtest run --plugin は kind=strategy のみ対応)",
             file=sys.stderr)
        return 1
    timeframe = strategy_gate._eval_timeframe(args.timeframe or meta.timeframe)
    if args.symbol not in meta.pairs:
        print(f"エラー: plugin '{args.plugin}' は symbol={args.symbol!r} を "
             f"宣言していません (pairs={meta.pairs})", file=sys.stderr)
        return 1
    try:
        plugin_sandbox.check_source(meta.path / "plugin.py")
    except plugin_sandbox.SandboxError as e:
        print(f"エラー: plugin '{args.plugin}' は sandbox 検査を通りません: {e}",
             file=sys.stderr)
        return 1

    # [indicator-consumption-wiring] §2.3 の root 表 (人間 CLI):
    # strategy meta は `discover` のまま (承認不要の手元評価という既存契約を
    # 変えない)。依存解決用の inventory だけ `approved_plugins` から作り、
    # `pin_mode="check"` (pin があれば一致を要求、無ければ通す) で解決する。
    # **解決は保存前・try の中** — 失敗は rc=1 / 固定 stderr / 行なし。
    inventory = tools_plugin_loader.approved_plugins(
        conn, plugins_dir, settings=settings)
    try:
        resolved = resolve_indicator_deps(
            meta, inventory.inventory, settings=settings, pin_mode="check")
    except IndicatorResolutionError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    dataset = HistoryDataset(args.source, args.base_interval)
    with _fixed_history(conn) as (fixed, history):
        if not (_empty_history_guard(history, args)
                and _conversion_history_guard(history, settings, args)):
            return 1
        try:
            require_reference_history(history, dataset, resolved)
        except ReferenceHistoryMissingError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        intent_source = strategy_adapter.build_intent_source(
            meta, conn=history, pair=args.symbol, dataset=dataset,
            settings=settings, resolved=resolved)
        try:
            # strategy_adapter の「貫通」契約 (SandboxError を hold へ読み替え
            # ない・run_replay を止める) は変えない — run_replay は
            # SandboxError をそのまま送出させる。ここで catch するのは
            # 「人間向け CLI は生 traceback を出さない」という CLI 境界の
            # 確立方針を --plugin 経路にも適用するため (最終レビュー F2、
            # `plugin submit`/`bless` の既存 catch と同じ変換規律)。fail
            # closed の実体 (human_custom 行を残さない・rc≠0) は維持する。
            result = run_replay(settings, symbol=args.symbol, dataset=dataset,
                                start=args.from_, end=args.to,
                                intent_source=intent_source,
                                eval_timeframe=timeframe, history_conn=history)
        except plugin_sandbox.SandboxError as e:
            # 失敗文言を組む前に close で親の診断 (worker_pid 等) を取り込む。
            # call() 中に worker が死ぬと worker_pid は診断取り込みまで None なので、
            # 先に print すると pid つきの SIGSYS 案内が出せない。close は冪等なので
            # finally の再 close は no-op になる。
            intent_source.close()
            print(_sandbox_failure_text(args.plugin, e, intent_source), file=sys.stderr)
            return 1
        finally:
            # run_replay が例外で終わってもサンドボックスプロセスをリークさせない。
            intent_source.close()
        recorded = _recorded_inputs(
            fixed, settings, args, dataset, timeframe, intent_source)

    if intent_source.eval_count == 0:
        print("警告: plugin の評価が 1 回も発火しませんでした "
             "(宣言 timeframe・期間・データ範囲を確認してください)",
             file=sys.stderr)

    metrics = compute_metrics(result)
    run_id = backtest_runs.save_human_run(
        conn, plugin_ref=f"plugins/{meta.name}", content_hash=meta.content_hash,
        kind="strategy", pair=args.symbol, timeframe=timeframe,
        source=dataset.source, base_interval=dataset.base_interval,
        period=(args.from_, args.to), metrics=metrics,
        settings_hash=backtest_runs.settings_snapshot_hash(settings),
        core_commit=backtest_runs.core_commit(),
        initial_balance=settings.backtest.initial_balance,
        now=datetime.now(timezone.utc), params={"stale_skips": result.stale_skips},
        **recorded)
    print(f"backtest run id={run_id}")
    print(metrics)
    return 0


def _backtest_run(conn, settings, args: argparse.Namespace, root: Path) -> int:
    try:
        if args.plugin is not None:
            return _backtest_run_plugin(conn, settings, args, root)
        return _backtest_run_proposal(conn, settings, args)
    except eval_inputs.HistorySnapshotError:
        print("エラー: 評価の入力の写しを作れません (空き容量と DB を確かめてください)",
              file=sys.stderr)
    except history_lease.HistoryLeaseBusy:
        print("エラー: 履歴の更新中です。終わってから実行し直してください", file=sys.stderr)
    return 1


# ---- analyze corr -----------------------------------------------------------


def _analyze_corr(conn, args: argparse.Namespace) -> int:
    in_sample_until = args.to if args.to is not None else _NO_LIMIT
    dataset = HistoryDataset(args.source, "1m")
    result = corr_matrix(conn, [args.a, args.b], timeframe=args.timeframe,
                         dataset=dataset, in_sample_until=in_sample_until,
                         since=args.from_)
    print(result[(args.a, args.b)])
    return 0


# ---- plugin submit / bless (プラン 7 Task 6) --------------------------------


# 裁定3 (11d/11e): `afx plugin bless <name>` (--from なし) は常に拒否する。
_BLESS_NO_FROM_ERROR = (
    "afx plugin bless <name> は廃止されました。"
    "'afx plugin materialize <name>' で候補を書き出し、編集してから "
    "'afx plugin bless --from _human <name>' を実行してください。")

_UNRESOLVED_JOURNAL_RECOVERY_HINT = plugin_deploy_cli.UNRESOLVED_JOURNAL_RECOVERY_HINT
_OPEN_DEPLOY_OP_RECOVERY_HINT = plugin_deploy_cli.OPEN_DEPLOY_OP_RECOVERY_HINT

_HISTORY_GIT_RECOVERY_HINT = (
    "  次の一手: 表示された原因を確認してください "
    "(初期化先・権限・git 実行環境・履歴 repo "
    "`plugins/.history.git`・候補と版の一致)。"
    "`git -C plugins/.history.git fsck` は repo が使える場合の診断のみで、"
    "修復はしません。原因を解消したら `afx ctl approval list` から対象を確認し、"
    "`afx ctl --as approver approval retry <id>` を実行してください。"
)

_HASH_MISMATCH_RECOVERY_HINT = (
    "  次の一手: `afx ctl approval list` → "
    "`afx ctl approval show <id>` で対象を確認し、版 "
    "(`plugins/.versions/<name>/`) を承認対象と一致するよう復旧してから "
    "`afx ctl --as approver approval retry <id>` を実行してください。取り消すなら "
    "`afx ctl --as approver reject <id> [理由]` を実行してください。"
)


_SUBMIT_NO_FROM_ERROR = (
    "afx plugin submit は候補領域を明示する必要があります。"
    "'afx plugin materialize <name>' で候補を書き出し、"
    "'afx plugin submit --from _human <name>' を実行してください "
    "(live plugins/ を直接申請する旧経路は廃止しました)。")


_GATE_NOT_EVALUATED = (
    "エラー: 環境のため候補を評価していません (合否は出ていません。承認も配備も"
    "していません): {}")


_TRY_NO_FROM_ERROR = (
    "afx plugin try は候補領域を明示する必要があります。"
    "'afx plugin try --from _human <name>' を実行してください "
    "(配備済の plugin は 'afx plugin materialize <name>' で候補を書き出します)。")


@contextmanager
def _interrupt_flag():
    """Ctrl-C を 1 回目は印にして、再生と比較の区切りで止める。2 回目はすぐ中断する。"""
    pressed = threading.Event()

    def handler(signum, frame):
        if pressed.is_set():
            raise KeyboardInterrupt
        pressed.set()

    previous = signal.signal(signal.SIGINT, handler)
    try:
        yield pressed.is_set
    finally:
        signal.signal(signal.SIGINT, previous)


def _plugin_try(conn, settings, args: argparse.Namespace, root: Path) -> int:
    if getattr(args, "from_kind", None) != "_human":
        print(_TRY_NO_FROM_ERROR, file=sys.stderr)
        return 1
    deadline = time.monotonic() + candidate_try.TRY_SECONDS
    try:
        with _interrupt_flag() as interrupted:
            result = candidate_try.run_try(
                conn, root=root, name=args.name, settings=settings,
                now=datetime.now(timezone.utc), deadline=deadline,
                interrupted=interrupted)
    except (GateEnvironmentError, candidate_try.TryNotEvaluated) as e:
        print(_GATE_NOT_EVALUATED.format(e), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("エラー: 中断しました (記録していません)", file=sys.stderr)
        return 1
    except (candidate_try.TryRefused, candidate_try.TryAborted, ValueError,
            plugin_sandbox.SandboxError, plugin_switch.CandidateMissingError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _plugin_submit(conn, settings, args: argparse.Namespace, root: Path) -> int:
    if getattr(args, "from_kind", None) == "_human":
        # 11d/11e: --from _human は switch.submit_candidate (P1) を通す
        # (candidate_origin="human" — plugins/_human/<name> を候補にする)
        plugins_dir = root / "plugins"
        # [profitability-floor] T1 Step 1-7/T1-g (2026-09-13、codex R2-I2):
        # bless と同じ ActivityLog を渡す — `submit_candidate` の
        # フロア不合格 activity 行 (`submit_floor_rejected`) の配線元。
        # `plugins_root.parent / "logs"` を関数内で推測する新しい所有
        # 規則は作らない (cli.py:556 の既存例と同じ構築のみ)。
        activity = ActivityLog(root / "logs" / "activity.log")
        try:
            approval_id = plugin_switch.submit_candidate(
                conn, name=args.name, staging_dir=plugins_dir / "_human",
                candidate_origin="human", mission_id=None, backlog_id=None,
                settings=settings, now=datetime.now(timezone.utc),
                activity=activity)
        except GateEnvironmentError as e:
            print(_GATE_NOT_EVALUATED.format(e), file=sys.stderr)
            return 1
        except (ValueError, plugin_sandbox.SandboxError,
                plugin_switch.CandidateMissingError) as e:
            print(f"エラー: {e}", file=sys.stderr)
            return 1
        print(f"承認申請 id={approval_id} (pending)")
        for text in excess_view.approval_lines(conn, approval_id):
            print(text, file=sys.stderr)
        return 0

    # --from _human 以外は共有 gate (固定 holdout を含む) を通らない旧経路になる。
    # plugin の探索・検証に入る前に全 kind で拒否し、pending 行を作らない。
    print(_SUBMIT_NO_FROM_ERROR, file=sys.stderr)
    return 1


# 確認の入力を待つ上限。置き去りの端末でいつまでも待たない
_BLESS_CONFIRM_TIMEOUT_SEC = 300.0


def _open_terminal():
    """stdin と /dev/tty の両方が端末のときだけ確認口を返す。"""
    from agentic_fx.ops.client import Terminal
    return Terminal.open(sys.stdin)


_BLESS_NO_TERMINAL = (
    "エラー: afx plugin bless は端末からの確認が要ります。stdin と /dev/tty の両方が"
    "端末のときだけ実行できます (承認も配備もしていません)")


def _plugin_bless(conn, settings, args: argparse.Namespace, root: Path) -> int:
    # 裁定3: --from _human 無しは常に拒否 (materialize を案内)。
    # 検収 m9 是正: 他の全エラーと同じく stderr へ (旧稿は stdout へ print
    # していて統一が取れていなかった)。
    if getattr(args, "from_kind", None) != "_human":
        print(_BLESS_NO_FROM_ERROR, file=sys.stderr)
        return 1
    plugins_dir = root / "plugins"
    human_dir = plugins_dir / "_human" / args.name
    activity = ActivityLog(root / "logs" / "activity.log")
    # 端末が無ければ評価を回さずに止める (確認を省く指定は無い)
    terminal = _open_terminal()
    if terminal is None:
        print(_BLESS_NO_TERMINAL, file=sys.stderr)
        return 1
    floor: list[str] = []

    # [profitability-floor] T1 Step 1-5 (2026-09-13、codex I5):
    # `bless_candidate` は収益性フロア不合格でも `int` を返す (警告のみ)。
    # ここで stderr へ settings からレンダした警告文を出す。終了コードは
    # 0 のまま (人間裁定で承認は成立している)。
    def _warn(label: str, detail: str) -> None:
        # [profitability-floor] codex 2 周目レビュー CR1/CR3 (2026-09-13):
        # 条件節は共有 helper `strategy_gate.floor_rule_text` から得る。
        # audience="human" — `require_holdout_evaluable=True` のとき
        # holdout 条件も文言に含める (CR1: 人間は遮断 8 の対象外)。
        g = settings.improve.gate
        condition = strategy_gate.floor_rule_text(g, audience="human")
        floor.append(f"警告: この候補は収益性フロア ({condition}) を満たしません: "
                     f"{display_text(detail, 300)}\n")

    def _confirm(warnings: list) -> bool:
        for text in floor:
            terminal.show(text)
        # 床の警告は条件つきの文を上で出すので、ここではほかの警告を出す
        for text in approval_warnings.lines(
                [w for w in warnings if w["code"] != approval_warnings.FLOOR_FAILED]):
            terminal.show(text + "\n")
        # 評価を待つ間に打たれた入力は、警告を見た後の答えではない
        terminal.discard_input()
        answer = terminal.ask(
            f"承認して配備するには plugin 名 ({args.name}) をもう一度入力してください: ",
            exact=True, timeout=_BLESS_CONFIRM_TIMEOUT_SEC)
        return answer == args.name

    def _show_excess(lines: list) -> None:
        for text in lines:
            terminal.show(text + "\n")

    try:
        approval_id = plugin_switch.bless_candidate(
            conn, name=args.name, human_dir=human_dir, settings=settings,
            now=datetime.now(timezone.utc), decided_by="human_cli",
            on_floor_warning=_warn, activity=activity, confirm=_confirm,
            on_excess_lines=_show_excess)
    except GateEnvironmentError as e:
        print(_GATE_NOT_EVALUATED.format(e), file=sys.stderr)
        return 1
    except plugin_switch.OpenDeployOpError as e:
        print(f"エラー: {e}\n{_OPEN_DEPLOY_OP_RECOVERY_HINT}", file=sys.stderr)
        return 1
    except plugin_switch.UnresolvedJournalError as e:
        # [switch-ops-hardening] T6: `UnresolvedJournalError` は `Exception`
        # 直系なので `(ValueError, SandboxError)` にも外側の包括 catch にも
        # 掛からず traceback になっていた。`plugin_deploy_cli.plugin_retire` と
        # 同じ作法 (rc=1 + `エラー: `) に揃え、**次の 1 手**を添える。
        # 元メッセージの `op_id=` / `approval_id=` は runbook と既存テストが
        # 依存しているので必ず含める。
        print(f"エラー: {e}\n{_UNRESOLVED_JOURNAL_RECOVERY_HINT}", file=sys.stderr)
        return 1
    except HistoryGitError as e:
        print(f"エラー: {e}\n{_HISTORY_GIT_RECOVERY_HINT}", file=sys.stderr)
        return 1
    except (plugin_switch.LiveHashMismatchAfterSwitchError,
            plugin_switch.VersionHashMismatchError) as e:
        print(f"エラー: {e}\n{_HASH_MISMATCH_RECOVERY_HINT}", file=sys.stderr)
        return 1
    except (ValueError, plugin_sandbox.SandboxError) as e:
        if str(e) == "not_confirmed":
            print("取り消しました (承認も配備もしていません)", file=sys.stderr)
        elif str(e) == "candidate_changed":
            print("エラー: candidate_changed: 評価の後に候補・依存・配備・評価の条件が変わりました。"
                  "承認も配備もしていません。もう一度実行してください", file=sys.stderr)
        else:
            print(f"エラー: {e}", file=sys.stderr)
        return 1
    finally:
        terminal.close()
    if floor:
        condition = strategy_gate.floor_rule_text(settings.improve.gate, audience="human")
        print(
            f"警告: この候補は収益性フロア ({condition}) "
            "を満たしません。人間裁定で承認申請を作成しました。詳細は "
            "`afx ctl approval show <id>`", file=sys.stderr)
    for text in excess_view.approval_lines(conn, approval_id):
        print(text, file=sys.stderr)
    print(f"approval id={approval_id}")
    return 0


def _plugin_materialize(conn, settings, args: argparse.Namespace, root: Path) -> int:
    plugins_dir = root / "plugins"
    try:
        dest = plugin_switch.materialize_plugin(plugins_dir, args.name)
    except (FileExistsError, FileNotFoundError, OSError, ValueError) as e:
        # [switch-ops-hardening] T6: `materialize_plugin` は live symlink が
        # plugins_root の外を指すとき `ValueError` を投げる (containment 検査)。
        # 従来は外側の包括 catch に落ちてメッセージ形式だけが不揃いだった。
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    print(f"materialize: {dest}")
    return 0


_LOCK_NO_FROM_ERROR = (
    "afx plugin lock は候補領域を明示する必要があります。"
    "'afx plugin lock --from _human <name>' を実行してください "
    "(配備済 plugin は既にロック済みです)。")


def _plugin_lock(conn, settings, args: argparse.Namespace, root: Path) -> int:
    """[indicator-consumption-wiring] §2.1: 人間の明示的なロック操作。
    **pin はハーネスが書く** — 作者が 64 hex を写さない。現在の inventory で
    `pin_mode="ignore"` 解決し (古い pin は上書き)、`lock_config` が
    `config.yaml` を再シリアライズする (U5: コメント・キー順は保持しない
    ので差分を表示する)。書き換え後に `discover` を通ることを同じ関数内で
    確認する (壊れた config を残さない)。

    **snapshot 再取得** (ユーザー裁定 2026-09-14 ⑥): `check_candidate_snapshot`
    (`gate_pytest.py`) はファイル 3 本の存在・属性しか見ず、lock による
    内容変更を検査しない。そのため「lock 後も submit は無条件で通る」と
    決め打ちせず、ここでは `lock_config` が書き込み**後**に返す
    `new_hash` (disk から再計算した content_hash) を唯一の正とし、
    `resolve_indicator_deps` 実行時点で得た `meta.content_hash` を
    使い回さない。`discover_one_with_reason` の再実行結果
    (`relocked.content_hash`) と一致することを**明示チェック**し、
    不一致なら stderr に固定文言を出して `1` を返す (どちらも同じ disk
    状態を独立に読んでいるので、食い違えば書き込みと再読取のあいだに
    何かが起きた = TOCTOU)。

    codex 2 周目 X2 [Minor] (2026-09-18): 実装は 1 周目ローカル LLM の
    是正 (c15 ornith、`assert` は `python -O` で消える) で明示チェック +
    `rc=1` に変わっていたのに、この docstring だけ「assert する」のまま
    残っていた — 今回の是正対象そのものと記述が矛盾し、呼出し側が期待
    する失敗形を誤らせる。`_human` は人間所有領域なので `config.yaml` の
    自動書き戻しはしない (直前の `relocked is None` 分岐と同じ作法)。"""
    if getattr(args, "from_kind", None) != "_human":
        print(_LOCK_NO_FROM_ERROR, file=sys.stderr)
        return 1
    plugins_dir = root / "plugins"
    candidate_dir = plugins_dir / "_human" / args.name
    meta, reason = plugin_loader.discover_one_with_reason(candidate_dir, args.name)
    if meta is None:
        print(f"エラー: 候補 {candidate_dir} を読めません ({reason})",
             file=sys.stderr)
        return 1
    if meta.kind != "strategy":
        print(f"エラー: plugin '{args.name}' の kind は {meta.kind!r} です "
             "(lock は kind=strategy のみ対象)", file=sys.stderr)
        return 1
    inventory = tools_plugin_loader.approved_plugins(
        conn, plugins_dir, settings=settings)
    try:
        resolved = resolve_indicator_deps(
            meta, inventory.inventory, settings=settings, pin_mode="ignore")
    except IndicatorResolutionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    before_text, after_text, new_hash = plugin_resolve.lock_config(
        candidate_dir, resolved.pins())
    relocked, relock_reason = plugin_loader.discover_one_with_reason(
        candidate_dir, args.name)
    if relocked is None:
        print(f"エラー: ロック後の config.yaml が discover を通りません "
             f"({relock_reason}) — 元に戻してください", file=sys.stderr)
        return 1
    if relocked.content_hash != new_hash:
        # 1 周目 ローカル LLM (c15 ornith Important、指揮者裁定 2026-09-18):
        # ここは以前 `assert` だったが `python -O` で消えるので防御に
        # 数えられない (`lock_staging_deps` と同一の不変条件 — 両者とも
        # 書き込み後の disk を独立に読むので、食い違い = TOCTOU)。
        # `config.yaml` の自動書き戻しはしない — `_human` は人間所有領域で、
        # 直前の `relocked is None` 分岐も「元に戻してください」と人間に
        # 委ねる作法なので揃える。
        print(f"エラー: ロック後の content_hash が食い違います "
             f"({new_hash} != {relocked.content_hash}) — 元に戻してください",
             file=sys.stderr)
        return 1
    if before_text == after_text:
        print(f"lock: {args.name} は既に最新の pin です (変更なし)")
        return 0
    print(f"lock: {args.name} content_hash {meta.content_hash} -> "
         f"{new_hash}")
    for line in difflib.unified_diff(
            before_text.splitlines(), after_text.splitlines(),
            fromfile="config.yaml (before)", tofile="config.yaml (after)",
            lineterm=""):
        print(line)
    print("ロック後に self-test と backtest を再実行してから submit してください "
         "(テストした artifact == 提出する artifact)")
    return 0


def verify_backend_command(root: Path, args: argparse.Namespace) -> int:
    """Run the explicit online backend check without opening the application DB."""
    from agentic_fx.core.contracts import SystemClock
    from agentic_fx.config import ConfigError
    from agentic_fx.loops.verify_backend import (
        OPERATOR_SHELL_NO_ISOLATION, verify_backend)
    load_env_file(root / ".env")
    try:
        settings = load_settings(root / "config" / "settings.yaml")
        print("この確認は運用者の shell で、service の追加隔離 (seccomp / cgroup) なしに疎通だけを見る。"
              "隔離適合の合格ではない。隔離付きの自己試験の結果は service 起動時の技術ログ "
              "(`improve isolation: enabled; … fingerprint=`) を見る")
        print("実 backend へ 1 往復し、課金またはサブスク枠を使う。")
        result = verify_backend(root, settings, backend=args.backend,
                                provider=args.provider, clock=SystemClock(),
                                isolation_options=OPERATOR_SHELL_NO_ISOLATION)
    except (ConfigError, ValueError, KeyError, OSError, sqlite3.Error,
            VerifyBackendGateError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    if not result.ok:
        print(f"エラー: {result.operator_detail or result.detail}", file=sys.stderr)
        return 1
    print(result.operator_detail or result.detail)
    print(f"fingerprint: {result.fingerprint}")
    if result.backend == "opencode":
        print("合格後、人間が config/settings.yaml の improve.llama_swap_verified "
             "を true に設定してください (この CLI は書き換えません)。")
    return 0


# ---- dispatch ---------------------------------------------------------------


def dispatch(args: argparse.Namespace, root: Path) -> int:
    plugin_view = args.command == "plugin" and getattr(args, "plugin_command", None) in {"versions", "list"}
    if args.command in {"backtest", "history", "news", "plugin", "analyze"} and not plugin_view:
        try:
            snapshot = (root / "config" / "settings.yaml").read_text(encoding="utf-8")
            from agentic_fx.setup.settings_migrate import classify_schema_version
            version_state, _ = classify_schema_version(snapshot)
        except (OSError, UnicodeError):
            version_state = "unreadable"
        if version_state == "old":
            print("afx: settings_schema_old: settings を afx init で移行してください", file=sys.stderr)
            return 1
        if version_state == "new":
            print("afx: settings_schema_new: afx を更新してください", file=sys.stderr)
            return 1
    if args.command == "news":
        from agentic_fx.news_cli import dispatch_news
        return dispatch_news(args, root)
    if args.command == "history" and getattr(args, "history_command", None) == "rescore":
        return signal_rescore.run_command(root, yes=args.yes)
    if args.command == "backtest" and getattr(args, "backtest_command", None) == "rerun":
        # DB を読むだけなので、初期化と移行を通さない
        load_env_file(root / ".env")
        return backtest_rerun.run_command(root, args.run_id)
    if args.command == "history" and history_sync_cli.is_readonly(args):
        return history_sync_cli.dispatch_readonly(args, root)
    # `plugin versions` は何も書かない読み取り専用の表示なので、state ファイルの
    # lock を作りうる初期化確認を通さない (DB が無ければ自身で案内して終わる)。
    read_only_view = args.command == "plugin" and args.plugin_command in {"versions", "list"}
    if args.command == "plugin" and args.plugin_command == "list":
        try:
            settings = load_settings(root / "config" / "settings.yaml")
        except (ConfigError, OSError, UnicodeError):
            settings = None
        return plugin_deploy_cli.plugin_list(
            root, kind=args.kind, settings=settings, unused=args.unused)
    if (args.command == "plugin" and args.plugin_command == "bless"
            and getattr(args, "from_kind", None) == "_human"):
        # 端末が無ければ、DB の初期化を含めて何もせずに止める
        probe = _open_terminal()
        if probe is None:
            print(_BLESS_NO_TERMINAL, file=sys.stderr)
            return 1
        probe.close()
    if not read_only_view:
        ensure_initialized(root)
    # 設定の検証は環境を変えないので、.env はこの CLI の入口で明示的に読む。
    load_env_file(root / ".env")
    try:
        settings = load_settings(root / "config" / "settings.yaml")
    except ConfigError as e:
        return plugin_deploy_cli.report_config_error(e)

    # Fix Round 1 F6 (sonnet I-3): 統一エラー境界。人間向け CLI なので生の
    # traceback を出さない — 診断メッセージを stderr に出して rc=1 とする。
    # SystemExit (ensure_initialized 由来) は Exception ではないのでここを
    # 経由せず素通りする。DB 接続・初期化も catch 対象に含める (codex I-2)。
    try:
        if args.command == "plugin" and args.plugin_command == "versions":
            return plugin_deploy_cli.plugin_versions(settings, args, root)
        if args.command == "history" and history_sync_cli.is_history_change(args):
            if args.history_command == "sync":
                return history_sync_cli.run_sync_command(args, root, settings)
            if args.history_command == "conflicts":
                return history_sync_cli.run_resolve_command(args, root)
            return _history_import_locked(settings, args, root)
        repair_apply = (args.command == "history" and args.history_command == "repair-time"
                        and args.apply)
        if repair_apply:
            return _history_repair_time(None, args, root, settings)
        repair_dry_run = (args.command == "history" and args.history_command == "repair-time"
                          and not args.apply)
        db_path = root / "data" / "agentic.db"
        conn = connect_observer_readonly(db_path) if repair_dry_run else connect(db_path)
        if not repair_apply and not repair_dry_run:
            init_db(conn)
        try:
            if args.command == "history":
                if args.history_command == "import":
                    return _history_import(conn, settings, args)
                if args.history_command == "compare":
                    return _history_compare(conn, settings, args)
                if args.history_command == "repair-time":
                    return _history_repair_time(conn, args, root, settings)
                return _history_coverage(conn, args)
            if args.command == "backtest":
                return _backtest_run(conn, settings, args, root)
            if args.command == "plugin":
                if args.plugin_command == "submit":
                    return _plugin_submit(conn, settings, args, root)
                if args.plugin_command == "try":
                    return _plugin_try(conn, settings, args, root)
                if args.plugin_command == "materialize":
                    return _plugin_materialize(conn, settings, args, root)
                if args.plugin_command == "lock":
                    return _plugin_lock(conn, settings, args, root)
                if args.plugin_command == "retire":
                    return plugin_deploy_cli.plugin_retire(conn, settings, args, root)
                if args.plugin_command == "bless":
                    return _plugin_bless(conn, settings, args, root)
                if args.plugin_command == "disable":
                    return plugin_deploy_cli.plugin_disable(conn, settings, args, root)
                if args.plugin_command == "rollback":
                    return plugin_deploy_cli.plugin_rollback(conn, settings, args, root)
                if args.plugin_command == "revoke":
                    return plugin_deploy_cli.plugin_revoke(conn, settings, args, root)
                if args.plugin_command == "reevaluate":
                    return plugin_deploy_cli.plugin_reevaluate(conn, settings, args, root)
                raise ValueError(f"unknown plugin subcommand: {args.plugin_command!r}")
            return _analyze_corr(conn, args)
        finally:
            conn.close()
    except time_repair.RepairError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return e.exit_code
    except (ValueError, KeyError, OSError, sqlite3.Error,
           VerifyBackendGateError, ReplayAccountError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
