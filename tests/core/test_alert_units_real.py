"""afx.service の雛形の再起動と知らせを、使い捨ての user unit で確かめる (実 systemd --user)。

unit は雛形を render し、名前・ExecStart・時間だけを差し替えて runtime dir に置く
(daemon-reload はしない。新しい名前の unit は最初の参照で読み込まれる)。知らせの unit は
本番の script を走らせ、送り先は file に書くだけの loopback の server にする。触る unit は
`afxtest-<nonce>-*` だけで、finally で止めて消す。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agentic_fx.ops_setup.units import UnitPaths, install_units
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.setup.unit import render_alert_unit, render_unit
from tests.core._disposable_unit import environment_skip_reason
from tests.test_run_marker_and_alert import _Sink
from tests.test_service_app import _seam_app

REPO = Path(__file__).resolve().parents[2]
OPS_TEMPLATE = REPO / "src" / "agentic_fx" / "ops_setup" / "afx-ops@.service.in"


def _run(*argv: str, timeout: float = 60) -> str:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL).stdout.strip()


def _sub(text: str, key: str, value: str | None) -> str:
    """`key=` の行をちょうど 1 つ置き換える (None なら消す)。雛形から行が消えたら落とす。"""
    pattern = re.compile(rf"^{key}=.*\n", re.MULTILINE)
    assert len(pattern.findall(text)) == 1, key
    return pattern.sub("" if value is None else f"{key}={value}\n", text)


class Units:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.nonce = secrets.token_hex(6)
        self.dir = Path(os.environ["XDG_RUNTIME_DIR"]) / "systemd" / "user"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.names: list[str] = []
        self.sink = _Sink(tmp_path / "sink.jsonl")
        self.runs = tmp_path / "runs"

    def name(self, case: str) -> str:
        return f"afxtest-{self.nonce}-{case}.service"

    def write(self, case: str, text: str) -> str:
        name = self.name(case)
        self.names.append(name)
        (self.dir / name).write_text(text, encoding="utf-8")
        return name

    def alert(self) -> str:
        root = self.tmp / "alert-root"
        (root / "config").mkdir(parents=True)
        (root / "config" / "settings.yaml").write_text("discord:\n  enabled: true\n")
        (root / ".env").write_text(f"DISCORD_WEBHOOK_URL={self.sink.url}\n")
        text = render_alert_unit(REPO, Path(sys.executable))
        text = _sub(text, "ExecStart",
                    f"{sys.executable} -I {REPO}/src/agentic_fx/alert.py {root}")
        # 利用者の manager の環境に本物の URL があっても使わせない
        text = text.replace("[Service]\n", "[Service]\nUnsetEnvironment=DISCORD_WEBHOOK_URL\n")
        return self.write("alert", text)

    def script(self, body: str) -> str:
        """起動のたびに回数を `runs` に足し、`$n` に今の回を入れて body を走らせる。"""
        path = self.tmp / f"script-{len(self.names)}.sh"
        path.write_text(f"#!/bin/sh\necho x >> {self.runs}\nn=$(wc -l < {self.runs})\n{body}\n")
        return f"/bin/sh {path}"

    def afx(self, exec_start: str, alert: str, *, direct: bool = True, burst: int = 20,
            restart_sec: str = "200ms", stop_sec: str = "5s") -> str:
        text = render_unit(REPO, Path(sys.executable), ["/usr/bin", "/bin"], "C.UTF-8", False)
        for key, value in (("ExecStart", exec_start), ("WorkingDirectory", str(self.tmp)),
                           ("OnFailure", alert), ("RestartSec", restart_sec),
                           ("StartLimitIntervalSec", "120"), ("StartLimitBurst", str(burst)),
                           ("TimeoutStopSec", stop_sec)):
            text = _sub(text, key, value)
        if not direct:
            text = _sub(text, "RestartMode", None)
        text = text.replace("[Service]\n",
                            f"[Service]\nLimitCORE=0\nEnvironment=HOME={self.tmp}\n")
        return self.write("afx", text)

    def start(self, unit: str) -> None:
        _run("systemctl", "--user", "start", "--no-block", "--", unit)

    def stop(self, unit: str) -> None:
        _run("systemctl", "--user", "stop", "--", unit, timeout=90)

    def show(self, unit: str, prop: str) -> str:
        return _run("systemctl", "--user", "show", "-p", prop, "--value", "--", unit)

    def count_runs(self) -> int:
        return len(self.runs.read_text().splitlines()) if self.runs.exists() else 0

    def wait(self, what, timeout: float = 30) -> None:
        end = time.monotonic() + timeout
        while not what():
            assert time.monotonic() < end, "timed out"
            time.sleep(0.1)

    def settled_alerts(self) -> int:
        """知らせの unit が走り終えるまで待ってから、届いた数を返す。"""
        time.sleep(2.0)
        return len(self.sink.bodies())

    def cleanup(self) -> None:
        for name in self.names:
            for verb in ("stop", "reset-failed"):
                try:
                    _run("systemctl", "--user", verb, "--", name, timeout=90)
                except subprocess.TimeoutExpired:
                    pass
        for name in self.names:
            (self.dir / name).unlink(missing_ok=True)
        self.sink.close()


@pytest.fixture
def units(tmp_path):
    reason = environment_skip_reason()
    if reason is not None:
        pytest.skip(reason)
    u = Units(tmp_path)
    try:
        yield u
    finally:
        u.cleanup()
    assert _run("systemctl", "--user", "list-units", "--all", "--no-legend", "--plain",
                "--", f"afxtest-{u.nonce}-*") == ""


FAIL_TWICE = "[ $n -le 2 ] && exit 1\nexec sleep 60"


@pytest.mark.parametrize("direct", [True, False])
def test_restarts_on_the_way_do_not_notify(units, direct):
    alert = units.alert()
    unit = units.afx(units.script(FAIL_TWICE), alert, direct=direct)
    units.start(unit)
    units.wait(lambda: units.count_runs() == 3 and units.show(unit, "ActiveState") == "active")
    assert units.show(unit, "NRestarts") == "2"
    arrived = units.settled_alerts()
    if direct:
        assert arrived == 0
    else:
        # 対照: この行が無いと途中の失敗でも知らせが走る
        assert arrived >= 1


def test_exit_78_notifies_once_without_restart(units):
    unit = units.afx(units.script("exit 78"), units.alert())
    units.start(unit)
    units.wait(lambda: units.sink.bodies())
    assert units.settled_alerts() == 1
    assert (units.count_runs(), units.show(unit, "ActiveState")) == (1, "failed")


def test_start_limit_notifies_once(units):
    unit = units.afx(units.script("exit 1"), units.alert(), burst=4)
    units.start(unit)
    units.wait(lambda: units.sink.bodies())
    assert units.settled_alerts() == 1
    assert (units.count_runs(), units.show(unit, "ActiveState")) == (4, "failed")


def test_stop_by_hand_does_not_notify(units):
    unit = units.afx(units.script("exec sleep 60"), units.alert())
    units.start(unit)
    units.wait(lambda: units.count_runs() == 1 and units.show(unit, "ActiveState") == "active")
    units.stop(unit)
    assert units.show(unit, "ActiveState") == "inactive"
    assert units.settled_alerts() == 0


def test_stop_by_hand_that_ends_in_failure_does_notify(units):
    """停止が時間切れで非 0 になったときは、手で止めても unit は failed になる。"""
    unit = units.afx(units.script(f"trap 'exit 1' TERM\ntouch {units.tmp}/ready\n"
                                  "sleep 60 & wait"), units.alert())
    units.start(unit)
    units.wait(lambda: (units.tmp / "ready").exists())
    units.stop(unit)
    assert units.show(unit, "ActiveState") == "failed"
    units.wait(lambda: units.sink.bodies())


def test_stalled_scheduler_is_restarted_by_the_unit(units):
    root = units.tmp / "daemon-root"
    root.mkdir()
    _seam_app(root, FakeRunner([])).close()
    child = REPO / "tests" / "_stall_child.py"
    unit = units.afx(f"{sys.executable} {child} {root} main_blocked 3 3", units.alert())
    activity = root / "logs" / "activity.log"

    def resumed() -> bool:
        return activity.exists() and "resumed_after_abnormal_exit" in activity.read_text()
    units.start(unit)
    units.wait(resumed, timeout=90)
    assert int(units.show(unit, "NRestarts")) >= 1
    assert "scheduler thread is stalled" in activity.read_text()
    units.stop(unit)
    assert units.settled_alerts() == 0


def _afx_with_ops(units, *, direct: bool, restart_sec: str) -> tuple[str, str, Path]:
    """`Requisite` / `PartOf` を持つ ops の unit と、`Wants` でそれを呼ぶ afx (ウィザードの
    drop-in と同じ関係)。`trigger` を置くと afx が 1 回だけ非 0 で終わる。"""
    alert = units.alert()
    ops_name = units.name("ops")
    trigger = units.tmp / "fail"
    afx = units.afx(
        units.script(f"[ $n -ge 2 ] && exec sleep 60\n"
                     f"while [ ! -e {trigger} ]; do sleep 0.1; done\nexit 1"),
        alert, direct=direct, restart_sec=restart_sec)
    text = (units.dir / afx).read_text().replace("[Unit]\n", f"[Unit]\nWants={ops_name}\n")
    (units.dir / afx).write_text(text)
    ops_text = OPS_TEMPLATE.read_text().replace("@AFX_UNIT@", afx).replace("%i", "bot")
    ops_text = _sub(ops_text, "Type", "exec")
    ops_text = _sub(ops_text, "ExecStart", "/bin/sleep 60")
    ops_text = _sub(ops_text, "RestartSec", "200ms")
    units.write("ops", ops_text)
    units.start(afx)
    units.wait(lambda: units.show(ops_name, "ActiveState") == "active"
               and units.count_runs() == 1)
    return afx, ops_name, trigger


@pytest.mark.parametrize("direct", [True, False])
def test_ops_unit_across_an_automatic_afx_restart(units, direct):
    """direct では ops の process は起こし直されず動き続け、無ければ一緒に起こし直される。"""
    afx, ops_name, trigger = _afx_with_ops(units, direct=direct, restart_sec="200ms")
    first = units.show(ops_name, "InvocationID")
    trigger.touch()
    units.wait(lambda: units.count_runs() == 2 and units.show(afx, "ActiveState") == "active")
    units.wait(lambda: units.show(ops_name, "ActiveState") == "active")
    time.sleep(2.0)
    assert units.show(ops_name, "ActiveState") == "active"
    assert (units.show(ops_name, "InvocationID") == first) is direct
    units.stop(afx)
    units.wait(lambda: units.show(ops_name, "ActiveState") == "inactive")


def test_ops_unit_that_dies_while_afx_is_restarting_comes_back(units):
    afx, ops_name, trigger = _afx_with_ops(units, direct=True, restart_sec="4s")
    first = units.show(ops_name, "InvocationID")
    trigger.touch()
    units.wait(lambda: units.show(afx, "SubState") != "running")
    _run("systemctl", "--user", "kill", "--signal=KILL", "--", ops_name)
    units.wait(lambda: units.count_runs() == 2 and units.show(afx, "ActiveState") == "active")
    units.wait(lambda: units.show(ops_name, "ActiveState") == "active", timeout=15)
    assert units.show(ops_name, "InvocationID") != first


# afx と ops の代役。afx は UDS を開き、合図で非 0 終了する (socket の file は残る)。
# ops は起動時に daemon を待って駄目なら 3 で終わる。bot・notify は読めなくなったら 3 で
# 終わり、web は動き続ける (終了コードと動きは afx-ops の起動口と各機能の本体と同じ)。
_STANDIN = """
import os, socket, sys, time
def alive(path):
    with socket.socket(socket.AF_UNIX) as s:
        try:
            s.connect(path)
        except OSError:
            return False
        return True
