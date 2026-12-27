"""改善の指示に選んだ backend とモデルの、受付と回の前の両方で使う規則。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from agentic_fx.core import market_hours
from agentic_fx.core.mission_ceiling import improve_ceiling_sec
from agentic_fx.egress import policy

if TYPE_CHECKING:
    from agentic_fx.config import Settings

#: 選べる backend。改善のローカル LLM は opencode から使うので `local` は無い
BACKENDS = ("codex", "claude", "opencode")
#: 回の前の確認全体の期限
CHECK_LIMIT_SEC = 600.0
#: 期限で切ってから、確認の worker の回収が終わるまでの見込み
CHECK_CLEANUP_SEC = 120.0

# 回を始めずに job を止める理由。`market_open` 以外は、確認の不合格として数える
STOP_BACKEND_UNAVAILABLE = "backend_unavailable"
STOP_MODEL_CHECK_FAILED = "model_check_failed"
#: 選んだ backend の利用枠が切れている
STOP_QUOTA_EXHAUSTED = "quota_exhausted"
STOP_SANDBOX_UNAVAILABLE = "sandbox_unavailable"
STOP_MARKET_OPEN = "market_open"


def opencode_endpoint_matches(settings: "Settings") -> bool:
    """設定の llama-swap が、隔離した opencode のつなぐ先と同じか。"""
    host, port = policy.OPENCODE_DIRECT_TARGET
    try:
        url = urlsplit(settings.llama_swap.base_url)
        return (url.scheme == "http" and url.hostname in (host, "localhost")
                and (url.port or 80) == port
                and url.path.rstrip("/") == urlsplit(policy.LLAMA_SWAP_URL).path)
    except ValueError:
        return False


def market_allows(settings: "Settings", backend: str, now: datetime, *, checked: bool) -> bool:
    """今から始めて、取引判断とモデルの載せ替えを取り合わずに終えられるか。

    `checked` は、回の前の確認が済んでいるか。まだなら、その分の時間も空いている必要がある。"""
    if backend != "opencode" or settings.runner.trade.backend != "local":
        return True
    need = improve_ceiling_sec(settings) + (0 if checked else CHECK_LIMIT_SEC + CHECK_CLEANUP_SEC)
    return not market_hours.open_time_between(now, now + timedelta(seconds=need))
