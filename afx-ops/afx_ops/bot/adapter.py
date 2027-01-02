"""gate と discord.py の間の結線 (plain module、cog にしない)。

役割は写すことだけで、認可・状態遷移・文面は gate が決める:

- interaction: 安価な確認 (component であること、custom_id が文字列、利用者が居る) の後、
  gate や API を呼ぶ前に一度だけ ``defer(ephemeral=True)`` する。defer の後に worker thread
  で ``GateService.handle`` → snapshot 保存 → (決定があれば) ``perform`` → 保存を行い、
  結果を followup で本人だけに返す。同期の ``BotClient`` は pidfd の poll を含みブロックするので、
  event loop では呼ばない。
- 状態: gate の状態を触るもの (interaction、event 配送、reconcile) は全部、1 本の worker thread
  で直列に行う。snapshot の置換もその thread だけが行う (単一 writer)。外部操作 (daemon 呼出し・
  Discord への投稿・edit) の前に、必要な遷移を snapshot に確定する。
- 表示更新: interaction token は使わず、bot token の message edit だけを使う (token の失効や
  再起動の後も同じ経路で View を外せる)。

失敗の扱い: snapshot を保存できない・gate が想定外の例外を出したときは ``BotFailure`` で
process を止める (systemd の再起動に委ねる)。Discord の一時的な失敗は記録を残して次の
周回で再試行する。
"""
from __future__ import annotations

import asyncio
import errno
import os
import re
import sys
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import discord

from afx_ops import base_text, improve_events, reevaluation_text
from afx_ops.event_outcome import SkipKnown, is_improve
from afx_ops.events_page import is_transient_refusal, parse_page, unreadable_notice
from afx_ops.gate import reconcile as gate_reconcile
from afx_ops.gate import state as gate_state
from afx_ops.gate.reconcile import MessageMetadata
from afx_ops.api_client import ApiError
from afx_ops.gate.improve_render import mission_id_of, validate_improve_run
from afx_ops.gate.render import footer as gate_footer
from afx_ops.gate.render import notice_heading
from afx_ops.gate.render import (FINDINGS_HIDDEN_NOTE, MATERIALS_HIDDEN_NOTE,
                                 MATERIALS_HIDDEN_REEVALUATION_NOTE, findings_hidden,
                                 footer_identity, plugin_name_or_none, primary_view,
                                 render_terminal, warning_lines)
from afx_ops.gate.request_card import (blocks, heading, read, render_card, request_terminal,
                                       state_word, via_word)
from afx_ops.gate.service import BUTTON_HIDDEN_NOTE, REQUEST_STILL_WAITING, GateService
from afx_ops.gate.state import ApprovalRecord, StateError
from afx_ops.warning_text import WARNINGS_NOT_FETCHED, unreadable as warnings_unreadable
from afx_ops.notify.payload import PayloadError
from afx_ops.gate.types import (CustomIdError, GateResult, Interaction, SideEffect,
                                decode_custom_id, is_request)
from afx_ops.bot.progress import ProgressTracker
from afx_ops.bot.rest import (PERMANENT, REST_ERRORS, classify, is_message_gone,
                              is_message_local_rejection, is_shared_rejection)
from afx_ops.bot.views import GateView

EVENTS_LIMIT = 100
APPROVALS_LIMIT = 20
# 表示更新 (bot token の edit) の再試行。上限に達したら、この process では諦めて記録だけ残す
# (snapshot の edit_pending は再起動後の reconcile が拾う)
EDIT_RETRY_LIMIT = 8
EDIT_BACKOFF_SECONDS = 2.0
EDIT_BACKOFF_MAX_SECONDS = 60.0
# fetch / history の一時失敗は、操作を保留して倍々の待ちで再試行する。上限は起動 reconcile と poll
# 周回の監視窓 (runtime の monitor) が持つ
REST_RETRY_SECONDS = 2.0
REST_RETRY_MAX_SECONDS = 60.0
# 正本が 429 / 503 を返した承認の次の問合せまでの待ち。Retry-After があればそれ (上限つき)、
# 無ければ既定
THROTTLE_DEFAULT_SECONDS = 10.0
THROTTLE_MAX_SECONDS = 300.0
NAME_LOOKUP_TIMEOUT_SECONDS = 3.0
# /events の一時的な拒否の読み直し。倍々の待ちで、合計が監視窓 (10 分) に届く前に一時の失敗で終える
EVENTS_BACKOFF_SECONDS = 2.0
EVENTS_BACKOFF_MAX_SECONDS = 60.0
EVENTS_RETRY_LIMIT = 9
# 利用者の操作一回に対する応答 (defer / followup) と、単発の後始末 edit の await の打切り
RESPONSE_DEADLINE_SECONDS = 10.0
# 改善通知の詳細取得は、接続から本文の読込までの合計をこの秒数で打ち切る
IMPROVE_DETAIL_DEADLINE_SECONDS = 3.0
# 投稿済みの改善通知 (ref, state) をこの process で覚える件数の上限 (古いものから捨てる)
POSTED_IMPROVE_LIMIT = 512
_TERMINAL = frozenset({"done"})
_REQUEST_REF = re.compile(r"request:([1-9][0-9]{0,17})\Z")
# 開いている依頼のカードを正本と照合する間隔。材料の件数は event なしで変わる
REQUEST_CHECK_SECONDS = 30.0
# event の ref は daemon の固定形。int() が受ける Unicode 数字や先頭 0 は承認 ID とみなさない
_APPROVAL_REF = re.compile(r"approval:([1-9][0-9]{0,17})\Z")
# 固定の応答。gate の文面が無い失敗 (処理できなかった) だけに使う
_FAILED_TEXT = "This request could not be processed."


