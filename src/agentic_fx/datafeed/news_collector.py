"""NewsCollector — news_sources を回して RAG へ。scheduler の on_news_cycle 実装。

ニュースは価格と違い、取れなくても取引を止める種類のデータではない
(グローバル制約)。1 ソースの失敗で collector 全体を落とさず、取れた
ものは取り込み、失敗は技術ログに warning として残すだけにする
(fail-open)。一方で時刻の正しさは妥協しない — fetchers.py / rag.py が
tz-aware UTC を強制する経路はそのまま素通しし、ここで naive を UTC と
みなす処理は一切行わない。
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from typing import Callable

from agentic_fx.activity import ActivityLog, Category
from agentic_fx.core.contracts import Clock
from agentic_fx.core.display_time import news_source_skipped
from agentic_fx.datafeed.fetchers import fetch_feed, fetch_web
from agentic_fx.datafeed.news_probe import classify_failure
from agentic_fx.store import fetch_attempts, news_health, news_sources
from agentic_fx.store.rag import Rag

_log = logging.getLogger("agentic_fx.news")

UNKNOWN_FETCHER_REASON = "未知の取得方式"

# 保存 (埋め込み) を 1 回で行う記事の数。束ごとに進みを記録し、RAG の lock を一度放す。
STORE_BATCH = 16

__all__ = ["NewsCollector"]


class NewsCollector:
    """enabled な news_sources を全件回し、fetcher で取得して RAG へ upsert する。

    源ごとの取得結果は健康記録 (store/news_health) に残り、連続失敗や先方の
    拒否が続く源は段階的に間引かれる。健康記録を読めない周期は取得を見送る。
    """

    def __init__(self, conn: sqlite3.Connection, rag: Rag,
                 activity: ActivityLog, clock: Clock, *, timeout_sec: float) -> None:
        self.conn = conn
        self.rag = rag
        self.activity = activity
        self.clock = clock
        self.timeout_sec = timeout_sec
        # 源に入る・取得・保存の束が終わるたびに呼ぶ (停滞の見張り用)。源と記事の数に上限が無い。
        self.progress: Callable[[], None] = lambda: None
        self._skip_reported: dict[str, datetime] = {}
        # 書込に失敗した源の (新しい記録, 取得前に読んだ DB の原文)。DB の原文が
        # 組の原文と文字列として一致する間だけ、現在の記録として使う。
        self._health_overlay: dict[str, tuple[news_health.Health, str | None]] = {}
        self._gate_errors: set[str] = set()

    def collect(self) -> int:
        """1 サイクル分の収集を実行する。取得記事総数を返す。

        個別ソースの失敗 (フェッチ層の例外) はスキップして次のソースへ
        進む — 1 ソースの障害で全体を止めない (グローバル制約)。
        """
        now = self.clock.now()
        total = 0
        for src in news_sources.list_enabled(self.conn):
            self.progress()
            name = src["name"]
            key = fetch_attempts.news_source_key(name)
            gate = self._gate(name, key, now)
            if gate is None:
                continue
            raw, current, wait = gate
            if wait is not None:
                self._report_skip(name, current, wait)
                continue
            self._skip_reported.pop(name, None)
            if src["fetcher"] == "feed":
                fetch = fetch_feed
            elif src["fetcher"] == "web":
                fetch = fetch_web
            else:
                # news_sources.add / スキーマは fetcher の値を検証しない
                # (CHECK 制約なし)。feed/web 以外を fetch_web に無言で
                # フォールバックさせない (壊れた抽出結果が記事として RAG に
                # 混入しうる)。要求は出さないので健康記録は更新しない。
                self._record_failure(name, UNKNOWN_FETCHER_REASON)
                continue
            self._remember_attempt(key, now)
            try:
                articles = fetch(src["url"], src["name"], timeout_sec=self.timeout_sec)
                self.progress()
            except Exception as e:  # noqa: BLE001 — 1 ソース障害で止めない
                failure = classify_failure(e, now)
                self._remember_retry_after(key, failure, now)
                self._update_health(name, raw, current, failure.kind, now,
                                    reason=failure.reason)
                self._record_failure(name, failure.reason)
                continue
            try:
                total += self._store(articles, now)
            except Exception as e:  # noqa: BLE001 — 保存側の障害は源の失敗に数えない
                _log.warning("news source %s store failed (%s)", name, type(e).__name__)
                self.activity.write(Category.NEWS, "news_store_failed", name)
                continue
            self._update_health(name, raw, current, "ok", now, count=len(articles))
        removed = self.rag.cleanup_news(now, hours=48)
        self.activity.write(Category.NEWS, "collected",
                            f"{total} articles ({removed} cleaned)")
        return total

    def _store(self, articles, now: datetime) -> int:
        """束に分けて保存し、保存件数を返す。同じ ID は束をまたがないよう先に後勝ちで畳む。"""
        by_id = {a.rag_id or a.url: {
            "url": a.url, "title": a.title, "body": a.body,
            "source_name": a.source_name, "published": a.published,
            **({"rag_id": a.rag_id} if a.rag_id else {})} for a in articles}
        rows = list(by_id.values())
        stored = 0
        for start in range(0, len(rows), STORE_BATCH):
            stored += self.rag.add_news(rows[start:start + STORE_BATCH], now)
            self.progress()
        return stored

    def _gate(self, name: str, key: str, now: datetime):
        """(取得前の原文, 現在の記録, 実効待機) を返す。読めなければ None (見送り)。"""
        try:
            observed = news_health.read(self.conn, name)
            observed = news_health.cap_backoff_for_collector(self.conn, name, observed, now)
            current = observed.record
            overlay = self._health_overlay.get(name)
            if overlay is not None:
                if overlay[1] == observed.raw:
                    current = overlay[0]
                else:
                    del self._health_overlay[name]
            attempt = news_health.load_attempt(self.conn, key)
            wait = news_health.effective_wait(current, attempt, now)
        except (sqlite3.Error, ValueError) as exc:
            if name not in self._gate_errors:
                self._gate_errors.add(name)
                _log.warning("news source %s: state unreadable, skipping (%s)",
                             name, type(exc).__name__)
            return None
        self._gate_errors.discard(name)
        return observed.raw, current, wait

    def _report_skip(self, name: str, current: news_health.Health | None,
                     wait: tuple[datetime, str]) -> None:
        until, cause = wait
        # 周期ごとに記録すると長い待ちで activity が埋まるので、期限ごとに 1 回
        if self._skip_reported.get(name) == until:
            return
        self._skip_reported[name] = until
        if cause == "failures":
            prefix = f"{name}: 連続 {current.consecutive_failures if current else 0} 回失敗のため "
        elif cause == "refusals":
            prefix = f"{name}: 先方の拒否が {current.retry_after_streak if current else 0} 回続いたため "
        else:
            prefix = f"{name}: 先方の指示により "
        self.activity.write(*news_source_skipped(prefix, until))

    def _update_health(self, name: str, raw: str | None,
                       current: news_health.Health | None, outcome: str,
                       now: datetime, *, count: int | None = None,
                       reason: str | None = None) -> None:
        try:
            record = news_health.next_record(current, outcome, now, count=count, reason=reason)
        except ValueError as exc:
            _log.warning("news source %s health update failed (%s)", name, type(exc).__name__)
            return
        try:
            news_health.write_if_unchanged(self.conn, name, raw, record, now)
        except Exception as exc:  # noqa: BLE001 — 取得結果の扱いは止めない
            self._health_overlay[name] = (record, raw)
            _log.warning("news source %s health write failed (%s)", name, type(exc).__name__)
            return
        self._health_overlay.pop(name, None)

    def _remember_attempt(self, key: str, now: datetime) -> None:
        try:
            fetch_attempts.record_attempt(self.conn, key, now)
        except Exception as e:  # noqa: BLE001
            _log.warning("news attempt record failed (%s)", type(e).__name__)

    def _remember_retry_after(self, key: str, failure, now: datetime) -> None:
        if failure.retry_after is None:
            return
        try:
            fetch_attempts.record_retry_after(self.conn, key, now, failure.retry_after)
        except Exception as exc:  # noqa: BLE001 — 失敗の記録で失敗を増やさない
            _log.warning("news retry-after record failed (%s)", type(exc).__name__)

    def _record_failure(self, source_name: str, detail: str) -> None:
        """ソース単位の失敗を技術ログ **と** activity の両方に残す。

        codex C-M4: 以前は技術ログ warning のみで、activity には成功
        (`collected`) しか載らなかった。恒常的に落ちているソース (URL 失効・
        未知 fetcher で登録されたエージェント追加ソース等) が人の目に触れる
        経路が無く、`collected 0 articles` が「今日はニュースが無い」と
        読めてしまう。EconCalendar._record_failure と同じ形に揃える。

        **fail-open は維持する** — この関数は記録するだけで、呼び出し側の
        制御フロー (スキップして次のソースへ) は変えない。detail は固定語
        だけを渡すこと (例外の文面にはソース URL の秘密が含まれうる)。
        """
        _log.warning("news source %s failed: %s", source_name, detail)
        self.activity.write(Category.NEWS, "news_source_failed",
                            f"{source_name}: {detail}")
