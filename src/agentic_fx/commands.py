"""操作コマンド定義 — main.py シェルと (Phase 2) client.py で共有 (設計書 §8)。"""
from __future__ import annotations

import json
from contextvars import ContextVar
import logging
import math
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path

from agentic_fx._safe_error import one_line_error, safe_error_text
from agentic_fx import metric_words
from agentic_fx.activity import ActivityLog, Category
from agentic_fx.core.kill_switch_words import KILL_SWITCH_RESET_WARNING
from agentic_fx.core import display_time
from agentic_fx.core.display_time import (
    convert_activity_line, convert_log_line, convert_or_raw, display_header,
    effective_tz_name)
from agentic_fx.core.contracts import Clock
from agentic_fx.display_tz import region_name_warning
from agentic_fx.core.idea_check import idea_looks_unintended, normalize_idea_display
from agentic_fx.ops import paper_dd_view, state_error_view
from agentic_fx.core.health_latch import HealthLatch
from agentic_fx.core.paper_broker import PaperBroker
from agentic_fx.core.paper_dd import DDPolicy, dd_policy_for
from agentic_fx.cli_surface import render_shell_help
from agentic_fx.datafeed.outage import format_unprocessed_positions
from agentic_fx.datafeed.resume_reply import resume_reply
from agentic_fx.loops import approval_facts
from agentic_fx.loops.approval_facts import display_text
from agentic_fx.store import (approvals, backlog, candidate_archives,
                              missions, orders, reflection_attempts,
                              reflections)
from agentic_fx.store.approvals import AlreadyDecidedError, ApprovalNotFoundError
from agentic_fx.store.state import (
    GenerationMismatch, NotLatched, ResetNotApplied, StateStore, StateUncertain)
from agentic_fx.loops import econ_signal_report
from agentic_fx.ops import base_view, reevaluation_view
from agentic_fx.plugin import base_identity, history_reasons
from agentic_fx.ops.contracts import ErrorCode, OpsError, ShellCaller
from agentic_fx.policy_projection import (
    POLICY_TEXT_LIMIT, MigrationRecordUnknown, ProjectionReconcileBlocked, insert_policy,
    reconcile_policy_file)

POLICY_WRITE_ERRORS = (sqlite3.Error, OSError, ValueError, ProjectionReconcileBlocked,
                       MigrationRecordUnknown)

_log = logging.getLogger(__name__)
_notice_failures = ContextVar("shell_guard_notice_failures", default=None)

_APPROVED_OUTCOMES = ("deployed", "deployed_after_rollback", "reevaluation_confirmed")

class PolicyFileNotReflected(RuntimeError):
    """A committed policy record could not be reflected to its file."""


def add_policy_directive(conn, policy_path: Path, activity: ActivityLog, text: str, now) -> int:
    """Converge the projection, record a policy, reflect it, then record the activity event.

    Failures before the insert propagate as they are (ValueError for an invalid
    body); a failure to reflect the committed row raises PolicyFileNotReflected;
    an activity failure propagates as it is because the file is already reflected.
    """
    if not text.strip():
        raise ValueError("方針文が空です")
    if len(text) > POLICY_TEXT_LIMIT:
        raise ValueError(f"方針文は {POLICY_TEXT_LIMIT} 字以下にしてください")
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    reconcile_policy_file(conn, policy_path)
    identifier = insert_policy(conn, text, request_id=uuid.uuid4().hex, now=now)
    try:
        reconcile_policy_file(conn, policy_path)
    except Exception as error:
        raise PolicyFileNotReflected() from error
    activity.write(Category.SYSTEM, "policy_added", text[:200])
    return identifier


_LEGACY_IMPROVE_ADD_NOTICE = "improve add は旧名です。backlog add を使ってください。"


def add_backlog_idea(conn: sqlite3.Connection, activity: ActivityLog, text: str, now: datetime,
                     *, via: str = "shell") -> int:
    """バックログへ課題を足し、activity に backlog_added を残す (shell と初期設定が共有)。"""
    bid = backlog.add(conn, idea=text, source="user", now=now)
    activity.write(Category.IMPROVE, "backlog_added", f"#{bid} via {via}", ref_id=str(bid))
    return bid



_RECONCILE_NOTICE = (
    "kill switch の状態が不確定です (解除の途中で止まった印が残っています)。"
    "新規の取引は止めたままです。`killswitch reconcile` で確認してください。")