class BotFailure(Exception):
    """bot を止める失敗。``reason`` は固定語。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class BotSettings:
    guild_id: int
    channel_id: int
    mention_role_id: int | None
    mention_user_ids: tuple[int, ...]
    # 取引通知の出し方。隔離の前に検査済みの設定の値で、runtime では読み直さない
    trade_notices: str = "all"
    trade_amounts: str = "absolute"
    ops_notices: str = "default"
    # 改善通知の出し方 (all | results | off)。起動時に確定し、runtime では読み直さない
    improve_notices: str = "all"


@dataclass(frozen=True)
class _Route:
    """View を付けた投稿 1 つ分の dispatch 先。"""

    approval_id: int
    # この View を作った世代 (click の世代は View 作成時に束縛済みで、ここから読み直さない)
    generation: int
    custom_ids: frozenset[str]
    view: GateView


def _post_effect(record: ApprovalRecord, detail=None) -> SideEffect:
    """承認の投稿内容 (文面・footer・primary View)。

    detail は取得済みの approval detail の応答。文面の facts は renderer の allowlist を通る。
    """
    data = getattr(detail, "data", None) if getattr(detail, "status", None) == 200 else None
    # 材料を読めないまま投稿するときは、ボタンを付けない
    shown = record if data is not None else record.blocking(True, True)
    if data is not None and is_request(record.approval_id):
        shown = record.blocking(*blocks(record.approval_id, data))
    return SideEffect("repost", approval_id=record.approval_id,
                      content=render_card(record, data),
                      footer=gate_footer(record.approval_id, record.payload_sha256,
                                         _post_generation(record)),
                      view=primary_view(shown))


def _post_generation(record: ApprovalRecord) -> int:
    """これから出す投稿の世代: 出し直しの意図があればその世代、無ければ record の世代。"""
    return (record.repost_generation if record.repost_generation is not None
            else record.display_generation)


def _detail_status(reply) -> str | None:
    """approval detail の正本の状態。読めなければ None (一時障害として扱う)。"""
    data = getattr(reply, "data", None)
    status = getattr(reply, "status", None)
    if status == 404:
        return "not_found"
    if status != 200 or type(data) is not dict:
        return None
    value = data.get("status")
    return value if type(value) is str else None


def _detail_digest(reply) -> str | None:
    data = getattr(reply, "data", None)
    value = data.get("payload_sha256") if type(data) is dict else None
    return value if type(value) is str else None


def _approval_of(custom_id: object) -> int | None:
    try:
        return decode_custom_id(custom_id)[1]
    except CustomIdError:
        return None


def _approval_id_of(event: dict) -> int | None:
    ref = event.get("ref")
    if event.get("code") != "approval_state_changed" or type(ref) is not str:
        return None
    matched = _APPROVAL_REF.fullmatch(ref)
    return int(matched.group(1)) if matched is not None else None


def _request_key_of(event: dict) -> int | None:
    ref = event.get("ref")
    if event.get("code") != "request_state_changed" or type(ref) is not str:
        return None
    matched = _REQUEST_REF.fullmatch(ref)
    return -int(matched.group(1)) if matched is not None else None


def _plugin_name(reply: object) -> str | None:
    data = getattr(reply, "data", None)
    change = data.get("change") if type(data) is dict else None
    name = change.get("name") if type(change) is dict else None
    return plugin_name_or_none(name)


def _open_statuses(key: int) -> frozenset[str]:
    """カードを終端にしない正本の状態。依頼の実行中は、結果が出るまで残す。"""
    return frozenset({"pending", "running"}) if is_request(key) else frozenset({"pending"})


def _event_content(plan) -> str:
    """Discord の 2000 字制限に合わせ、必要なら通知 mention だけを外す。"""
    content = " ".join((*plan.mentions, plan.content))
    return plan.content if len(content) > 2000 else content


class BotAdapter:
    def __init__(self, *, gate: GateService, client, dir_fd: int, settings: BotSettings,
                 discord_client: discord.Client, now: Callable[[], float] = time.time,
                 progress: ProgressTracker | None = None,
                 response_deadline: float = RESPONSE_DEADLINE_SECONDS,
                 sleep: Callable[[float], object] = asyncio.sleep) -> None:
        self.gate = gate
        self._sleep = sleep
        self.client = client
        self.settings = settings
        self.discord = discord_client
        self._dir_fd = dir_fd
        self._now = now
        # gateway / 配送 / poller の進捗。10 分の判定は runtime の monitor が行う
        self.progress = progress if progress is not None else ProgressTracker()
        self._response_deadline = response_deadline
        # 投稿に成功した改善通知の (ref, state)。同じ event の重複を 1 通に畳む。この process の
        # 中だけで持ち、永続化しない
        self._posted_improve: OrderedDict[tuple[str, str], None] = OrderedDict()
        # gate の状態と snapshot を触る唯一の thread
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="afx-bot-gate")
        # 改善通知の詳細取得 (最大 deadline まで待つ) 専用。gate の thread (承認ボタンの処理と
        # 共有) を塞がないよう分ける。gate の状態は触らない
        self._improve_worker = ThreadPoolExecutor(max_workers=1,
                                                  thread_name_prefix="afx-bot-improve")
        self._routes: dict[int, _Route] = {}
        # approval_id → (表示 (世代, 状態), 失敗回数, 次に試してよい時刻)。表示が変われば数え直す
        self._edit_retry: dict[int, tuple[tuple[int, str], int, float]] = {}
        # 終端 edit の再試行の間、一度読んだ文面を使い回す (終端処理ごとに正本を読むのは 1 回)
        self._terminal_text: dict[int, str] = {}
        # approval_id → 次に正本へ問合せてよい時刻。429 / 503 の後だけ載る
        self._next_poll_at: dict[int, float] = {}
        # /events が続けて拒否された回数と、次に読んでよい時刻
        self._events_refused = 0
        self._events_retry_at = 0.0
        # approval_id → 前の投稿を探すときに履歴を読めなかった回数と、次に読んでよい時刻
        self._search_retry: dict[int, tuple[int, float]] = {}
        # 依頼のカードの鍵 → 次に正本と照合してよい時刻
        self._request_due: dict[int, float] = {}
        # approval_id → 表示更新と出し直しを排他する lock (footer の世代と record の世代を揃える)
        self._display_locks: dict[int, asyncio.Lock] = {}
        self.failure: BotFailure | None = None
        self.failed = asyncio.Event()
        gate.persist = self._save

    # ------------------------------------------------------------------ 共通

    async def _run(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self._worker, fn, *args)

    async def _run_improve(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self._improve_worker, fn, *args)

    def _save(self) -> None:
        try:
            gate_state.save(self._dir_fd, self.gate.state)
        except StateError as exc:
            raise BotFailure(exc.reason) from None

    def _fail(self, failure: BotFailure) -> None:
        if self.failure is None:
            self.failure = failure
        self.failed.set()

    def close(self) -> None:
        self._worker.shutdown()
        self._improve_worker.shutdown()

    @property
    def _channel(self) -> discord.PartialMessageable:
        return self.discord.get_partial_messageable(self.settings.channel_id,
                                                    guild_id=self.settings.guild_id)

    def _allowed_mentions(self) -> discord.AllowedMentions:
        roles = ([discord.Object(self.settings.mention_role_id)]
                 if self.settings.mention_role_id is not None else False)
        users = [discord.Object(user) for user in self.settings.mention_user_ids] or False
        return discord.AllowedMentions(everyone=False, roles=roles, users=users,
                                       replied_user=False)

    # ------------------------------------------------------------------ 起動

    def _load_and_invalidate(self) -> None:
        """再起動前の確認を snapshot 1 回の置換で失効させる。

        先に in_flight を正本と照合し、残った claim と job の無い in_flight は世代を進めた fresh に
        戻す。job のある in_flight は決定が daemon に届いているので残す。
        """
        try:
            self.gate.state = gate_state.load(self._dir_fd)
        except StateError as exc:
            raise BotFailure(exc.reason) from None
        self._reconcile_in_flight()
        self.gate.state = gate_reconcile.invalidate_restart(self.gate.state)
        self._save()

    def _reconcile_in_flight(self, approval_id: int | None = None) -> None:
        """応答を失った in_flight を正本と照合する: 再起動時は全部、interaction の前はその承認。"""
        ids = ([approval_id] if approval_id is not None else
               [record.approval_id for record in self.gate.state.approvals
                if record.state == "in_flight"])
        for one in ids:
            record = self.gate.state.record(one)
            if record is not None and record.state == "in_flight":
                self._reconcile_one(one)

    def _reconcile_one(self, approval_id: int) -> None:
        if not self._poll_due(approval_id):
            return
        self.gate.reconcile_in_flight(approval_id)
        # gate が見た 429 / 503 を、この承認の次の問合せ時刻に写す。成功なら先送りを解く
        self._absorb_throttle(approval_id)

    def _absorb_throttle(self, approval_id: int) -> None:
        if approval_id in self.gate.throttled:
            self._defer(approval_id, self.gate.throttled.pop(approval_id))
        else:
            self._next_poll_at.pop(approval_id, None)

    def _poll_due(self, approval_id: int) -> bool:
        return self._now() >= self._next_poll_at.get(approval_id, 0.0)

    def _defer(self, approval_id: int, retry_after: int | None) -> None:
        wait = THROTTLE_DEFAULT_SECONDS if retry_after is None else float(retry_after)
        self._next_poll_at[approval_id] = self._now() + min(wait, THROTTLE_MAX_SECONDS)

    def _observe(self, approval_id: int, reply) -> None:
        """正本の応答を見て、429 / 503 なら先送りし、それ以外なら先送りを解く。"""
        if getattr(reply, "status", None) in {429, 503}:
            self._defer(approval_id, getattr(reply, "retry_after", None))
        else:
            self._next_poll_at.pop(approval_id, None)

    async def prepare(self) -> None:
        """login の前に行う: snapshot を読み、未終端の確認を失効させて保存する。"""
        await self._run(self._load_and_invalidate)

    async def reconcile_startup(self) -> None:
        """login の後・gateway 接続の前に行う。

        View 登録 (未終端の投稿) → 終端の投稿の bot token edit → 既存投稿の adopt / repost →
        snapshot に無い pending 承認の adopt / 投稿、の順。
        """
        state = self.gate.state
        for record in state.approvals:
            if record.state == "fresh":
                self._register(record)
        messages = []
        for record in state.approvals:
            if record.state in _TERMINAL:
                continue
            found = await self._fetch(record.message_id)
            if found is not None:
                messages.append(found)
        plan = gate_reconcile.plan_reconcile(state, tuple(messages))

        def commit_plan() -> None:
            self.gate.state = plan.state
            self._save()
        await self._run(commit_plan)
        for effect in plan.effects:
            await self._apply_effect(effect)
        await self.sync_pending()
        await self.sync_requests()

    async def _apply_effect(self, effect: SideEffect) -> None:
        record = self.gate.state.record(effect.approval_id)
        if record is None:
            return
        if effect.kind == "edit":
            await self._update_display(record)
            return
        if effect.kind == "adopt":
            # View の登録と edit は通常の表示更新 (再試行・backoff・消えた投稿の再投稿) と同じ経路
            await self._update_display(record)
            return
        if effect.kind == "repost":
            await self._repost(record)

    async def _repost(self, record: ApprovalRecord) -> bool:
        async with self._display_lock(record.approval_id):
            return await self._repost_locked(record)

    async def _repost_locked(self, record: ApprovalRecord) -> bool:
        """投稿を新しく出し直し、record をその message と新しい世代へ付け替える。

        送信の前に出し直す意図を snapshot に確定する。意図が残っている (前回が送信後・保存前に
        止まったかもしれない) ときは、先に bot 自身の投稿を探して、あればそれを採用する。
        """
        if not self._poll_due(record.approval_id):
            return False
        latest = self.gate.state.record(record.approval_id)
        if latest is None or latest.message_id != record.message_id:
            # 待っている間に別の出し直しが済んだ (record は既に新しい投稿を指す)
            return False
        marked = await self._run(self._mark_repost_intent, record.approval_id)
        if marked is None:
            return False
        current, recovering = marked
        message_id = None
        # 回収した投稿の本文は、書き直しを待っていた record では未更新のまま扱う
        content_current = not current.content_pending
        if recovering:
            searched, message_id = await self._search_history(
                current, _post_generation(current), current.message_id)
            if not searched:
                # 届いたかもしれないので送らない
                return False
        if message_id is None:
            detail = await self._run(read, self.client, record.approval_id)
            self._observe(record.approval_id, detail)
            if await self._run(self._renew_record, record.approval_id, detail):
                # 本文と footer の hash を揃えるため、付け替えた record で次の周回に出し直す
                return False
            # 材料が読めなくなっていれば、ボタンを外した record で出す
            current = self.gate.state.record(record.approval_id)
            content_current = (getattr(detail, "status", None) == 200
                               and (not current.content_pending
                                    or _detail_digest(detail) == current.payload_sha256))
            message = await self._send_approval(current, _post_effect(current, detail),
                                                deadline=self._response_deadline)
            if message is None:
                return False
            message_id = message.id

        committed = await self._run(self._commit_repost, record.approval_id, message_id,
                                    _post_generation(current), content_current)
        if committed is None:
            # footer の世代と record の意図が食い違った: この投稿は採用せず、View を外した表示にする
            await self._edit(message_id, cleanup=True, deadline=self._response_deadline,
                             content=gate_reconcile.no_longer_active(record.approval_id), view=None)
            return False
        if committed.message_id != current.message_id:
            self._unregister(current.message_id)
        if committed.state in _TERMINAL:
            # 送信の間に終端へ遷移した: 新しい投稿に View を残さず、終端の表示にする
            await self._update_display_locked(committed)
            return True
        self._register(committed)
        return True

    def _mark_repost_intent(self, approval_id: int) -> tuple[ApprovalRecord, bool] | None:
        """意図を確定し、(現在の record、前から意図が残っていたか) を返す。"""
        record = self.gate.state.record(approval_id)
        if record is None:
            return None
        recovering = record.repost_generation is not None
        self.gate.state = gate_reconcile.mark_repost_intent(self.gate.state, approval_id)
        self._save()
        return self.gate.state.record(approval_id), recovering

    # ------------------------------------------------------------------ Discord REST

    async def _fetch(self, message_id: int) -> MessageMetadata | None:
        delay = REST_RETRY_SECONDS
        while True:
            try:
                message = await self._channel.fetch_message(message_id)
            except REST_ERRORS as exc:
                if is_message_gone(exc):
                    return None
                if classify(exc) == PERMANENT:
                    raise BotFailure("discord_rejected") from None
                # 一時の障害は投稿の消失とみなして出し直さず、保留して再試行する
                await self._sleep(delay)
                delay = min(delay * 2, REST_RETRY_MAX_SECONDS)
                continue
            return self._metadata(message)

    def _metadata(self, message: discord.Message) -> MessageMetadata:
        # REST の message は guild_id を持たない。channel は guild を跨いで一意なので、設定の
        # channel の投稿だけを設定の guild の投稿とみなす
        channel_id = message.channel.id
        return MessageMetadata(
            message_id=message.id,
            author_is_bot=self.discord.user is not None and message.author.id == self.discord.user.id,
            guild_id=self.settings.guild_id if channel_id == self.settings.channel_id else 0,
            channel_id=channel_id, footer=_footer_text(message))

    async def _edit(self, message_id: int, *, cleanup: bool = False,
                    deadline: float | None = None, **kwargs) -> str:
        """bot token の edit。結果は ok、gone (投稿が無い)、failed (一時的な失敗)。

        gone は edit の成功ではない。呼び出し側が、終端なら表示の削除済み、pending なら再投稿として扱う。
        gone は 404 かつ code 10008 だけ。channel・認証・権限の拒否 (10003 / 50001 / 50013 は status によらず、
        401 / 403、その他の 404) は恒久で ``BotFailure("discord_rejected")``。cleanup (View の取り外しや不採用の
        投稿の後始末) は、投稿一つに閉じた 400 等だけ failed にする。deadline があれば await を打ち切る。
        """
        if "content" in kwargs:
            kwargs.setdefault("allowed_mentions", discord.AllowedMentions.none())
        try:
            request = self._channel.get_partial_message(message_id).edit(**kwargs)
            if deadline is not None:
                await asyncio.wait_for(request, deadline)
            else:
                await request
        except REST_ERRORS as exc:
            if is_message_gone(exc):
                return "gone"
            if classify(exc) == PERMANENT and (not cleanup or is_shared_rejection(exc)):
                raise BotFailure("discord_rejected") from None
            return "failed"
        return "ok"

    async def _send_approval(self, record: ApprovalRecord, effect: SideEffect,
                             prefix: str | None = None,
                             deadline: float | None = None) -> discord.Message | None:
        view = GateView(effect.view,
                        self._click_handler(record.approval_id, record.display_generation))
        content = effect.content if prefix is None else f"{prefix}\n{effect.content}"
        try:
            request = self._channel.send(
                content, embed=discord.Embed().set_footer(text=effect.footer), view=view,
                allowed_mentions=discord.AllowedMentions.none())
            return await (request if deadline is None
                          else asyncio.wait_for(request, deadline))
        except REST_ERRORS as exc:
            view.stop()
            if classify(exc) == PERMANENT:
                raise BotFailure("discord_rejected") from None
            return None

    # ------------------------------------------------------------------ View の dispatch 表

    def _register(self, record: ApprovalRecord) -> GateView:
        self._unregister(record.message_id)
        model = primary_view(record)
        view = GateView(model, self._click_handler(record.approval_id, record.display_generation))
        self.discord.add_view(view, message_id=record.message_id)
        self._routes[record.message_id] = _Route(record.approval_id, record.display_generation,
                                                 view.custom_ids, view)
        return view

    def _unregister(self, message_id: int | None) -> None:
        route = self._routes.pop(message_id, None) if message_id is not None else None
        if route is not None:
            route.view.stop()

    def _click_handler(self, approval_id: int, generation: int):
        """View を作った時点の世代を束縛する (click 時に dispatch 表から読み直さない)。

        新しい世代の View に差し替わった後も旧 View の callback は旧世代を渡すので、gate が
        record の現在の世代と照合して拒否できる。
        """
        async def clicked(interaction: discord.Interaction) -> None:
            message = interaction.message
            if message is None or message.id not in self._routes:
                await self.on_component(interaction, message_id=None, generation=None)
                return
            record = self.gate.state.record(approval_id)
            outdated = (record is not None and message.id == record.message_id
                        and not self._shows(message, record))
            # 期限で打ち切った edit が後から届くと、投稿だけが古い内容に戻る。見た内容への決定に
            # ならないので受けない
            await self.on_component(interaction, message_id=message.id,
                                    generation=None if outdated else generation)
            if outdated:
                await self._restore_content(approval_id)
        return clicked

    @staticmethod
    def _shows(message: discord.Message, record: ApprovalRecord) -> bool:
        """投稿の実物が record の内容を見せているか。世代は View だけの更新では変わらないので見ない。"""
        shown = _footer_text(message)
        return shown is not None and shown.startswith(
            footer_identity(record.approval_id, record.payload_sha256))

    async def _restore_content(self, approval_id: int) -> None:
        try:
            if await self._run(self.gate.require_rewrite, approval_id):
                await self._sync_views()
        except BotFailure as failure:
            # interaction の callback の例外は discord.py が握るので、bot の停止として記録する
            self._fail(failure)

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """View の dispatch 表に載らない component interaction (旧投稿・改変 custom_id 等)。

        View が受けるものはここでは扱わない (二重処理しない)。載らないものも gate へ渡し、
        拒否・無効化は gate が決める (表示起点が無いので generation は渡さない)。
        """
        if interaction.type is not discord.InteractionType.component:
            return
        custom_id = (interaction.data or {}).get("custom_id")
        message = interaction.message
        route = self._routes.get(message.id) if message is not None else None
        if route is not None and custom_id in route.custom_ids:
            return
        await self.on_component(interaction,
                                message_id=message.id if message is not None else None,
                                generation=None)

    # ------------------------------------------------------------------ interaction

    async def on_component(self, interaction: discord.Interaction, *,
                           message_id: int | None, generation: int | None) -> None:
        custom_id = (interaction.data or {}).get("custom_id")
        if interaction.user is None or type(custom_id) is not str:
            return
        # API・gate の前に一度だけ。以後の応答は followup だけ。ACK できなければこの操作で終え、
        # gate も daemon も触らない (bot は止めない)
        acked, _ = await self._respond_within(interaction.response.defer(ephemeral=True,
                                                                         thinking=True))
        if not acked:
            return
        request = Interaction(custom_id=custom_id, guild_id=interaction.guild_id,
                              channel_id=interaction.channel_id, user_id=interaction.user.id,
                              message_id=message_id, display_generation=generation)
        try:
            result = await self._run(self._decide, request)
        except BotFailure as failure:
            self._fail(failure)
            result = GateResult(_FAILED_TEXT)
        except Exception:
            self._fail(BotFailure("bot_internal_error"))
            result = GateResult(_FAILED_TEXT)
        await self._respond(interaction, result)
        try:
            await self._sync_views()
        except BotFailure as failure:
            # interaction の callback の例外は discord.py が握るので、bot の停止として記録する
            self._fail(failure)

    async def _respond_within(self, request):
        """interaction の応答一回を deadline 内で待つ。失敗は (False, None) で返し、bot は止めない。

        期限切れ interaction / 二重の ACK 等の 4xx、429 / 5xx / network / timeout を区別しない
        (一操作の失効であり、channel 規則の恒久拒否ではない)。同じ応答は再送しない。
        """
        try:
            return True, await asyncio.wait_for(request, self._response_deadline)
        except (*REST_ERRORS, discord.ClientException):
            return False, None

    def _decide(self, request: Interaction) -> GateResult:
        approval_id = _approval_of(request.custom_id)
        if approval_id is not None:
            self._reconcile_in_flight(approval_id)
        # gate は遷移ごとに persist 口で snapshot へ確定する
        result = self.gate.handle(request, now=int(self._now()))
        if result.decision is None:
            if approval_id is not None and is_request(approval_id):
                return self._with_request_check(request, approval_id, result)
            return self._with_base_warning(request, self._with_reject_warning(request, result))
        try:
            return self.gate.perform(result.decision)
        finally:
            # perform の事前 detail が受けた 429 / 503 も、その承認の次の問合せ時刻へ写す
            if result.decision.approval_id in self.gate.throttled:
                self._absorb_throttle(result.decision.approval_id)

    def _with_request_check(self, request: Interaction, key: int,
                            result: GateResult) -> GateResult:
        """依頼の確認を出す前に材料を読み直す。見せたカードと違えば確認を出さない。"""
        action, _ = decode_custom_id(request.custom_id)
        if action not in {"claim", "approve", "reject"} or result.confirm_view is None:
            return result
        record = self.gate.state.record(key)
        reply = None
        if self._poll_due(key):
            try:
                reply = read(self.client, key)
            except Exception:  # noqa: BLE001 — 下で確認を出さない扱いにする
                pass
            else:
                self._observe(key, reply)
        status = _detail_status(reply)
        refusal = None
        if record is None or status is None:
            refusal = "依頼の材料を確かめられないので、確認を出しません。少し待ってからもう一度押してください"
        elif status == "not_found":
            refusal = "この依頼は見つかりません"
        elif status != "pending":
            refusal = (f"先に別の経路で決まりました。{heading(key, reply.data)}: "
                       f"{state_word(status)} (経路: {via_word(reply.data)})")
            self._request_due.pop(key, None)
        elif _detail_digest(reply) != record.payload_sha256:
            refusal = REQUEST_STILL_WAITING["payload_changed"]
        else:
            approve_blocked, reject_blocked = blocks(key, reply.data)
            if reject_blocked if action == "reject" else approve_blocked:
                refusal = BUTTON_HIDDEN_NOTE
        if refusal is None:
            word = "却下" if action == "reject" else "承認して実行"
            return GateResult(f"{heading(key, reply.data)} を{word}します。よければ Confirm を"
                              "押してください", result.effects, result.confirm_view,
                              result.decision)
        self.gate.release_claim(key)
        if status == "pending":
            self._renew_record(key, reply)
        return GateResult(refusal)

    def _with_base_warning(self, request: Interaction, result: GateResult) -> GateResult:
        """Approve / Retry の確認文に、承認の警告と土台の警告を添える。

        lock の外で詳細を取り直す。警告を取れない (先送り中・取得失敗・形が不正・読めない) ときは
        確認を出さず、claim を解いてやり直しを案内する。"""
        try:
            action, approval_id = decode_custom_id(request.custom_id)
        except CustomIdError:
            return result
        if action not in {"claim", "approve", "retry"} or result.confirm_view is None:
            return result
        data, status = None, 0
        if self._poll_due(approval_id):
            try:
                reply = self.client.approval(approval_id)
            except Exception:  # noqa: BLE001 — 下で確認を出さない扱いにする
                pass
            else:
                self._observe(approval_id, reply)
                data = getattr(reply, "data", None)
                status = getattr(reply, "status", 0)
        if not (200 <= status < 300 and type(data) is dict) or warnings_unreadable(data):
            self.gate.release_claim(approval_id)
            if 200 <= status < 300 and type(data) is dict:
                self._renew_record(approval_id, reply)
            return GateResult(WARNINGS_NOT_FETCHED)
        if action != "reject" and findings_hidden(data):
            self.gate.release_claim(approval_id)
            self._renew_record(approval_id, reply)
            return GateResult(FINDINGS_HIDDEN_NOTE.format(id=approval_id))
        if action != "reject" and blocks(approval_id, data)[0]:
            self.gate.release_claim(approval_id)
            self._renew_record(approval_id, reply)
            return GateResult(MATERIALS_HIDDEN_NOTE.format(id=approval_id))
        lines = warning_lines(data)
        line = base_text.warning_line(data.get("base_check"))
        if line is not None:
            lines.append(line)
        if not lines:
            return result
        return GateResult("\n".join([result.text, *lines]), result.effects, result.confirm_view,
                          result.decision)

    def _with_reject_warning(self, request: Interaction, result: GateResult) -> GateResult:
        """再評価の依頼の Reject の確認文に、配備を停止することを明記する。
        daemon への問合せは承認ごとの先送り (429 / 503) に従い、読めない・先送り中は
        「配備を止める可能性がある」固定の警告を出す。再評価でないと分かれば gate の確認文のまま。"""
        try:
            action, approval_id = decode_custom_id(request.custom_id)
        except CustomIdError:
            return result
        if action != "reject" or result.confirm_view is None:
            return result
        unknown = GateResult(reevaluation_text.UNKNOWN_REJECT_WARNING, result.effects,
                             result.confirm_view, result.decision)
        if not self._poll_due(approval_id):
            return unknown
        try:
            reply = self.client.approval(approval_id)
        except Exception:  # noqa: BLE001 — 確認文の補足が取れないときは固定の警告にする
            return unknown
        self._observe(approval_id, reply)
        data = getattr(reply, "data", None)
        status = getattr(reply, "status", 0)
        if status == 404 or (200 <= status < 300 and type(data) is dict
                             and not reevaluation_text.is_reevaluation(data)):
            return result
        if not (200 <= status < 300 and reevaluation_text.is_reevaluation(data)):
            return unknown
        if blocks(approval_id, data)[1]:
            self.gate.release_claim(approval_id)
            self._renew_record(approval_id, reply)
            return GateResult(MATERIALS_HIDDEN_REEVALUATION_NOTE.format(id=approval_id))
        view = data.get("reevaluation") if type(data.get("reevaluation")) is dict else {}
        change = data.get("change") if type(data.get("change")) is dict else {}
        name = (reevaluation_text.safe_name(view.get("name"))
                or reevaluation_text.safe_name(change.get("name")) or "(名前不明)")
        return GateResult(reevaluation_text.reject_warning(name), result.effects,
                          result.confirm_view, result.decision)

    async def _respond(self, interaction: discord.Interaction, result: GateResult) -> None:
        view = None
        if result.confirm_view is not None:
            approval_id = _approval_of((interaction.data or {}).get("custom_id"))
            record = self.gate.state.record(approval_id) if approval_id is not None else None
            if record is not None:
                view = GateView(result.confirm_view,
                                self._click_handler(approval_id, record.display_generation))
        if view is None:
            await self._respond_within(interaction.followup.send(result.text, ephemeral=True))
            return
        sent, message = await self._respond_within(
            interaction.followup.send(result.text, ephemeral=True, view=view, wait=True))
        if not sent:
            view.stop()
            return
        # gate に結べた確認 message だけを dispatch 表に載せる (結べない claim の View は残さない)
        if await self._run(self.gate.bind_confirm, record.approval_id, message.id):
            self._routes[message.id] = _Route(record.approval_id, record.display_generation,
                                              view.custom_ids, view)
        else:
            view.stop()

    async def _sync_views(self) -> None:
        """record の状態を投稿の View に写す (bot token の edit)。

        確認 message (ephemeral) の route は、その claim が生きている間だけ残す (cancel・期限切れ・
        世代更新で claim が解けたら View ごと外す。ephemeral は bot token で edit できない)。
        表示更新が要る record (edit_pending) は、終端なら View を外し、失効で世代が進んだものには
        新しい世代の primary View を付け直す (daemon ではまだ pending なので操作できる形を保つ)。
        """
        records = {record.approval_id: record for record in self.gate.state.approvals}
        for message_id, route in list(self._routes.items()):
            record = records.get(route.approval_id)
            if record is None or (message_id != record.message_id
                                  and (record.state not in {"claimed", "in_flight"}
                                       or message_id != record.confirm_message_id)):
                self._unregister(message_id)
        for record in records.values():
            if record.edit_pending:
                await self._update_display(record)

    def _display_lock(self, approval_id: int) -> asyncio.Lock:
        return self._display_locks.setdefault(approval_id, asyncio.Lock())

    async def _update_display(self, record: ApprovalRecord) -> None:
        async with self._display_lock(record.approval_id):
            current = self.gate.state.record(record.approval_id)
            if current is not None:
                await self._update_display_locked(current)

    async def _update_display_locked(self, record: ApprovalRecord) -> None:
        now = self._now()
        target = (record.display_generation, record.state)
        seen, failures, not_before = self._edit_retry.get(record.approval_id, (target, 0, 0.0))
        if seen != target:
            failures, not_before = 0, 0.0
        # 本文を直せないカードと、出し直しが届いたか分からないカードは、決まる前は上限なしで続ける
        keep_trying = ((record.content_pending or record.repost_generation is not None)
                       and record.state not in _TERMINAL)
        if (failures >= EDIT_RETRY_LIMIT and not keep_trying) or now < not_before:
            return
        if (record.content_pending and record.state not in _TERMINAL
                and not self._poll_due(record.approval_id)):
            # daemon が指定した時刻までは詳細を読まない (失敗には数えない)
            return
        read_failed = False
        if record.state in _TERMINAL:
            content = await self._terminal_content(record)
            read_failed = content is None
            if content is None:
                # 正本の一時障害: 固定文で確定せず、次の周回で読み直す
                outcome = "failed"
            else:
                outcome = await self._edit(record.message_id, cleanup=True, content=content,
                                           view=None)
            if outcome == "gone":
                # 外す View を載せた表示が既に無い
                outcome = "ok"
        else:
            if record.content_pending:
                outcome = await self._rewrite(record)
            else:
                # dispatch は edit の成否に関わらず新しい世代へ移す (Discord 側の component は同じ)
                outcome = await self._edit(record.message_id, view=self._register(record))
            if outcome == "gone":
                # daemon ではまだ pending なので、操作できる投稿を出し直す (record も付け替わる)
                if await self._repost_locked(record):
                    after = self.gate.state.record(record.approval_id)
                    if after is None or after.state not in _TERMINAL:
                        # 終端へ遷移していたときの再試行の記録は、その表示更新のものを残す
                        self._edit_retry.pop(record.approval_id, None)
                    return
                outcome = "failed"
        if outcome != "ok":
            # route は残し、次の周回で backoff の後に再試行する
            failures += 1
            if record.state in _TERMINAL and failures >= EDIT_RETRY_LIMIT and read_failed:
                # 正本を読めないままでも View は外す: 固定文の edit を成功するまで改めて試す
                self._terminal_text[record.approval_id] = (
                    gate_reconcile.no_longer_active(record.approval_id))
                self._edit_retry[record.approval_id] = (target, 0, 0.0)
                await self._update_display_locked(record)
                return
            if record.state in _TERMINAL and failures >= EDIT_RETRY_LIMIT:
                self._edit_retry.pop(record.approval_id, None)
                self._terminal_text.pop(record.approval_id, None)
                if await self._run(lambda: self.gate.abandon_edit(
                        record.approval_id, generation=record.display_generation)):
                    print("afx-ops bot: edit_abandoned", file=sys.stderr)
                return
            delay = min(EDIT_BACKOFF_SECONDS * 2 ** min(failures - 1, EDIT_RETRY_LIMIT),
                        EDIT_BACKOFF_MAX_SECONDS)
            self._edit_retry[record.approval_id] = (target, failures, now + delay)
            return
        self._edit_retry.pop(record.approval_id, None)
        self._terminal_text.pop(record.approval_id, None)
        if record.state in _TERMINAL:
            for message_id, route in list(self._routes.items()):
                if route.approval_id == record.approval_id:
                    self._unregister(message_id)
        await self._run(self._edit_done, record)

    async def _rewrite(self, record: ApprovalRecord) -> str:
        """本文・footer の hash・View を 1 回の edit で新しい内容にする。record の hash と同じ
        内容を読めなければ何も変えない (次の周回でやり直す)。詳細の取得と edit の待ちを合わせて
        期限を超えたら打ち切り、他のカードに周回を譲る。"""
        loop = asyncio.get_running_loop()
        until = loop.time() + self._response_deadline
        try:
            detail = await self._run(lambda: read(
                self.client, record.approval_id, timeout=self._response_deadline))
        except Exception:  # noqa: BLE001 — 取得の失敗は再試行に回す
            return "failed"
        self._observe(record.approval_id, detail)
        if (_detail_status(detail) not in _open_statuses(record.approval_id)
                or _detail_digest(detail) != record.payload_sha256):
            return "failed"
        embed = discord.Embed().set_footer(text=gate_footer(
            record.approval_id, record.payload_sha256, record.display_generation))
        view = self._register(record)
        return await self._edit(record.message_id, content=render_card(record, detail.data),
                                embed=embed, view=view, deadline=until - loop.time())

    async def _terminal_content(self, record: ApprovalRecord) -> str | None:
        """終端の投稿に残す文面。決定結果を正本から読み直して要約と状態を残す。

        正本が 404、又は 200 でも終端の結果でないときは固定の代替文にする (View の取り外しは文面の
        取得に依存させない)。429 / 503 / 例外などの一時障害は None を返し、呼び出し側が再試行に回す。
        読めた文面は終端処理が終わるまで使い回す。
        """
        cached = self._terminal_text.get(record.approval_id)
        if cached is not None:
            return cached
        try:
            reply = await self._run(read, self.client, record.approval_id)
        except Exception:  # noqa: BLE001 — 取得の失敗は再試行に回す
            return None
        status = getattr(reply, "status", None)
        if status == 200:
            try:
                data = getattr(reply, "data", None)
                text = (request_terminal(record.approval_id, data)
                        if is_request(record.approval_id) else render_terminal(record, data))
            except Exception:  # noqa: BLE001 — 文面を作れなくても View は外す
                text = None
            text = text or gate_reconcile.no_longer_active(record.approval_id)
        elif status == 404:
            text = gate_reconcile.no_longer_active(record.approval_id)
        else:
            return None
        self._terminal_text[record.approval_id] = text
        return text

    def _edit_done(self, record: ApprovalRecord) -> None:
        self.gate.edit_done(record.approval_id, generation=record.display_generation,
                            state=record.state)

    # ------------------------------------------------------------------ 定期処理

    async def poll_once(self) -> None:
        await self.deliver_events()
        await self.sync_pending()
        await self.sync_requests()
        # 一覧に載ったままの in_flight (決定の応答を失った等) も毎周回正本と照合する
        await self._run(self._reconcile_in_flight)
        await self._run(lambda: self.gate.expire_due(int(self._now())))
        await self._sync_views()

    def _events_refusal(self, reply) -> None:
        self._events_refused += 1
        if self._events_refused >= EVENTS_RETRY_LIMIT:
            raise BotFailure("events_unavailable")
        wait = EVENTS_BACKOFF_SECONDS * 2 ** (self._events_refused - 1)
        retry_after = getattr(reply, "retry_after", None)
        if retry_after is not None:
            wait = max(wait, float(retry_after))
        self._events_retry_at = self._now() + min(wait, EVENTS_BACKOFF_MAX_SECONDS)

    async def deliver_events(self) -> None:
        if self._now() < self._events_retry_at:
            return
        reply = await self._run(lambda: self.client.events(after=self.gate.state.cursor,
                                                           limit=EVENTS_LIMIT))
        # 一時的でない非 200 は形の誤りと同じ扱い
        if is_transient_refusal(reply):
            self._events_refusal(reply)
            return
        self._events_refused = 0
        events, high, unreadable = _page(reply)
        self._regression_guard(high)
        if not self.gate.state.event_cursor_initialized:
            # 最初の正常な応答の時点を開始とし、その page は配送せず末尾から読み始める
            if unreadable:
                print(f"afx-ops bot: {unreadable_notice(events, unreadable)}", file=sys.stderr)
            await self._run(self._initialize_cursor, high)
            return
        # 新しい watermark は最初の確定 (投稿・既知の skip) と同じ置換で保存する
        progressed = False
        for event in events:
            detail = None
            plugin_name = None
            approval_id = _approval_id_of(event)
            request_key = _request_key_of(event)
            owed = None
            try:
                plan = await self._plan(event)
            except PayloadError:
                if event.get("code") != improve_events.CODE:
                    raise BotFailure("payload_invalid") from None
                # 形が契約に反する改善 event は、固定語を残して確定し、後ろの event を止めない
                if event["id"] > self.gate.state.cursor:
                    print(f"afx-ops bot: improve_event_invalid event={event['id']}",
                          file=sys.stderr)
                    await self._run(self._commit_skip, event["id"], max(high, event["id"]))
                    self.progress.delivery_committed(event["id"], delivered=False)
                    progressed = True
                continue
            except Exception:
                raise BotFailure("payload_invalid") from None
            if plan is None:
                # cursor 以下 (確定済み)
                continue
            if request_key is not None:
                # 状態が変わった依頼のカードは、この周回の照合で直す
                self._request_due.pop(request_key, None)
                if event["fields"].get("state") == "waiting":
                    owed = -request_key
            if isinstance(plan, SkipKnown):
                # 設定で出さない既知の event は、投稿せずに cursor と high watermark を進める
                await self._run(self._commit_skip, plan.event_id, max(high, plan.event_id),
                                *(() if owed is None else (owed,)))
                self.progress.delivery_committed(plan.event_id, delivered=False)
                progressed = True
                continue
            improve_key = None
            if is_improve(event):
                improve_key = (event["ref"], event["fields"]["state"])
                if improve_key in self._posted_improve:
                    # 投稿済みの event の重複 (at-least-once)。投稿せずに確定する
                    await self._run(self._commit_skip, plan.event_id, max(high, plan.event_id))
                    self.progress.delivery_committed(plan.event_id, delivered=False)
                    progressed = True
                    continue
                plan = await self._improve_plan(event)
            if (approval_id is not None and event["fields"].get("state") in {"approved", "rejected", "expired"}
                    and self._poll_due(approval_id)):
                try:
                    detail = await self._run(
                        lambda: self.client.approval(approval_id, timeout=NAME_LOOKUP_TIMEOUT_SECONDS))
                except (ApiError, TimeoutError, OSError):
                    pass
                else:
                    self._observe(approval_id, detail)
                    plugin_name = _plugin_name(detail)
                    plan = await self._plan(event, plugin_name=plugin_name)
            content = _event_content(plan)
            allowed = (self._allowed_mentions() if plan.allow_mentions
                       else discord.AllowedMentions.none())
            # 先頭の event の最初の試行から数える。例外を捕まえた時点ではなく送信の直前
            self.progress.delivery_begin(plan.event_id)
            try:
                await self._channel.send(content, allowed_mentions=allowed)
            except REST_ERRORS as exc:
                if is_message_local_rejection(exc):
                    # この event だけの不正な body。本文を含まない固定の代替文を 1 回だけ送り、
                    # 通れば確定して後ろの event を止めない
                    if not await self._send_substitute(plan.event_id):
                        return
                else:
                    if classify(exc) == PERMANENT:
                        # cursor はこの event より先へ進めない。設定の修復後に同じ event から再送する
                        raise BotFailure("discord_rejected") from None
                    # 一時の失敗: 投稿できなかった event から先は確定しない。次の周回で同じ event から再送する
                    return
            if improve_key is not None:
                self._remember_improve(improve_key)
            await self._run(self._commit_post, plan.event_id, max(high, plan.event_id),
                            *(() if owed is None else (owed,)))
            self.progress.delivery_committed(plan.event_id)
            progressed = True
            if approval_id is not None:
                await self._settle(approval_id, detail=detail if _detail_status(detail) not in {None, "pending"} else None)
        if unreadable:
            raise BotFailure("payload_invalid")
        if not progressed and high > self.gate.state.high_watermark:
            # 確定する event が無い周回でも watermark を進め、daemon の巻戻りを次回以降も検出する
            await self._run(self._observe_high, high)

    async def _send_substitute(self, event_id: int) -> bool:
        """表示できない event の代わりの固定文を送る。送れたら True、一時の失敗なら False。

        代替文も拒否されたら恒久。event の本文・例外文は含めない。
        """
        try:
            await self._channel.send(notice_heading("運用", f"表示できませんでした (event {event_id})",
                                                    target="この通知"),
                                     allowed_mentions=discord.AllowedMentions.none())
        except REST_ERRORS as exc:
            if is_message_local_rejection(exc) or classify(exc) == PERMANENT:
                raise BotFailure("discord_rejected") from None
            return False
        return True

    async def _plan(self, event: dict, *, plugin_name: str | None = None, **extra):
        """event の扱いを gate の thread で決める。設定の分岐はここだけ。"""
        settings = self.settings
        kwargs = dict(mention_role_id=settings.mention_role_id,
                      mention_user_ids=settings.mention_user_ids,
                      trade_notices=settings.trade_notices, trade_amounts=settings.trade_amounts,
                      ops_notices=settings.ops_notices, plugin_name=plugin_name,
                      improve_notices=settings.improve_notices, **extra)
        return await self._run(lambda: self.gate.plan_event(event, **kwargs))

    async def _improve_plan(self, event: dict):
        """改善通知の詳細を GET で 1 回取り、検査を通ったものだけで文面を作る。

        取得の失敗 (接続・deadline 超過・404 / 5xx・検査違反) は詳細なしの文面に倒し、投稿は
        止めない。GET は gate の thread と別の thread で待つ。応答の本文はこの関数の局所値で、
        検査済みの写しだけを文面の組立てに渡す。
        """
        mission_id = mission_id_of(event)
        detail = None
        try:
            reply = await self._run_improve(lambda: self.client.improve_run(
                mission_id, deadline=time.monotonic() + IMPROVE_DETAIL_DEADLINE_SECONDS))
        except (ApiError, TimeoutError, OSError):
            reply = None
        if reply is not None and getattr(reply, "status", None) == 200:
            try:
                detail = validate_improve_run(getattr(reply, "data", None), mission_id)
            except Exception:  # noqa: BLE001 — 検査できない応答は詳細なしと同じ
                detail = None
        del reply
        try:
            return await self._plan(event, improve_detail=detail)
        except Exception:
            raise BotFailure("payload_invalid") from None

    def _remember_improve(self, key: tuple[str, str]) -> None:
        self._posted_improve[key] = None
        self._posted_improve.move_to_end(key)
        while len(self._posted_improve) > POSTED_IMPROVE_LIMIT:
            self._posted_improve.popitem(last=False)

    def _initialize_cursor(self, high: int) -> None:
        try:
            self.gate.initialize_event_cursor(high)
        except StateError as exc:
            raise BotFailure(exc.reason) from None

    def _observe_high(self, high: int) -> None:
        self._regression_guard(high)
        try:
            self.gate.observe_high_watermark(high)
        except StateError as exc:
            raise BotFailure(exc.reason) from None

    def _commit_post(self, event_id: int, high: int, request_id: int | None = None) -> None:
        """投稿が成功した後にだけ cursor と high watermark を 1 回の置換で確定する。"""
        self._regression_guard(high)
        try:
            self.gate.commit_event(event_id, high_watermark=high, request_id=request_id)
        except StateError as exc:
            raise BotFailure(exc.reason) from None

    def _commit_skip(self, event_id: int, high: int, request_id: int | None = None) -> None:
        """配信しない既知の event の確定 (投稿の成功を待たない)。"""
        self._regression_guard(high)
        try:
            self.gate.commit_skip(event_id, high_watermark=high, request_id=request_id)
        except StateError as exc:
            raise BotFailure(exc.reason) from None

    def _regression_guard(self, high: int) -> None:
        if high < self.gate.state.high_watermark:
            raise BotFailure("high_watermark_regressed")

    async def _settle(self, approval_id: int, *, detail=None) -> None:
        """正本が pending でなくなった承認の record を終端にし、投稿から View を外す。"""
        record = self.gate.state.record(approval_id)
        if record is None or record.state in _TERMINAL:
            return
        if record.state == "in_flight":
            # 決定が届いた後の status は job の終わりを表さないので、gate の再照合 (job の poll) に任せる
            await self._run(self._reconcile_one, approval_id)
            await self._sync_views()
            return
        if not self._poll_due(approval_id):
            return
        if detail is None:
            detail = await self._run(read, self.client, approval_id)
            self._observe(approval_id, detail)
        status = _detail_status(detail)
        if status is None or status in _open_statuses(approval_id):
            return
        await self._run(self.gate.settle, approval_id)
        await self._sync_views()

    async def sync_pending(self) -> None:
        """pending 承認のうち snapshot に無いものを adopt 又は投稿し、消えたものを決着させる。"""
        reply = await self._run(lambda: self.client.approvals(limit=APPROVALS_LIMIT))
        data = getattr(reply, "data", None)
        rows = data.get("approvals") if getattr(reply, "status", None) == 200 and type(data) is dict else None
        if type(rows) is not list:
            return
        listed = {row["id"]: row.get("payload_sha256") for row in rows
                  if type(row) is dict and type(row.get("id")) is int and row["id"] > 0}
        pending = list(listed)
        for approval_id in pending:
            record = self.gate.state.record(approval_id)
            if record is None:
                await self._post_pending(approval_id)
            elif (type(listed[approval_id]) is str
                    and listed[approval_id] != record.payload_sha256):
                await self._renew(approval_id)
        if len(rows) < APPROVALS_LIMIT:
            for record in self.gate.state.approvals:
                if (record.state not in _TERMINAL and record.approval_id not in pending
                        and not is_request(record.approval_id)):
                    await self._settle(record.approval_id)

    async def sync_requests(self) -> None:
        """依頼のカード: まだ出していないものを投稿し、開いているものを正本と照合する。

        bot は依頼を一覧できないので、相手は event で覚えた番号と、出したカードだけ。
        """
        for request_id in self.gate.state.requests_owed:
            key = -request_id
            if not self._request_check_due(key):
                continue
            if self.gate.state.record(key) is not None or await self._post_pending(key):
                await self._run(self.gate.paid_request, request_id)
                self._request_due.pop(key, None)
        for record in self.gate.state.approvals:
            key = record.approval_id
            if (not is_request(key) or record.state not in {"fresh", "claimed"}
                    or not self._poll_due(key) or not self._request_check_due(key)):
                continue
            detail = await self._run(read, self.client, key)
            self._observe(key, detail)
            status = _detail_status(detail)
            if status is None:
                continue
            if status not in _open_statuses(key):
                await self._settle(key, detail=detail)
            elif (_detail_digest(detail), *blocks(key, detail.data)) != (
                    record.payload_sha256, record.approve_blocked, record.reject_blocked):
                await self._renew(key, detail=detail)

    def _request_check_due(self, key: int) -> bool:
        now = self._now()
        if now < self._request_due.get(key, 0.0):
            return False
        self._request_due[key] = now + REQUEST_CHECK_SECONDS
        return True

    async def _renew(self, approval_id: int, *, detail=None) -> None:
        """出した後に内容が変わった承認のカードを、新しい内容と hash で出し直す。"""
        record = self.gate.state.record(approval_id)
        if record is None or record.state not in {"fresh", "claimed"}:
            return
        if not self._poll_due(approval_id):
            return
        if detail is None:
            detail = await self._run(read, self.client, approval_id)
            self._observe(approval_id, detail)
        if (_detail_status(detail) not in _open_statuses(approval_id)
                or _detail_digest(detail) is None):
            return
        # 回収と付け替えの間に、別の出し直しが始まらないようにする
        async with self._display_lock(approval_id):
            if not await self._adopt_lost_repost(approval_id):
                return
            renewed = await self._run(self._renew_record, approval_id, detail)
        if renewed:
            await self._update_display(self.gate.state.record(approval_id))

    async def _adopt_lost_repost(self, approval_id: int) -> bool:
        """出し直しが届いたか分からないままの投稿があれば、今のカードにする。表示の lock の中で呼ぶ。

        投稿は今の hash で探すので、hash を付け替える前に済ませる。False は、届いたかを確かめられず
        付け替えてはいけないこと。
        """
        record = self.gate.state.record(approval_id)
        if record is None or record.repost_generation is None:
            return True
        generation = record.repost_generation
        searched, message_id = await self._search_history(record, generation, record.message_id)
        if message_id is not None:
            # View の登録は本文の出し直しに任せる
            await self._run(self._commit_repost, approval_id, message_id, generation, False)
        return searched

    async def _search_history(self, record: ApprovalRecord, generation: int,
                              exclude: int | None) -> tuple[bool, int | None]:
        """前の投稿を履歴から 1 回だけ探す。戻り値は (読めたか, 見つけた投稿)。

        読めなければ他のカードを先に進め、間隔を広げて後で読み直す。
        """
        failures = self._search_retry.get(record.approval_id, (0, 0.0))[0]
        if not self._search_due(record.approval_id):
            return False, None
        try:
            found = await asyncio.wait_for(
                self._scan_history(record, generation, exclude),
                self._response_deadline)
        except REST_ERRORS as exc:
            if classify(exc) == PERMANENT:
                raise BotFailure("discord_rejected") from None
            delay = min(REST_RETRY_SECONDS * 2 ** min(failures, EDIT_RETRY_LIMIT),
                        REST_RETRY_MAX_SECONDS)
            self._search_retry[record.approval_id] = (failures + 1, self._now() + delay)
            return False, None
        self._search_retry.pop(record.approval_id, None)
        return True, found

    def _commit_repost(self, approval_id: int, message_id: int, generation: int,
                       content_current: bool) -> ApprovalRecord | None:
        adopted = gate_reconcile.record_reposted(
            self.gate.state, approval_id, message_id, generation=generation,
            content_current=content_current)
        if adopted is None:
            return None
        self.gate.state = adopted
        self._save()
        return self.gate.state.record(approval_id)

    def _renew_record(self, approval_id: int, detail) -> bool:
        digest = _detail_digest(detail)
        record = self.gate.state.record(approval_id)
        if (record is None or _detail_status(detail) not in _open_statuses(approval_id)
                or digest is None):
            return False
        approve_blocked, reject_blocked = blocks(approval_id, detail.data)
        try:
            if digest == record.payload_sha256 and not is_request(approval_id):
                self.gate.block(approval_id, approve_blocked=approve_blocked,
                                reject_blocked=reject_blocked)
                return False
            return self.gate.renew(approval_id, digest, approve_blocked=approve_blocked,
                                   reject_blocked=reject_blocked)
        except StateError as exc:
            raise BotFailure(exc.reason) from None

    def _search_due(self, approval_id: int) -> bool:
        return self._now() >= self._search_retry.get(approval_id, (0, 0.0))[1]

    async def _post_pending(self, approval_id: int) -> bool:
        """待ちのカードを投稿する。True はもう投稿するものが無いこと (投稿した・待ちでない)。"""
        if not (self._poll_due(approval_id) and self._search_due(approval_id)):
            return False
        detail = await self._run(read, self.client, approval_id)
        self._observe(approval_id, detail)
        digest = _detail_digest(detail)
        status = _detail_status(detail)
        if status != "pending" or digest is None:
            return status is not None and status != "pending"
        draft = ApprovalRecord(approval_id=approval_id, message_id=1,
                               guild_id=self.settings.guild_id,
                               channel_id=self.settings.channel_id, payload_sha256=digest,
                               display_generation=0, state="fresh")
        draft = draft.blocking(*blocks(approval_id, detail.data))
        searched, adopted = await self._search_history(draft, draft.display_generation, None)
        if not searched:
            # 同じ投稿が無いと分かるまで出さない。次の周回で読み直す
            return False
        if adopted is None:
            message = await self._send_approval(draft, _post_effect(draft, detail))
            if message is None:
                return False
            message_id = message.id
        else:
            message_id = adopted

        record = await self._run(self._commit_new_record, draft, message_id)
        if record is not None:
            if adopted is None:
                self._register(record)
            else:
                await self._update_display(record)
        return True

    def _commit_new_record(self, draft: ApprovalRecord,
                           message_id: int) -> ApprovalRecord | None:
        """投稿 (又は adopt) が済んだ後に、承認と投稿の対応を 1 回の置換で確定する。"""
        if self.gate.state.record(draft.approval_id) is not None:
            return None
        record = draft.posted_as(message_id)
        self.gate.state = self.gate.state.with_record(record)
        self._save()
        return record

    async def _scan_history(self, draft: ApprovalRecord, generation: int,
                            exclude: int | None) -> int | None:
        """投稿後・保存前に止まった承認の投稿を、固定識別子 (footer) と bot author で探す。

        generation はその投稿を出したときの世代で、過去世代の投稿は採用しない。
        exclude は record が今指している (消えた) 投稿。
        """
        expected = gate_footer(draft.approval_id, draft.payload_sha256, generation)
        async for message in self._channel.history(limit=100):
            meta = self._metadata(message)
            if (meta.message_id != exclude and meta.author_is_bot
                    and meta.guild_id == draft.guild_id
                    and meta.channel_id == draft.channel_id and meta.footer == expected):
                return meta.message_id
        return None


def _footer_text(message: discord.Message) -> str | None:
    embeds = message.embeds
    return (embeds[0].footer.text or None) if embeds and embeds[0].footer else None


def _page(reply) -> tuple[list[dict], int, int]:
    return parse_page(reply, BotFailure)


def open_state_dir(path: os.PathLike) -> int:
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        # symlink (ELOOP)・dir でない (ENOTDIR)・無い (ENOENT) は再試行しても直らない恒久。
        # それ以外の OS の失敗は一時として再試行する
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENOENT):
            raise BotFailure("bot_state_invalid") from None
        raise BotFailure("bot_state_unavailable") from None
