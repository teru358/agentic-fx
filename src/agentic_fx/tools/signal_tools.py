"""get_signals ツール — 取引判断 loop 専用 (プラン 7 Task 9)。

承認済み signal/strategy plugin が signals テーブル (Task 7) に投入した
直近の出力を、取引判断 Mission から読めるようにする薄いラッパー。
`_TRADE_TOOLS` (loops/trade_loop.py) 経由で trade / ask 両 Mission に
露出する — read-only な判断材料であり、lookback 上限で遮断は保たれる
ため意図的 (opus R2 M11)。

**lookback のクランプ (二重防御)**: ToolDef の JSON Schema
(``minimum: 1`` / ``maximum: settings.plugin.signals_max_lookback_hours``)
は ``registry.execute`` (LLM 経由の呼び出し) 側の防御。関数本体でも同じ
範囲へクランプする — スキーマ検証を経由しない呼び出し (テスト・将来の
直接呼び出し) に対する防波堤。

**strategy 行への成績添付**: ``kind=="strategy"`` の行には
``backtest_runs.latest_in_sample_metrics(content_hash, pair=row["pair"])``
を ``"in_sample_metrics"`` キーで添付し、``_ANNOTATION`` (バックテスト
成績は実運用成績の予測値ではない) を ``"note"`` キーで必ず同梱する
(metrics が None = 未計測でも注記だけは付ける — None であることが判断
材料になる)。signal 行には両キーとも付けない。pair を必ず渡すのは fix
round 1 F2 (content_hash はコード由来で pair 非依存。渡さないと多 pair
strategy で他 pair の成績が誤帰属される)。

**足と鮮度の明示**: 列 ``timeframe`` は signal を作った strategy の足
なので ``strategy_timeframe`` の名で返し、``bar_close`` (strategy 足の
確定時刻) と ``fresh_until`` (``signals.freshness_window``) を添える。

**返却 projection**: 返却 item は明示的なキー列挙で構築する
(``dict(row)`` は使わない) — signals テーブルの内部管理列
(``claimed_by_mission_id``/``claimed_at``/``requeue_count``/
``created_at``) は LLM に渡さない。``"status"`` は例外的に露出する
(pending/claimed/consumed/abandoned は判断材料として有用で漏洩問題は
無い — fix round 1 F3(a): 欠落していると abandoned/consumed の行が
pending と区別できず「直近シグナル」として誤認される)。

**改善ループ非露出**: ``IMPROVE_FORBIDDEN`` は改善ループ (プラン 9) の
allowed tools リストに現れてはならないツール名の集合。改善ループの
allowed リストの実体はまだ存在しない (現時点で改善ループの Mission 構築点
は ``loops/reflection_cycle.py`` の ``tools=[]`` のみ)。プラン 9 で実際の
allowed リストが実装されたら、その組み立て箇所で本集合との非交差を assert
すること (引き継ぎ)。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import timedelta

from agentic_fx.config import Settings
from agentic_fx.core.contracts import Clock
from agentic_fx.backtest.metrics import agent_metrics
from agentic_fx.store import backtest_runs, signals
from agentic_fx.tools import market_tools
from agentic_fx.tools.registry import ToolDef

_log = logging.getLogger("agentic_fx.tools.signal_tools")

# strategy 行の in_sample_metrics に必ず同梱する注記 (brief 逐語)。
_ANNOTATION = "バックテスト成績は実運用成績の予測値ではない"

# プラン 8 B 束: ToolDef description の「既定 Nh」が since_hours の実際の
# デフォルト値と独立に手打ちされ、乖離し得た (Task 9 deferred①)。
# 1 箇所の定数に統一し description は f-string で生成する。
_DEFAULT_SINCE_HOURS = 24

# 改善ループの allowed tools リストに現れてはならないツール名の集合。
# "get_signals": 取引判断 loop 専用 (改善ループがバックテスト成績を材料に
# 使うのは run_in_sample/run_holdout_gate 経由であるべきで、この読み取り
# ツール経由ではない)。
# "bless": plugin 承認 (plugin/approval.py) は人間 CLI (`afx plugin bless`)
# 専用であり、そもそも ToolDef として存在しない — 改善ループの tools に
# 混入しうる経路自体が無いことの回帰ピンを兼ねる。
IMPROVE_FORBIDDEN = frozenset({"get_signals", "bless"})

# signal の採否・shadow 成績・反応統計を返す tool の名前の接頭辞。改善ループの tool 一覧は
# 名前がこれで始まるものを 1 つも含んではならない (これらは人間面と cron 取引だけの材料)。
IMPROVE_FORBIDDEN_PREFIXES = (
    "signal_", "get_signal", "shadow_", "get_shadow", "decision_",
    "get_decision", "reaction_", "get_reaction", "get_econ_reaction")


def improve_forbidden_hits(names) -> list[str]:
    """改善ループの tool 名のうち、禁止集合か禁止の接頭辞に当たるもの。"""
    return sorted(n for n in names
                  if n in IMPROVE_FORBIDDEN or n.startswith(IMPROVE_FORBIDDEN_PREFIXES))


def assert_improve_allowlist(names) -> None:
    """改善ループに組み立てた tool 名が禁止集合と交わるなら組み立てを失敗させる。"""
    hits = improve_forbidden_hits(names)
    if hits:
        raise ValueError(f"improve tool allowlist contains forbidden tools: {hits}")


def _clamp_since_hours(value: object, max_hours: int) -> int:
    """int 検証 (bool 除外) → ``[1, max_hours]`` へのクランプ。

    ``bool`` は ``int`` のサブクラスのため ``isinstance(value, int)`` だけ
    では ``True``/``False`` を通してしまう — 先に bool を弾く。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"since_hours must be an int (bool not allowed): {value!r}")
    return max(1, min(value, max_hours))