role, path = sys.argv[1], sys.argv[2]
if role == "afx":
    if os.path.exists(path):
        os.unlink(path)
    server = socket.socket(socket.AF_UNIX)
    server.bind(path)
    server.listen(64)
    server.settimeout(0.05)
    while not os.path.exists(sys.argv[3]):
        try:
            server.accept()[0].close()
        except TimeoutError:
            pass
    os.unlink(sys.argv[3])
    sys.exit(int(sys.argv[4]))
end = time.monotonic() + float(sys.argv[4])
while not alive(path):
    if time.monotonic() > end:
        sys.exit(3)
    time.sleep(0.05)
notify = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
notify.connect(os.environ["NOTIFY_SOCKET"])
notify.send(b"READY=1")
notify.close()
while True:
    time.sleep(0.2)
    if sys.argv[3] != "web" and not alive(path):
        sys.exit(3)
"""
# 本番の秒数に掛ける倍率 (開始の上限の回数と、秒数どうしの比は保つ)
_SCALE = 0.1
_FEATURES = ("bot", "notify", "web")


@pytest.fixture
def real_ops(units):
    """本物の template・Wants と bot の drop-in を置く (起動コマンドと秒数だけ差し替える)。"""
    standin = units.tmp / "standin.py"
    standin.write_text(_STANDIN)
    sock, trigger = units.tmp / "api.sock", units.tmp / "crash"
    launcher = units.tmp / "ops.sh"
    launcher.write_text(f'#!/bin/sh\nexec {sys.executable} {standin} ops {sock} "$1" '
                        f"{30 * _SCALE}\n")
    launcher.chmod(0o755)
    afx = units.name("afx")
    paths = UnitPaths(units.dir, afx_unit=afx, ops_prefix=f"afxtest-{units.nonce}-ops",
                      ops_exec=str(launcher))
    ops = {feature: paths.feature_unit(feature) for feature in _FEATURES}

    def place(rc: int) -> str:
        units.afx(f"{sys.executable} {standin} afx {sock} {trigger} {rc}", units.alert(),
                  restart_sec=f"{30 * _SCALE}s")
        install_units(paths, set(_FEATURES))
        units.names.extend(ops.values())
        for path, key, value in (
                (paths.template_path, "RestartSec", 5 * _SCALE),
                (paths.template_path, "StartLimitIntervalSec", 60 * _SCALE),
                (paths.bot_dropin_path, "RestartSec", 30 * _SCALE),
                (paths.bot_dropin_path, "RestartMaxDelaySec", 600 * _SCALE)):
            path.write_text(_sub(path.read_text(), key, f"{value}s"))
        units.start(afx)
        units.wait(lambda: all(units.show(name, "ActiveState") == "active"
                               for name in ops.values()))
        return afx

    try:
        yield place, ops, trigger
    finally:
        for name in [afx, *ops.values()]:
            _run("systemctl", "--user", "stop", "--", name, timeout=90)
        for path in (paths.template_path, paths.dropin_path, paths.bot_dropin_path):
            path.unlink(missing_ok=True)
        for path in (paths.dropin_path.parent, paths.bot_dropin_path.parent):
            if path.is_dir():
                path.rmdir()


def test_real_ops_units_come_back_after_repeated_afx_crashes(units, real_ops):
    """開始の上限 (3 回 / 60 秒) に当たらず、毎回 3 つとも動いている状態へ戻る。"""
    place, ops, trigger = real_ops
    afx = place(1)
    web = units.show(ops["web"], "InvocationID")
    for count in range(1, 4):
        before = {name: units.show(ops[name], "InvocationID") for name in ("bot", "notify")}
        trigger.touch()
        units.wait(lambda: units.show(afx, "NRestarts") == str(count)
                   and all(units.show(name, "ActiveState") == "active" for name in ops.values())
                   and all(units.show(ops[name], "InvocationID") != old
                           for name, old in before.items()), timeout=60)
    assert units.show(ops["web"], "InvocationID") == web


def test_real_ops_units_come_back_when_afx_is_started_by_hand_after_a_permanent_exit(
        units, real_ops):
    place, ops, trigger = real_ops
    afx = place(78)
    trigger.touch()
    units.wait(lambda: units.show(afx, "ActiveState") == "failed")
    # ops の再起動の試行が依存の失敗で終わるまで置く
    time.sleep(2 * 30 * _SCALE)
    assert units.show(ops["bot"], "ActiveState") != "active"
    assert units.show(ops["notify"], "ActiveState") != "active"
    _run("systemctl", "--user", "reset-failed", "--", afx)
    units.start(afx)
    units.wait(lambda: all(units.show(name, "ActiveState") == "active" for name in ops.values()))
