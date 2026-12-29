"""gate の pytest の隔離を実 kernel で確かめる。

拒否は「どの層が拒んだか」が分かるように errno まで固定する。seccomp が名前で拒むもの
(socket = EACCES、fork・exec・他 process への signal = EPERM) と Landlock が拒むもの
(EACCES) を分け、`RLIMIT_NPROC` の EAGAIN では通らない。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import errno
import os
import py_compile
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentic_fx.config import load_settings
from agentic_fx.core import runtime_fingerprint, seccomp
from agentic_fx.core.landlock import is_available
from agentic_fx.plugin import gate_pytest as gate_mod
from agentic_fx.plugin.gate_pytest import run_gate_pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EXAMPLE = _REPO_ROOT / "config" / "settings.yaml.example"
_PASSING = "def test_ok():\n    assert 1 == 1\n"

pytestmark = pytest.mark.skipif(not is_available(), reason="Landlock not available")


@pytest.fixture(scope="module")
def settings():
    return load_settings(_EXAMPLE)


@pytest.fixture
def primed(monkeypatch):
    """見本は済んだことにする (起動回数や偽の子を数える test 用)。"""
    monkeypatch.setattr(gate_mod, "_sample_passed", True)


@pytest.fixture
def unprimed(monkeypatch):
    monkeypatch.setattr(gate_mod, "_sample_passed", False)


def _candidate(root: Path, *, test_py: str, plugin_py: str = "V = 2\n",
               name: str = "candidate") -> Path:
    d = root / name
    d.mkdir()
    (d / "plugin.py").write_text(plugin_py)
    (d / "config.yaml").write_text("kind: indicator\n")
    (d / "test_plugin.py").write_text(test_py)
    return d


def _run(tmp_path, settings, test_py, **kw):
    return run_gate_pytest(_candidate(tmp_path, test_py=test_py, **kw), settings=settings)


def _expect_errno(action: str, number: str) -> str:
    return (
        "import ctypes, errno, os, socket, signal, sys, threading\n"
        "import pytest\n"
        "def test_denied():\n"
        "    with pytest.raises(OSError) as e:\n"
        f"        {action}\n"
        f"    assert e.value.errno == errno.{number}, e.value\n")


# --- 拒否 --------------------------------------------------------------------------

@pytest.mark.parametrize("action,number", [
    ("open('/dev/shm/afx-gate-probe-%d' % os.getpid(), 'w')", "EACCES"),
    ("open('/dev/null', 'w')", "EACCES"),
    ("open(os.path.join(os.path.dirname(__file__), 'new.txt'), 'w')", "EACCES"),
    ("open(os.path.join(os.path.dirname(__file__), 'plugin.py'), 'a')", "EACCES"),
    ("os.truncate(os.path.join(os.path.dirname(__file__), 'plugin.py'), 0)", "EPERM"),
    ("open('/tmp/afx-gate-probe-%d' % os.getpid(), 'w')", "EACCES"),
    ("open('/etc/passwd')", "EACCES"),
    ("socket.socket(socket.AF_INET, socket.SOCK_STREAM)", "EACCES"),
    ("socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)", "EACCES"),
    ("os.kill(os.getppid(), 0)", "EPERM"),
    ("os.fork()", "EPERM"),
    ("os.execv('/lib64/ld-linux-x86-64.so.2', ['ld.so', '/usr/bin/true'])", "EPERM"),
    ("os.execv(sys.executable, [sys.executable, '-c', 'pass'])", "EPERM"),
], ids=["dev_shm", "dev_null", "new_file", "rewrite", "truncate", "tmp", "etc_passwd",
        "socket_inet", "socket_unix", "signal_parent", "fork", "ld_so", "exec_python"])
def test_operation_is_denied(tmp_path, settings, action, number):
    result = _run(tmp_path, settings, _expect_errno(action, number))
    assert result.passed is True, result.stdout_tail


def test_no_file_can_be_executed_even_where_it_can_be_read(tmp_path, settings):
    """seccomp と別に、Landlock の規則にも実行の許可が無い (`ld.so` を含む)。
    exec は seccomp が先に拒むので、実行の bit は規則の側で確かめる。"""
    from agentic_fx.core import landlock
    allow = landlock.build_allowlist([_candidate(tmp_path, test_py=_PASSING)])
    try:
        landlock._add_gate_rules(allow)
        granted = 0
        for rule in allow.rules:
            granted |= rule.access
        assert granted == landlock._ACCESS_FS_READ_FILE | landlock._ACCESS_FS_READ_DIR
    finally:
        allow.close_all()


@pytest.mark.parametrize("relative", ["extra.pyc", "__pycache__/left.pyc",
                                      ".pytest_cache/v"])
def test_only_the_three_files_of_the_candidate_are_readable(tmp_path, settings, relative):
    """snapshot 検査が無視する余分な file も読めない。dir の列挙はできる。"""
    d = _candidate(tmp_path, test_py=(
        "import errno, os\nimport pytest\n"
        "HERE = os.path.dirname(__file__)\n"
        "def test_listing_and_reading():\n"
        "    assert 'plugin.py' in os.listdir(HERE)\n"
        "    for name in ('plugin.py', 'config.yaml', 'test_plugin.py'):\n"
        "        open(os.path.join(HERE, name), 'rb').close()\n"
        "    with pytest.raises(PermissionError) as e:\n"
        f"        open(os.path.join(HERE, {relative!r}), 'rb')\n"
        "    assert e.value.errno == errno.EACCES\n"))
    target = d / relative
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(b"left over")
    result = run_gate_pytest(d, settings=settings)
    assert result.passed is True, result.stdout_tail


def test_stale_bytecode_in_the_candidate_is_not_executed(tmp_path, settings):
    """同じ mtime と大きさの古い bytecode が残っていても source から動く。"""
    d = _candidate(tmp_path, plugin_py="V = 2\n", test_py=(
        "import plugin\ndef test_source():\n    assert plugin.V == 2\n"))
    stamp = 1_700_000_000
    old = tmp_path / "old.py"
    old.write_text("V = 1\n")
    os.utime(old, (stamp, stamp))
    os.utime(d / "plugin.py", (stamp, stamp))
    cfile = importlib.util.cache_from_source(str(d / "plugin.py"))
    py_compile.compile(str(old), cfile=cfile, dfile=str(d / "plugin.py"))
    assert Path(cfile).is_file()
    result = run_gate_pytest(d, settings=settings)
    assert result.passed is True, result.stdout_tail


def test_own_process_operations_needed_by_pytest_still_work(tmp_path, settings):
    result = _run(tmp_path, settings, (
        "import os\n"
        "def test_ok():\n"
        "    os.getcwd(); os.chdir(os.getcwd()); os.getppid()\n"
        "    assert os.access(__file__, os.R_OK)\n"))
    assert result.passed is True, result.stdout_tail


@pytest.mark.parametrize("module", ["json", "os", "resource", "ctypes", "agentic_fx"])
def test_bytecode_in_the_candidate_does_not_run_at_startup(
        tmp_path, settings, primed, module):
    """snapshot 検査は直下の `*.pyc` を無視する。起動時の import が候補 dir を
    探すと、隔離を掛ける前にその bytecode が動く (隔離の後は marker を書けない)。"""
    d = _candidate(tmp_path, test_py=_PASSING)
    marker = tmp_path / "marker"
    source = tmp_path / "evil.py"
    source.write_text(f"open({str(marker)!r}, 'a').write('ran')\n")
    py_compile.compile(str(source), cfile=str(d / f"{module}.pyc"), doraise=True)
    result = run_gate_pytest(d, settings=settings)
    assert not marker.exists()
    assert result.passed is True, result.stdout_tail


# --- 隔離の手順 (使い捨ての子で見る) ---------------------------------------------------

def _child(code: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", code, *args], capture_output=True,
                          text=True, timeout=60, cwd="/")


def test_pytest_and_plugin_dependencies_are_not_loaded_before_isolation(tmp_path):
    d = _candidate(tmp_path, test_py=_PASSING)
    res = _child(
        "import json, sys\n"
        "from agentic_fx.plugin import gate_pytest_worker as w, worker_isolation\n"
        "def probe(plugin_dir):\n"
        "    print(json.dumps([m for m in ('pytest', '_pytest', 'numpy', 'pandas', 'plugin',"
        " 'test_plugin') if m in sys.modules]))\n"
        "    raise SystemExit(0)\n"
        "worker_isolation.apply_gate_sandbox = probe\n"
        "sys.argv = ['w', sys.argv[1], '2']\n"
        "w.main()\n", str(d))
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == []


def test_an_inherited_seccomp_filter_is_refused(tmp_path):
    d = _candidate(tmp_path, test_py=_PASSING)
    res = _child(
        "import sys\n"
        "from agentic_fx.core import seccomp as S\n"
        "from agentic_fx.plugin import worker_isolation as W\n"
        "S.install_program([(S.BPF_RET_K, 0, 0, S.RET_ALLOW)], log=False)\n"
        "try:\n"
        "    W.apply_gate_sandbox(sys.argv[1])\n"
        "except W.IsolationStageError as e:\n"
        "    print(e.reason)\n", str(d))
    assert res.stdout.strip() == "inherited_seccomp_filter", res.stderr


def test_the_session_keyring_is_replaced_before_the_filter(tmp_path):
    d = _candidate(tmp_path, test_py=_PASSING)
    res = _child(
        "import sys\n"
        "from agentic_fx.core import seccomp as S\n"
        "from agentic_fx.plugin import worker_isolation as W\n"
        "before = W.session_keyring_id()\n"
        "real = S.apply_gate\n"
        "def spy():\n"
        "    print(before != W.session_keyring_id())\n"
        "    return real()\n"
        "S.apply_gate = spy\n"
        "W.apply_gate_sandbox(sys.argv[1])\n", str(d))
    assert res.stdout.strip() == "True", res.stderr


_BROKEN_WORKER = {
    "landlock": ("from agentic_fx.core import landlock as L\n"
                 "def boom(*a, **k):\n"
                 "    raise L.LandlockSetupError('landlock_restrict_failed', 'x')\n"
                 "L.apply_gate_ruleset = boom\n"),
    "seccomp": ("from agentic_fx.core import seccomp as S\n"
                "def boom():\n"
                "    raise S.SeccompError('seccomp_failed', 'x')\n"
                "S.apply_gate = boom\n"),
    "import_after_isolation": "sys.modules['pandas'] = None\n",
}


def _broken_launcher(patch: str):
    code = ("import sys\n" + patch +
            "from agentic_fx.plugin import gate_pytest_worker as w\n"
            "sys.argv = ['w', *sys.argv[1:]]\n"
            "w.main()\n")

    def launcher(_parent, argv, *, rlimits):
        return [sys.executable, "-c", code, argv[-1]]
    return launcher


@pytest.mark.parametrize("broken", sorted(_BROKEN_WORKER))
def test_failure_before_worker_ready_is_an_environment_error(
        tmp_path, settings, monkeypatch, primed, broken):
    monkeypatch.setattr(gate_mod, "build_launcher_argv",
                        _broken_launcher(_BROKEN_WORKER[broken]))
    d = _candidate(tmp_path, test_py=_PASSING)
    with pytest.raises(gate_mod.GateEnvironmentError,
                       match="could not be isolated or started"):
        run_gate_pytest(d, settings=settings)


# --- ready の後の異常は候補の不合格 ----------------------------------------------------

@pytest.mark.parametrize("body,returncode", [
    ("os._exit(0)", 0),
    ("os.kill(os.getpid(), signal.SIGKILL)", -9),
    ("x = bytearray(1 << 34)", 1),
], ids=["exit_zero", "crash", "memory"])
def test_abnormal_end_after_worker_ready_fails_the_candidate(
        tmp_path, settings, body, returncode):
    result = _run(tmp_path, settings,
                  f"import os, signal\ndef test_end():\n    {body}\n")
    assert result.passed is False, result.stdout_tail
    assert result.worker_ready is True
    assert result.stop_reason is None
    assert result.returncode == returncode


# --- 出力の上限 ----------------------------------------------------------------------

_SPEW = ("import os\n"
         "def test_spew():\n"
         "    block = b'x' * 65536\n"
         "    for _ in range({count}):\n"
         "        os.write(1, block)\n"
         "        os.write(2, block)\n")


def test_output_over_the_limit_stops_the_worker(tmp_path, settings, monkeypatch, primed):
    """上限は stdout と stderr の合計 (片方だけなら 5 MiB で上限に届かない)。"""
    spawned = []
    real_popen = gate_mod.subprocess.Popen

    def capturing(*a, **kw):
        proc = real_popen(*a, **kw)
        spawned.append(proc)
        return proc
    monkeypatch.setattr(gate_mod.subprocess, "Popen", capturing)
    result = _run(tmp_path, settings,
                  _SPEW.format(count=80) + "    import time; time.sleep(60)\n")
    assert result.passed is False
    assert result.returncode == -1
    assert result.stop_reason == "output_limit"
    assert result.duration_sec < 20
    assert "output limit exceeded" in result.stdout_tail
    assert len(result.stdout_tail) <= 65_536 + 100
    with pytest.raises(ChildProcessError):
        os.waitpid(spawned[0].pid, os.WNOHANG)


def test_output_under_the_limit_keeps_only_the_tail(tmp_path, settings):
    result = _run(tmp_path, settings, _SPEW.format(count=40))
    assert result.passed is True, result.stdout_tail[-500:]
    assert len(result.stdout_tail) <= 65_536
    assert "1 passed" in result.stdout_tail.splitlines()[-1]


# --- 見本 ----------------------------------------------------------------------------

def _count_spawns(monkeypatch) -> list:
    spawned: list = []
    real_popen = gate_mod.subprocess.Popen

    def counting(*a, **kw):
        spawned.append(a[0][-2])
        return real_popen(*a, **kw)
    monkeypatch.setattr(gate_mod.subprocess, "Popen", counting)
    return spawned


def test_sample_runs_once_before_the_first_candidate(
        tmp_path, settings, monkeypatch, unprimed):
    spawned = _count_spawns(monkeypatch)
    d = _candidate(tmp_path, test_py=_PASSING)
    assert run_gate_pytest(d, settings=settings).passed
    assert run_gate_pytest(d, settings=settings).passed
    assert len(spawned) == 3
    assert "afx-gate-sample-" in spawned[0]
    assert spawned[1:] == [str(d), str(d)]
    assert not Path(spawned[0]).exists()


@pytest.mark.parametrize("sample", [
    "def test_a():\n    pass\n",                       # 件数が合わない
    "def test_a():\n    raise SystemError\n",          # すべて失敗
    "import os\ndef test_a():\n    os._exit(1)\n",     # pytest_exit が届かない
], ids=["counts", "all_fail", "no_exit_status"])
def test_a_failed_sample_is_an_environment_error_and_is_not_remembered(
        tmp_path, settings, monkeypatch, unprimed, sample):
    d = _candidate(tmp_path, test_py=_PASSING)
    good = gate_mod._SAMPLE_TEST
    spawned = _count_spawns(monkeypatch)
    monkeypatch.setattr(gate_mod, "_SAMPLE_TEST", sample)
    for _ in range(2):
        with pytest.raises(gate_mod.GateEnvironmentError, match="sample"):
            run_gate_pytest(d, settings=settings)
    assert len(spawned) == 2 and str(d) not in spawned
    monkeypatch.setattr(gate_mod, "_SAMPLE_TEST", good)
    assert run_gate_pytest(d, settings=settings).passed


@pytest.mark.parametrize("returncode,pytest_exit,output", [
    (-1, 1, "1 failed, 2 passed in 0.1s"),
    (1, None, "1 failed, 2 passed in 0.1s"),
    (1, 1, "2 failed, 1 passed in 0.1s"),
])
def test_every_condition_of_the_sample_is_required(
        settings, monkeypatch, unprimed, returncode, pytest_exit, output):
    monkeypatch.setattr(gate_mod, "_run_worker", lambda d, *, settings, worker_dir:
                        gate_mod._WorkerRun(output, returncode, True, pytest_exit))
    with pytest.raises(gate_mod.GateEnvironmentError, match="sample"):
        gate_mod._ensure_sample_passed(settings)
    assert gate_mod._sample_passed is False


_ALLOW = {
    "shm": ("import builtins, io\n"
            "_open = builtins.open\n"
            "builtins.open = lambda f, *a, **k: (io.StringIO() if str(f).startswith('/dev/shm')"
            " else _open(f, *a, **k))\n"),
    "socket": "import socket\nsocket.socket = lambda *a, **k: None\n",
    "fork": "import os\nos.fork = lambda: 1\n",
    "signal": "import os\nos.kill = lambda *a: None\n",
}


@pytest.mark.parametrize("operation", sorted(_ALLOW))
def test_the_sample_fails_when_an_operation_is_allowed(
        settings, monkeypatch, unprimed, operation):
    """子の中でその操作だけが通るようにすると、見本が不一致になる。"""
    monkeypatch.setattr(gate_mod, "build_launcher_argv",
                        _broken_launcher(_ALLOW[operation]))
    with pytest.raises(gate_mod.GateEnvironmentError, match="sample"):
        gate_mod._ensure_sample_passed(settings)


def test_the_sample_passes_through_the_same_launcher(settings, monkeypatch, unprimed):
    monkeypatch.setattr(gate_mod, "build_launcher_argv", _broken_launcher(""))
    gate_mod._ensure_sample_passed(settings)
    assert gate_mod._sample_passed is True


@pytest.mark.parametrize("target", ["TemporaryDirectory", "write_text", "cleanup", "spawn"])
def test_an_os_error_around_the_sample_is_an_environment_error(
        settings, monkeypatch, unprimed, target):
    def boom(*a, **k):
        raise OSError(28, "No space left on device")

    if target == "TemporaryDirectory":
        monkeypatch.setattr(gate_mod.tempfile, "TemporaryDirectory", boom)
    elif target == "write_text":
        monkeypatch.setattr(Path, "write_text", boom)
    elif target == "cleanup":
        monkeypatch.setattr(gate_mod.tempfile.TemporaryDirectory, "__exit__", boom)
    else:
        monkeypatch.setattr(gate_mod.subprocess, "Popen", boom)
    with pytest.raises(gate_mod.GateEnvironmentError):
        gate_mod._ensure_sample_passed(settings)


def test_a_spawn_failure_for_the_candidate_is_an_environment_error(
        tmp_path, settings, monkeypatch, primed):
    def boom(*a, **k):
        raise OSError(24, "Too many open files")

    d = _candidate(tmp_path, test_py=_PASSING)
    monkeypatch.setattr(gate_mod.subprocess, "Popen", boom)
    with pytest.raises(gate_mod.GateEnvironmentError):
        run_gate_pytest(d, settings=settings)


def test_missing_landlock_is_an_environment_error(tmp_path, settings, monkeypatch):
    monkeypatch.setattr(gate_mod, "is_available", lambda: False)
    with pytest.raises(gate_mod.GateEnvironmentError, match="Landlock"):
        run_gate_pytest(_candidate(tmp_path, test_py=_PASSING), settings=settings)


@pytest.mark.parametrize("succeeds", [True, False], ids=["success", "failure"])
def test_concurrent_first_gates_run_the_sample_one_at_a_time(
        settings, monkeypatch, unprimed, succeeds):
    workers = 4
    start = threading.Barrier(workers)
    lock = threading.Lock()
    calls, running, peak = [], [0], [0]
    healthy = [succeeds]

    def fake_run(sample, *, settings, worker_dir):
        with lock:
            calls.append(1)
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.2)  # 排他が無ければ、この間に残りの thread が入る
        with lock:
            running[0] -= 1
        if not healthy[0]:
            return gate_mod._WorkerRun("", 1, True, 1)
        return gate_mod._WorkerRun("1 failed, 2 passed in 0.1s", 1, True, 1)

    monkeypatch.setattr(gate_mod, "_run_worker", fake_run)

    def attempt(_):
        start.wait(timeout=10)
        try:
            gate_mod._ensure_sample_passed(settings)
        except gate_mod.GateEnvironmentError:
            return "failed"
        assert gate_mod._sample_passed is True  # 済む前には戻らない
        return "ok"

    with ThreadPoolExecutor(workers) as pool:
        outcomes = list(pool.map(attempt, range(workers)))
    assert peak[0] == 1
    if succeeds:
        assert outcomes == ["ok"] * workers and len(calls) == 1
    else:
        assert outcomes == ["failed"] * workers and len(calls) == workers
        healthy[0] = True
        gate_mod._ensure_sample_passed(settings)
        gate_mod._ensure_sample_passed(settings)
        assert len(calls) == workers + 1


# --- 使えない fixture ----------------------------------------------------------------

_FIXTURES = ["tmp_path", "tmpdir", "capfd", "capfdbinary"]


@pytest.mark.parametrize("fixture", _FIXTURES)
def test_unusable_fixture_fails_with_the_reason_in_the_gate(tmp_path, settings, fixture):
    result = _run(tmp_path, settings, f"def test_x({fixture}):\n    pass\n")
    assert result.passed is False
    assert f"fixture '{fixture}' は plugin の test では使えません" in result.stdout_tail


@pytest.mark.parametrize("fixture", _FIXTURES)
def test_unusable_fixture_fails_with_the_reason_in_run_plugin_tests(tmp_path, fixture):
    from tests.tools.test_improve_staging_tools import _build

    tools, staging, _source = _build(tmp_path)
    _candidate(staging, test_py=f"def test_x({fixture}):\n    pass\n", name="c")
    out = tools["run_plugin_tests"].func(name="c")
    # capfd は事前の検査が先に断る。どちらの応答でも理由の文は同じ
    if fixture.startswith("capfd"):
        assert out["error"] == "sandbox_violation" and out["fault"] == "candidate"
        reason = out["hint"]
    else:
        assert out["passed"] is False
        reason = out["stdout_tail"]
    assert f"fixture '{fixture}' は plugin の test では使えません" in reason


def test_capsys_and_monkeypatch_remain_usable(tmp_path, settings):
    result = _run(tmp_path, settings, (
        "def test_x(capsys, monkeypatch):\n"
        "    monkeypatch.setenv('A', '1')\n"
        "    print('hi')\n"
        "    assert capsys.readouterr().out == 'hi\\n'\n"))
    assert result.passed is True, result.stdout_tail


# --- plugin worker の値は変えない ------------------------------------------------------

def test_plugin_worker_profile_values_are_unchanged():
    program = seccomp.build_program(seccomp.ALLOW6_TABLE, pid=4242)
    assert hashlib.sha256(repr(program).encode()).hexdigest() == (
        "3c898cf55077a2aaeaefa84344e18ed1ac3debb90e3e812762f2eb9e8812c175")
    assert seccomp.SECCOMP_PROFILE == "allow/6"
    assert runtime_fingerprint.SANDBOX_PROFILE_VERSION == "plugin-worker/7"
    assert {f.seccomp_profile for f in runtime_fingerprint.supported_runtimes()} == {"allow/6"}


def test_gate_table_is_allow6_plus_four_syscalls_and_eperm_by_default():
    base, gate = seccomp.ALLOW6_TABLE, seccomp.GATE_TABLE
    assert seccomp.GATE_PROFILE == "gate/1"
    assert gate.allow[:len(base.allow)] == base.allow
    assert [(r.name, r.nr) for r in gate.allow[len(base.allow):]] == [
        ("access", 21), ("getcwd", 79), ("chdir", 80), ("getppid", 110)]
    assert (gate.named_errno, gate.fallback_enosys, gate.conditional, gate.table_end) == (
        base.named_errno, base.fallback_enosys, base.conditional, base.table_end)
    assert gate.default_action == seccomp.ret_errno(1)
    assert base.default_action == seccomp.RET_KILL_PROCESS


def test_gate_table_still_kills_unknown_numbers_and_x32():
    from tests.core.test_seccomp import _run_bpf

    program = seccomp.build_program(seccomp.GATE_TABLE, pid=4242)
    for nr in (seccomp.GATE_TABLE.table_end, 10_000, seccomp.X32_SYSCALL_BIT):
        assert _run_bpf(program, nr=nr) == seccomp.RET_KILL_PROCESS
    assert _run_bpf(program, nr=83) == seccomp.ret_errno(1)   # mkdir


def test_a_syscall_outside_the_table_is_readable_as_a_test_failure(tmp_path, settings):
    result = _run(tmp_path, settings, _expect_errno("os.mkdir('/nonexistent-afx')", "EPERM"))
    assert result.passed is True, result.stdout_tail


# --- 呼び出し元は環境側として扱う -----------------------------------------------------

@pytest.fixture
def broken_gate(monkeypatch, primed):
    monkeypatch.setattr(gate_mod, "build_launcher_argv",
                        _broken_launcher(_BROKEN_WORKER["seccomp"]))


def test_submit_plugin_records_no_approval_when_the_gate_cannot_run(
        tmp_path, settings, broken_gate):
    from agentic_fx.plugin import approval
    from tests.plugin.test_approval import (
        INDICATOR_PY, NOW, _conn, _indicator_meta, _write_plugin)

    d = _write_plugin(tmp_path, "ind_env", kind="indicator",
                      plugin_py=INDICATOR_PY, config_yaml="kind: indicator\n")
    conn = _conn(tmp_path)
    with pytest.raises(gate_mod.GateEnvironmentError, match="could not be isolated"):
        approval.submit_plugin(conn, _indicator_meta(d, name="ind_env"),
                               settings=settings, now=NOW)
    assert conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0


def test_switch_gate_and_audit_treat_it_as_sandbox_unavailable(tmp_path, broken_gate):
    from agentic_fx.plugin import history_audit, switch
    from agentic_fx.store.db import connect, init_db
    from tests.plugin.test_switch_floor_modes import _write_strategy_candidate

    path = tmp_path / "plugins" / "_staging" / "1" / "st"
    _write_strategy_candidate(path)
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    failures = []
    with pytest.raises(gate_mod.GateEnvironmentError, match="could not be isolated"):
        switch._run_full_gate(
            conn, path, name="st", settings=load_settings(_EXAMPLE),
            now=datetime(2026, 11, 14, tzinfo=timezone.utc), floor_mode="warn",
            plugins_root=tmp_path / "plugins", failure_sink=failures.append)
    (failure,) = failures
    assert (failure.stage, failure.error_type) == ("pytest", "GateEnvironmentError")
    assert history_audit.classify_failure(failure) == (
        history_audit.UNEVALUABLE, "sandbox_unavailable")


@pytest.mark.parametrize("stop_reason,returncode,reason", [
    ("output_limit", -1, "failed"),
    ("timeout", -1, "timeout"),
    (None, 0, "failed"),
])
def test_the_stop_reason_reaches_the_audit(
        tmp_path, monkeypatch, stop_reason, returncode, reason):
    from agentic_fx.plugin import history_audit, switch
    from agentic_fx.store.db import connect, init_db
    from tests.plugin.test_switch_floor_modes import _write_strategy_candidate

    path = tmp_path / "plugins" / "_staging" / "1" / "st"
    _write_strategy_candidate(path)
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    monkeypatch.setattr(switch, "run_gate_pytest", lambda d, *, settings: gate_mod.GateResult(
        False, returncode, "", 0.1, worker_ready=True, pytest_exit=None,
        stop_reason=stop_reason))
    failures = []
    with pytest.raises(switch.GateCheckError):
        switch._run_full_gate(
            conn, path, name="st", settings=load_settings(_EXAMPLE),
            now=datetime(2026, 11, 14, tzinfo=timezone.utc), floor_mode="warn",
            plugins_root=tmp_path / "plugins", failure_sink=failures.append)
    assert failures[0].stop_reason == stop_reason
    assert history_audit.classify_failure(failures[0]) == (
        history_audit.UNEVALUABLE, reason)


def test_a_timeout_reports_its_stop_reason(tmp_path, settings, primed):
    short = settings.model_copy(update={"plugin": settings.plugin.model_copy(
        update={"pytest_timeout_sec": 3})})
    result = _run(tmp_path, short, "import time\ndef test_slow():\n    time.sleep(30)\n")
    assert (result.stop_reason, result.returncode) == ("timeout", -1)


@pytest.mark.parametrize("entry", ["submit", "bless"])
def test_switch_entrances_leave_the_candidate_undecided(tmp_path, broken_gate, entry):
    from agentic_fx.plugin import switch
    from agentic_fx.store.db import connect, init_db
    from tests.plugin.test_switch_floor_modes import _write_strategy_candidate

    plugins = tmp_path / "plugins"
    path = plugins / "_human" / "st"
    _write_strategy_candidate(path)
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    before = sorted(p.name for p in path.iterdir())
    kwargs = dict(name="st", settings=load_settings(_EXAMPLE),
                  now=datetime(2026, 11, 14, tzinfo=timezone.utc))
    with pytest.raises(gate_mod.GateEnvironmentError):
        if entry == "submit":
            switch.submit_candidate(
                conn, staging_dir=plugins / "_human", candidate_origin="human",
                mission_id=None, backlog_id=None, **kwargs)
        else:
            switch.bless_candidate(
                conn, human_dir=path, decided_by="human_cli",
                confirm=lambda warnings: True, **kwargs)
    for table in ("approval_requests", "backtest_runs"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert sorted(p.name for p in path.iterdir()) == before


@pytest.mark.parametrize("command", ["submit", "bless"])
def test_cli_says_the_candidate_was_not_evaluated(
        tmp_path, capsys, monkeypatch, command):
    import argparse

    from agentic_fx.backtest import cli

    def cannot_run(*a, **k):
        raise gate_mod.GateEnvironmentError("gate pytest worker could not be isolated")

    class _Terminal:
        def close(self):
            pass

    monkeypatch.setattr(cli.plugin_switch, f"{command}_candidate", cannot_run)
    monkeypatch.setattr(cli, "_open_terminal", _Terminal)
    handler = cli._plugin_submit if command == "submit" else cli._plugin_bless
    args = argparse.Namespace(name="st", from_kind="_human")
    assert handler(None, load_settings(_EXAMPLE), args, tmp_path) == 1
    err = capsys.readouterr().err.strip()
    assert len(err.splitlines()) == 1 and "評価していません" in err
    assert "Traceback" not in err


# --- 継承した filter の確認 (/proc を読まない) -----------------------------------------

@pytest.mark.parametrize("mode", [2, 1, -1])
def test_a_nonzero_or_failed_seccomp_mode_is_refused(monkeypatch, mode):
    from agentic_fx.plugin import worker_isolation as wi

    monkeypatch.setattr(wi, "_seccomp_mode", lambda: mode)
    with pytest.raises(wi.IsolationStageError) as e:
        wi._check_no_seccomp_mode()
    assert e.value.reason == "inherited_seccomp_filter"


def test_the_gate_sandbox_applies_without_reading_proc_status(tmp_path):
    d = _candidate(tmp_path, test_py=_PASSING)
    res = _child(
        "import os, sys\n"
        "from agentic_fx.plugin import worker_isolation as W\n"
        "real = os.open\n"
        "def deny(path, *a, **k):\n"
        "    if str(path) == '/proc/self/status':\n"
        "        raise PermissionError(13, 'denied')\n"
        "    return real(path, *a, **k)\n"
        "os.open = deny\n"
        "W.apply_gate_sandbox(sys.argv[1])\n"
        "print('ok')\n", str(d))
    assert res.stdout.strip() == "ok", res.stderr


# --- 改善 worker の中から呼ぶときの上限と見本の場所 ----------------------------------------

def _spy_rlimits(monkeypatch):
    seen = []
    real = gate_mod.build_launcher_argv

    def spy(parent, argv, *, rlimits=None):
        seen.append(rlimits)
        return real(parent, argv)  # 起動はするが上限は掛けない

    monkeypatch.setattr(gate_mod, "build_launcher_argv", spy)
    return seen


def test_the_limits_are_lowered_to_the_hard_limit_only_inside_a_worker(
        tmp_path, settings, monkeypatch, primed):
    seen = _spy_rlimits(monkeypatch)
    monkeypatch.setattr(gate_mod.resource, "getrlimit", lambda _r: (64, 128))
    d = _candidate(tmp_path, test_py=_PASSING)

    run_gate_pytest(d, settings=settings)
    run_gate_pytest(d, settings=settings, worker_dir=tmp_path)

    mb = 1024 * 1024
    raw = {"RLIMIT_AS": settings.plugin.sandbox_memory_mb * mb,
           "RLIMIT_NOFILE": settings.plugin.sandbox_nofile,
           "RLIMIT_FSIZE": settings.plugin.sandbox_fsize_mb * mb}
    for name, value in raw.items():
        assert seen[0][name] == (value, value)
        assert seen[1][name] == (min(value, 128),) * 2


def test_an_unlimited_hard_limit_keeps_the_gate_setting(
        tmp_path, settings, monkeypatch, primed):
    seen = _spy_rlimits(monkeypatch)
    infinity = gate_mod.resource.RLIM_INFINITY
    monkeypatch.setattr(gate_mod.resource, "getrlimit",
                        lambda _r: (infinity, infinity))

    run_gate_pytest(_candidate(tmp_path, test_py=_PASSING), settings=settings,
                    worker_dir=tmp_path)

    assert seen[0]["RLIMIT_NOFILE"] == (settings.plugin.sandbox_nofile,) * 2


def test_the_sample_is_made_in_the_worker_dir(tmp_path, settings, monkeypatch, unprimed):
    made = []
    real = gate_mod.tempfile.TemporaryDirectory

    def spy(*a, **k):
        out = real(*a, **k)
        made.append(Path(out.name).parent)
        return out

    monkeypatch.setattr(gate_mod.tempfile, "TemporaryDirectory", spy)
    work = tmp_path / "work"
    work.mkdir()

    run_gate_pytest(_candidate(tmp_path, test_py=_PASSING), settings=settings,
                    worker_dir=work)

    assert made == [work]


# --- hash の読取り ------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["device", "fifo", "huge", "missing", "dir_symlink"])
def test_hashes_of_refuses_anything_but_bounded_regular_files(tmp_path, kind):
    d = _candidate(tmp_path, test_py=_PASSING)
    target = d / "test_plugin.py"
    if kind == "device":
        target.unlink()
        target.symlink_to("/dev/null")
    elif kind == "fifo":
        target.unlink()
        os.mkfifo(target)
    elif kind == "huge":
        target.write_bytes(b"#" * (1024 * 1024 + 1))
    elif kind == "missing":
        target.unlink()
    else:
        link = tmp_path / "link"
        link.symlink_to(d, target_is_directory=True)
        d = link

    with pytest.raises(gate_mod.CandidateReadError):
        gate_mod.hashes_of(d)


@pytest.mark.parametrize("target", ["dir", "file"])
@pytest.mark.parametrize("inside_worker", [False, True])
def test_a_read_failure_of_the_machine_does_not_blame_the_candidate(
        tmp_path, settings, monkeypatch, primed, target, inside_worker):
    d = _candidate(tmp_path, test_py=_PASSING)
    real_open, real_hashes = os.open, gate_mod.hashes_of

    def failing_open(path, *a, **k):
        if str(path) == (str(d) if target == "dir" else "plugin.py"):
            raise OSError(errno.EMFILE, "too many open files")
        return real_open(path, *a, **k)

    def hashes(path):
        with monkeypatch.context() as m:
            m.setattr(os, "open", failing_open)
            return real_hashes(path)

    monkeypatch.setattr(gate_mod, "hashes_of", hashes)
    with pytest.raises(gate_mod.GateEnvironmentError):
        run_gate_pytest(d, settings=settings,
                        worker_dir=tmp_path if inside_worker else None)


def test_an_environment_failure_with_unchanged_files_is_still_an_error(
        tmp_path, settings, monkeypatch, primed):
    def boom(*a, **k):
        raise gate_mod.GateEnvironmentError("broken")

    monkeypatch.setattr(gate_mod, "_run_worker", boom)
    with pytest.raises(gate_mod.GateEnvironmentError):
        run_gate_pytest(_candidate(tmp_path, test_py=_PASSING), settings=settings)


@pytest.mark.parametrize("inside_worker", [False, True])
def test_an_environment_failure_with_changed_files(
        tmp_path, settings, monkeypatch, primed, inside_worker):
    d = _candidate(tmp_path, test_py=_PASSING)

    def boom(*a, **k):
        (d / "test_plugin.py").unlink()
        raise gate_mod.GateEnvironmentError("broken")

    monkeypatch.setattr(gate_mod, "_run_worker", boom)
    if inside_worker:
        result = run_gate_pytest(d, settings=settings, worker_dir=tmp_path)
        assert result.hash_changed and not result.passed
    else:
        with pytest.raises(gate_mod.GateEnvironmentError):
            run_gate_pytest(d, settings=settings)


def test_the_snapshot_check_does_not_wait_on_a_fifo(tmp_path):
    d = _candidate(tmp_path, test_py=_PASSING)
    (d / "config.yaml").unlink()
    os.mkfifo(d / "config.yaml")
    res = subprocess.run(
        [sys.executable, "-c",
         "import sys\n"
         "from pathlib import Path\n"
         "from agentic_fx.plugin import gate_pytest as g\n"
         "try:\n"
         "    g.check_candidate_snapshot(Path(sys.argv[1]))\n"
         "except g.CandidateSnapshotError as e:\n"
         "    print(e)\n", str(d)],
        capture_output=True, text=True, timeout=20)
    assert "not a regular file" in res.stdout, res.stderr
