"""対話起動 (端末で ``afx`` を起動した形) の終了: Ctrl-C・Ctrl-D・起動途中・命令の実行中・
停止処理中の 2 回目の割込みのどれでも、後始末 (API 停止・supervisor の停止・app.close・記録) が
全部走り、rc 0 で終わる。

実 run_service・実 signal・実 build_app・実 listener を子 process で動かし、stdin を疑似端末にして
本物の Ctrl-C (SIGINT) と Ctrl-D (EOF) を送る。実物でないのは、外へ出る取得 (価格・ニュース・
経済指標)、runner、embedding と、`slow_ask` の `ask` の中身だけ。"""
from __future__ import annotations

import os
import pty
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ._daemon import activity, base_env, init_root

CHILD = Path(__file__).with_name("_interactive_child.py")
CTRL_C = b"\x03"
CTRL_D = b"\x04"


class _Session:
    def __init__(self, root: Path, mode: str) -> None:
        self.root = root
        self.master, slave = pty.openpty()
        self.output = root / "shell.out"
        self._out = self.output.open("wb")
        self.proc = subprocess.Popen(
            [sys.executable, str(CHILD), str(root), mode], cwd=str(root), env=base_env(),
            stdin=slave, stdout=self._out, stderr=subprocess.STDOUT, start_new_session=True)
        os.close(slave)
        self._closed = False

    def text(self) -> str:
        return self.output.read_text(encoding="utf-8", errors="replace")

    def events(self) -> list[str]:
        path = self.root / "shell-events.txt"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def wait_for(self, predicate, what: str, timeout: float = 90.0) -> None:
        end = time.monotonic() + timeout
        while not predicate():
            if self.proc.poll() is not None:
                raise AssertionError(f"child exited early rc={self.proc.returncode}:\n{self.text()}")
            if time.monotonic() > end:
                raise AssertionError(f"{what} did not happen:\n{self.text()}")
            time.sleep(0.05)

    def wait_prompt(self) -> None:
        self.wait_for(lambda: "afx> " in self.text(), "the prompt")

    def send(self, data: bytes) -> None:
        os.write(self.master, data)

    def finish(self, timeout: float = 90.0) -> int:
        try:
            return self.proc.wait(timeout)
        finally:
            self.close()

    def close(self) -> None:
        """生きていれば kill して回収し、出力 file と pty master を 1 回だけ閉じる。"""
        if self._closed:
            return
        self._closed = True
        try:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(30)
        finally:
            self._out.close()
            os.close(self.master)


@pytest.fixture
def root(tmp_path):
    return init_root(tmp_path / "afx-root")


@pytest.fixture
def start(root):
    """待機や assert の成否によらず、終了時に子を回収する Session の factory。"""
    sessions: list[_Session] = []

    def factory(mode: str) -> _Session:
        session = _Session(root, mode)
        sessions.append(session)
        return session

    yield factory
    for session in sessions:
        session.close()


def _assert_a_full_shutdown(session: _Session, rc: int) -> None:
    text = session.text()
    assert rc == 0, text
    assert "Traceback" not in text, text
    assert text.count("停止しています") == 1, text
    log = activity(session.root)
    assert "\tservice_stopped\tgraceful" in log, log
    events = session.events()
    for step in ("stop_ops_api", "supervisor_shutdown", "app_close_started",
                 "app_close_finished"):
        assert step in events, (step, events)
    assert events.index("stop_ops_api") < events.index("supervisor_shutdown")
    assert events.index("supervisor_shutdown") < events.index("app_close_finished")


def test_ctrl_c_at_the_prompt_stops_the_whole_service_with_rc_0(start):
    session = start("plain")
    session.wait_prompt()
    session.send(CTRL_C)
    _assert_a_full_shutdown(session, session.finish())


def test_ctrl_d_at_the_prompt_stops_the_whole_service_with_rc_0(start):
    session = start("plain")
    session.wait_prompt()
    session.send(CTRL_D)
    _assert_a_full_shutdown(session, session.finish())


def test_ctrl_c_while_a_command_is_running_waits_for_it_then_shuts_down(start):
    session = start("slow_ask")
    session.wait_prompt()
    session.send(b"ask hello\n")
    session.wait_for(lambda: "ask_started" in session.events(), "the ask start")
    session.send(CTRL_C)
    rc = session.finish()
    _assert_a_full_shutdown(session, rc)
    events = session.events()
    assert events.index("ask_returned") < events.index("app_close_started")
    assert "ask-answer-text" in session.text()


def test_ctrl_c_during_a_slow_mission_says_stopping_before_the_mission_ends(start):
    """命令の側の待ちは停止要求で抜け、Mission の終了は停止処理が待ってから app.close へ進む。
    時間の差は event の順序で見る (停止の告知の直後に supervisor_shutdown が記録される)。"""
    session = start("mission_ignores_stop")
    session.wait_prompt()
    session.send(b"ask hello\n")
    session.wait_for(lambda: "mission_ask_started" in session.events(), "the mission start")
    session.send(CTRL_C)
    rc = session.finish()
    assert rc == 0, session.text()
    events = session.events()
    assert "停止しています" in session.text()
    assert events.index("supervisor_shutdown") < events.index("mission_ask_returned")
    assert events.index("mission_ask_returned") < events.index("app_close_started")
    assert "late-answer" not in session.text()


def test_an_interrupt_before_the_threads_start_still_runs_the_whole_shutdown(start):
    session = start("int_in_splash")
    _assert_a_full_shutdown(session, session.finish())


def test_an_interrupt_after_the_threads_started_still_runs_the_whole_shutdown(start):
    session = start("int_after_threads")
    _assert_a_full_shutdown(session, session.finish())


def test_a_second_interrupt_during_the_shutdown_is_ignored_and_the_cleanup_finishes(start):
    session = start("int_in_close")
    session.wait_prompt()
    session.send(CTRL_C)
    _assert_a_full_shutdown(session, session.finish())
