"""価格源の観測結果の保存。後着足の判定・消費は scheduler の注文保護が行う。"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from agentic_fx.activity import Category
from agentic_fx.core import market_hours
from agentic_fx.core.contracts import OrderStatus
from agentic_fx.core.executor import _EXPOSURE
from agentic_fx.core.failure_backoff import FailureBackoff
from agentic_fx.core.timeutil import as_utc
from agentic_fx.datafeed import notice_rules, outage_transition
from agentic_fx.store import ohlcv, orders, outage_facts
from agentic_fx.store.db import rollback_or_block

DATA_STATES = ("ready", "stopped")
NOTICE_STATES = ("stopped", "resumed")
log = logging.getLogger(__name__)
_PENDING_NOTICE_LIMIT = 64
_KNOWN_STATUSES = tuple(status.value for status in OrderStatus)


def unknown_guidance() -> dict:
    return {"phase": "unknown", "next_action": "check_status", "problems": [],
            "stopped_since": None}


@dataclass(frozen=True, slots=True)
class IngestTickReport:
    """`Ingest.prepare()` が 1 tick ごとに使い捨てる、真に immutable な報告。

    - ``attempted``: この tick に実際にリクエストを試みた key。
    - ``succeeded``: 例外なく応答が返った key (0 本の応答も含む — 空応答か
      どうかは ``empty`` を見る)。
    - ``failed``: 例外が起きた key と、その tick 限りのエラー文字列の組。
      `Ingest.last_errors` (失敗した key が後で成功してもクリアされず残留
      する既存の再試行制御) とは独立 — 前回失敗して今回成功した key は
      ここには現れない。
    - ``deferred``: budget 切れで持ち越した判断足優先度の key (未試行)。
    - ``empty``: 成功したが 0 本だった key。
    - ``soft_*``: hard の要求が無い key (参照系列など) だけの同名の集合。
      ``attempted`` 以下の集合には soft key を決して入れない。soft の失敗や
      空応答は outage の判定に使われない。``soft_backoff_waiting`` は
      backoff 待ちで今回は probe しなかった soft key。

    ``attempted``/``failed``/``succeeded``/``deferred``/``empty`` の
    いずれにも無い key は「backoff 待ちで今回はそもそも probe しなかった」
    (not-attempted) と読む契約。
    """

    attempted: frozenset[tuple[str, str]]
    succeeded: frozenset[tuple[str, str]]
    failed: frozenset[tuple[tuple[str, str], str]]
    deferred: frozenset[tuple[str, str]]
    empty: frozenset[tuple[str, str]]
    soft_attempted: frozenset[tuple[str, str]] = frozenset()
    soft_succeeded: frozenset[tuple[str, str]] = frozenset()
    soft_failed: frozenset[tuple[tuple[str, str], str]] = frozenset()
    soft_deferred: frozenset[tuple[str, str]] = frozenset()
    soft_empty: frozenset[tuple[str, str]] = frozenset()
    soft_backoff_waiting: frozenset[tuple[str, str]] = frozenset()
    # hard 1m key の固定窓の取得 (成功した key だけ) の取得前水位と
    # 取得前水位以前で同 source の cache に無かった足 (後着)。いずれも key 順・時刻順の tuple
    pre_watermarks: tuple = ()
    late_bars: tuple = ()


EMPTY_REPORT = IngestTickReport(
    attempted=frozenset(), succeeded=frozenset(), failed=frozenset(),
    deferred=frozenset(), empty=frozenset())


@dataclass(frozen=True, slots=True)
class _Outcome:
    state: str
    epoch: int
    activities: tuple
    attempt_ok: dict
    problems: list
    notices: tuple
    read_error: bool


def _iso(dt: datetime) -> str:
    return as_utc(dt).isoformat()


class OutageStateMachine:
    def __init__(self, conn, *, hard_keys, interval_widths: dict[str, timedelta],
                 grace: timedelta, storage_source: str, activity=None,
                 startup_recovery: bool = False, protection_behind=lambda: False) -> None:
        self.conn = conn
        self.hard_keys = frozenset(hard_keys)
        self.interval_widths = dict(interval_widths)
        self.grace = grace
        self.storage_source = storage_source
        self.activity = activity
        self.protection_behind = protection_behind
        self._startup_wait = startup_recovery
        self._first_observe = True
        self._attempt_restored = False
        self._last_attempt_ok = {}
        self._problems = []
        self._observe_failed = False
        self._observe_failure_at = None
        self._own_transaction_left_open = False
        self._pending_notices = []
        self._failures = FailureBackoff()

    def release_startup_wait(self) -> None:
        self._startup_wait = False

    @property
    def state(self) -> str:
        return self.state_from(self.conn)

    def state_from(self, conn) -> str:
        if self._observe_failed or self._startup_wait:
            return "stopped"
        try:
            return self._load_row(conn=conn)["state"]
        except Exception:
            return "stopped"

    def status(self, *, conn=None) -> dict:
        return self._load_row(conn=conn)

    def guidance_snapshot(self, now: datetime, *, conn=None) -> dict:
        try:
            row = self._load_row(conn=conn)
        except Exception:
            return unknown_guidance()
        state = "stopped" if self._observe_failed or self._startup_wait else row["state"]
        phase = "starting" if self._startup_wait else state
        if self._observe_failed:
            phase = "stopped"
        return {"state": state, "epoch": row["epoch"], "phase": phase,
                "next_action": "none" if phase == "ready" else "wait_recovery",
                "observe_failed": self._observe_failed, "problems": list(self._problems),
                "stopped_since": (None if row["state"] == "ready" else row.get("entered_degraded_at")),
                "source": self.storage_source}

    def observe(self, now: datetime, report: IngestTickReport) -> str:
        now = as_utc(now)
        try:
            outcome = self._commit_observation(now, report)
        except Exception:
            self._observe_failed = True
            if self._observe_failure_at is None:
                self._observe_failure_at = now
            raise
        self._observe_failed = False
        self._retry_pending_notices()
        if isinstance(outcome, str):
            return self.state
        self._observe_failure_at = None
        self._first_observe = False
        self._startup_wait = False
        self._attempt_restored = self._attempt_restored or not outcome.read_error
        self._last_attempt_ok = outcome.attempt_ok
        self._problems = outcome.problems
        self._record_notices(outcome.epoch, now, outcome.notices)
        if outcome.read_error:
            if self._failures.due("datafeed_state_unreadable", now):
                log.warning("datafeed_state_unreadable")
                self._write_activity("datafeed_state_unreadable", f"epoch={outcome.epoch}")
        else:
            self._failures.recovered("datafeed_state_unreadable")
        for event, summary in outcome.activities:
            self._write_activity(event, summary)
        return outcome.state

    def _commit_observation(self, now: datetime, report: IngestTickReport):
        """休場なら現在の state (str)、そうでなければ commit 済みの遷移結果。"""
        # observe は自分の transaction を所有する。呼び出し元の未確定の書き込みが
        # ある状態で入ると、それを黙って commit してしまうので入口で拒否する。
        if self._own_transaction_left_open:
            # 残骸が既に無ければ (接続側で閉じられた) 何もせず印だけ下ろす。
            # 他人の transaction を巻き込まないため、印が立っていないときは触らない。
            # rollback が失敗すれば例外で抜ける (印は残り、次の tick でまた試す)。
            if self.conn.in_transaction:
                self.conn.rollback()
                unblock = getattr(self.conn, "unblock_commit", None)
                if unblock is not None:
                    unblock()
            self._own_transaction_left_open = False
        if self.conn.in_transaction:
            raise RuntimeError(
                "observe は自分の transaction を所有する: 呼び出し元の未確定の"
                "書き込みがある状態では呼べない")
        # 注文の読取りから状態の保存まで、別接続の書込みを入れない。
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._insert_row_if_missing(self.conn, now)
            if not market_hours.is_market_open(now):
                result = self._load_row()["state"]
            else:
                result = self._observe_open(now, report, self._load_row())
            self.conn.commit()
        except BaseException:
            # 戻せなければ接続に commit を拒否させ、同じ接続の後続の処理に途中の観測を確定させない
            rollback_or_block(self.conn)
            self._own_transaction_left_open = self.conn.in_transaction
            raise
        return result

    def _observe_open(self, now: datetime, report: IngestTickReport, row: dict) -> _Outcome:
        attempt_ok = dict(self._last_attempt_ok)
        read_error = False
        try:
            key_facts = outage_facts.load_key_facts(self.conn, self.storage_source)
            flat = self._is_flat(self.conn)
            watermarks = self._read_watermarks(now)
        except Exception:
            key_facts, watermarks, flat, read_error = {}, {}, False, True
        if not self._attempt_restored:
            for key, kf in key_facts.items():
                if key in self.hard_keys and kf.last_attempt_ok is False:
                    attempt_ok.setdefault(key, False)
        hard_failed = {key for key, _ in report.failed if key in self.hard_keys}
        hard_empty = self.hard_keys & report.empty
        one_m = frozenset(key for key in self.hard_keys if key[1] == "1m") or self.hard_keys
        views: list[outage_transition.KeyView] = []
        stall_starts: dict[tuple[str, str], datetime | None] = {}
        for key in sorted(self.hard_keys):
            mark = watermarks.get(key)
            stalled = self._is_stalled(now, key[1], mark)
            if key in hard_failed:
                status = outage_transition.STATUS_FAILED
            elif key in hard_empty:
                status = outage_transition.STATUS_EMPTY
            elif key in report.succeeded:
                status = outage_transition.STATUS_OK
            else:
                status = outage_transition.STATUS_IDLE
            kf = key_facts.get(key)
            same_run = kf is not None and kf.stall_start is not None and kf.observed_through == mark
            carried = kf.stall_start if same_run else None
            if stalled:
                base = self._expected(key[1], mark)
                start = min(carried, base) if carried is not None else base
            elif status in (outage_transition.STATUS_FAILED, outage_transition.STATUS_EMPTY):
                start = carried if carried is not None else now
            elif status == outage_transition.STATUS_IDLE and carried is not None:
                start = carried
            else:
                start = None
            stall_starts[key] = start
            views.append(outage_transition.KeyView(key, key in one_m, status, stalled, start))
        stalled_keys = {v.key for v in views if v.stalled}
        for key in self.hard_keys:
            if key in report.succeeded and key not in report.empty:
                attempt_ok[key] = True
            elif key in hard_failed or key in hard_empty:
                attempt_ok[key] = False
        # 上位足は取得しない tick があるため、直近の試行結果を据え置く。
        gate_keys = one_m
        healthy = (not hard_failed and not hard_empty and not stalled_keys
                   and all(key in report.succeeded and key not in report.empty
                           for key in gate_keys)
                   and all(attempt_ok.get(key) is not False
                           for key in self.hard_keys - gate_keys))
        prior_activities = ()
        if self._observe_failure_at is not None:
            # 保存できなかった停止も、回復後の安定時間からは除く。
            row, previous = outage_transition.outage_transition(row, outage_transition.Facts(
                now=self._observe_failure_at, flat=flat, keys=(), healthy=False, read_error=True))
            prior_activities = previous.activities
        epoch = row["epoch"]
        noticed = self._notice_recorded(epoch, ("stopped", "awaiting_resume"))
        resumed = self._notice_recorded(epoch, ("resumed",))
        facts = outage_transition.Facts(
            now=now, flat=flat, keys=tuple(views), healthy=healthy,
            read_error=read_error, noticed=noticed, resumed_recorded=resumed,
            stopped_recorded=self._notice_recorded(epoch, ("stopped",), normal_key=True),
            protection_behind=self._first_observe or self.protection_behind())
        next_row, effects = outage_transition.outage_transition(row, facts)
        self._save_state(updated_at=_iso(now), **next_row)
        if effects.recovered and effects.notices:
            self._insert_notices_with_recovery(next_row["epoch"], now, effects.notices)
        if not read_error:
            for pair, interval in self.hard_keys:
                key = (pair, interval)
                outage_facts.save_key_facts(
                    self.conn, pair, interval, self.storage_source,
                    observed_through=watermarks.get(key), stall_start=stall_starts.get(key),
                    last_attempt_ok=attempt_ok.get(key), now=now)
        problems = [{"pair": k.key[0], "interval": k.key[1], "reason": reason}
                    for k in views for reason in ("stalled", "failed", "empty")
                    if (k.stalled if reason == "stalled" else k.status == reason)]
        previous_reasons = {(p["pair"], p["interval"]): p["reason"] for p in self._problems
                            if p["reason"] in ("failed", "empty")}
        for key in sorted(self.hard_keys - gate_keys):
            if attempt_ok.get(key) is False and key not in hard_failed and key not in hard_empty:
                problems.append({"pair": key[0], "interval": key[1],
                                 "reason": previous_reasons.get(key, "failed")})
        return _Outcome(next_row["state"], next_row["epoch"], prior_activities + effects.activities,
                        attempt_ok, problems, effects.notices, read_error)

    def _notice_recorded(self, epoch: int, kinds: tuple[str, ...], *, normal_key=False) -> bool:
        try:
            marks = ",".join("?" for _ in kinds)
            key_clause = " AND request_key=''" if normal_key else ""
            return (self.conn.execute(
                f"SELECT 1 FROM datafeed_outage_notices WHERE epoch=? AND notice_state IN ({marks})"
                + key_clause,
                (epoch, *kinds)).fetchone() is not None
                or any(e == epoch and any(kind in kinds and (not normal_key or key == "") for kind, key in entries)
                       for e, _now, entries in self._pending_notices))
        except Exception:
            return False

    def _is_flat(self, conn) -> bool:
        return not orders.list_by_status(conn, *_EXPOSURE) and not self._has_unknown_status(conn)

    @staticmethod
    def _has_unknown_status(conn) -> bool:
        marks = ",".join("?" * len(_KNOWN_STATUSES))
        return conn.execute(
            f"SELECT 1 FROM orders WHERE status NOT IN ({marks}) LIMIT 1",
            _KNOWN_STATUSES).fetchone() is not None

    def _ensure_row(self, now: datetime, conn=None) -> None:
        c = conn if conn is not None else self.conn
        with c:
            self._insert_row_if_missing(c, now)

    def _insert_row_if_missing(self, c, now: datetime) -> None:
        """commit はしない。呼び出し側の transaction の中で使う。"""
        row = c.execute(
            "SELECT 1 FROM datafeed_outage_state WHERE id=1").fetchone()
        if row is None:
            c.execute(
                "INSERT INTO datafeed_outage_state "
                "(id, state, epoch, confirmed, entered_degraded_at, "
                "restricted_since, restricted_deadline_at, "
                "ready_streak, pending_human_confirmation, "
                "resume_requested_at, resume_acknowledge, updated_at) "
                "VALUES (1, 'ready', 0, 0, NULL, NULL, NULL, 0, 0, NULL, 0, ?)",
                (_iso(now),))

    def _load_row(self, conn=None) -> dict:
        c = conn if conn is not None else self.conn
        row = c.execute(
            "SELECT * FROM datafeed_outage_state WHERE id=1").fetchone()
        values = dict(row) if row is not None else {"state": "ready", "epoch": 0}
        if values["state"] != "ready":
            values["entered_degraded_at"] = notice_rules.stop_origin(
                values["state"], values.get("entered_degraded_at"), values.get("restricted_since"))
            values["state"] = "stopped"
        return values

    def _save_state(self, *, state: str, epoch: int, entered_degraded_at: str | None,
                    ready_since: str | None, updated_at: str) -> None:
        self.conn.execute(
            "UPDATE datafeed_outage_state SET state=?, epoch=?, entered_degraded_at=?, "
            "ready_since=?, updated_at=?, confirmed=0, ready_streak=0, "
            "pending_human_confirmation=0, migration_confirmation_pending=0, "
            "restricted_since=NULL, restricted_deadline_at=NULL WHERE id=1",
            (state, epoch, entered_degraded_at, ready_since, updated_at))

    def _read_watermarks(self, now: datetime) -> dict[tuple[str, str], datetime | None]:
        watermarks: dict[tuple[str, str], datetime | None] = {}
        for pair, interval in self.hard_keys:
            width = self.interval_widths[interval]
            watermarks[(pair, interval)] = ohlcv.latest_closed_cache_bar_time(
                self.conn, pair, interval, now=now, width=width, grace=self.grace,
                source=self.storage_source)
        return watermarks

    def _is_stalled(self, now: datetime, interval: str,
                    watermark: datetime | None) -> bool:
        """`expected = next_bar_confirmation(watermark, 足幅, grace)` を過ぎた最初の tick で
        停滞と判定する単一の式 (ingest 内部の処理時間予算などを重ねて
        二重に猶予を加算しない)。
        """
        if watermark is None:
            # データが一度も無い key は「不通」ではなく「未整備」— 停滞式の
            # 対象外にする (ingest 自体の失敗は report.failed 側で拾う)。
            return False
        width = self.interval_widths[interval]
        expected = market_hours.next_bar_confirmation(watermark, width, self.grace)
        return now > expected

    def _expected(self, interval: str, watermark: datetime) -> datetime:
        return market_hours.next_bar_confirmation(
            watermark, self.interval_widths[interval], self.grace)

    def _record_notices(self, epoch: int, now: datetime,
                        entries: list[tuple[str, str]]) -> None:
        """通知の記録を 観測の transaction の外で書く。

        失敗しても状態更新や保護処理を止めない (例外は握って固定語をログに残す)。
        失敗した分はメモリに保留し、次の tick の冒頭で同じ書込みを再試行する。
        書くのは固定語・整数・空のキーだけ。同じ鍵は `ON CONFLICT DO NOTHING` で重複させない。
        """
        if entries and not self._write_notices(epoch, now, entries):
            # 保留に同じ (epoch, 状態, 要求キー) があれば重ねない。書込みが続けて失敗する間に
            # 同じ記録が積まれて、保留の上限で別の結果の記録を押し出さないため
            queued = {(e, kind, key) for e, _t, items in self._pending_notices
                      for kind, key in items}
            fresh = [(kind, key) for kind, key in entries if (epoch, kind, key) not in queued]
            if fresh:
                self._pending_notices.append((epoch, now, fresh))
                self._trim_pending_notices()

    def _insert_notices(self, epoch: int, now: datetime, entries) -> None:
        for notice_state, request_key in entries:
            self.conn.execute(
                "INSERT INTO datafeed_outage_notices "
                "(epoch, notice_state, request_key, occurred_at, event_id) "
                "VALUES (?, ?, ?, ?, NULL) "
                "ON CONFLICT (epoch, notice_state, request_key) DO NOTHING",
                (epoch, notice_state, request_key, _iso(now)))

    def _insert_notices_with_recovery(self, epoch: int, now: datetime, entries) -> None:
        """復帰と同じ transaction で書く。ready を確定した後に落ちると、停止の長さから
        作り直せないため。失敗しても復帰は止めず、commit の後の `_record_notices` に任せる。"""
        self.conn.execute("SAVEPOINT recovery_notice")
        try:
            self._insert_notices(epoch, now, entries)
        except Exception:  # noqa: BLE001
            log.warning("datafeed_notice_deferred")
            self.conn.execute("ROLLBACK TO recovery_notice")
        self.conn.execute("RELEASE recovery_notice")

    def _write_notices(self, epoch: int, now: datetime,
                       entries: list[tuple[str, str]]) -> bool:
        try:
            with self.conn:
                self._insert_notices(epoch, now, entries)
            return True
        except Exception:  # noqa: BLE001 - 通知の記録の失敗で状態更新を止めない
            log.warning("datafeed_notice_deferred")
            rollback_or_block(self.conn)
            return False

    def _retry_pending_notices(self) -> None:
        """保留を古い順に書き直す。最初の失敗で止め、残りは保留に残す
        (lock 待ちを tick あたり保留分の 1 回に抑える)。"""
        pending, self._pending_notices = self._pending_notices, []
        for index, item in enumerate(pending):
            if not self._write_notices(*item):
                self._pending_notices = pending[index:] + self._pending_notices
                break
        self._trim_pending_notices()

    def _trim_pending_notices(self) -> None:
        """保留は件数の上限つき。超えたら古い順に捨てる。"""
        total = sum(len(entries) for _e, _t, entries in self._pending_notices)
        while total > _PENDING_NOTICE_LIMIT and self._pending_notices:
            total -= len(self._pending_notices[0][2])
            del self._pending_notices[0]
            log.warning("datafeed_notice_dropped")

    # ---- internal: activity --------------------------------------------

    def _write_activity(self, event: str, summary: str) -> None:
        if self.activity is not None:
            self.activity.write(Category.SYSTEM, event, summary)
