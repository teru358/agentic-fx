"""改善中の試験 (`run_plugin_tests`) が gate の入口を通ることと、その応答の決まり。"""
from __future__ import annotations

import ast
import os
import subprocess
from pathlib import Path

import pytest

from agentic_fx.config import ImproveToolBudgetSettings, load_settings
from agentic_fx.core.landlock import is_available
from agentic_fx.plugin import gate_pytest as gate_mod
from agentic_fx.tools.improve_staging_tools import build_improve_staging_tooldefs
from agentic_fx.tools.mission_counters import MissionToolCounters

_REPO_ROOT = Path(__file__).resolve().parents[2]
SETTINGS = load_settings(_REPO_ROOT / "config" / "settings.yaml.example")
_SENTINEL = "SENTINEL-do-not-show"
_FILES = ("plugin.py", "config.yaml", "test_plugin.py")


def _write_candidate(staging: Path, name: str = "c",
                     test_py: str = "def test_x():\n    assert True\n") -> Path:
    d = staging / name
    d.mkdir(parents=True)
    (d / "plugin.py").write_text("V = 1\n")
    (d / "config.yaml").write_text("kind: indicator\n")
    (d / "test_plugin.py").write_text(test_py)
    return d


def _tool(tmp_path, *, settings=SETTINGS, **budget):
    staging = tmp_path / "staging"
    source = tmp_path / "source"
    staging.mkdir()
    source.mkdir()
    budgets = ImproveToolBudgetSettings(**budget)
    counters = MissionToolCounters(budget=budgets)
    defs = build_improve_staging_tooldefs(
        staging_dir=staging, source_snapshot_dir=source, settings=settings, work_dir=tmp_path,
        counters=counters, budget=budgets)
    run = {d.name: d.func for d in defs}["run_plugin_tests"]
    return run, staging, counters


def _result(**kw):
    base = dict(passed=False, returncode=1, stdout_tail="FAILED t.py::t - x",
                duration_sec=0.1, worker_ready=True, pytest_exit=1)
    return gate_mod.GateResult(**{**base, **kw})


def _stub_gate(monkeypatch, outcome, calls=None):
    def fake(plugin_dir, *, settings, worker_dir=None):
        if calls is not None:
            calls.append((plugin_dir, settings, worker_dir))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome
    monkeypatch.setattr(gate_mod, "run_gate_pytest", fake)


# --- 構造の検査は回数の予約より前 ---------------------------------------------------

def _drop_plugin(d):
    (d / "plugin.py").unlink()


def _add_extra(d):
    (d / "helper.py").write_text("x = 1\n")


def _symlink_config(d):
    (d / "config.yaml").unlink()
    (d / "config.yaml").symlink_to("/dev/zero")


def _symlink_test(d):
    (d / "test_plugin.py").unlink()
    (d / "test_plugin.py").symlink_to(d / "nowhere")


@pytest.mark.parametrize("breaker,word", [
    (_drop_plugin, "plugin.py"), (_add_extra, "helper.py"),
    (_symlink_config, "config.yaml"), (_symlink_test, "test_plugin.py")])
def test_a_broken_candidate_is_an_argument_error_before_the_reservation(
        tmp_path, monkeypatch, breaker, word):
    run, staging, counters = _tool(tmp_path)
    breaker(_write_candidate(staging))
    _stub_gate(monkeypatch, AssertionError("must not run"))

    out = run("c")

    assert out["fault"] == "arguments" and word in out["hint"], out
    assert counters.self_test_runs == 0


def test_ignored_by_products_are_still_accepted(tmp_path, monkeypatch):
    run, staging, _ = _tool(tmp_path)
    d = _write_candidate(staging)
    (d / "__pycache__").mkdir()
    (d / "x.pyc").write_bytes(b"")
    _stub_gate(monkeypatch, _result(passed=True, returncode=0, pytest_exit=0))

    assert run("c")["passed"] is True


# --- 応答の決め方 -------------------------------------------------------------------

@pytest.mark.parametrize("configured,expected", [(300.0, 120.0), (5.0, 5.0)])
def test_the_time_limit_is_the_shorter_of_120_and_the_gate_setting(
        tmp_path, monkeypatch, configured, expected):
    settings = SETTINGS.model_copy(update={"plugin": SETTINGS.plugin.model_copy(
        update={"pytest_timeout_sec": configured})})
    run, staging, _ = _tool(tmp_path, settings=settings)
    _write_candidate(staging)
    calls = []
    _stub_gate(monkeypatch, _result(stop_reason="timeout", returncode=-1,
                                    pytest_exit=None), calls)

    out = run("c")

    assert calls[0][1].plugin.pytest_timeout_sec == expected
    assert out == {"passed": False, "stdout_tail": f"pytest timeout ({expected:g}s)",
                   "remaining_budget": {"self_tests": 11}}


@pytest.mark.parametrize("exc", [
    gate_mod.GateEnvironmentError(_SENTINEL), OSError(12, _SENTINEL),
    subprocess.TimeoutExpired(_SENTINEL, 5)])
def test_an_environment_failure_does_not_show_the_exception_text(
        tmp_path, monkeypatch, caplog, exc):
    run, staging, counters = _tool(tmp_path)
    _write_candidate(staging)
    _stub_gate(monkeypatch, exc)

    out = run("c")

    assert out["passed"] is False and out["fault"] == "harness", out
    assert out["stdout_tail"] == "pytest could not start"
    assert _SENTINEL in caplog.text
    assert _SENTINEL not in repr(out)
    assert counters.self_test_runs == 1


