"""状態ファイルを読めないときの表示文 (ctl・shell・splash・起動時が同じ文を使う)。

kill switch 欄は「不明」にし、止めている範囲と次の操作を添える。`missing` / `unreadable`
以外の値は理由を付けずに「不明」だけにして、生の値を端末へ出さない。読むだけで何も書かない。
"""
from __future__ import annotations

from agentic_fx.core.app_state_health import MISSING, UNREADABLE, classify_state_failure

#: 復旧手順の置き場 (文面に使う)。
RECOVERY_REFERENCE = "docs/operations/bot-and-killswitch.md の『状態ファイルの復旧』"

_REASONS = {MISSING: "状態ファイルがありません", UNREADABLE: "状態ファイルが読めません"}
_STOPPED = "新規発注・指値約定・判断の起動を止めています。建玉の保護は続いています"
_NEXT = (f"次の操作: {RECOVERY_REFERENCE}の手順で戻すと、次の周期で自動で再開します。"
         "daemon は止めないでください (止めると建玉の保護も止まります)")
_UNCHANGED_TAIL = " (何も変えていません)"
_NOT_SENT_TAIL = " (変更の要求は送っていません)"


def has_state_error(kill: object) -> bool:
    """kill switch 欄が「状態ファイルを読めない」部分応答か。値の中身は問わない。"""
    return isinstance(kill, dict) and kill.get("state_error") is not None


def reason_of(value: object) -> str | None:
    """既知の値の理由文。未知の値・型違いは None (理由を付けない)。"""
    return _REASONS.get(value) if isinstance(value, str) else None


def failure_kind(exc: Exception) -> str | None:
    """読取の例外を `missing` / `unreadable` に分ける。lock の期限・中止は None で、
    呼び出し側は今までどおりの扱いに戻す。"""
    kind = classify_state_failure(exc, "")
    return kind if kind in _REASONS else None


def headline(value: object) -> str:
    """`kill switch:` の行の値。"""
    reason = reason_of(value)
    return "不明" if reason is None else f"不明 ({reason})"


def detail_lines(value: object) -> list[str]:
    """見出しの後に足す行。理由が既知のときだけ、止めている範囲と次の操作を言う。"""
    return [_STOPPED, _NEXT] if reason_of(value) is not None else []


def lines(value: object) -> list[str]:
    return ["kill switch: " + headline(value), *detail_lines(value)]


def unchanged(value: object) -> str:
    """shell の `killswitch reset` が何も変えずに返す文。"""
    return "\n".join(lines(value)) + _UNCHANGED_TAIL


def not_sent(value: object) -> str:
    """ctl が何も送らずに返す文。"""
    return "\n".join(lines(value)) + _NOT_SENT_TAIL


def _root_cause_name(exc: BaseException) -> str:
    """大元の例外の型名。権限の不足と中身の壊れを見分けるため。本文は出さない。"""
    while exc.__cause__ is not None:
        exc = exc.__cause__
    return type(exc).__name__


def startup_message(kind: str, exc: BaseException | None = None) -> str:
    """起動できないときの案内。壊れているときは `afx init` を勧めない (途中で失敗して
    導入中の印が残るため)。"""
    if kind == MISSING:
        return (f"状態ファイルがありません。{RECOVERY_REFERENCE}を参照してください。"
                "初めての導入なら `uv run afx init` を実行してください。")
    cause = "" if exc is None else f" ({_root_cause_name(exc)})"
    return (f"状態ファイルが読めません{cause}。{RECOVERY_REFERENCE}を参照してください。")


#: offline status の warning (導入済みなのに状態ファイルが無い)。
OFFLINE_MISSING_WARNING = (
    f"kill switch の状態ファイルがありません。{RECOVERY_REFERENCE}を参照してください")
