"""Discord adapter と gate の間だけで使う値 object。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

_ACTIONS = frozenset({"approve", "claim", "confirm", "cancel", "reject", "retry"})
_CUSTOM_ID = re.compile(r"afx:v1:(approve|claim|confirm|cancel|reject|retry):(r?)([1-9][0-9]*)\Z")

Action = Literal["approve", "reject", "retry"]


class CustomIdError(ValueError):
    """component ID が gate の所有する形式でない。"""


def is_request(key: int) -> bool:
    """カードの鍵は、承認なら承認の番号、依頼なら依頼の番号の符号を反転した値。
    番号の列が別なので、同じ番号でも取り違えない (負の値は承認の API が受け付けない)。"""
    return key < 0


def encode_custom_id(action: str, approval_id: int) -> str:
    if action not in _ACTIONS or type(approval_id) is not int or approval_id == 0:
        raise CustomIdError("custom_id_invalid")
    number = f"r{-approval_id}" if is_request(approval_id) else str(approval_id)
    return f"afx:v1:{action}:{number}"


def decode_custom_id(value: object) -> tuple[str, int]:
    if type(value) is not str:
        raise CustomIdError("custom_id_invalid")
    matched = _CUSTOM_ID.fullmatch(value)
    if matched is None:
        raise CustomIdError("custom_id_invalid")
    number = int(matched.group(3))
    return matched.group(1), -number if matched.group(2) else number


@dataclass(frozen=True, slots=True)
class Interaction:
    custom_id: str
    guild_id: int | None
    channel_id: int | None
    user_id: int | None
    message_id: int | None
    display_generation: int | None


Tone = Literal["neutral", "positive", "destructive"]


@dataclass(frozen=True, slots=True)
class ViewComponent:
    custom_id: str
    label: str
    tone: Tone = "neutral"


@dataclass(frozen=True, slots=True)
class ViewModel:
    components: tuple[ViewComponent, ...]
    ephemeral: bool = False


@dataclass(frozen=True, slots=True)
class SideEffect:
    """adapter が Discord REST / persistent View へそのまま写す操作。"""

    kind: str
    approval_id: int | None = None
    message_id: int | None = None
    content: str | None = None
    footer: str | None = None
    view: ViewModel | None = None


@dataclass(frozen=True, slots=True)
class DecisionPlan:
    """worker thread で ``GateService.perform`` に渡す決定操作。"""

    approval_id: int
    action: Action
    actor: str
    payload_sha256: str


@dataclass(frozen=True, slots=True)
class EventPlan:
    """投稿が成功した後にだけ cursor を commit する通知投稿。"""

    event_id: int
    content: str
    mentions: tuple[str, ...]
    # false の投稿は設定済みの mention を付けず、allowed_mentions も none にする
    allow_mentions: bool = True


@dataclass(frozen=True, slots=True)
class GateResult:
    text: str
    effects: tuple[SideEffect, ...] = ()
    confirm_view: ViewModel | None = None
    decision: DecisionPlan | None = None
