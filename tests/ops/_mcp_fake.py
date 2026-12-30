"""``afx mcp`` の確認の test で使う、偽の運用 API と pipe 越しの相手。"""
from __future__ import annotations

import io
import json
import os
import queue
import threading

from agentic_fx.ops import client, keys, mcp_server
from agentic_fx.ops.client import ApiClient, Reply
from agentic_fx.ops.contracts import Principal

JOB_ID = "0" * 32


def enroll(root) -> None:
    directory = keys.key_dir(root)
    (root / "data").mkdir(parents=True, exist_ok=True)
    keys.ensure_initialized(directory, root=root)
    keys.enroll(directory, Principal.SUPERVISOR)


class FakeDaemon:
    """``ApiClient.request`` の代わり。詳細は読むたびに ``details`` の先頭から返し、
    最後の 1 件は残す。"""

    def __init__(self, *details: dict) -> None:
        self.details = list(details)
        self.posts: list[tuple[str, dict, bool]] = []
        self.reads = 0
        self.post_reply: object = Reply(202, {"job_id": JOB_ID, "state": "queued"}, None)
        self.job: object = {"id": JOB_ID, "state": "done",
                            "result": {"outcome": "deployed", "status": "approved"}}
        self.on_read = None

    def request(self, method, path, *, body=None, params=None, idempotent=False,
                resend=True):
        if method == "POST":
            self.posts.append((path, body, idempotent))
            answer = self.post_reply
        elif path.startswith("/v1/jobs/"):
            answer = self.job
        else:
            self.reads += 1
            if self.on_read is not None:
                self.on_read(self.reads)
            answer = self.details.pop(0) if len(self.details) > 1 else self.details[0]
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, Reply):
            return answer
        return Reply(200, json.loads(json.dumps(answer)), None)

    def install(self, monkeypatch) -> "FakeDaemon":
        daemon = self

        def request(_api, method, path, **kwargs):
            return daemon.request(method, path, **kwargs)

        monkeypatch.setattr(ApiClient, "request", request)
        monkeypatch.setattr(client, "_POLL_INTERVAL", 0.01)
        return self


class _Out(io.TextIOBase):
    def __init__(self) -> None:
        self.lines: queue.Queue = queue.Queue()

    def write(self, text: str) -> int:
        for line in text.splitlines():
            self.lines.put(line)
        return len(text)


class Harness:
    """実 pipe を標準入力にして ``serve`` を別 thread で動かす。"""

    def __init__(self, root) -> None:
        read_end, self._write_end = os.pipe()
        self._stdin = open(read_end, "rb", buffering=0)
        self.out = _Out()
        self.sent: list[dict] = []  # server から届いた行
        self.error: BaseException | None = None

        def run():
            try:
                mcp_server.serve(root, self._stdin, self.out)
            except BaseException as exc:  # noqa: BLE001 - test の側で確かめる
                self.error = exc

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def raw(self, data: bytes) -> None:
        while data:
            data = data[os.write(self._write_end, data):]

    def send(self, *messages: dict) -> None:
        self.raw(b"".join(json.dumps(m).encode() + b"\n" for m in messages))

    def recv(self, timeout: float = 10.0) -> dict:
        message = json.loads(self.out.lines.get(timeout=timeout))
        self.sent.append(message)
        return message

    def initialize(self, capabilities=None, name="claude-code", version=None) -> None:
        info = {"name": name} if version is None else {"name": name, "version": version}
        params = {"protocolVersion": "2025-06-18", "clientInfo": info,
                  "capabilities": {"elicitation": {}} if capabilities is None else capabilities}
        self.send({"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": params})
        assert self.recv()["id"] == "init"

    def call(self, approval_id=3, rpc_id=7) -> None:
        self.send(confirm_call(approval_id, rpc_id))

    def screens(self) -> list[dict]:
        return [m for m in self.sent if m.get("method") == "elicitation/create"]

    def to_decision(self) -> dict:
        """材料の画面を全部続けて、決定の画面を返す (答えてはいない)。"""
        while True:
            question = self.recv()
            assert question.get("method") == "elicitation/create", question
            if "decision" in question["params"]["requestedSchema"]["properties"]:
                return question
            self.send(reply(question))

    def result(self, rpc_id=7) -> dict:
        while True:
            message = self.recv()
            if message.get("id") == rpc_id and "method" not in message:
                return json.loads(message["result"]["content"][0]["text"])

    def decide(self, value: str, rpc_id=7) -> dict:
        self.send(reply(self.to_decision(), content={"decision": value}))
        return self.result(rpc_id)

    def eof(self) -> None:
        if self._write_end is not None:
            os.close(self._write_end)
            self._write_end = None

    def close(self) -> None:
        self.eof()
        self.thread.join(10)
        assert not self.thread.is_alive()
        self._stdin.close()
        assert self.error is None, self.error


def confirm_call(approval_id=3, rpc_id=7) -> dict:
    return {"jsonrpc": "2.0", "id": rpc_id, "method": "tools/call",
            "params": {"name": "afx_confirm", "arguments": {"id": approval_id}}}


def reply(question: dict, action: str = "accept", content: dict | None = None) -> dict:
    result: dict = {"action": action}
    # 材料の画面は、指定が無ければ「続ける」で答える
    if (content is None and action == "accept"
            and "next" in question["params"]["requestedSchema"]["properties"]):
        content = {"next": "続ける"}
    if content is not None:
        result["content"] = content
    return {"jsonrpc": "2.0", "id": question["id"], "result": result}
