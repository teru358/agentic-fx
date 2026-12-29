"""本物の改善 worker の隔離を掛けた process から `run_plugin_tests` を呼ぶ。

隔離は不可逆なので、worker は毎回使い捨ての子にする。claude / codex の隔離は、
CLI の代わりに `/bin/true` の写しを置いて組む (CLI は起動しない)。
"""
from __future__ import annotations

import json
import os
import resource
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from agentic_fx.core import worker_limits
from agentic_fx.core.landlock import is_available
from agentic_fx.tools.registry import UNKNOWN_FAULT_NOTE

pytestmark = pytest.mark.skipif(not is_available(), reason="Landlock not available")

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BACKENDS = ["local", "claude", "codex"]
_MISSION = "m-001"

# 隔離の前に設定を読み、`tempfile` の既定も覚えさせる (本番の worker と同じく、
# 掛けた後は `/tmp` の直下に書けない)
_WORKER = """
import json, sys, tempfile
from pathlib import Path
from agentic_fx import mission_worker as mw
from agentic_fx.config import load_settings

p = json.loads(sys.argv[1])
if p["skip_preflight"]:   # 事前の検査を通り抜けた候補でも、隔離が効くことを確かめる
    from agentic_fx.tools import improve_staging_tools
    improve_staging_tools.check_source_preflight = lambda *a, **k: None
tempfile.gettempdir()
settings = load_settings(Path(p["settings"]))
settings = settings.model_copy(update={"plugin": settings.plugin.model_copy(update=p["plugin"])})
mw._bootstrap_improve_profile(
    backend=p["backend"], mission_id=p["mission"], staging_dir=p["staging"],
    source_snapshot_dir=p["source"], claude_bin=p["claude"], codex_bin=p["codex"],
    codex_host_required=False)
mw._set_resource_limits(as_mb=8192, nofile=200, fsize_mb=4)

from agentic_fx.plugin import gate_pytest
real = gate_pytest.tempfile.TemporaryDirectory
samples = []
def spy(*a, **k):
    out = real(*a, **k)
    samples.append(str(Path(out.name).parent))
    return out
gate_pytest.tempfile.TemporaryDirectory = spy
if p["skip_sample"]:
    gate_pytest._sample_passed = True
if p["slow_sample"]:
    gate_pytest._SAMPLE_TEST = "import time\\n\\ndef test_x():\\n    time.sleep(90)\\n"

registry, counters = mw._build_improve_registry(
    settings=settings, workdir=Path.cwd(), staging_dir=Path(p["staging"]),
    source_snapshot_dir=Path(p["source"]), rpc_client=lambda *a: {})
print("READY", flush=True)
out = {name: json.loads(registry.execute("run_plugin_tests", {"name": name},
                                         registry.names()))
       for name in p["names"]}
print(json.dumps({"results": out, "samples": samples, "cwd": str(Path.cwd())}))
"""


