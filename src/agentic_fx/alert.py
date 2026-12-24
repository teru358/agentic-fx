"""afx.service が再起動されずに止まったときの知らせ (afx-alert.service の本体)。

`python -I alert.py <repo root>` で file のまま走らせる。daemon が起動できない状態でも
送れるように、agentic_fx を import せず、設定の schema 検証もしない。journal には固定語
だけを出す (URL を含みうる例外文は出さない)。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

#: 知らせの本文の共通部分
ALERT_ASK_TEXT = "ハーネスで「afx の状態を見て」と頼んでください"
MESSAGE = f"[agentic-fx] afx が停止し、自動では再起動しません。{ALERT_ASK_TEXT}"

_TIMEOUT_SEC = 10.0
_ATTEMPTS = 3
_RETRY_WAIT_SEC = 5.0
# YAML が壊れているときに `discord:` の節の `enabled: true` だけを拾う
_ENABLED_LINE = re.compile(
    r"^discord:[ \t]*(?:#.*)?\n(?:(?:[ \t]+.*|[ \t]*(?:#.*)?)\n)*?[ \t]+enabled:[ \t]*true\b",
    re.MULTILINE)


def _say(word: str) -> None:
    print(f"afx-alert: {word}", file=sys.stderr, flush=True)


def discord_enabled(root: Path) -> bool | None:
    """`discord.enabled`。設定を読めなければ None。"""
    try:
        text = (root / "config" / "settings.yaml").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    try:
        import yaml
        section = yaml.safe_load(text)["discord"]
        return section["enabled"] is True
    except Exception:  # noqa: BLE001 — 壊れた設定でも、有効と書いてあれば送る
        return True if _ENABLED_LINE.search(text + "\n") else None


def webhook_url(root: Path) -> str | None:
    """daemon と同じ順: 環境変数、無ければ `<root>/.env` の DISCORD_WEBHOOK_URL。"""
    if "DISCORD_WEBHOOK_URL" in os.environ:
        return os.environ["DISCORD_WEBHOOK_URL"] or None
    try:
        from dotenv import dotenv_values
        return dotenv_values(root / ".env").get("DISCORD_WEBHOOK_URL") or None
    except Exception:  # noqa: BLE001
        return None


def send(url: str, *, sleep=time.sleep) -> bool:
    for attempt in range(_ATTEMPTS):
        if attempt:
            sleep(_RETRY_WAIT_SEC)
        try:
            request = urllib.request.Request(
                url, data=json.dumps({"content": MESSAGE}).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=_TIMEOUT_SEC):
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parents[2]
    enabled = discord_enabled(root)
    if enabled is None:
        _say("config_unreadable")
        return 1
    if not enabled:
        _say("webhook_disabled")
        return 0
    url = webhook_url(root)
    if url is None:
        _say("webhook_not_set")
        return 0
    if not send(url):
        _say("send_failed")
        return 1
    _say("sent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
