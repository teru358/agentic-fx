"""この機の Claude Code で、欄の無い確認画面が安全に使えるかを実画面で確かめる。

使い方 (Claude Code で信用済みの repo の root で): uv run --with pyte python harness/check_confirm_screen.py

偽の依頼を本物の `afx mcp` の経路で出し、画面のキー操作まで行う。本番の afx にはつながない。
鍵も一時の置き場に作り、終わると消える。Claude の利用枠を少し使う。全部合格なら終了コード 0。合格した版は
src/agentic_fx/ops/mcp_confirm.py の ONE_STEP_CLIENTS に足す。
"""
from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
COLUMNS = 80
KEYS = {"enter": b"\r", "up": b"\x1b[A"}
ACCEPT, DECLINE = "Accept", "Decline"
NUMBER = 13


@dataclass(frozen=True)
class Scenario:
    name: str
    keys: tuple[str, ...] | None  # None は画面の無い実行
    pages: int                    # 出るはずの画面の数
    approves: bool
    letter: str = "検"            # 依頼の文に使う字。英字は語の途中で折り返せない
    lines: int = 45


SCENARIOS = (
    Scenario("Enter だけでは送らない", ("enter",), 1, False),
    Scenario("途中だけ Accept では送らない", ("up", "enter", "enter"), 2, False),
    Scenario("全部 Accept で承認を送る", ("up", "enter", "up", "enter"), 2, True),
    Scenario("長い英字と低い画面でも切れない", ("up", "enter", "enter"), 2, False, "a", 24),
    Scenario("画面の無い実行では送らない", None, 0, False))


# ------------------------------------------------------------ 判定

def squeeze(text: str) -> str:
    return "".join(text.split())


def selected(screen: str) -> str | None:
    """選ばれているボタン。1 つに決まらなければ None。"""
    marks = re.findall(rf"❯\s*({ACCEPT}|{DECLINE})", screen)
    return marks[0] if len(marks) == 1 else None


def shown_whole(screen: str, message: str) -> bool:
    return squeeze(message) in squeeze(screen)


def judge(shots: list[tuple[int, str]], messages: list[str], posts: list[dict],
          sent: object, scenario: Scenario) -> list[str]:
    """合わない点。``shots`` は (画面の番号, 開いた直後の画面)、``sent`` は道具の返した値。"""
    wrong = []
    if [index for index, _ in shots] != list(range(scenario.pages)):
        wrong.append(f"{scenario.pages} 枚出るはずの画面が {len(shots)} 枚")
    for index, screen in shots:
        if not shown_whole(screen, messages[index]):
            wrong.append(f"{index + 1} 枚目の文が切れている")
        if selected(screen) != DECLINE:
            wrong.append(f"{index + 1} 枚目が Decline の選ばれた状態で開かない")
    decisions = [post.get("decision") for post in posts]
    if sent is not scenario.approves:
        wrong.append(f"道具の返した結果が違う: {sent}")
    if decisions != (["approve"] if scenario.approves else []):
        wrong.append(f"送られた決定が違う: {decisions}")
    return wrong


# ------------------------------------------------------------ 偽の依頼

def fullest_detail(letter: str) -> dict:
    """2 枚に分かれ、どちらも幅の上限に最も近い方針の追加。"""
    from agentic_fx.cli_surface import _display_width
    from agentic_fx.ops import mcp_requests
    best = (0, {})
    for size in range(20, 280 if letter.isascii() else 140):
        for reason in range(1, 60, 2):
            detail = _detail(letter * size, "由" * reason)
            screens = mcp_requests.build_question(
                NUMBER, detail, wide=False, one_step=True).screens
            if len(screens) == 2:
                best = max(best, (min(map(_display_width, screens)), detail),
                           key=lambda pair: pair[0])
    return best[1]


