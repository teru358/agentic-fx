"""Bounded, closed-bar ingestion for the scheduler thread."""
from __future__ import annotations

import inspect
import logging
import time
from types import MappingProxyType
from typing import Mapping
from datetime import datetime, timedelta, timezone

import httpx

from agentic_fx._safe_error import safe_text
from agentic_fx.core import market_hours
from agentic_fx.datafeed.closed_bars import normalize_closed_range
from agentic_fx.datafeed.outage import EMPTY_REPORT, IngestTickReport
from agentic_fx.datafeed.planner import RequirementPlanner
from agentic_fx.datafeed.requirements import build_registry
from agentic_fx.datafeed import sources
from agentic_fx.store import outage_facts
from agentic_fx.store.ohlcv import upsert_cache_bars
from agentic_fx.symbols import priced_pairs

_log = logging.getLogger("agentic_fx.ingest")


# Soft (reference) keys back off from this many seconds, doubling per consecutive
# empty / failed / not-advancing attempt, and never beyond one bar width.
SOFT_BACKOFF_BASE_SEC = 60


# hard 1m key の通常取得は、水位のこの時間前から now までを毎回同じ要求で読み直す。
# 取得前水位以前で cache に無い足 (後着) の検出は、この固定窓の内側に限る
LATE_WINDOW = timedelta(minutes=10)

# 予算を延ばして取って失敗した足を、次に予算を延ばして試すまでの間隔
EXTENSION_RETRY_AFTER = timedelta(minutes=5)

# 失敗が続く足に、予算と同じ長さの時間を渡して試す間隔
FULL_TRY_AFTER = timedelta(minutes=5)

# 起動の後、必要な本数が保存より多いときに備えて、範囲を広げて取る間隔と回数
BACKFILL_INTERVAL = timedelta(hours=1)
BACKFILL_ATTEMPTS = 3
_NOT_WAITING = datetime.max.replace(tzinfo=timezone.utc)
UNVERIFIED_ALERT_AFTER = timedelta(seconds=300)
UNVERIFIED_ERROR_TEXT = "bridge time rule unverified while market open"


# これ以内の時計の戻りは揺れとみなし、次に取得する時刻をそのまま使う
CLOCK_JITTER = timedelta(minutes=1)


def soft_backoff_delay(attempt: int, width_sec: float) -> float:
    """Capped exponential delay after the ``attempt``-th consecutive miss (1-based)."""
    return min(width_sec, SOFT_BACKOFF_BASE_SEC * 2 ** (attempt - 1))


def classify_fetch_error(exc: BaseException) -> str:
    """``source_unavailable`` for transport faults and 5xx, otherwise ``fetch_failed``."""
    if isinstance(exc, (sources.BridgeTimeRuleMismatch,
                        sources.BridgeTimeUnverified)):
        return "source_unavailable"
    if isinstance(exc, httpx.HTTPStatusError):
        return ("source_unavailable" if exc.response.status_code >= 500
                else "fetch_failed")
    if isinstance(exc, (httpx.TransportError, OSError)):
        return "source_unavailable"
    return "fetch_failed"


