"""web runtime の配線: 実 aiohttp・実 loopback 接続で、配る画面に form が無く、変更の要求は
daemon へ届かず 405 になり、使う client は読取り専用の ``WebClient`` であることを確かめる。

隔離は掛けない (fake client)。
"""
from __future__ import annotations

import base64
import socket
import threading
from asyncio import selector_events
from pathlib import Path

import pytest

from afx_ops.api_client import WebClient
from afx_ops.config import OpsConfig
from afx_ops.isolation import startup
from afx_ops.isolation.accept_loop import prebind_listener
from afx_ops.web import runtime

from tests.web.test_approval_change import Client

PASSWORD = b"runtime-write-pass-42"
BASIC = "Basic " + base64.b64encode(b"afx:" + PASSWORD).decode("ascii")


@pytest.fixture(autouse=True)
def _send_only(monkeypatch):
    monkeypatch.setattr(selector_events, "_HAS_SENDMSG", True)
    runtime.use_send_only_transport()


class _Response:
    def __init__(self, raw: bytes) -> None:
        head, _, self.body = raw.partition(b"\r\n\r\n")
        self.status = int(head.split(b" ", 2)[1])


class Served:
    """`runtime.run` を fake の Isolated で回す。`connections` 本の接続が閉じたら戻る。

    `client` を渡すと run にそのまま渡す (試験の差し替え)。None なら run は client_for で作る。
    """

    def __init__(self, *, connections: int, bind: str = "127.0.0.1",
                 client: object | None = "fake") -> None:
        self.listener = prebind_listener(0)
        self.port = self.listener.getsockname()[1]
        self.bind = bind
        self.client = Client() if client == "fake" else client
        config = OpsConfig(Path("/srv/afx"), Path("/srv/keys"), None, port=self.port,
                           bind=bind, auth="basic")
        self.isolated = startup.Isolated(
            feature="web", pid=1, proc_dir="/proc/1", secrets={startup.WEB_PASSWORD: PASSWORD},
            listener=self.listener, kept_fds=frozenset({0, 1, 2}), config=config,
            endpoint=startup.endpoint_for(Path("/srv/afx")), api_token=b"x" * 64,
            state_dir=Path("/srv/state"))
        serving = threading.Event()
        self.outcome: list[object] = []

        def main() -> None:
            try:
                kwargs = {} if self.client is None else {"client": self.client}
                self.outcome.append(runtime.run(self.isolated, on_serving=serving.set,
                                                stop_after=connections, **kwargs))
            except BaseException as exc:  # noqa: BLE001 - 試験の報告用
                self.outcome.append(exc)
            finally:
                self.listener.close()

        self.thread = threading.Thread(target=main, daemon=True)
        self.thread.start()
        assert serving.wait(10)

    def ask(self, method: str, path: str):
        host = f"{self.bind}:{self.port}"
        lines = [f"{method} {path} HTTP/1.1", f"Host: {host}", f"Authorization: {BASIC}",
                 f"Origin: http://{host}", "Connection: close"]
        if method == "POST":
            lines.append("Content-Length: 0")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(raw)
            data = b""
            while chunk := sock.recv(65536):
                data += chunk
        return _Response(data)

    def finish(self) -> None:
        self.thread.join(15)
        assert self.outcome == [0], self.outcome


@pytest.mark.parametrize("bind", ["127.0.0.1", "192.0.2.10"])
def test_the_served_web_has_no_form_and_refuses_every_post(bind):
    posts = ["/approvals/7/approve", "/approvals/7/reject", "/improve/runs", "/confirm"]
    served = Served(connections=1 + len(posts), bind=bind)
    detail = served.ask("GET", "/approvals/7")
    statuses = [served.ask("POST", path).status for path in posts]
    served.finish()
    assert detail.status == 200 and b"<form" not in detail.body
    assert statuses == [405] * len(posts)
    assert served.client.calls == [("approval", 7), ("change", 7)]


def test_the_production_client_is_the_read_only_one(monkeypatch):
    asked = []

    def fake_client_for(isolated, client_cls):
        asked.append(client_cls)
        return Client()

    monkeypatch.setattr(runtime, "client_for", fake_client_for)
    served = Served(connections=1, client=None)
    served.ask("GET", "/approvals/7")
    served.finish()
    assert asked == [WebClient]