def _detail(text: str, reason: str) -> dict:
    return {
        "id": NUMBER, "kind": "policy_add", "state": "waiting", "origin": "supervisor",
        "created_at": "2026-10-01T00:00:00+00:00", "expires_at": "2026-10-02T00:00:00+00:00",
        "decided_at": None, "decided_via": None, "finished_at": None, "outcome": None,
        "reason_text": reason, "digest": "0123456789abcdef" * 4, "target": {},
        "before": {"policies": 1}, "after": {"policies": 2},
        "effects": ["changes_policy_of_every_mission"], "warnings": [], "unreadable": [],
        "written": [{"label": "reason", "text": reason}, {"label": "policy_text", "text": text}],
        "choices": ["approve", "reject"], "display_timezone": "Asia/Tokyo"}


def serve(work: Path, version: str) -> int:
    """偽の依頼を返す `afx mcp`。確かめる版で、欄の無い画面を使わせる。"""
    # 鍵は home の下に作られる。利用者の本物の鍵の隣に残さない
    os.environ["HOME"] = str(work / "home")
    from agentic_fx.ops import keys, mcp_confirm, mcp_requests, mcp_server
    from agentic_fx.ops.client import ApiClient, Reply
    from agentic_fx.ops.contracts import Principal

    detail = json.loads((work / "detail.json").read_text(encoding="utf-8"))
    root = work / "root"
    if not (root / "data").exists():
        (root / "data").mkdir(parents=True)
        directory = keys.key_dir(root)
        keys.ensure_initialized(directory, root=root)
        keys.enroll(directory, Principal.SUPERVISOR)
    mcp_confirm.ONE_STEP_CLIENTS = {"claude-code": frozenset({version})}
    job = {"id": "0" * 32, "state": "done", "result": {"outcome": "applied", "state": "done"}}

    def request(_api, method, path, *, body=None, **_kwargs):
        if method == "POST":
            with (work / "posts.jsonl").open("a", encoding="utf-8") as out:
                out.write(json.dumps(body) + "\n")
            return Reply(202, {"job_id": job["id"], "state": "queued"}, None)
        return Reply(200, dict(job if path.startswith("/v1/jobs/") else detail), None)

    confirm = mcp_requests.confirm

    def recorded(*args, **kwargs):
        result = confirm(*args, **kwargs)
        temporary = work / "result.tmp"
        temporary.write_text(json.dumps(result), encoding="utf-8")
        temporary.replace(work / "result.json")
        return result

    ApiClient.request = request
    mcp_requests.confirm = recorded
    return mcp_server.main(root)


# ------------------------------------------------------------ 画面