class Ingest:
    """Fetch required native bars before the core critical section, then save them."""

    def __init__(self, settings, deployed_plugins=(), *, fetch=None, planner=None,
                 monotonic=time.monotonic, read_conn=None,
                 close_only_pairs=()) -> None:
        self.settings = settings
        # 同じ名前の参照銘柄があっても、建玉の保護に使う価格として取る
        self.price_pairs = frozenset(priced_pairs(settings, close_only_pairs))
        self.source = settings.datafeed.primary
        self.storage_source = "mt5-live" if self.source == "mt5" else self.source
        self.registry = build_registry(settings, deployed_plugins,
                                       close_only_pairs=close_only_pairs)
        self.planner = planner or RequirementPlanner()
        self.fetch = fetch or self._fetch_primary
        self.monotonic = monotonic
        self.read_conn = read_conn
        self.next_probe_at: dict[tuple[str, str], datetime] = {}
        self._backoff: dict[tuple[str, str], int] = {}
        self._last_now: datetime | None = None
        self._pending: dict[tuple[str, str], list] = {}
        self._late: list = []
        self._late_detected_at: datetime | None = None
        self._deferred: list[tuple[str, str]] = []
        # 失敗が続く hard key と、時間が足りず取れていない 1 分足が待ち始めた時刻 (取得の順番だけに使う)
        self._failing: set[tuple[str, str]] = set()
        self._waiting_ones: dict[tuple[str, str], datetime] = {}
        # 失敗が続く通貨の 1 分足と判断足を、次に予算と同じ長さで試せる時刻
        self._full_try_at: dict[tuple[str, str], datetime] = {}
        # 範囲を広げて取った回数、次に広げてよい時刻、失敗の後に普段の範囲で取り直すもの
        self._backfill_count: dict[tuple[str, str], int] = {}
        self._backfill_at: dict[tuple[str, str], datetime] = {}
        self._backfill_recovery: set[tuple[str, str]] = set()
        # 予算が足りず取れなかった、取引通貨のその他の足 (古い順) と、予算を延ばして次に試せる時刻
        self._deferred_others: list[tuple[str, str]] = []
        self._extension_retry_at: dict[tuple[str, str], datetime] = {}
        self._soft_deferred: list[tuple[str, str]] = []
        self._soft_last_attempt: dict[tuple[str, str], int] = {}
        self._soft_last_request_at: dict[tuple[str, str], datetime] = {}
        self._rejected_soft: set[tuple[str, str]] = set()
        self._soft_state: dict[tuple[str, str], str] = {}
        self._attempt_serial = 0
        self.last_request_count = 0
        self.budget_exhausted = False
        self.last_errors: dict[tuple[str, str], str] = {}
        self._unverified_since: dict[tuple[str, str], datetime] = {}
        self._unverified_reported: set[tuple[str, str]] = set()
        # Replaced wholesale by the scheduler thread each prepare; other threads
        # only read the reference, so no lock is needed.
        self.reference_fetch_state: Mapping[tuple[str, str], str] = MappingProxyType({})

    @property
    def keys(self):
        return self.registry.keys()

    def _is_hard(self, key) -> bool:
        """Trading-pair keys keep the per-tick schedule whatever asked for them; only other reference keys are soft."""
        return key[0] in self.settings.pairs or not self.registry.is_reference(*key)

    def _priority(self, key):
        _, interval = key
        if interval == "1m":
            return 0
        return 1 if interval in self.settings.datafeed.primary_intervals else 2

    def _ordered_hard_keys(self):
        """予算切れの判断足、1 分足、判断足、その他の順。失敗が続く通貨は、残りの予算を
        使い切っても他の通貨の 1 分足を止めないよう、正常な 1 分足の後に回す。1 分足と
        その他の足は、長く待っているものを先にする。"""
        normal = sorted((key for key in self.keys if self._is_hard(key)),
                        key=lambda key: (self._priority(key), key))
        failing_pairs = {pair for pair, _ in self._failing}
        ones = sorted((key for key in normal if self._priority(key) == 0),
                      key=lambda key: (key in self._failing,
                                       self._waiting_ones.get(key, _NOT_WAITING),
                                       key[0] in failing_pairs, key))
        decisions = [key for key in normal if self._priority(key) == 1]
        others = [key for key in normal if self._priority(key) == 2]
        deferred_decisions = [key for key in self._deferred if key in decisions]
        return tuple(dict.fromkeys([
            *(key for key in deferred_decisions if key[0] not in failing_pairs),
            *(key for key in ones if key not in self._failing),
            *deferred_decisions, *ones, *decisions,
            *(key for key in self._deferred_others if key in others), *others]))

    def _next_full_try(self, now):
        """この tick で予算と同じ長さの時間を渡す足。失敗が続く 1 分足と、失敗が続く足が
        ある通貨の判断足のうち、試せる時刻を一番長く過ぎているもの。"""
        failing_pairs = {pair for pair, _ in self._failing}
        due = [key for key in self._ordered_hard_keys()
               if (key in self._failing if self._priority(key) == 0
                   else self._priority(key) == 1 and key[0] in failing_pairs)
               and self.next_probe_at.get(key, now) <= now
               and self._full_try_at.get(key, now) <= now]
        # まだ試していない足を先にする。試した足だけで枠を回し続けない
        return min(due, key=lambda key: (key in self._full_try_at,
                                         self._full_try_at.get(key, now)), default=None)

    def _ordered_soft_keys(self):
        """Previously deferred keys first, then the least recently attempted."""
        soft = [key for key in self.keys if not self._is_hard(key)]
        deferred = set(self._soft_deferred)
        return tuple(sorted(soft, key=lambda key: (
            0 if key in deferred else 1, self._soft_last_attempt.get(key, -1), key)))

    def _ordered_keys(self):
        return (*self._ordered_hard_keys(), *self._ordered_soft_keys())

    def _watermark(self, conn, key):
        row = conn.execute("SELECT MAX(bar_time) FROM ohlcv_cache WHERE symbol=? AND interval=? AND source=?",
                           (key[0], key[1], self.storage_source)).fetchone()
        return datetime.fromisoformat(row[0]) if row and row[0] else None

    def _is_late_window_key(self, key) -> bool:
        return key[1] == "1m" and self._is_hard(key)

    def _cached_times(self, conn, key, start, end) -> set[datetime]:
        rows = conn.execute(
            "SELECT bar_time FROM ohlcv_cache WHERE symbol=? AND interval=? AND source=? "
            "AND bar_time>=? AND bar_time<=?",
            (key[0], key[1], self.storage_source, start.isoformat(),
             end.isoformat())).fetchall()
        return {datetime.fromisoformat(r[0]) for r in rows}

    def _request(self, pair, interval, start, end, timeout):
        params = inspect.signature(self.fetch).parameters
        if "timeout" in params:
            return self.fetch(pair, interval, start, end, timeout=timeout)
        return self.fetch(pair, interval, start, end)

    def _reference_symbol_allowed(self, symbol: str) -> bool:
        """A non-trading symbol is fetched only when it is a valid watched raw name."""
        if symbol in self.settings.pairs:
            return True
        try:
            sources.MT5RawSymbol.parse(symbol)
        except ValueError:
            return False
        return (self.source == "mt5"
                and symbol in (getattr(self.settings.datafeed, "watch_symbols", ()) or ()))

    def prepare(self, now: datetime, conn=None) -> tuple[int, IngestTickReport]:
        """Collect due keys without writing.  ``conn`` is read-only in production.

        戻り値は ``(count, report)``。``report`` はこの tick 限りの immutable
        なスナップショットであり、``self.last_errors`` (失敗した key が後で
        成功してもクリアされずに残り続ける永続的な再試行制御) には依存しない
        — 一度失敗した key が次 tick で成功すれば ``report.succeeded`` に載る。

        hard key (取引 pair の価格) を全て先に試し、soft key (参照系列) は残りの
        budget だけを使う。soft の結果は ``report.attempted`` 以下の集合に入れず
        ``soft_*`` に分ける。

        取引通貨の足のうち 1 分足でも判断足でもないものは、1 分足と判断足が済んだ後に
        取る。1 分足が budget を使い切る間も取れるよう、そこから budget の半分までは
        budget を超えてよい。1 分足の順番と時間は変えない。

        時間が足りずに打ち切られた 1 分足は、失敗が続く足に数えず、待った順に次の tick で
        取る。失敗が続く 1 分足は最後に回し、その通貨の判断足と合わせて、ときどき 1 つだけ
        budget と同じ長さで試す。残り時間だけで試し続けると、直っても戻れない。
        """
        conn = conn or self.read_conn
        if conn is None:
            raise ValueError("prepare requires a read connection")
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        now = now.astimezone(timezone.utc)
        self._pending.clear()
        self._late = []
        self._late_detected_at = now
        self.last_request_count = 0
        self.budget_exhausted = False
        if not market_hours.is_market_open(now):
            self._unverified_since.clear()
            self._unverified_reported.clear()
            return 0, EMPTY_REPORT
        started = self.monotonic()
        budget = self.settings.datafeed.ingest_budget_sec
        if self._last_now is not None and self._last_now - now > CLOCK_JITTER:
            # 時計が戻った。先の時刻で決めた次の取得を待つと、建玉の保護に足が届かない。
            # 小さな揺れでは消さない (消すと tick ごとに要求が飛ぶ)
            self.next_probe_at.clear()
            self._backoff.clear()
            self._extension_retry_at.clear()
            self._waiting_ones.clear()
            self._full_try_at.clear()
            self._backfill_at.clear()
            self._unverified_since.clear()
            self._last_now = now
        self._last_now = now if self._last_now is None else max(self._last_now, now)
        grace = timedelta(seconds=self.settings.datafeed.closed_bar_grace_sec)
        deferred = []
        full_try_key = self._next_full_try(now)
        asked = False                        # この tick で先に別の要求をしたか
        one_asked = False                    # この tick で 1 分足を要求したか
        deferred_others: list[tuple[str, str]] = []
        attempted: set[tuple[str, str]] = set()
        succeeded: set[tuple[str, str]] = set()
        empty: set[tuple[str, str]] = set()
        failed_errors: dict[tuple[str, str], str] = {}
        soft_deferred: list[tuple[str, str]] = []
        soft_attempted: set[tuple[str, str]] = set()
        soft_succeeded: set[tuple[str, str]] = set()
        soft_empty: set[tuple[str, str]] = set()
        soft_failed: dict[tuple[str, str], str] = {}
        soft_waiting: set[tuple[str, str]] = set()
        pre_watermarks: dict[tuple[str, str], datetime | None] = {}
        late_bars: list = []
        soft_keys = {key for key in self.keys if not self._is_hard(key)}
        others_end: float | None = None      # その他の足を取り終える時刻
        extended = False
        for key in self._ordered_keys():
            soft = key in soft_keys
            if soft and key in self._rejected_soft:
                continue
            if self.next_probe_at.get(key, now) > now:
                if soft:
                    soft_waiting.add(key)
                continue
            other = not soft and self._priority(key) == 2
            one = not soft and self._priority(key) == 0
            full_try = key == full_try_key
            if other:
                clock = self.monotonic()
                if others_end is None:
                    others_end = max(started + budget, clock + budget / 2)
                    extended = others_end > started + budget
                # 残りわずかの時間で要求すると、届くはずの足まで失敗になる
                short = others_end - clock < budget / 4
                if short or (extended and self._extension_retry_at.get(key, now) > now):
                    self.budget_exhausted = True
                    deferred_others.append(key)
                    continue
            elif not full_try and self.monotonic() - started >= budget:
                self.budget_exhausted = True
                if soft:
                    soft_deferred.append(key)
                    self._soft_state[key] = "budget_deferred"
                elif self._priority(key) == 1:
                    deferred.append(key)
                else:
                    self._waiting_ones.setdefault(key, now)
                continue
            pair, interval = key
            if soft and not self._reference_symbol_allowed(pair):
                self._rejected_soft.add(key)
                soft_failed[key] = "symbol_rejected"
                self._soft_state[key] = "symbol_rejected"
                _log.warning("reference symbol rejected for %s %s", pair, interval)
                continue
            watermark = self._watermark(conn, key)
            required = self.registry.required_closed_bars(pair, interval)
            plan = self.planner.plan(self.source, interval, required)
            if not plan.ok:
                if soft:
                    if self._soft_state.get(key) != "plan_failed":
                        _log.warning("reference plan failed for %s %s", pair, interval)
                    self._soft_state[key] = "plan_failed"
                continue
            (soft_attempted if soft else attempted).add(key)
            window_key = self._is_late_window_key(key)
            lookback = (LATE_WINDOW if window_key
                        else timedelta(minutes=sources.INTERVAL_MIN[interval]))
            start = (now - timedelta(days=plan.days) if watermark is None
                     else watermark - lookback)
            early_decision = (not soft and self._priority(key) == 1
                              and key in self._deferred and not one_asked)
            due = (interval != "1m" and self._backfill_count.get(key, 0) < BACKFILL_ATTEMPTS
                   and self._backfill_at.get(key, now) <= now)
            wide = (due and key not in self._backfill_recovery
                    and not early_decision and not full_try)
            if wide:
                start = min(start, now - timedelta(days=plan.days))
            # 保存が空なら、広げないときも最初から広い範囲になるので数える
            counted = due and (wide or watermark is None)
            if full_try:
                self._full_try_at[key] = now + FULL_TRY_AFTER
                remaining = budget
            else:
                end = others_end if other else started + budget
                remaining = max(0.01, end - self.monotonic())
            timeout = min(remaining, max(0.01, budget / 2)) if soft else remaining
            # 最初の要求でも時計はわずかに進むので、時間の比較だけでは満額と見分けられない
            shortened, asked = asked and remaining < budget, True
            if soft:
                self._attempt_serial += 1
                self._soft_last_attempt[key] = self._attempt_serial
                self._soft_last_request_at[key] = now
            width = timedelta(minutes=sources.INTERVAL_MIN[interval])
            if counted:
                self._backfill_count[key] = self._backfill_count.get(key, 0) + 1
                self._backfill_at[key] = now + BACKFILL_INTERVAL
            if one:
                one_asked = True
            try:
                raw = self._request(pair, interval, start, now, timeout)
                self._unverified_since.pop(key, None)
                self._unverified_reported.discard(key)
                bars = normalize_closed_range(raw, interval=interval, start=start,
                                              end=now, cutoff=now, grace=grace)
                self._backfill_recovery.discard(key)
                if window_key:
                    cached = (set() if watermark is None
                              else self._cached_times(conn, key, start, watermark))
                    late = [b for b in bars
                            if watermark is not None and b.ts <= watermark
                            and b.ts not in cached]
                    pre_watermarks[key] = watermark
                    late_bars.extend(late)
                self._pending[key] = bars
                self.last_request_count += 1
                (soft_succeeded if soft else succeeded).add(key)
                self._extension_retry_at.pop(key, None)
                self._failing.discard(key)
                self._waiting_ones.pop(key, None)
                if not bars:
                    (soft_empty if soft else empty).add(key)
                newest = max((b.ts for b in bars), default=watermark)
                if soft:
                    # The next bar closes one width after the newest one's end; when
                    # that moment has already passed (market closed, late bar) the
                    # source is polled with capped backoff instead.
                    expected = None if newest is None else newest + 2 * width + grace
                    self._soft_state[key] = "ok"
                    if expected is not None and expected > now:
                        self._backoff[key] = 0
                        self.next_probe_at[key] = expected
                    else:
                        self._soft_miss(key, now, width)
                    continue
                # 次に取りに行くのは次に取引される足の確定時刻 (閉場は飛ばす)。
                # 取得時刻 + 足幅にすると、10:22 に 09:00 の 1h 足を取ったあと 11:22 まで
                # 取りに行かず、10:00 の足が 22 分遅れて判断も遅れる (2026-09-22 実機)。
                # 期待時刻を過ぎても足が無いときだけ、足幅を上限に指数 backoff で再試行
                expected = None if newest is None else market_hours.next_bar_confirmation(
                    newest, width, grace)
                if expected is not None and expected > now:
                    self._backoff[key] = 0
                    self.next_probe_at[key] = expected
                else:
                    attempt = self._backoff.get(key, 0) + 1
                    self._backoff[key] = attempt
                    delay = min(sources.INTERVAL_MIN[interval] * 60, 2 ** attempt)
                    self.next_probe_at[key] = now + timedelta(seconds=delay)
            except Exception as exc:  # one broken key must not suppress protection
                if counted:
                    self._backfill_recovery.add(key)
                if isinstance(exc, sources.BridgeTimeUnverified):
                    (soft_attempted if soft else attempted).discard(key)
                    attempt = self._backoff.get(key, 0) + 1
                    self._backoff[key] = attempt
                    delay = min(sources.INTERVAL_MIN[interval] * 60, 2 ** attempt)
                    self.next_probe_at[key] = now + timedelta(seconds=delay)
                    _log.info("ingest deferred for %s %s: %s", pair, interval, exc)
                    since = self._unverified_since.setdefault(key, now)
                    if (now - since >= UNVERIFIED_ALERT_AFTER
                            and key not in self._unverified_reported):
                        self._unverified_reported.add(key)
                        self.last_errors[key] = UNVERIFIED_ERROR_TEXT
                        _log.warning(
                            "ingest still deferred for %s %s: bridge time rule "
                            "unverified for %d sec while the market is open",
                            pair, interval, int((now - since).total_seconds()))
                    continue
                self._unverified_since.pop(key, None)
                self._unverified_reported.discard(key)
                self.last_request_count += 1
                if wide and watermark is not None and not soft:
                    # 普段の範囲なら取れるかもしれないので、故障とせず次の tick に取り直す
                    attempted.discard(key)
                    self.next_probe_at[key] = now
                    if self._priority(key) == 1:
                        deferred.append(key)
                    _log.warning("ingest backfill failed for %s %s: %s", pair, interval,
                                 safe_text(str(exc)))
                    continue
                # 失敗した要求の URL には鍵が載りうる
                text = safe_text(str(exc))
                self.last_errors[key] = text
                if soft:
                    soft_failed[key] = text
                    self._soft_state[key] = classify_fetch_error(exc)
                    self._soft_miss(key, now, width)
                else:
                    self.next_probe_at[key] = now
                    failed_errors[key] = text
                    cut = (one and shortened
                           and isinstance(exc, (TimeoutError, httpx.TimeoutException)))
                    if cut and key not in self._failing:
                        self._waiting_ones.setdefault(key, now)
                    elif self._priority(key) < 2:
                        # その他の足は最後に取るので、失敗しても通貨の 1 分足を後に回す理由にならない
                        if key not in self._failing:
                            self._full_try_at[key] = now + FULL_TRY_AFTER
                        self._waiting_ones.pop(key, None)
                        self._failing.add(key)
                    if other and extended:
                        self._extension_retry_at[key] = now + EXTENSION_RETRY_AFTER
                _log.warning("ingest failed for %s %s: %s", pair, interval, text)
        self._deferred = deferred
        self._deferred_others = deferred_others
        self._soft_deferred = soft_deferred
        self.reference_fetch_state = MappingProxyType(
            {key: state for key, state in self._soft_state.items() if key in soft_keys})
        _log.info("ingest requests=%d budget_exhausted=%s", self.last_request_count,
                  self.budget_exhausted)
        report = IngestTickReport(
            attempted=frozenset(attempted),
            succeeded=frozenset(succeeded),
            failed=frozenset(failed_errors.items()),
            deferred=frozenset(deferred),
            empty=frozenset(empty),
            soft_attempted=frozenset(soft_attempted),
            soft_succeeded=frozenset(soft_succeeded),
            soft_failed=frozenset(soft_failed.items()),
            soft_deferred=frozenset(soft_deferred),
            soft_empty=frozenset(soft_empty),
            soft_backoff_waiting=frozenset(soft_waiting),
            pre_watermarks=tuple(sorted(pre_watermarks.items(), key=lambda kv: kv[0])),
            late_bars=tuple(sorted(late_bars, key=lambda b: (b.ts, b.symbol, b.interval))))
        self._late = list(report.late_bars)
        return self.last_request_count, report

    def _soft_miss(self, key, now: datetime, width: timedelta) -> None:
        attempt = self._backoff.get(key, 0) + 1
        self._backoff[key] = attempt
        backoff_due = now + timedelta(
            seconds=soft_backoff_delay(attempt, width.total_seconds()))
        rate_due = self._soft_last_request_at.get(key, now) + width
        self.next_probe_at[key] = max(backoff_due, rate_due)

    def commit(self, conn) -> int:
        """取得した足と未検査の後着足を 1 つの transaction で保存して commit する。"""
        written = 0
        try:
            for bars in self._pending.values():
                written += upsert_cache_bars(conn, bars, source=self.storage_source,
                                             commit=False)
            if self._late:
                outage_facts.add_late_bars(conn, self._late, self.storage_source,
                                           detected_at=self._late_detected_at)
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            self._pending.clear()
            self._late = []
        return written

    def _fetch_primary(self, pair, interval, start, end, *, timeout):
        # The public source adapters all carry explicit transport timeouts.  MT5
        # additionally supports an exact range; other adapters receive the
        # planner's bounded calendar window and are normalized above.
        source = self.source
        if source == "mt5":
            if pair not in self.price_pairs:
                if not self._reference_symbol_allowed(pair):
                    raise ValueError("reference symbol rejected")
                return sources.mt5_raw_bars_range(
                    self.settings.datafeed.mt5.bridge_url,
                    sources.MT5RawSymbol.parse(pair), interval, start, end,
                    timeout=timeout)
            return sources.mt5_bars_range(self.settings.datafeed.mt5.bridge_url,
                                           pair, interval, start, end,
                                           timeout=timeout)
        days = max(1, int((end - start).total_seconds() / 86400) + 1)
        if source == "yfinance":
            return sources.yf_bars(pair, interval, days, timeout=timeout)
        if source == "twelvedata":
            import os
            key = os.environ.get("TWELVEDATA_API_KEY")
            if not key:
                raise RuntimeError("TWELVEDATA_API_KEY is unset")
            return sources.td_bars(key, pair, interval, days, timeout=timeout)
        raise ValueError(f"unsupported primary source: {source}")
