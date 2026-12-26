"""NewsCollector — news_sources を回して RAG へ。scheduler が起こす裏の thread で走る。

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
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Callable, ContextManager, TypeVar

from agentic_fx.activity import ActivityLog, Category
from agentic_fx.core.contracts import Clock
from agentic_fx.core.display_time import news_source_skipped
from agentic_fx.core.writer_admission import WriteDeferred
from agentic_fx.datafeed.econ_fetch import FetchCancelled
from agentic_fx.datafeed.news_fetch import fetch_source
from agentic_fx.datafeed.news_probe import classify_failure
from agentic_fx.store import fetch_attempts, news_health, news_sources
from agentic_fx.store.rag import Rag

_log = logging.getLogger("agentic_fx.news")

UNKNOWN_FETCHER_REASON = "未知の取得方式"

# 保存 (埋め込み) を 1 回で行う記事の数。束ごとに RAG の lock を一度放し、停止を確かめる。
STORE_BATCH = 16

# 1 行を書く順番を待つ上限と、取り直すまでの間隔。
WRITE_WAIT_SEC = 30.0
WRITE_RETRY_SEC = 0.05

_T = TypeVar("_T")


class _EndCycle(BaseException):
    """この回をここで終える。源や保存の失敗を扱う `except Exception` には掛からない。"""


class _WriteTimeout(sqlite3.OperationalError):
    """書く順番が取れないまま待ちの上限を過ぎた。書込みの失敗として扱う。"""


def _is_busy(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)

__all__ = ["NewsCollector"]


class NewsCollector:
    """enabled な news_sources を全件回し、fetcher で取得して RAG へ upsert する。

    源ごとの取得結果は健康記録 (store/news_health) に残り、連続失敗や先方の
    拒否が続く源は段階的に間引かれる。健康記録を読めない周期は取得を見送る。

    scheduler とは別の thread で走る。DB の接続は 1 回の収集ごとに `open_conn`
    で開いて閉じ、書込みは 1 行ずつ `write_scope` の順番を取る。通信と記事の保存の
    間は順番も transaction も持たない。`stop_event` が立った後は書かずに終わる。
    """

    def __init__(self, open_conn: Callable[[], sqlite3.Connection], rag: Rag,
                 activity: ActivityLog, clock: Clock, *, timeout_sec: float,
                 stop_event: threading.Event | None = None,
                 write_scope: Callable[[], ContextManager] = nullcontext,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._open_conn = open_conn
        self._stop_event = stop_event if stop_event is not None else threading.Event()
        self._write_scope = write_scope
        self._monotonic = monotonic
        self.rag = rag
        self.activity = activity
        self.clock = clock
        self.timeout_sec = timeout_sec
        self._skip_reported: dict[str, datetime] = {}
        # 書込に失敗した源の (新しい記録, 取得前に読んだ DB の原文)。DB の原文が
        # 組の原文と文字列として一致する間だけ、現在の記録として使う。
        self._health_overlay: dict[str, tuple[news_health.Health, str | None]] = {}
        self._gate_errors: set[str] = set()

    def collect(self) -> int:
        """1 サイクル分の収集を実行する。取得記事総数を返す。

        個別ソースの失敗 (フェッチ層の例外) はスキップして次のソースへ
        進む — 1 ソースの障害で全体を止めない (グローバル制約)。停止の指示と、
        片付けられない書込みの失敗では、その回をそこで終える。
        """
        conn = self._open_conn()
        try:
            return self._collect(conn)
        except _EndCycle:
            return 0
        finally:
            conn.close()

    def _collect(self, conn: sqlite3.Connection) -> int:
        now = self.clock.now()
        total = 0
        for src in news_sources.list_enabled(conn):
            self._check_stop()
            name = src["name"]
            key = fetch_attempts.news_source_key(name)
            gate = self._gate(conn, name, key, now)
            if gate is None:
                continue
            raw, current, wait = gate
            if wait is not None:
                self._report_skip(name, current, wait)
                continue
            self._skip_reported.pop(name, None)
            if src["fetcher"] not in ("feed", "web"):
                # スキーマは fetcher の値を検証しない。別の方法で無言に代えると、壊れた
                # 抽出結果が記事として混ざる。要求は出さないので健康記録は更新しない。
                self._record_failure(name, UNKNOWN_FETCHER_REASON)
                continue
            self._remember_attempt(conn, key, now)
            self._check_stop()
            try:
                articles = fetch_source(src, timeout_sec=self.timeout_sec,
                                        cancelled=self._stop_event.is_set)
            except FetchCancelled:
                raise _EndCycle() from None
            except Exception as e:  # noqa: BLE001 — 1 ソース障害で止めない
                self._check_stop()
                failure = classify_failure(e, now)
                self._remember_retry_after(conn, key, failure, now)
                self._update_health(conn, name, raw, current, failure.kind, now,
                                    reason=failure.reason)
                self._record_failure(name, failure.reason)
                continue
            try:
                total += self._store(articles, now)
            except Exception as e:  # noqa: BLE001 — 保存側の障害は源の失敗に数えない
                self._check_stop()
                _log.warning("news source %s store failed (%s)", name, type(e).__name__)
                self.activity.write(Category.NEWS, "news_store_failed", name)
                continue
            self._update_health(conn, name, raw, current, "ok", now, count=len(articles))
        self._check_stop()
        removed = self.rag.cleanup_news(now, hours=48)
        self._check_stop()
        self.activity.write(Category.NEWS, "collected",
                            f"{total} articles ({removed} cleaned)")
        return total

    def _check_stop(self) -> None:
        if self._stop_event.is_set():
            raise _EndCycle()

    def _write(self, conn: sqlite3.Connection,
               op: Callable[[sqlite3.Connection], _T]) -> _T:
        """`op` (1 行を書いて commit する) を、書く順番を取って実行する。

        順番が取れない間と DB が他の書込みで塞がる間は取り直し、`WRITE_WAIT_SEC`
        を過ぎたら `_WriteTimeout`。失敗はその場で rollback する。
        """
        deadline = self._monotonic() + WRITE_WAIT_SEC
        while True:
            self._check_stop()
            try:
                with self._write_scope():
                    self._check_stop()
                    # 順番を持ったまま接続の中で待たない。読取りは普通に待つ
                    waited = conn.execute("PRAGMA busy_timeout").fetchone()[0]
                    conn.execute("PRAGMA busy_timeout=0")
                    try:
                        return op(conn)
                    except BaseException:
                        self._rollback(conn)
                        raise
                    finally:
                        conn.execute(f"PRAGMA busy_timeout={waited}")
            except WriteDeferred:
                pass
            except sqlite3.OperationalError as exc:
                if not _is_busy(exc):
                    raise
            if self._monotonic() >= deadline:
                raise _WriteTimeout("news write turn timed out")
            self._stop_event.wait(WRITE_RETRY_SEC)

    def _rollback(self, conn: sqlite3.Connection) -> None:
        """片付かなければ、この回をそこで終える (接続を閉じて捨てる)。"""
        try:
            conn.rollback()
            clean = not conn.in_transaction
        except Exception:  # noqa: BLE001
            clean = False
        if not clean:
            _log.warning("news cycle ended: rollback failed")
            raise _EndCycle()

    def _store(self, articles, now: datetime) -> int:
        """束に分けて保存し、保存件数を返す。同じ ID は束をまたがないよう先に後勝ちで畳む。"""
        by_id = {a.rag_id or a.url: {
            "url": a.url, "title": a.title, "body": a.body,
            "source_name": a.source_name, "published": a.published,
            **({"rag_id": a.rag_id} if a.rag_id else {})} for a in articles}
        rows = list(by_id.values())
        stored = 0
        for start in range(0, len(rows), STORE_BATCH):
            self._check_stop()
            stored += self.rag.add_news(rows[start:start + STORE_BATCH], now)
        return stored

    def _gate(self, conn: sqlite3.Connection, name: str, key: str, now: datetime):
        """(取得前の原文, 現在の記録, 実効待機) を返す。読めなければ None (見送り)。"""
        try:
            observed = news_health.read(conn, name)
            if news_health.needs_backoff_cap(observed, now):
                observed = self._write(
                    conn, lambda c, seen=observed: news_health.cap_backoff_for_collector(
                        c, name, seen, now))
            current = observed.record
            overlay = self._health_overlay.get(name)
            if overlay is not None:
                if overlay[1] == observed.raw:
                    current = overlay[0]
                else:
                    del self._health_overlay[name]
            attempt = news_health.load_attempt(conn, key)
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

    def _update_health(self, conn: sqlite3.Connection, name: str, raw: str | None,
                       current: news_health.Health | None, outcome: str,
                       now: datetime, *, count: int | None = None,
                       reason: str | None = None) -> None:
        try:
            record = news_health.next_record(current, outcome, now, count=count, reason=reason)
        except ValueError as exc:
            _log.warning("news source %s health update failed (%s)", name, type(exc).__name__)
            return
        try:
            self._write(conn, lambda c: news_health.write_if_unchanged(
                c, name, raw, record, now))
        except Exception as exc:  # noqa: BLE001 — 取得結果の扱いは止めない
            self._health_overlay[name] = (record, raw)
            _log.warning("news source %s health write failed (%s)", name, type(exc).__name__)
            return
        self._health_overlay.pop(name, None)

    def _remember_attempt(self, conn: sqlite3.Connection, key: str, now: datetime) -> None:
        try:
            self._write(conn, lambda c: fetch_attempts.record_attempt(c, key, now))
        except Exception as e:  # noqa: BLE001
            _log.warning("news attempt record failed (%s)", type(e).__name__)

    def _remember_retry_after(self, conn: sqlite3.Connection, key: str, failure,
                              now: datetime) -> None:
        if failure.retry_after is None:
            return
        try:
            self._write(conn, lambda c: fetch_attempts.record_retry_after(
                c, key, now, failure.retry_after, started_at=now))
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