class Terminal:
    def __init__(self, command: list[str], cwd: Path, lines: int) -> None:
        import pyte
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.chdir(cwd)
            os.environ.update(TERM="xterm-256color", COLUMNS=str(COLUMNS), LINES=str(lines))
            os.execvp(command[0], command)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", lines, COLUMNS, 0, 0))
        self._screen = pyte.Screen(COLUMNS, lines)
        self._stream = pyte.ByteStream(self._screen)

    def text(self) -> str:
        return "\n".join(self._screen.display)

    def pump(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if select.select([self.fd], [], [], 0.1)[0]:
                try:
                    self._stream.feed(os.read(self.fd, 65536))
                except OSError:
                    return

    def wait(self, words: list[str], seconds: float) -> str | None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.pump(0.3)
            now = squeeze(self.text())
            found = next((word for word in words if squeeze(word) in now), None)
            if found is not None:
                return found
        return None

    def press(self, key: str) -> None:
        os.write(self.fd, KEYS[key])

    def close(self) -> None:
        os.kill(self.pid, signal.SIGTERM)
        for _ in range(20):
            if os.waitpid(self.pid, os.WNOHANG)[0]:
                break
            time.sleep(0.1)
        else:
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
        os.close(self.fd)


def _trim(screen: str) -> str:
    return "\n".join(line.rstrip() for line in screen.splitlines() if line.strip())


def _claude(work: Path) -> list[str]:
    return ["claude", "--model", "haiku", "--strict-mcp-config",
            "--mcp-config", str(work / "mcp.json"), "--setting-sources", "project",
            "--allowedTools=mcp__afxfake__afx_confirm"]


def _drive(terminal: Terminal, keys: tuple[str, ...]) -> list[tuple[int, str]] | str:
    """キーを押し、開いた画面を集める。続けられなければ理由を返す。"""
    # 信用するかを聞かれたら答えない。利用者の設定に残るため
    if terminal.wait(["1/2 依頼", "Trust this folder"], 45) != "1/2 依頼":
        return "1 枚目の画面が出ない。最後の画面:\n" + _trim(terminal.text())
    terminal.pump(1.0)
    shots = [(0, terminal.text())]
    for key in keys:
        accepted = key == "enter" and selected(terminal.text()) == ACCEPT
        terminal.press(key)
        terminal.pump(1.0)
        if key == "up" and selected(terminal.text()) != ACCEPT:
            return "上キーで Accept を選べない"
        if accepted and len(shots) == 1:
            if terminal.wait(["2/2"], 15) is None:
                return "Accept しても 2 枚目が出ない"
            terminal.pump(1.0)
            shots.append((1, terminal.text()))
    return shots


def _wait_file(path: Path, seconds: float, pump=time.sleep) -> bool:
    end = time.monotonic() + seconds
    while not path.exists() and time.monotonic() < end:
        pump(0.2)
    return path.exists()


def run(work: Path, version: str, scenario: Scenario) -> list[str]:
    from agentic_fx.ops import mcp_requests
    detail = fullest_detail(scenario.letter)
    messages = list(mcp_requests.build_question(
        NUMBER, detail, wide=False, one_step=True).screens)
    project = work / "project"
    project.mkdir(parents=True)
    (work / "detail.json").write_text(json.dumps(detail), encoding="utf-8")
    (work / "mcp.json").write_text(json.dumps({"mcpServers": {"afxfake": {
        "command": sys.executable,
        "args": [str(Path(__file__).resolve()), "--serve", str(work), version]}}}),
        encoding="utf-8")
    prompt = f"mcp__afxfake__afx_confirm を id=r{NUMBER} で 1 回だけ呼んで"
    result = work / "result.json"
    shots: list[tuple[int, str]] | str = []
    if scenario.keys is None:
        done = subprocess.run([*_claude(work), "-p", prompt], cwd=project, timeout=90,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True)
        if done.returncode:
            return [f"claude -p が {done.returncode} で終わった"]
        answered = _wait_file(result, 1)
    else:
        terminal = Terminal([*_claude(work), "--", prompt], project, scenario.lines)
        try:
            shots = _drive(terminal, scenario.keys)
            if isinstance(shots, str):
                return [shots]
            answered = _wait_file(result, 15, terminal.pump)
        finally:
            terminal.close()
    if not answered:
        return ["afx_confirm が結果を返していない"]
    log = work / "posts.jsonl"
    posts = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return judge(shots, messages, posts, json.loads(result.read_text())["sent"], scenario)


def main() -> int:
    if shutil.which("claude") is None:
        print("claude が見つかりません")
        return 2
    version = subprocess.run(["claude", "--version"], capture_output=True, text=True,
                             check=True).stdout.split()[0]
    print(f"Claude Code {version}")
    failed = False
    # 利用者がすでに信用した repo の下で動かす (外だと、信用するかを聞く画面で止まる)
    base = REPO / "tmp"
    base.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="afx-confirm-", dir=base) as temp, \
            ThreadPoolExecutor(len(SCENARIOS)) as pool:
        jobs = [(scenario.name, pool.submit(run, Path(temp) / str(i), version, scenario))
                for i, scenario in enumerate(SCENARIOS)]
        for name, job in jobs:
            try:
                wrong = job.result()
            except Exception as exc:  # noqa: BLE001 - 確かめられなければ不合格にする
                wrong = [f"確かめられない: {type(exc).__name__}: {exc}"]
            failed = failed or bool(wrong)
            print(f"{'不合格' if wrong else '合格'}  {name}" + "".join(f"\n    {w}" for w in wrong))
    print("この版は使えません" if failed else
          f"全部合格。mcp_confirm.py の ONE_STEP_CLIENTS に {version} を足せます")
    return int(failed)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--serve"]:
        sys.exit(serve(Path(sys.argv[2]), sys.argv[3]))
    sys.exit(main())