class _Layout:
    def __init__(self, root: Path, backend: str) -> None:
        self.backend = backend
        self.workdir = root / "work"
        self.staging = root / "repo" / "plugins" / "_staging" / _MISSION
        self.source = self.workdir / "source"
        self.source.mkdir(parents=True)
        self.staging.mkdir(parents=True, mode=0o700)
        self.bins = {"claude": None, "codex": None}
        if backend != "local":
            fake = root / "fakebin" / backend
            fake.parent.mkdir()
            shutil.copy(os.path.realpath("/bin/true"), fake)
            self.bins[backend] = str(fake)

    def candidate(self, name: str, test_py: str) -> None:
        d = self.staging / name
        d.mkdir()
        (d / "plugin.py").write_text("V = 1\n")
        (d / "config.yaml").write_text("kind: indicator\n")
        (d / "test_plugin.py").write_text(textwrap.dedent(test_py))

    def start(self, names, *, skip_sample=False, slow_sample=False,
              skip_preflight=False, **plugin) -> subprocess.Popen:
        params = {
            "backend": self.backend, "mission": _MISSION, "staging": str(self.staging),
            "source": str(self.source), "names": names, "skip_sample": skip_sample,
            "slow_sample": slow_sample, "skip_preflight": skip_preflight,
            "settings": str(_REPO_ROOT / "config" / "settings.yaml.example"),
            "plugin": plugin, **self.bins}
        env = {"PATH": "/usr/bin:/bin",
               "AGENTIC_FX_MISSION_TRANSCRIPTS_DIR": str(self.workdir / "transcripts")}
        return subprocess.Popen(
            [sys.executable, "-c", _WORKER, json.dumps(params)],
            cwd=str(self.workdir), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def run(self, names, **kw) -> dict:
        proc = self.start(names, **kw)
        try:
            out, err = proc.communicate(timeout=120)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        assert proc.returncode == 0, err[-4000:]
        return json.loads(out.splitlines()[-1])


@pytest.fixture(params=_BACKENDS)
def layout(request, tmp_path):
    return _Layout(tmp_path, request.param)


def test_the_self_test_is_isolated_like_the_gate(layout):
    outside = [str(layout.staging / "neighbor.txt"), str(layout.workdir / "work.txt")]
    layout.candidate("denied", f"""
        import os, socket
        import pytest

        def test_socket():
            with pytest.raises(PermissionError):
                socket.socket()

        def test_signal_to_the_worker():
            with pytest.raises(PermissionError):
                os.kill(os.getppid(), 0)

        def test_writes_outside_the_candidate():
            for path in {outside!r}:
                with pytest.raises(PermissionError):
                    open(path, "w")

        def test_fork():
            with pytest.raises(PermissionError):
                if os.fork() == 0:
                    os._exit(0)
        """)
    layout.candidate("failing", "def test_x():\n    assert 1 == 2\n")

    out = layout.run(["denied", "failing"], skip_preflight=True)

    denied, failing = out["results"]["denied"], out["results"]["failing"]
    assert denied["passed"] is True and "4 passed" in denied["stdout_tail"], denied
    assert failing["passed"] is False and failing["fault"] == "candidate", failing
    assert not any(os.path.exists(p) for p in outside)
    assert out["samples"] == [out["cwd"]]


def test_a_timeout_is_reported_like_before(layout):
    layout.candidate("slow", "def test_x():\n    while True:\n        pass\n")

    out = layout.run(["slow"], pytest_timeout_sec=10.0)

    assert out["results"]["slow"] == {
        "passed": False, "stdout_tail": "pytest timeout (10s)",
        "fault_note": UNKNOWN_FAULT_NOTE,
        "remaining_budget": {"self_tests": 11}}


def test_the_thread_limit_is_applied(layout):
    """`/proc/loadavg` を読めない backend でも、機全体の thread 数の上限が掛かる。"""
    with open(worker_limits.LOADAVG_PATH, encoding="ascii") as f:
        threads = int(f.read().split()[3].split("/")[1])
    bound = threads + worker_limits.NPROC_HEADROOM + 4096
    inherited = resource.getrlimit(resource.RLIMIT_NPROC)[0]
    if inherited != resource.RLIM_INFINITY and inherited <= bound:
        pytest.skip("継承した上限がもう低く、掛けたかを区別できない")
    layout.candidate("nproc", f"""
        import resource

        def test_x():
            soft = resource.getrlimit(resource.RLIMIT_NPROC)[0]
            assert 0 < soft <= {bound}, soft
        """)

    out = layout.run(["nproc"], skip_preflight=True)

    assert out["results"]["nproc"]["passed"] is True, out


def test_gate_settings_above_the_worker_limits_still_work(layout):
    layout.candidate("ok", "def test_x():\n    assert True\n")

    out = layout.run(["ok"], sandbox_memory_mb=65536, sandbox_nofile=4096,
                     sandbox_fsize_mb=64)

    assert out["results"]["ok"]["passed"] is True, out


def _gate_children(pid: int) -> list[int]:
    found = []
    for children in Path(f"/proc/{pid}/task").glob("*/children"):
        for child in children.read_text().split():
            try:
                argv = Path(f"/proc/{child}/cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            if argv[1:3] == [b"-m", b"agentic_fx.plugin.gate_pytest_worker"]:
                found.append(int(child))
    return found


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


@pytest.mark.parametrize("during", ["candidate", "sample"])
def test_killing_the_worker_leaves_no_test_process(layout, during):
    layout.candidate("sleeping", "import time\n\ndef test_x():\n    time.sleep(90)\n")
    worker = layout.start(["sleeping"], skip_sample=during == "candidate",
                          slow_sample=during == "sample", skip_preflight=True)
    child = None
    try:
        assert worker.stdout.readline().strip() == "READY"
        deadline = time.monotonic() + 30
        while child is None and time.monotonic() < deadline:
            child = next(iter(_gate_children(worker.pid)), None)
            time.sleep(0.05)
        assert child is not None
        time.sleep(2.0)  # 隔離を掛けて test に入るまで
        assert _alive(child)

        worker.kill()
        worker.wait(timeout=10)

        deadline = time.monotonic() + 10
        while _alive(child) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _alive(child)
    finally:
        if worker.poll() is None:
            worker.kill()
        worker.wait(timeout=10)
        if child is not None and _alive(child):
            os.kill(child, signal.SIGKILL)
        worker.stdout.close()
        worker.stderr.close()
