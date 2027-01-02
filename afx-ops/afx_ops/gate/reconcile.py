"""snapshot と Discord message metadata から adapter の REST 操作を決める。"""
from __future__ import annotations

from dataclasses import dataclass, replace

from .render import footer, footer_identity, footer_number, notice_heading, primary_view
from .request_card import render_card
from .state import ApprovalRecord, BotState
from .types import SideEffect, is_request

NO_LONGER_ACTIVE = "Approval is no longer active."


def no_longer_active(key: int) -> str:
    """操作できなくした投稿の本文。決定の結果は分からないので書かない。"""
    category, number = ("依頼", f"#r{-key}") if is_request(key) else ("承認", f"#{key}")
    return f"{notice_heading(category, 'この投稿は操作できません', number=number)}\n{NO_LONGER_ACTIVE}"

@dataclass(frozen=True, slots=True)
class MessageMetadata:
    message_id: int
    author_is_bot: bool
    guild_id: int
    channel_id: int
    footer: str | None


@dataclass(frozen=True, slots=True)
class ReconcilePlan:
    state: BotState
    effects: tuple[SideEffect, ...]


def mark_repost_intent(state: BotState, approval_id: int) -> BotState:
    """投稿を出し直す意図 (次の世代) を、送信の前に確定する。既にある世代は変えない。
    出し直しが済まなければ続けられるように、表示の更新も求める。"""
    record = state.record(approval_id)
    if record is None:
        raise ValueError("repost metadata")
    generation = record.repost_generation
    return state.replace_record(replace(
        record, edit_pending=True,
        repost_generation=record.display_generation + 1 if generation is None else generation))


def record_reposted(state: BotState, approval_id: int, message_id: int, *,
                    generation: int, content_current: bool = True) -> BotState | None:
    """Discord の投稿が確かめられた後、対応と新しい View 世代を commit する。

    generation は送信時に footer へ書いた世代で、record の出し直しの意図と一致するときだけ採用する
    (一致しなければ None、commit しない)。送信の間に終端へ遷移していたら世代は進めず、新しい投稿の
    View を外す edit を残す。
    """
    record = state.record(approval_id)
    if record is None or type(message_id) is not int or message_id <= 0:
        raise ValueError("repost metadata")
    if record.repost_generation is None or record.repost_generation != generation:
        return None
    if record.state == "done":
        return state.replace_record(replace(record, message_id=message_id, edit_pending=True,
                                            repost_generation=None))
    # 本文を新しい内容にできなかった投稿は、後の表示更新で本文を書き直す
    return state.replace_record(replace(record, message_id=message_id,
                                        display_generation=generation,
                                        edit_pending=not content_current,
                                        content_pending=not content_current,
                                        repost_generation=None))


def _matches(record: ApprovalRecord, message: MessageMetadata) -> bool:
    # 本文の出し直しが済んでいない投稿の footer は古い hash なので、承認の番号だけで照合する
    identity = (footer_number(record.approval_id) if record.content_pending
                else footer_identity(record.approval_id, record.payload_sha256))
    return (message.author_is_bot and message.guild_id == record.guild_id
            and message.channel_id == record.channel_id
            and type(message.footer) is str
            and message.footer.startswith(identity))


def invalidate_restart(state: BotState) -> BotState:
    """再起動前の確認を一 replace で失効させる次 state。

    claim と、job ID の無い in_flight は世代を進めて fresh に戻す (daemon ではまだ pending)。
    job ID のある in_flight は決定が daemon に届いているので残し、job の poll を続ける。
    """
    records = []
    for record in state.approvals:
        if record.state == "claimed" or (record.state == "in_flight" and record.job_id is None):
            records.append(replace(record.fresh(), display_generation=record.display_generation + 1,
                                   edit_pending=True))
        else:
            records.append(record)
    return replace(state, approvals=tuple(records))


def plan_reconcile(state: BotState, messages: tuple[MessageMetadata, ...]) -> ReconcilePlan:
    """adopt は footer と bot author と投稿先が全て一致するときだけ行う。"""
    effects: list[SideEffect] = []
    next_state = state
    for record in state.approvals:
        if record.state == "done":
            if not record.edit_pending:
                continue
            effects.append(SideEffect("edit", approval_id=record.approval_id,
                                      message_id=record.message_id,
                                      content=no_longer_active(record.approval_id)))
            continue
        message = next((item for item in messages if _matches(record, item)), None)
        if message is None:
            effects.append(SideEffect("repost", approval_id=record.approval_id,
                                      content=render_card(record, None),
                                      footer=footer(record.approval_id, record.payload_sha256,
                                                    record.display_generation + 1),
                                      view=primary_view(record)))
            continue
        if message.message_id != record.message_id:
            record = replace(record, message_id=message.message_id,
                             display_generation=record.display_generation + 1)
            next_state = next_state.replace_record(record)
        effects.append(SideEffect("adopt", approval_id=record.approval_id,
                                  message_id=record.message_id,
                                  view=primary_view(record)))
    return ReconcilePlan(next_state, tuple(effects))
