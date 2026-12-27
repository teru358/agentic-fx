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
# 手で止めて後始末が時間内に終わらなかったときにも走るので、その場合も読める文にする
MESSAGE = ("[agentic-fx] afx が失敗として停止しました (手で止めた・再起動した場合は、後始末が"
           f"時間内に終わっていません)。自分で起動していなければ止まったままです。{ALERT_ASK_TEXT}")

_TIMEOUT_SEC = 10.0
_ATTEMPTS = 3
_RETRY_WAIT_SEC = 5.0
#: agentic_fx.setup.last_good が書く控え
_RECORD = Path("data") / "last-good-settings.json"
# YAML が壊れているときに `discord:` の節の `enabled: true` だけを拾う
_ENABLED_LINE = re.compile(
    r"^discord:[ \t]*(?:#.*)?\n(?:(?:[ \t]+.*|[ \t]*(?:#.*)?)\n)*?[ \t]+enabled:[ \t]*true\b",
    re.MULTILINE)


def _say(word: str) -> None:
    print(f"afx-alert: {word}", file=sys.stderr, flush=True)


def discord_enabled(root: Path) -> bool | None:
    """`discord.enabled`。設定 file から読めなければ最後に動いた設定の控えを見る。無ければ None。"""
    try:
        text = (root / "config" / "settings.yaml").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        found = None
    else:
        found = _enabled_in(text)
    if found is not None:
        return found
    try:
        text = json.loads((root / _RECORD).read_text(encoding="utf-8"))["text"]
        return _enabled_in(text)
    except Exception:  # noqa: BLE001 — 控えが無い・読めない
        return None


def _enabled_in(text: str) -> bool | None:
    try:
        import yaml
        # 節や欄が無ければ、本体の設定と同じ既定の無効
        section = yaml.safe_load(text).get("discord") or {}
        return section.get("enabled", False) is True
    except Exception:  # noqa: BLE001 — 壊れた設定でも、有効と書いてあれば送る
        return True if _ENABLED_LINE.search(text + "\n") else None


def webhook_url(root: Path) -> str | None:
    """daemon と同じ規則: `<root>/.env` を上書きせずに読み、環境の DISCORD_WEBHOOK_URL。

    展開と無効化の条件を揃えるため同じ `load_dotenv` で読み、足した分は戻す。
    """
    before = set(os.environ)
    try:
        try:
            from dotenv import load_dotenv
            load_dotenv(dotenv_path=root / ".env", override=False)
        except Exception:  # noqa: BLE001 — 読めなければ環境変数だけで決める
            pass
        return os.environ.get("DISCORD_WEBHOOK_URL") or None
    finally:
        for key in set(os.environ) - before:
            del os.environ[key]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """redirect は追わない。追うと POST が GET になり、本文が届かないまま成功に見える。"""

    def redirect_request(self, *_args, **_kwargs):
        return None


def send(url: str, *, sleep=time.sleep) -> bool:
    opener = urllib.request.build_opener(_NoRedirect)
    for attempt in range(_ATTEMPTS):
        if attempt:
            sleep(_RETRY_WAIT_SEC)
        try:
            request = urllib.request.Request(
                url, data=json.dumps({"content": MESSAGE}).encode(),
                headers={"Content-Type": "application/json"})
            with opener.open(request, timeout=_TIMEOUT_SEC):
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
