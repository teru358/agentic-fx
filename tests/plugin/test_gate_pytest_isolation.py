"""gate の pytest の隔離を実 kernel で確かめる。

拒否は「どの層が拒んだか」が分かるように errno まで固定する。seccomp が名前で拒むもの
(socket = EACCES、fork・exec・他 process への signal = EPERM) と Landlock が拒むもの
(EACCES) を分け、`RLIMIT_NPROC` の EAGAIN では通らない。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import py_compile
import subprocess
import sys
import tempfile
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
    with pytest.raises(RuntimeError, match="could not be isolated or started"):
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
        with pytest.raises(RuntimeError, match="sample"):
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
    monkeypatch.setattr(gate_mod, "_run_worker", lambda d, *, settings:
                        gate_mod._WorkerRun(output, returncode, True, pytest_exit))
    with pytest.raises(RuntimeError, match="sample"):
        gate_mod._ensure_sample_passed(settings)
    assert gate_mod._sample_passed is False


@pytest.mark.parametrize("allowed", [
    "open('/dev/shm/afx-gate-sample-%d' % os.getpid(), 'w')", "socket.socket()",
    "os.fork()", "os.kill(os.getppid(), 0)"], ids=["shm", "socket", "fork", "signal"])
def test_sample_checks_that_each_operation_is_refused(allowed):
    """見本の拒否の test が、4 つの操作を実際に呼んでいること。"""
    head = allowed.split("(")[0]
    assert head in gate_mod._SAMPLE_TEST.split("def test_denied")[1]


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
    assert out["passed"] is False
    assert f"fixture '{fixture}' は plugin の test では使えません" in out["stdout_tail"]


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
    assert runtime_fingerprint.SANDBOX_PROFILE_VERSION == "plugin-worker/6"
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
    with pytest.raises(RuntimeError, match="could not be isolated"):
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
    with pytest.raises(RuntimeError, match="could not be isolated"):
        switch._run_full_gate(
            conn, path, name="st", settings=load_settings(_EXAMPLE),
            now=datetime(2026, 11, 14, tzinfo=timezone.utc), floor_mode="warn",
            plugins_root=tmp_path / "plugins", failure_sink=failures.append)
    (failure,) = failures
    assert (failure.stage, failure.error_type) == ("pytest", "RuntimeError")
    assert history_audit.classify_failure(failure) == (
        history_audit.UNEVALUABLE, "sandbox_unavailable")