class Commands:
    def __init__(self, *, conn: sqlite3.Connection, state_store: StateStore,
                 broker: PaperBroker, trade_loop, activity: ActivityLog,
                 log_dir: Path, clock: Clock,
                 health_latch: HealthLatch | None = None,
                 improve_supervisor: object | None = None,
                 policy_path: Path | None = None,
                 plugins_root: Path | None = None,
                 settings: object | None = None,
                 outage: object | None = None) -> None:
        self.conn = conn
        self.state = state_store
        self.broker = broker
        self.trade_loop = trade_loop
        self.activity = activity
        self.log_dir = log_dir
        self.clock = clock
        self.health_latch = health_latch or HealthLatch()
        self.improve_supervisor = improve_supervisor
        self._policy_path = policy_path
        # プラン10 Task11e/11g: `approval retry <id>` シェルコマンド、および
        # kind="plugin" の approve/reject を switch.py (plugin flock 経由)
        # へ振り分けるために必要 (B-1 是正)。
        self.plugins_root = plugins_root
        self.settings = settings
        # `OutageStateMachine`。`Commands` は `core_lock` を取得しない —
        # `data resume` は `outage.request_resume()` で要求を永続化する
        # だけで、実際の判定・遷移は次 scheduler tick の lock 区間で
        # 行われる。
        self.outage = outage
        # 操作 API と同じ ops / 決定レーンを共有するときに use_ops_service で
        # 注入する。未注入の間は従来の直接経路のまま動く。
        self.ops_service = None
        self.econ_status_source = None

    @property
    def record_only(self) -> bool:
        """paper の DD 記録専用 (RECORD_ONLY) か。ops を注入した後はその述語、未注入は broker から。

        `is True` で取り、truthy な偽物を RECORD_ONLY に倒さない。"""
        if self.ops_service is not None:
            return self.ops_service.record_only is True
        return dd_policy_for(self.broker) is DDPolicy.RECORD_ONLY

    def use_econ_status_source(self, source) -> None:
        """status 行に足す econ 集計の読み口 (共有 cache)。status 全体は走らせない。"""
        self.econ_status_source = source

    def _tz(self) -> str:
        """表示 tz (設定の display_timezone。読めなければ UTC)。"""
        return effective_tz_name(getattr(self.settings, "display_timezone", None))

    def _when(self, value) -> str:
        """時刻の値を表示 tz に換算する。換算できないものは元の表記のまま。"""
        return convert_or_raw(value, self._tz())

    def use_ops_service(self, ops_service) -> None:
        """操作 API と同じレーンを使うよう切り替える。

        配線は service の起動処理が行う (OpsService を作った直後に呼ぶ)。以後、
        approve / reject / approval retry、backlog・policy・reflect retry、improve は
        ops 関数を通り、決定は API と同じ単一の決定 worker で直列に実行される。
        """
        self.ops_service = ops_service

    def dispatch(self, line: str) -> str:
        failures = []
        token = _notice_failures.set(failures)
        try:
            return self._dispatch(line)
        finally:
            _notice_failures.reset(token)
            if failures:
                _log.warning("guard_notice_deferred")

    def _dispatch(self, line: str) -> str:
        parts = line.strip().split()
        if not parts:
            return ""
        cmd, args = parts[0], parts[1:]
        try:
            if cmd == "status":
                return self._status()
            if cmd == "log":
                return self._log(int(args[0]) if args else 20)
            if cmd == "activity":
                n = int(args[0]) if args else 20
                cat = Category(args[1].upper()) if len(args) > 1 else None
                tz = self._tz()
                return "\n".join(convert_activity_line(line, tz)
                                 for line in self.activity.tail(n, cat)) or "(なし)"
            if cmd == "ask":
                if not args:
                    return "usage: ask <質問>"
                return self.trade_loop.ask_once(" ".join(args))
            if cmd == "data" and args and args[0] == "resume":
                return self._data_resume(args[1:])
            if cmd == "approve" and args:
                approval_id = int(args[0])
                if self.ops_service is not None:
                    return self._ops_decide("approve", approval_id, None, args[0])
                # 裁定1 (11g Step1b): decide() 全廃。kind="plugin" は
                # plugin flock を経由する switch.approve_candidate を、
                # それ以外は apply_decision を直接通す (二重経路にしない)。
                row = self.conn.execute(
                    "SELECT kind FROM approval_requests WHERE id=?",
                    (approval_id,)).fetchone()
                if row is not None and row["kind"] == "plugin":
                    if self.plugins_root is None or self.settings is None:
                        return ("plugin approval backend "
                               "(plugins_root/settings) が未配線です")
                    from agentic_fx.plugin import switch as plugin_switch
                    # [switch-ops-hardening] T9 (設計書 §3.6、2026-09-20 裁定 R9):
                    # `approve_candidate` は **plugin flock の内側で確定した**
                    # `ApprovalOutcome` を返す。検収 m5 是正の「実際の到達状態を
                    # 読み直して報告する」形は、lock を抜けた後の DB を読むため
                    # **別プロセスの決定を自分の結果として報告しうる** (§3.6.1)。
                    # retry と同じく、写すだけにする。未知 / None は文言にせず
                    # 例外に落とす (fail loud)。
                    outcome = plugin_switch.approve_candidate(
                        self.conn, approval_id, decided_by="shell",
                        now=self.clock.now(), plugins_root=self.plugins_root,
                        settings=self.settings, activity=self.activity)
                    text = self._approval_outcome_text(outcome)
                    if outcome.outcome not in _APPROVED_OUTCOMES:
                        # 「今回の操作では」= status が既に `approved` の
                        # 二重 approve (`already_decided`) でも文が矛盾しない
                        # ようにするため (§3.6.3 / §3.6.5 の 1)。
                        return (f"approval #{args[0]} は今回の操作では承認されません"
                               f"でした (status={outcome.status}): {text}")
                    if outcome.outcome != "reevaluation_confirmed":
                        self.activity.write(Category.APPROVAL, "approved",
                                            f"#{args[0]} via shell", ref_id=args[0])
                    return f"approval #{args[0]} approved: {text}"
                # 決定の対象は kind='plugin' だけ (他の kind は将来枠で、決定経路を持たない)。
                if row is None:
                    raise ApprovalNotFoundError(approval_id)
                return f"approval #{args[0]} は plugin 以外の kind のため決定できません"
            if cmd == "reject" and args:
                approval_id = int(args[0])
                reason = " ".join(args[1:]) or None
                if self.ops_service is not None:
                    return self._ops_decide("reject", approval_id, reason, args[0])
                row = self.conn.execute(
                    "SELECT kind FROM approval_requests WHERE id=?",
                    (approval_id,)).fetchone()
                if row is not None and row["kind"] == "plugin":
                    if self.plugins_root is None:
                        return "plugin approval backend (plugins_root) が未配線です"
                    from agentic_fx.plugin import switch as plugin_switch
                    decided = plugin_switch.reject_candidate(
                        self.conn, approval_id, decided_by="shell",
                        reason=reason or "", now=self.clock.now(),
                        plugins_root=self.plugins_root, activity=self.activity)
                    if isinstance(decided, plugin_switch.ApprovalOutcome):
                        return self._reevaluation_reject_text(args[0], decided)
                else:
                    if row is None:
                        raise ApprovalNotFoundError(approval_id)
                    return f"approval #{args[0]} は plugin 以外の kind のため決定できません"
                self.activity.write(Category.APPROVAL, "rejected",
                                    f"#{args[0]} via shell", ref_id=args[0])
                return f"approval #{args[0]} rejected"
            if cmd == "approval" and len(args) == 2 and args[0] == "retry":
                # §5.3 契機③ (11e 新規命名): 手順を頭から再試行する。
                # plugin flock を経由する switch.retry_approval を呼ぶため
                # plugins_root/settings の配線が必須 (B-1 是正)。
                if self.ops_service is None and (self.plugins_root is None or self.settings is None):
                    return "approval retry backend (plugins_root/settings) が未配線です"
                from agentic_fx.plugin import switch as plugin_switch
                approval_id = int(args[1])
                if self.ops_service is not None:
                    return self._ops_decide("retry", approval_id, None, args[1])
                # [switch-ops-hardening] T5 (設計書 §3.5): `retry_approval` が
                # **plugin flock の内側で確定した** outcome を返す。ここでは
                # それを文言に写すだけで、lock の外で DB / FS を読み直さない
                # (読み直すと、別プロセスの後続の正規配備を「契約違反」と
                # 誤報する)。未知 / None は文言にせず例外に落とす (fail loud) —
                # 本体の return 漏れを「普通の応答」に化けさせないため。
                outcome = plugin_switch.retry_approval(
                    self.conn, approval_id, decided_by="shell", now=self.clock.now(),
                    plugins_root=self.plugins_root, settings=self.settings,
                    activity=self.activity)
                self.activity.write(Category.APPROVAL, "retry",
                                    f"#{approval_id} via shell", ref_id=str(approval_id))
                return (f"approval #{approval_id} を再試行しました: "
                        f"{self._approval_outcome_text(outcome)}")
            if cmd == "approval" and args and args[0] == "list" and len(args) <= 2:
                # [switch-ops-hardening] T7 (設計書 §3.5): `approval retry <id>`
                # の id を知るための一覧。**holdout / in_sample の数値は出さない**
                # (詳細は `approval <id>`)。
                return self._approval_list(args[1] if len(args) == 2 else None)
            if cmd == "approval" and args[:1] == ["show"]:
                args = args[1:]
                if len(args) != 1 or not args[0].isdigit():
                    return "usage: approval show <id>"
            if cmd == "approval" and len(args) == 1 and args[0].isdigit():
                # [approval-payload-missing-gate-metrics] 是正 (A4 10 回目
                # claude #69 観測 A、2026-09-11): approve/reject する前に
                # 人間が in-sample/holdout の成績を読める詳細表示。従来
                # `afx>` には approval の中身を見る手段が無く (splash の
                # 承認待ち件数のみ)、承認判断が agent の自己申告に偏って
                # いた欠陥の一部。
                return self._approval_detail(int(args[0]))
            if cmd == "killswitch" and args and args[0] == "reconcile":
                return self._killswitch_reconcile(args[1:])
            if cmd == "killswitch" and args and args[0] == "reset":
                if len(args) == 1:
                    failure = self._state_failure()
                    if failure is not None:
                        return state_error_view.unchanged(failure)
                    if self.record_only:
                        return paper_dd_view.RECORD_ONLY_UNCHANGED
                    shown = self.state.load()
                    if not shown.kill_switch_latched:
                        return "kill switch はラッチされていません"
                    return (f"kill switch は LATCHED です "
                            f"(gen={shown.kill_switch_generation} "
                            f"since={self._when(shown.kill_switch_latched_at)})。"
                            f"解除するには `killswitch reset "
                            f"{shown.kill_switch_generation}` を実行してください")
                generation = None
                if len(args) == 2 and args[1].isascii() and args[1].isdigit():
                    generation = int(args[1])
                if generation is None:
                    return "usage: killswitch reset [<世代>]"
                failure = self._state_failure()
                if failure is not None:
                    return state_error_view.unchanged(failure)
                if self.record_only:
                    return paper_dd_view.RECORD_ONLY_UNCHANGED
                self._emit_guard_notices(None)
                try:
                    before = self.state.load()
                    after = self.state.reset_kill_switch(generation)
                except NotLatched:
                    self.activity.write(
                        Category.SYSTEM, "killswitch_release_refused",
                        f"not latched (requested gen={generation})")
                    return "kill switch はラッチされていません"
                except GenerationMismatch as e:
                    self.activity.write(
                        Category.SYSTEM, "killswitch_release_refused",
                        f"generation mismatch (requested gen={generation} "
                        f"current gen={e.current})")
                    return ("kill switch のラッチが更新されたので status を"
                            "確認してからもう一度実行してください")
                except ResetNotApplied:
                    pending = self.state.reconcile_marker() is not None
                    self.activity.write(
                        Category.SYSTEM, "killswitch_release_not_applied",
                        f"save failed, latch kept (gen={generation}) "
                        f"reconcile_required={pending}")
                    self._emit_guard_notices(self._projected_state)
                    if pending:
                        return (_RECONCILE_NOTICE + "解除は完了していません。")
                    return ("解除は適用されていません (保存に失敗)。"
                            "再試行してください")
                except StateUncertain:
                    msg = _RECONCILE_NOTICE
                    self.activity.write(Category.SYSTEM,
                                        "kill_switch_state_uncertain", msg)
                    return msg
                self.activity.write(*display_time.kill_switch_reset(
                    generation, before.kill_switch_latched_at))
                self._emit_guard_notices(lambda: after)
                return f"kill switch ラッチを解除しました\n{KILL_SWITCH_RESET_WARNING}"
            if cmd == "reflect" and len(args) == 2 and args[0] == "retry":
                order_id = int(args[1])
                if self.ops_service is not None:
                    return self._ops_reflect_retry(order_id)
                order = orders.get(self.conn, order_id)
                if order is None:
                    raise ValueError(f"order #{order_id} does not exist")
                # F3 (レビュー 1 周目 codex Minor-3): 存在チェックだけでは、
                # まだ open な order や既に reflection 済みの order にも
                # 「戻しました」という誤った成功メッセージを返してしまう
                # (どちらも run_pending の抽出対象外で、台帳を触っても
                # 無意味)。
                status = order["status"]
                if status != "closed":
                    raise ValueError(
                        f"order #{order_id} は closed ではありません "
                        f"(status={status})")
                if reflections.get(self.conn, order_id) is not None:
                    raise ValueError(
                        f"order #{order_id} は既に reflection 済みです")
                had_attempt = reflection_attempts.attempts_of(
                    self.conn, order_id) > 0
                reflection_attempts.clear(self.conn, order_id)
                self.activity.write(Category.SYSTEM, "reflection_requeued",
                                    f"order_id={order_id} via shell",
                                    ref_id=str(order_id))
                suffix = "" if had_attempt else " (台帳に試行記録なし)"
                return (f"order #{order_id} を reflection 再試行対象へ"
                       f"戻しました{suffix}")
            if cmd == "improve" and not args:
                if self.improve_supervisor is None:
                    return "improve backend が未配線です"
                if self.ops_service is not None:
                    reply = self.ops_service.improve(ShellCaller.SHELL, uuid.uuid4().hex)
                    return f"improve job {reply['job_id']} を受理しました"
                mission_id = self.improve_supervisor.submit_manual()
                return f"improve mission #{mission_id} を起動しました"
            if cmd in ("backlog", "improve") and args[:1] == ["add"]:
                notice = _LEGACY_IMPROVE_ADD_NOTICE + "\n" if cmd == "improve" else ""
                text = " ".join(args[1:])
                if not text:
                    return notice + "usage: backlog add <idea text>"
                if self.ops_service is not None:
                    bid = self.ops_service.add_backlog(
                        ShellCaller.SHELL, uuid.uuid4().hex, text)["id"]
                    self.activity.write(Category.IMPROVE, "backlog_added",
                                        f"#{bid} via shell", ref_id=str(bid))
                else:
                    bid = add_backlog_idea(self.conn, self.activity, text, self.clock.now())
                display, removed = normalize_idea_display(text)
                reply = notice + f"backlog #{bid} を追加しました: 「{display}」"
                if idea_looks_unintended(display):
                    reply += ("\n⚠ 短い/プレースホルダのように見えます。意図した内容で"
                             "あることを確認してください (削除・訂正は "
                             f"`backlog reject {bid}` の上で `backlog add` を"
                             "やり直す)")
                if removed:
                    reply += f"\n表示できない文字を {removed} 個含みます"
                return reply
            if cmd == "backlog" and len(args) == 2 and args[0] == "reject":
                bid = int(args[1])
                if self.ops_service is not None:
                    return self._ops_backlog(bid, "reject")
                # 検収 B3 (2026-08-22): 設計書 §4.3 の状態機械 — reject は
                # open|observation からのみ。`backlog.set_status` (Task 8)
                # は `apply_approval_outcome` 用の汎用 setter でガードを
                # 持たないため、人間操作の入口である commands.py 側で
                # fail closed に検査する (現在の status も併せて未存在も
                # 検出 — M-e 対応)。
                row = self.conn.execute(
                    "SELECT status FROM improvement_backlog WHERE id=?",
                    (bid,)).fetchone()
                if row is None:
                    return f"backlog #{bid} は存在しません"
                current_status = row["status"]
                if current_status not in ("open", "observation"):
                    return (f"backlog #{bid} は status={current_status} のため"
                            f" reject できません (open|observation からのみ可)")
                backlog.set_status(self.conn, bid, "rejected", self.clock.now(),
                                   last_result="human_rejected", commit=True)
                self.activity.write(Category.IMPROVE, "backlog_rejected",
                                    f"#{bid} via shell", ref_id=str(bid))
                return f"backlog #{bid} を rejected にしました"
            if cmd == "backlog" and len(args) == 2 and args[0] == "note":
                bid = int(args[1])
                if self.ops_service is not None:
                    return self._ops_backlog(bid, "note")
                row = self.conn.execute(
                    "SELECT status FROM improvement_backlog WHERE id=?",
                    (bid,)).fetchone()
                if row is None:
                    return f"backlog #{bid} は存在しません"
                current_status = row["status"]
                if current_status not in ("open", "observation"):
                    return (f"backlog #{bid} は status={current_status} のため"
                            f" note にできません (open|observation からのみ可)")
                backlog.set_status(self.conn, bid, "note", self.clock.now(),
                                   last_result="human_noted", commit=True)
                self.activity.write(Category.IMPROVE, "backlog_noted",
                                    f"#{bid} via shell", ref_id=str(bid))
                return f"backlog #{bid} を note にしました"
            if cmd == "backlog" and len(args) == 2 and args[0] == "reopen":
                bid = int(args[1])
                if self.ops_service is not None:
                    return self._ops_backlog(bid, "reopen")
                # 検収 B3: reopen は done|rejected|note (終端) からのみ。
                # note からの reopen は d894983 (CR8) で追加 (note に出口を作る)。
                # `selected` (Mission 実行中) から reopen を許すと
                # 別 Mission の select_for_mission CAS が成功しうる
                # (設計書 §4 が挙げる「二重承認申請」への到達経路)。
                row = self.conn.execute(
                    "SELECT status FROM improvement_backlog WHERE id=?",
                    (bid,)).fetchone()
                if row is None:
                    return f"backlog #{bid} は存在しません"
                current_status = row["status"]
                if current_status not in ("done", "rejected", "note"):
                    return (f"backlog #{bid} は status={current_status} のため"
                            f" reopen できません (done|rejected|note からのみ可)")
                backlog.set_status(self.conn, bid, "open", self.clock.now(),
                                   last_result=("human_reopened" if current_status == "note"
                                                else "reopened"), commit=True)
                self.activity.write(Category.IMPROVE, "backlog_reopened",
                                    f"#{bid} via shell", ref_id=str(bid))
                return f"backlog #{bid} を open に戻しました"
            if cmd == "policy" and args and args[0] == "add":
                text = " ".join(args[1:])
                if not text:
                    return "usage: policy add <text>"
                if self.ops_service is not None:
                    self.ops_service.add_policy(ShellCaller.SHELL, uuid.uuid4().hex, text)
                    return "policy に追記しました"
                if self._policy_path is None:
                    return "policy directives の path が未配線です"
                try:
                    add_policy_directive(self.conn, self._policy_path, self.activity, text,
                                         self.clock.now())
                except PolicyFileNotReflected as error:
                    cause = error.__cause__ or error
                    return ("policy は記録しましたが policy/directives.md へ反映できませんでした "
                            f"({one_line_error(cause)})。afx の次回起動時に反映されます。")
                except POLICY_WRITE_ERRORS as error:
                    return f"policy を書けませんでした ({one_line_error(error)})"
                return "policy に追記しました"
        except ApprovalNotFoundError:
            # E1 裁定 (2026-08-25): 「ID 不存在」は「CAS 失敗 (決定済み)」と
            # 文言を分ける。既存の `test_approve_nonexistent` が pin して
            # いた「決定済み」という文言は、E1 是正前の apply_decision が
            # 両ケースを同一例外に混同していた頃の副産物であり、そのまま
            # 残すと「存在しない approval を決定済み扱いにした」という
            # E1 が正そうとしている混同そのものを再生産してしまう。
            # 確定-8 と同じ「欠陥の是正」として既存テストのアサーションも
            # 書き換える (最終報告の逸脱に明記)。
            return f"approval #{approval_id} は存在しません"
        except AlreadyDecidedError:
            return "その approval は決定済みです"
        except (ValueError, KeyError) as e:
            return f"エラー: {safe_error_text(e)}\n{render_shell_help()}"
        except Exception as e:
            return f"エラー: {safe_error_text(e)}" + self._reevaluation_stop_hint(
                cmd == "reject" and bool(args), args[0] if args else None)
        return render_shell_help()

    def _ops_decide(self, kind: str, approval_id: int, reason: str | None,
                    shown_id: str) -> str:
        """API と同じ決定レーンで決め、従来の文言で返す。"""
        try:
            job = self.ops_service.decide_from_shell(kind, approval_id, reason)
        except OpsError as e:
            if e.code is ErrorCode.NOT_FOUND:
                return f"approval #{approval_id} は存在しません"
            if e.code is ErrorCode.ALREADY_DECIDED:
                return "その approval は決定済みです"
            if e.code is ErrorCode.UNSUPPORTED_KIND:
                return f"approval #{approval_id} は plugin 以外の kind のため決定できません"
            return f"エラー: {e.code.value}"
        outcome = job.detail
        if kind == "reject":
            from agentic_fx.plugin import switch as plugin_switch
            if isinstance(outcome, plugin_switch.ApprovalOutcome):
                if job.error_code is not None and outcome.outcome != "history_epoch_changed":
                    return self._ops_decision_error(job.error_code, approval_id)
                return self._reevaluation_reject_text(shown_id, outcome)
            if job.error_code is not None:
                return (self._ops_decision_error(job.error_code, approval_id)
                        + self._reevaluation_stop_hint(True, shown_id))
            self.activity.write(Category.APPROVAL, "rejected",
                                f"#{shown_id} via shell", ref_id=shown_id)
            return f"approval #{shown_id} rejected"
        if outcome is None:
            return self._ops_decision_error(job.error_code, approval_id)
        text = self._approval_outcome_text(outcome)
        if kind == "retry":
            self.activity.write(Category.APPROVAL, "retry",
                                f"#{approval_id} via shell", ref_id=str(approval_id))
            return f"approval #{approval_id} を再試行しました: {text}"
        if outcome.outcome not in _APPROVED_OUTCOMES:
            return (f"approval #{shown_id} は今回の操作では承認されません"
                    f"でした (status={outcome.status}): {text}")
        if outcome.outcome != "reevaluation_confirmed":
            self.activity.write(Category.APPROVAL, "approved",
                                f"#{shown_id} via shell", ref_id=shown_id)
        return f"approval #{shown_id} approved: {text}"

    @staticmethod
    def _ops_decision_error(code: str | None, approval_id: int) -> str:
        if code == ErrorCode.NOT_FOUND.value:
            return f"approval #{approval_id} は存在しません"
        if code == ErrorCode.ALREADY_DECIDED.value:
            return "その approval は決定済みです"
        if code == ErrorCode.UNSUPPORTED_KIND.value:
            return f"approval #{approval_id} は plugin 以外の kind のため決定できません"
        return f"エラー: {code}"

    def _ops_backlog(self, bid: int, action: str) -> str:
        labels = {"reject": ("rejected", "open|observation", "reject できません",
                             "backlog_rejected"),
                  "note": ("note", "open|observation", "note にできません", "backlog_noted"),
                  "reopen": ("open", "done|rejected|note", "reopen できません",
                             "backlog_reopened")}
        target, allowed, refusal, event = labels[action]
        try:
            self.ops_service.transition_backlog(ShellCaller.SHELL, bid, action)
        except OpsError as e:
            if e.code is ErrorCode.NOT_FOUND:
                return f"backlog #{bid} は存在しません"
            if e.code is ErrorCode.INVALID_STATE:
                row = self.conn.execute(
                    "SELECT status FROM improvement_backlog WHERE id=?", (bid,)).fetchone()
                status = row["status"] if row is not None else "?"
                return (f"backlog #{bid} は status={status} のため"
                        f" {refusal} ({allowed} からのみ可)")
            return f"エラー: {e.code.value}"
        self.activity.write(Category.IMPROVE, event, f"#{bid} via shell", ref_id=str(bid))
        if action == "reopen":
            return f"backlog #{bid} を open に戻しました"
        return f"backlog #{bid} を {target} にしました"

    def _ops_reflect_retry(self, order_id: int) -> str:
        try:
            seen = self.ops_service.reflection_status(ShellCaller.SHELL, order_id)
        except OpsError as e:
            if e.code is ErrorCode.NOT_FOUND:
                raise ValueError(f"order #{order_id} does not exist") from None
            raise
        if seen["status"] != "closed":
            raise ValueError(f"order #{order_id} は closed ではありません "
                             f"(status={seen['status']})")
        if seen["reflected"]:
            raise ValueError(f"order #{order_id} は既に reflection 済みです")
        try:
            self.ops_service.retry_reflection(
                ShellCaller.SHELL, uuid.uuid4().hex, order_id,
                expected_attempts=seen["attempts"],
                expected_last_attempt_at=seen["last_attempt_at"])
        except OpsError as e:
            if e.code is ErrorCode.ATTEMPT_CHANGED:
                return (f"order #{order_id} の試行記録が更新されたため戻しませんでした。"
                        "もう一度実行してください")
            return f"エラー: {e.code.value}"
        self.activity.write(Category.SYSTEM, "reflection_requeued",
                            f"order_id={order_id} via shell", ref_id=str(order_id))
        suffix = "" if seen["attempts"] > 0 else " (台帳に試行記録なし)"
        return f"order #{order_id} を reflection 再試行対象へ戻しました{suffix}"

    def _state_failure(self) -> str | None:
        """状態ファイルを読めなければ `missing` / `unreadable`、読めれば None。

        lock の期限・中止は今までどおり例外のまま返す。"""
        try:
            self.state.load()
        except Exception as exc:  # noqa: BLE001 — 分類は共通の関数に任せる
            kind = state_error_view.failure_kind(exc)
            if kind is None:
                raise
            return kind
        return None

    def _projected_state(self):
        return self.state.load()

    def _emit_guard_notices(self, get_after) -> None:
        """kill switch の遷移 event を出す。通知の失敗は操作の結果へ伝えない。

        ops_service が無い構成 (test など) では何もしない。get_after が None のときは
        操作の前の呼出しで、after を渡さず現 state だけを照合する。"""
        if self.ops_service is None:
            return
        try:
            after = None if get_after is None else get_after()
            self.ops_service.emit_pending_guard_notices(
                after=after, on_failure=lambda: _notice_failures.get().append(True))
        except Exception:  # noqa: BLE001
            failures = _notice_failures.get()
            if failures is None:
                _log.warning("guard_notice_deferred")
            else:
                failures.append(True)

    def _killswitch_reconcile(self, rest: list[str]) -> str:
        if rest not in ([], ["confirm"]):
            return "usage: killswitch reconcile [confirm]"
        if self.record_only:
            return paper_dd_view.RECORD_ONLY_UNCHANGED
        marker = self.state.reconcile_marker()
        if marker is None:
            return "確認が必要な状態はありません (解除の途中で止まった印は無し)"
        if rest == ["confirm"]:
            self._emit_guard_notices(None)
            try:
                state = self.state.confirm_latched()
            except Exception as e:  # noqa: BLE001 — 確定に失敗しても印は残る
                msg = (f"確定に失敗しました ({type(e).__name__})。印は残して"
                       "新規の取引は止めたままです。ディスクを確認して再実行してください")
                self.activity.write(Category.SYSTEM,
                                    "kill_switch_reconcile_failed", msg)
                return msg
            self.activity.write(
                Category.SYSTEM, "kill_switch_reconcile_confirmed",
                f"latched confirmed gen={state.kill_switch_generation}")
            self._emit_guard_notices(lambda: state)
            return (f"kill switch をラッチ中として確定しました "
                    f"(gen={state.kill_switch_generation})。解除するには "
                    f"`killswitch reset {state.kill_switch_generation}`")
        try:
            raw = self.state.file_value()
        except Exception as e:  # noqa: BLE001
            return f"状態ファイルを読めません ({type(e).__name__})"
        file_line = ("LATCHED" if raw.kill_switch_latched else "解除済み")
        return (
            "解除の途中で止まった印があります。新規の取引は止めています。\n"
            f"状態ファイルの値: {file_line} "
            f"(gen={raw.kill_switch_generation} "
            f"since={self._when(raw.kill_switch_latched_at)})\n"
            f"印の内容: requested_generation="
            f"{marker.get('requested_generation')} "
            f"started_at={self._when(marker.get('started_at'))}"
            + (f" unreadable={marker['unreadable']}"
               if "unreadable" in marker else "") + "\n"
            "ラッチ中として確定するには `killswitch reconcile confirm` を実行して"
            "ください (解除する場合は確定のあとに `killswitch reset <世代>`)")

    def _status(self) -> str:
        failure: str | None = None
        s = None
        try:
            s = self.state.load()
        except Exception as exc:  # noqa: BLE001 — 分類は共通の関数に任せる
            failure = state_error_view.failure_kind(exc)
            if failure is None:
                raise
        balance, equity = self.broker.equity()
        active = orders.list_by_status(self.conn, "open", "pending_fill",
                                       "protection_pending")
        recent = missions.recent(self.conn, 1)
        last = (f"{recent[0]['loop']}:"
                f"{econ_signal_report.display_mission_status(recent[0]['status'])} "
                f"({self._when(recent[0]['started_at'])})") if recent else "なし"
        record_only = self.record_only
        paper_dd = (self.ops_service.paper_dd_status()
                    if record_only and self.ops_service is not None else None)
        if failure is not None:
            ks = state_error_view.headline(failure)
        elif record_only:
            ks = paper_dd_view.KILL_SWITCH_WORD
        elif s.kill_switch_latched:
            ks = ("LATCHED" + f" gen={s.kill_switch_generation}"
                  f" since={self._when(s.kill_switch_latched_at)}")
        else:
            ks = "ok"
        result = (f"{display_header(self._tz())}\n"
                f"kill switch: {ks}\n"
                f"残高: {balance:,.0f} / エクイティ: {equity:,.0f}\n"
                f"アクティブ orders: {len(active)}\n"
                f"直近 mission: {last}")
        marker = failure is None and self.state.reconcile_marker() is not None
        if failure is not None:
            for line in state_error_view.detail_lines(failure):
                result += "\n" + line
        if record_only:
            if failure is None:
                for line in paper_dd_view.leftover_lines(bool(s.kill_switch_latched), marker):
                    result += "\n" + line
            if paper_dd is not None:
                for line in paper_dd_view.status_lines(paper_dd, self._when):
                    result += "\n" + line
        elif marker:
            result += ("\nkill switch: 解除の途中で止まった印あり "
                       "(`killswitch reconcile` で確認)")
        if self.health_latch.is_latched():
            reasons = "; ".join(self.health_latch.summary()[:3])
            result += f"\nhealth: LATCHED ({reasons})"
        if self.outage is not None:
            result += "\n" + self._data_state_line()
        note = region_name_warning(getattr(self.settings, "display_timezone", "UTC"))
        if note is not None:
            result += f"\nwarning: {note}"
        result += self._econ_signal_lines()
        return result

    def _econ_signal_lines(self) -> str:
        """signal 採否・abandoned・slice 容量・worker の行。取れなければ何も足さない。"""
        if self.econ_status_source is None:
            return ""
        try:
            econ = self.econ_status_source()
            lines = econ_signal_report.format_econ_lines(
                econ if isinstance(econ, dict) else None, self._tz())
        except Exception:  # noqa: BLE001 - 補助表示は status を止めない
            return ""
        return "".join("\n" + line for line in lines)

    def _data_state_line(self) -> str:
        """`status` 表示に足す 1 行: state / epoch / gap / 未処理建玉数 /
        resume 要求の有無。"""
        now = self.clock.now()
        info = self.outage.gap_summary(now, conn=self.conn)
        state = info["state"]
        # 状態の保存に失敗した直後は DB の行 (ready 等) が古い。実際は新規リスクが
        # 止まっているので、行の値だけを見せて安心させない。
        failed_note = (" [状態の保存に失敗中: 新規リスクは停止、資金保護は継続]"
                       if info.get("observe_failed") else "")
        if state == "ready" and info["resume_requested_at"] is None:
            return f"data: ready (epoch {info['epoch']}){failed_note}"
        gap_texts = [f"{pair}/{interval} since {self._when(gs)}"
                    for (pair, interval), gs in sorted(info["gap_starts"].items())]
        gap_text = "; ".join(gap_texts) if gap_texts else "-"
        resume_text = (f" — resume 要求あり (acknowledge="
                      f"{bool(info['resume_acknowledge'])})"
                      if info["resume_requested_at"] is not None else "")
        detail = format_unprocessed_positions(info.get("unprocessed_by_pair", {}))
        unprocessed_text = f"未処理建玉 {info['unprocessed_positions']} 件"
        if detail:
            unprocessed_text += f" ({detail})"
        contacts = info.get("contacts") or []
        if contacts:
            unprocessed_text += " / 接触・不明: " + ", ".join(
                f"注文 #{order_id} 足 {self._when(bar_time.isoformat())} {kind}"
                for order_id, bar_time, kind in contacts[:5])
            if len(contacts) > 5:
                unprocessed_text += f" ほか {len(contacts) - 5} 件"
        if info.get("migration_confirmation_pending"):
            unprocessed_text += " / 移行確認待ち"
        if state == "restricted":
            since_text = (f"since {self._when(info['restricted_since'])}, "
                          f"deadline {self._when(info['restricted_deadline_at'])}")
        else:
            since_text = f"since {self._when(info['entered_degraded_at'])}"
            if info["restricted_since"] is not None:
                since_text += f", restricted from {self._when(info['restricted_since'])}"
        return (f"data: {state.upper()} (epoch {info['epoch']}, "
                f"{since_text}, gap: {gap_text}) — "
                f"{unprocessed_text}{resume_text}{failed_note}")

    def _data_resume(self, args: list[str]) -> str:
        if self.outage is None:
            return "outage backend が未配線です"
        acknowledge = "--acknowledge" in args
        now = self.clock.now()
        info = self.outage.gap_summary(now, conn=self.conn)
        unprocessed = info["unprocessed_positions"]
        detail = format_unprocessed_positions(info.get("unprocessed_by_pair", {}))
        recorded = self.outage.request_resume(now, acknowledge=acknowledge, conn=self.conn)
        return (resume_reply(recorded["outcome"], recorded["acknowledge"])
                + f"未処理の足がある建玉 {unprocessed} 件"
                + (f" ({detail})" if detail else ""))

    @staticmethod
    def _metrics_line(prefix: str, metrics: dict | None) -> str:
        """1 行分の pf/trades/avg_r/max_drawdown 表示。値が無ければ `-`。
        dict でない・値が数値でない場合はこの行だけを不正形式表示にする。"""
        prefix = display_text(prefix)
        if metrics is None:
            return f"{prefix}: -"
        if not isinstance(metrics, dict):
            return f"{prefix}: {approval_facts.INVALID_FORMAT_TEXT}"
        cells = []
        for key in ("pf", "trades", "avg_r", "max_drawdown"):
            v = metrics.get(key)
            if v is None:
                cells.append(f"{key}=-")
            elif type(v) is int or (type(v) is float and math.isfinite(v)):
                cells.append(f"{key}={approval_facts.num_text(v)}")
            else:
                return f"{prefix}: {approval_facts.INVALID_FORMAT_TEXT}"
        cells += metric_words.metric_items(metrics)
        return f"{prefix}: " + " ".join(cells)

    _METRIC_KEYS = frozenset({"pf", "trades", "avg_r", "max_drawdown"})

    @classmethod
    def _is_single_metrics(cls, value: dict) -> bool:
        """値の型で判別する: 全ての値が dict なら per-pair。そうでないとき
        (dict でない値を含む) は、指標名のキーを持てば単一の metrics、
        持たなければ不正な値を含む per-pair として扱う。"""
        if all(isinstance(v, dict) for v in value.values()):
            return False
        return bool(cls._METRIC_KEYS & set(value))

    @classmethod
    def _metrics_lines(cls, prefix: str, value) -> list[str]:
        """`value` は単一 pair の metrics dict (値が dict でない) か、
        複数 pair の `{pair: metrics}` dict、あるいは None
        ([approval-payload-missing-gate-metrics] 是正前の旧 payload との
        後方互換)。単一 dict は 1 行、per-pair dict は pair ごとに 1 行。
        その他の型は 1 行の不正形式表示。"""
        if value is None or value == {}:
            return [cls._metrics_line(prefix, None)]
        if not isinstance(value, dict):
            return [f"{display_text(prefix)}: "
                    f"{approval_facts.INVALID_FORMAT_TEXT}"]
        if cls._is_single_metrics(value):
            return [cls._metrics_line(prefix, value)]
        return [cls._metrics_line(f"{prefix} {display_text(pair)}", metrics)
                for pair, metrics in value.items()]

    _COMPARISON_KEYS = ("pf", "trades", "win_rate", "avg_r", "max_drawdown",
                        "total_pnl", "kill_switch_latches", "evaluable")

    @classmethod
    def _comparison_metrics_line(cls, prefix: str, metrics: dict) -> str:
        """比較表の 1 行。8 指標を固定の順で出し、値が無ければ `-`、数値でなければ不正形式。"""
        cells = []
        for key in cls._COMPARISON_KEYS:
            v = metrics.get(key)
            if v is None:
                cells.append(f"{key}=-")
            elif type(v) is bool:
                cells.append(f"{key}={'True' if v else 'False'}")
            elif type(v) is int or (type(v) is float and math.isfinite(v)):
                cells.append(f"{key}={approval_facts.num_text(v)}")
            else:
                return f"{display_text(prefix)}: {approval_facts.INVALID_FORMAT_TEXT}"
        return f"{display_text(prefix)}: " + " ".join(cells)

    @classmethod
    def _baseline_comparison_lines(cls, baseline, hash_warning=None) -> list[str]:
        """承認 payload に保存された比較 snapshot のみを表示する。"""
        if not isinstance(baseline, dict):
            return []
        comparison = baseline.get("comparison")
        base_hash = baseline.get("base_content_hash")
        if not isinstance(comparison, dict) or not isinstance(comparison.get("stages"), dict):
            return []
        verdict = comparison.get("verdict")
        labels = {"improved": "改善", "unavailable": "比較不能"}
        if verdict == "not_improved":
            label = "未改善 (観測のみ)"
        elif verdict == "unavailable":
            label = f"比較不能 ({display_text(comparison.get('reason'))})"
        else:
            label = labels.get(verdict, display_text(verdict))
        lines = ["配備中の版 (同条件で再評価)", f"判定={label}"]
        if isinstance(base_hash, str):
            lines.append(f"base_content_hash={display_text(base_hash[:12])}")
        if isinstance(hash_warning, dict):
            expected, actual = hash_warning.get("expected"), hash_warning.get("actual")
            if isinstance(expected, str) and isinstance(actual, str):
                lines.append("警告: 配備中の版の hash が比較時と異なります "
                             f"(比較時={display_text(expected)} 現在={display_text(actual)})")
        for stage in ("in_sample", "holdout"):
            pairs = comparison["stages"].get(stage)
            if not isinstance(pairs, dict):
                continue
            for pair, entry in pairs.items():
                if not isinstance(entry, dict):
                    continue
                lines.append(f"{stage} {display_text(pair)} 判定="
                             f"{display_text(entry.get('verdict'))}")
                for version, prefix in (("candidate", "候補"), ("deployed", "配備中の版")):
                    metrics = entry.get(version)
                    if isinstance(metrics, dict):
                        lines.append(cls._comparison_metrics_line(
                            f"{stage} {display_text(pair)} {prefix}", metrics))
        return lines

    _APPROVAL_LIST_DEFAULT = 20
    _APPROVAL_LIST_MAX = 200

    def _approval_outcome_text(self, outcome) -> str:
        """[switch-ops-hardening] T5 / T9: `ApprovalOutcome` を文言に写す
        (`approve` / `approval retry` 共用)。未知 / None はここで
        `ValueError` になり、`dispatch` の包括 `except` が `エラー: ...`
        を返す (fail loud — 設計書 §3.5 / §3.6)。"""
        kind = outcome.outcome  # None なら AttributeError (fail loud)
        if kind in ("deployed", "deployed_after_rollback"):
            tail = f"配備まで完了しました (plugins/{outcome.name} → {outcome.target})"
            if kind == "deployed_after_rollback":
                return (f"中断していた切替 (op_id={outcome.rolled_back_op_id}) を"
                        f"巻き戻してから再実行し、{tail}")
            return tail
        if kind == "foreign_waiting":
            return (f"live が第三者に触られているため自動収束しません "
                    f"(op_id={outcome.op_id})。plugins/{outcome.name} の状態を"
                    "確認してください")
        if kind == "still_pending":
            return f"approved になりませんでした (reason={outcome.reason})"
        if kind == "legacy_plain_present":
            return (f"plugins/{outcome.name} が旧式のディレクトリのままです "
                    "(先に afx plugin retire が要ります)")
        if kind == "invalidated" and outcome.reason == "reevaluation_stale":
            return reevaluation_view.STALE_TEXT
        if kind == "invalidated" and outcome.reason == base_identity.BASE_CHANGED:
            return base_identity.BASE_CHANGED_TEXT
        if kind == "reevaluation_confirmed":
            return reevaluation_view.CONFIRMED_TEXT
        if kind in ("already_decided", "invalidated"):
            return f"この承認は既に決着しています (status={outcome.status})"
        if kind == "history_epoch_changed":
            return "履歴修復後の評価でないため承認できません (history_epoch_changed)"
        if kind == history_reasons.OUTCOME:
            text = history_reasons.text_for(outcome.reason)
            if text is None:
                raise ValueError(f"unknown history reason: {outcome.reason!r}")
            return text
        raise ValueError(f"unknown approval outcome: {kind!r}")

    def _reevaluation_reject_text(self, shown_id: str, outcome) -> str:
        """再評価の依頼の却下を、結果の形どおりの文言にする。"""
        if outcome.outcome == "rejected":
            tail = reevaluation_view.reject_text(outcome.name, outcome.deploy_phase)
            if tail is None:
                raise ValueError(f"unknown deploy phase: {outcome.deploy_phase!r}")
            return f"approval #{shown_id} {tail}"
        if outcome.outcome == "invalidated" and outcome.reason == "reevaluation_stale":
            return (f"approval #{shown_id} "
                    + reevaluation_view.STALE_STOP_TEXT.format(name=outcome.name))
        if outcome.outcome == "history_epoch_changed":
            return (f"approval #{shown_id} "
                    + reevaluation_view.EPOCH_STOP_TEXT.format(name=outcome.name))
        raise ValueError(f"unexpected reject outcome: {outcome.outcome!r}")

    def _approval_list(self, limit_arg: "str | None") -> str:
        """承認待ちの一覧 + 未終端の切替ジャーナル (設計書 §3.5)。"""
        limit = self._APPROVAL_LIST_DEFAULT
        truncated = False
        if limit_arg is not None:
            try:
                limit = int(limit_arg)
            except ValueError:
                return "usage: approval list [n]"
            if limit <= 0:
                return "usage: approval list [n]"
            if limit > self._APPROVAL_LIST_MAX:
                limit = self._APPROVAL_LIST_MAX
                truncated = True
        rows = self.conn.execute(
            "SELECT id, kind, payload_json, created_at FROM approval_requests "
            "WHERE status='pending' ORDER BY id ASC LIMIT ?", (limit,)).fetchall()
        lines = []
        for row in rows:
            try:
                payload = (json.loads(row["payload_json"])
                          if row["payload_json"] else {})
            except (TypeError, ValueError):
                payload = {}
            content_hash = payload.get("content_hash") or ""
            lines.append(
                f"#{row['id']} kind={row['kind']} "
                f"name={payload.get('name', '-')} "
                f"created_at={self._when(row['created_at'])} "
                f"content_hash={content_hash[:8] or '-'}")
        if not lines:
            lines.append("承認待ちはありません")
        if truncated:
            lines.append(f"(上限 {self._APPROVAL_LIST_MAX} 件で打ち切り)")
        journal_lines = self._open_journal_lines()
        if journal_lines:
            lines.append("-- 未終端の切替ジャーナル --")
            lines += journal_lines
        return "\n".join(lines)

    def _open_journal_lines(self) -> list:
        """未終端 journal の行 (0 件なら空 list = 節ごと出さない)。
        `plugins_root` 未配線でも DB だけで引けるが、fail-soft に揃える。"""
        try:
            from agentic_fx.store import plugin_switch_journal as journal_store
            rows = journal_store.list_non_terminal(self.conn)
        except Exception:  # noqa: BLE001 — 一覧表示は fail-soft
            return []
        return [f"op_id={r['op_id']} name={r['name']} phase={r['phase']} "
                f"approval_id={r['approval_id']}" for r in rows]

    @staticmethod
    def _free_text(value) -> str:
        """payload 由来の自由な値を 1 行の安全な文字列にする。文字列以外は
        JSON (ASCII エスケープ) にして表示する。"""
        if not isinstance(value, str):
            try:
                value = json.dumps(value, ensure_ascii=True)
            except (TypeError, ValueError):
                return approval_facts.INVALID_FORMAT_TEXT
        return display_text(value, approval_facts.CLAIM_DISPLAY_LIMIT)

    def _reevaluation_stop_hint(self, wanted: bool, approval_id) -> str:
        """再評価の依頼の却下が止まったとき、配備を止める手段を添える。"""
        if not wanted:
            return ""
        try:
            row = self.conn.execute(
                "SELECT payload_json FROM approval_requests WHERE id=?",
                (int(approval_id),)).fetchone()
            payload = json.loads(row["payload_json"]) if row is not None else None
        except Exception:  # noqa: BLE001
            return ""
        if (not isinstance(payload, dict)
                or payload.get("candidate_origin") != reevaluation_view.ORIGIN
                or not isinstance(payload.get("name"), str)):
            return ""
        return "\n" + reevaluation_view.STOP_HINT.format(name=display_text(payload["name"]))

    def _reevaluation_view(self, payload: dict) -> dict | None:
        try:
            return reevaluation_view.build_view(self.conn, payload)
        except Exception:  # noqa: BLE001 — 比較の表示が読めなくても詳細は出す
            return None

    def _approval_detail(self, approval_id: int) -> str:
        row = self.conn.execute(
            "SELECT kind, status, payload_json, reason, decided_by, "
            "decided_at FROM approval_requests WHERE id=?",
            (approval_id,)).fetchone()
        if row is None:
            return f"approval #{approval_id} は存在しません"
        header = (f"approval #{approval_id} kind={display_text(row['kind'])} "
                  f"status={display_text(row['status'])}")
        decision_line = (
            f"reason={display_text(row['reason'], approval_facts.CLAIM_DISPLAY_LIMIT)} "
            f"decided_by={display_text(row['decided_by'])} "
            f"decided_at={self._when(display_text(row['decided_at']))}")
        try:
            payload = (json.loads(row["payload_json"])
                      if row["payload_json"] else {})
        except (TypeError, ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict):
            return "\n".join([header, approval_facts.PAYLOAD_INVALID_LINE,
                              decision_line])
        lines = [
            header,
            f"name={display_text(payload.get('name'))} "
            f"content_hash={display_text(payload.get('content_hash'))} "
            f"eval_timeframe={display_text(payload.get('eval_timeframe'))}",
        ]
        lines += reevaluation_view.lines(
            self._reevaluation_view(payload), self._when)
        lines += self._metrics_lines("in_sample", payload.get("in_sample"))
        lines += self._metrics_lines("holdout", payload.get("holdout"))
        warning = None
        baseline = payload.get("baseline")
        if (row["status"] == "pending" and isinstance(baseline, dict)
                and isinstance(payload.get("name"), str)
                and self.plugins_root is not None):
            try:
                from agentic_fx.core.plugin_files import content_hash_of_dir
                expected = baseline.get("base_content_hash")
                actual = content_hash_of_dir(self.plugins_root / payload["name"])
                if isinstance(expected, str) and actual != expected:
                    warning = {"expected": expected[:12], "actual": actual[:12]}
            except (AttributeError, OSError, ValueError):
                pass
        lines += self._baseline_comparison_lines(baseline, warning)
        lines += base_view.lines(
            base_view.detail(payload, self.plugins_root, row["status"]))
        lines += approval_facts.gate_lines(payload)
        lines += approval_facts.render_facts_lines(payload)
        # [reject-reason-leak] T0 (2026-09-12): 人間の却下理由の唯一の
        # 読み出し導線。`approval_requests.reason` は backlog の
        # `last_result` (固定文言 `rejected_by_human`) へは流れないため、
        # ここで表示しないと write-only になる。
        lines.append(decision_line)
        # [profitability-floor] T0 (2026-09-12、T1 Step 1-8 と対): 収益性
        # フロア警告 (`bless_candidate` の `floor_mode="warn"` 経路) の
        # payload キーを表示する。T1 実装前は payload に無いため fail-soft
        # (キー欠落時は行を出さない)。
        floor_warning = payload.get("floor_warning")
        if floor_warning:
            lines.append(f"floor_warning={self._free_text(floor_warning)}")
        floor_detail = payload.get("floor_detail")
        if floor_detail:
            lines.append(f"floor_detail={self._free_text(floor_detail)}")
        profitability_floor = payload.get("profitability_floor")
        if profitability_floor:
            lines.append(
                f"profitability_floor={self._free_text(profitability_floor)}")
        # [indicator-consumption-wiring] §2.7 (codex r4 M1): indicator の
        # 承認詳細に依存 strategy を 2 欄で列挙する。**payload には入れない**
        # (表示時に `InventoryBuildResult` を逆引きする — payload は承認時点の
        # snapshot であり、承認待ちの間に依存関係が変わるため)。
        # (i) この候補の hash に pin 済み = `inventory.metas` のうち当該
        #     alias の pin が候補 `content_hash` と一致する strategy
        # (ii) 同名 indicator の別 hash に pin (承認すると外れる) =
        #     `phase1_metas` のうち同名 indicator への pin が候補 hash と不一致
        if payload.get("kind") == "indicator":
            here, elsewhere = self._dependent_strategies(
                indicator_name=payload.get("name"),
                candidate_hash=payload.get("content_hash"))
            lines.append("dependent_pinned_here="
                         + (", ".join(display_text(n) for n in here) or "-"))
            lines.append(
                "dependent_pinned_elsewhere="
                + (", ".join(display_text(n) for n in elsewhere) or "-"))
        lines.append(self._archive_line(payload))
        return "\n".join(lines)

    def _dependent_strategies(self, *, indicator_name, candidate_hash
                              ) -> "tuple[list[str], list[str]]":
        """`_approval_detail` の 2 欄を作る。**決定順 (最新承認の approval
        `id` の昇順)** で並べる。

        `approval_requests` に `name` 列は無いので、
        `json_extract(payload_json,'$.name')` で引く。

        inventory 構築に失敗した場合は両方空 (表示は fail-soft)。
        `plugins_root` / `settings` は任意引数なので `None` があり得る —
        その場合も両方空を返す (fail-soft)。plugin の root は
        `self.plugins_root` (`self.root` は存在しない — opus r1 C4)。"""
        from agentic_fx.tools import plugin_loader as tools_plugin_loader
        if self.plugins_root is None or self.settings is None:
            return [], []
        try:
            result = tools_plugin_loader.approved_plugins(
                self.conn, self.plugins_root, settings=self.settings)
        except Exception:  # noqa: BLE001 — 表示は fail-soft
            return [], []

        def _pins_to(meta) -> list[str]:
            return [ref.pin for ref in meta.indicators
                    if ref.plugin == indicator_name and ref.pin is not None]

        # [codex plan r1 I9] 各 strategy 名の「最新承認 approval id」を
        # 1 クエリで引き、その昇順 = 決定順に並べる。承認行が無い名前
        # (まだ承認されていない配備物) は id を持たないので**末尾**に、
        # その中では名前昇順で安定させる。
        decided = {
            row["name"]: row["last_id"] for row in self.conn.execute(
                "SELECT json_extract(payload_json,'$.name') AS name, "
                "       MAX(id) AS last_id "
                "FROM approval_requests "
                "WHERE status='approved' "
                "  AND json_extract(payload_json,'$.kind')='strategy' "
                "GROUP BY name")
            if row["name"] is not None}

        def _in_decision_order(names: list[str]) -> list[str]:
            return sorted(names,
                          key=lambda n: (decided.get(n) is None,
                                         decided.get(n, 0), n))

        # /code-review 2 周目 CR4 是正 (2026-09-18、設計書 §2.7 v1.6):
        # (i) 欄も `phase1_metas` を走査する。旧実装は第 2 相 admit 済
        # (`result.inventory.metas` = live) だけを見ていたため、
        # 「候補 hash に pin 済だが現承認 hash と不一致なので live でない」
        # strategy = **まさにこの候補を承認すれば復帰する strategy** が
        # (i) にも (ii) にも出ず (その pin は candidate_hash と一致するので
        # (ii) の条件 `p != candidate_hash` も満たさない)、人間の承認判断
        # から完全に隠れていた。
        here = _in_decision_order(
            [m.name for m in result.phase1_metas
             if m.kind == "strategy" and candidate_hash in _pins_to(m)])
        elsewhere = _in_decision_order(
            [m.name for m in result.phase1_metas
             if m.kind == "strategy"
             and any(p != candidate_hash for p in _pins_to(m))])
        return here, elsewhere

    def _archive_line(self, payload: dict) -> str:
        """approval-quality 設計書 §C ([archive-artifact-hash-vs-
        submitted]): archive の引き当ては payload の `mission_id`/
        `content_hash` で行う — payload の `artifact_hash` は self-test
        修正 (提出直前の `test_plugin.py` 書き換え) でずれうるため引き
        当てキーには使わない (run12 観測 C、docstring は
        `store/candidate_archives.py::find_by_mission_content` 側にも
        明記)。見つからない (GC 済み・失敗終端等) ときは「archive 不明」
        と明示する。payload の型が壊れている (`mission_id` が int でない、
        `content_hash` が非空文字列でない) 場合も例外にせず「archive=
        不明」を返す (codex 1周目 I3 是正 — 手動修復・旧版移行・部分
        破損時に `_approval_detail` 全体が fail-hard するのを防ぐ)。"""
        mission_id = payload.get("mission_id")
        content_hash = payload.get("content_hash")
        if mission_id is None or content_hash is None:
            return "archive=不明 (mission_id/content_hash 欠落)"
        if (type(mission_id) is not int or type(content_hash) is not str
                or not content_hash):
            return "archive=不明 (mission_id/content_hash 不正)"
        row = candidate_archives.find_by_mission_content(
            self.conn, mission_id=mission_id, content_hash=content_hash)
        if row is None:
            return "archive=不明 (GC 済み・失敗終端等)"
        archive_path = row.get("archive_path")
        if archive_path is None:
            return "archive=不明 (パス欠落、GC 済みの可能性)"
        return f"archive={display_text(archive_path, 300)}"

    def _log(self, n: int) -> str:
        if n <= 0:
            return ""
        path = self.log_dir / "agentic.log"
        if not path.exists():
            return "(ログなし)"
        tz = self._tz()
        return "\n".join(
            convert_log_line(line, tz)
            for line in path.read_text(encoding="utf-8").splitlines()[-n:])