def build(conn: sqlite3.Connection, settings: Settings,
          clock: Clock) -> list[ToolDef]:
    """``get_signals(pair, since_hours={_DEFAULT_SINCE_HOURS})`` を提供する。

    brief は ``build(conn, settings)`` だが、``since_hours`` → ``since``
    (aware datetime) の変換に ``now()`` が要るため ``clock`` 引数へ拡張
    する (コントローラ解決)。service.py は既存の clock をそのまま渡す。
    """
    max_hours = settings.plugin.signals_max_lookback_hours
    # signals テーブルは source/base_interval を持たない (スキーマ変更なし)
    # — in_sample_metrics の絞りは現行 settings.backtest.dataset() を単一の
    # 評価基準として使う (strategy_gate/approval と同じ dataset 所有規律)。
    dataset = settings.backtest.dataset()
    freshness_bars = settings.plugin.signal_freshness_bars

    def get_signals(pair: str, since_hours: int = _DEFAULT_SINCE_HOURS) -> list[dict]:
        if pair not in settings.pairs:
            raise ValueError(
                f"pair must be one of {settings.pairs}: {pair!r}")
        clamped = _clamp_since_hours(since_hours, max_hours)
        since = clock.now() - timedelta(hours=clamped)
        rows = signals.recent(conn, pair, since=since,
                              exclude_deploy_linked=True)
        result: list[dict] = []
        reevaluation_cache: dict = {}
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError):
                # fail-open: 1 行の payload 破損で get_signals 全体を
                # 失敗させない (LLM 向けの参考情報という位置づけは
                # get_indicators の plugin 失敗時の方針と同じ)。
                _log.warning(
                    "get_signals: payload_json decode failed for signal "
                    "id=%s — skipping", row["id"])
                continue
            try:
                bar_close, fresh_until = signals.freshness_window(
                    row["timeframe"], row["bar_ts"], freshness_bars)
            except KeyError:
                # fail-open: 未知 timeframe (`TF_MINUTES` に無い) も payload
                # 破損と同じ規律で 1 行 skip する — get_signals 全体を
                # 失敗させない。
                _log.warning(
                    "get_signals: unknown timeframe %r for signal id=%s — "
                    "skipping", row["timeframe"], row["id"])
                continue
            item = {"id": row["id"], "plugin": row["plugin"],
                     "content_hash": row["content_hash"], "pair": row["pair"],
                     "strategy_timeframe": row["timeframe"],
                     "bar_ts": row["bar_ts"], "bar_close": bar_close,
                     "fresh_until": fresh_until,
                     "kind": row["kind"], "status": row["status"],
                     "payload": payload}
            if row["kind"] == "strategy":
                # fix round 1 F2: content_hash はコード由来で pair 非依存。
                # pair を渡さないと多 pair strategy で他 pair の成績が
                # 誤帰属される (latest_in_sample_metrics 側の docstring 参照)。
                item["in_sample_metrics"] = (
                    None if dataset.unconfigured
                    else backtest_runs.latest_in_sample_metrics(
                        conn, row["content_hash"], pair=row["pair"],
                        variant="candidate", source=dataset.source,
                        base_interval=dataset.base_interval, name=row["plugin"],
                        reevaluation_cache=reevaluation_cache))
                if item["in_sample_metrics"] is not None:
                    item["in_sample_metrics"] = agent_metrics(item["in_sample_metrics"])
                item["note"] = _ANNOTATION
            result.append(item)
        return result

    pair_schema = market_tools.pair_param(settings)["pair"]
    return [
        ToolDef(
            "get_signals",
            "取引判断 loop 専用: 承認済み signal/strategy plugin の直近 "
            f"出力 (pair, 直近 since_hours 時間分・既定 {_DEFAULT_SINCE_HOURS}h)。"
            "strategy 行には in_sample バックテスト成績 (in_sample_metrics) "
            "と、実運用成績の予測値ではない旨の注記 (note) が付く。"
            "strategy_timeframe は signal を作った strategy の足で判断足とは"
            "限らない。bar_close は strategy 足の確定時刻、fresh_until は"
            "判断に使える最後の時刻。status は pending (未判断) / claimed "
            "(判断中の Mission が引き受け済み) / consumed (判断済み) / "
            "abandoned (どの Mission にも引き受けられないまま fresh_until を"
            "過ぎた、または requeue 上限に達した)。consumed / abandoned の行は"
            "再提案しない",
            {"type": "object",
             "properties": {
                 "pair": pair_schema,
                 "since_hours": {"type": "integer", "minimum": 1,
                                 "maximum": max_hours}},
             "required": ["pair"]},
            get_signals),
    ]