def test_a_snapshot_refusal_after_the_reservation_spends_the_run(tmp_path, monkeypatch):
    run, staging, counters = _tool(tmp_path)
    _write_candidate(staging)
    _stub_gate(monkeypatch, gate_mod.CandidateSnapshotError(_SENTINEL))

    out = run("c")

    assert out["passed"] is False and "fault" not in out and "error" not in out, out
    assert _SENTINEL not in repr(out)
    assert counters.self_test_runs == 1


@pytest.mark.parametrize("result,fault", [
    (dict(pytest_exit=1), "candidate"),
    (dict(pytest_exit=2, returncode=2), "candidate"),
    (dict(pytest_exit=None, returncode=1), None),
    (dict(pytest_exit=3, returncode=3), None),
    (dict(pytest_exit=1, hash_changed=True), None),
    (dict(pytest_exit=None, returncode=-1, stop_reason="output_limit"), None),
])
def test_the_fault_is_the_candidates_only_when_pytest_says_so(
        tmp_path, monkeypatch, result, fault):
    run, staging, _ = _tool(tmp_path)
    _write_candidate(staging)
    _stub_gate(monkeypatch, _result(**result))

    out = run("c")

    assert out["passed"] is False and out.get("fault") == fault, out


def test_the_reason_stays_at_the_end_of_a_long_output(tmp_path, monkeypatch):
    run, staging, _ = _tool(tmp_path)
    _write_candidate(staging)
    _stub_gate(monkeypatch, _result(
        stdout_tail="x" * 5000 + "\n[gate_pytest] output limit exceeded",
        returncode=-1, pytest_exit=None, stop_reason="output_limit"))

    out = run("c")

    assert len(out["stdout_tail"]) == 2000
    assert out["stdout_tail"].endswith("output limit exceeded")


def test_a_timeout_with_changed_files_says_both(tmp_path, monkeypatch):
    run, staging, _ = _tool(tmp_path)
    _write_candidate(staging)
    _stub_gate(monkeypatch, _result(
        returncode=-1, pytest_exit=None, stop_reason="timeout", hash_changed=True))

    out = run("c")

    assert out["stdout_tail"].startswith("pytest timeout"), out
    assert out["stdout_tail"].endswith("candidate files changed during the run"), out
    assert out["passed"] is False and out.get("fault") is None


# --- 本物の gate で、予約の後と試験の直後に差し替える ----------------------------------

def _delete(d):
    (d / "test_plugin.py").unlink()


def _to_device(d):
    (d / "plugin.py").unlink()
    (d / "plugin.py").symlink_to("/dev/zero")


def _to_fifo(d):
    (d / "config.yaml").unlink()
    os.mkfifo(d / "config.yaml")


def _to_huge(d):
    (d / "plugin.py").write_bytes(b"#" * (2 * 1024 * 1024))


@pytest.mark.skipif(not is_available(), reason="Landlock not available")
@pytest.mark.parametrize("tamper", [_delete, _to_device, _to_fifo, _to_huge])
@pytest.mark.parametrize("moment", ["reserved", "checked", "before_worker", "after_worker"])
def test_files_changed_during_the_self_test_are_a_fixed_failure(
        tmp_path, monkeypatch, tamper, moment):
    run, staging, counters = _tool(tmp_path)
    d = _write_candidate(staging)
    gate_mod._ensure_sample_passed(SETTINGS)
    real_reserve, real_run = counters.reserve_self_test, gate_mod._run_worker
    real_sample = gate_mod._ensure_sample_passed

    def reserve(*a, **k):
        out = real_reserve(*a, **k)
        tamper(d)
        return out

    def worker(*a, **k):
        if moment == "before_worker":
            tamper(d)
        out = real_run(*a, **k)
        if moment == "after_worker":
            tamper(d)
        return out

    def sample(*a, **k):
        real_sample(*a, **k)
        tamper(d)  # gate の構造の検査と、最初の hash の間

    if moment == "reserved":
        monkeypatch.setattr(counters, "reserve_self_test", reserve)
    elif moment == "checked":
        monkeypatch.setattr(gate_mod, "_ensure_sample_passed", sample)
    else:
        monkeypatch.setattr(gate_mod, "_run_worker", worker)

    out = run("c")

    assert out["passed"] is False and "error" not in out and "fault" not in out, out
    assert out["stdout_tail"].rstrip().endswith("rejecting"), out
    assert "Errno" not in out["stdout_tail"] and "/dev/zero" not in out["stdout_tail"]
    assert counters.self_test_runs == 1


# --- 候補の test を起動する場所は gate だけ -------------------------------------------

def _launch_sites() -> set[str]:
    root = _REPO_ROOT / "src" / "agentic_fx"
    sites = set()
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.List, ast.Tuple)):
                values = [e.value if isinstance(e, ast.Constant) else None
                          for e in node.elts]
                if (("-m", "pytest") in zip(values, values[1:])
                        or "agentic_fx.plugin.gate_pytest_worker" in values):
                    sites.add(str(path.relative_to(root)))
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("main", "console_main")
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "pytest"):
                sites.add(str(path.relative_to(root)))
    return sites


def test_candidate_tests_are_started_only_by_the_gate():
    # 旧い起動先の module は残っているが、起こす code が src に無いことで除く
    idle = "plugin/pytest_sandbox_entry.py"
    assert _launch_sites() - {idle} == {
        "plugin/gate_pytest.py", "plugin/gate_pytest_worker.py"}
    for path in (_REPO_ROOT / "src" / "agentic_fx").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + [getattr(node, "module", None)]
            elif isinstance(node, (ast.List, ast.Tuple)):
                names = [e.value for e in node.elts if isinstance(e, ast.Constant)]
            else:
                continue
            assert not any("pytest_sandbox_entry" in str(n) for n in names), path
