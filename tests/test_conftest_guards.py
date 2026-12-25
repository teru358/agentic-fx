"""検収是正 C3 (test-hygiene 設計書 2026-09-12):
`tests/conftest.py::_new_untracked` の単体 pin。

`_guard_repo_root_has_no_new_untracked_files` は元々 `before != after` で
判定していたため、テスト中に untracked ファイルが**減った**場合にも
fail していた (文言「新規…残った」と矛盾する偽陽性)。判定本体を
`_new_untracked(before, after)` として切り出し、ここで単体検証する。
"""
from __future__ import annotations

from tests.conftest import _logs_dir_leaked, _new_untracked, _top_level_untracked


def test_new_untracked_returns_empty_set_when_a_file_is_removed():
    """減少ケース (before にあり after に無い) は「新規」ではないので
    空集合になる — before != after の旧判定はここで誤って fail していた。"""
    before = {"a.txt", "b.txt"}
    after = {"a.txt"}
    assert _new_untracked(before, after) == set()


def test_new_untracked_returns_added_names_only():
    before = {"a.txt"}
    after = {"a.txt", "b.txt"}
    assert _new_untracked(before, after) == {"b.txt"}


def test_new_untracked_returns_empty_set_when_unchanged():
    before = {"a.txt"}
    after = {"a.txt"}
    assert _new_untracked(before, after) == set()


def test_new_untracked_handles_simultaneous_add_and_remove():
    """同時に増減した場合は「増えた分」だけを見る — 減った分は無視する。"""
    before = {"a.txt", "b.txt"}
    after = {"a.txt", "c.txt"}
    assert _new_untracked(before, after) == {"c.txt"}


def test_new_untracked_is_empty_when_either_side_is_none():
    """git が使えず検査不能 (`_sig` が `None` を返す) な場合は「検査対象
    外」— 空集合を返し、呼び出し側で fail させない。"""
    assert _new_untracked(None, {"a.txt"}) == set()
    assert _new_untracked({"a.txt"}, None) == set()
    assert _new_untracked(None, None) == set()


# --- ローカル 1 周目 pin (P1, test-hygiene 2026-09-12):
# `_top_level_untracked` の porcelain 解析 pin ------------------------

def test_top_level_untracked_excludes_subdirectory_entries():
    """サブディレクトリ配下の untracked (`??` 行の path に `/` を含む)
    は非再帰の対象外 — 意図した一時ファイルまで拾って過検出にしない。"""
    assert _top_level_untracked("?? sub/x.txt\n") == set()


def test_top_level_untracked_unquotes_and_includes_quoted_non_ascii_path():
    """git がクォートした path (空白・非 ASCII を含む場合) は前後の
    クォートだけを外して top-level エントリとして含める。"""
    assert _top_level_untracked('?? "日本 語.txt"\n') == {"日本 語.txt"}


def test_top_level_untracked_excludes_tracked_changes_and_ignored_paths():
    """`??` (untracked) 以外の行 — 追跡済みファイルへの変更 (` M`) や
    `.gitignore` 済み (`!!`、`--ignored=` 指定時のみ現れる) — は対象外。"""
    porcelain = " M tracked.py\n!! ignored\n"
    assert _top_level_untracked(porcelain) == set()


def test_top_level_untracked_includes_new_top_level_directory():
    """`?? newdir/` (新規ディレクトリそのもの、末尾 `/` のみで内部の `/`
    を含まない) は top-level エントリとして含める。"""
    assert _top_level_untracked("?? newdir/\n") == {"newdir/"}


# --- フルスイート是正 (test-hygiene 2026-09-12): `_logs_dir_leaked` pin
# (`logs/mission-transcripts` の親 `logs/` が session 開始前に無かった
# のに残った、という .gitignore 済みで git status に出ない残骸クラス) --

def test_logs_dir_leaked_true_when_absent_before_and_present_after():
    assert _logs_dir_leaked(existed_before=False, exists_after=True) is True


def test_logs_dir_leaked_false_when_already_existed_before():
    """元々 `logs/` があった環境 (既存リポジトリでの継続実行等) では、
    session 後に存在していても「新規に残った」わけではないので False。"""
    assert _logs_dir_leaked(existed_before=True, exists_after=True) is False


def test_logs_dir_leaked_false_when_absent_both_before_and_after():
    assert _logs_dir_leaked(existed_before=False, exists_after=False) is False


def test_logs_dir_leaked_false_when_removed_during_session():
    """稀だが元々あったものが session 中に消えたケースは「残骸」ではない
    ので False (この guard の対象外 — 別の懸念)。"""
    assert _logs_dir_leaked(existed_before=True, exists_after=False) is False


def test_home_and_xdg_config_point_away_from_the_real_user_home():
    """全スイートで HOME / XDG_CONFIG_HOME は一時 dir を指す。実 home に鍵や設定を
    書くテストがあっても、書込み先は一時 dir に逸れる。"""
    import os
    import pwd
    from pathlib import Path

    from agentic_fx.ops.keys import key_dir

    real = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    home = Path.home().resolve()
    assert home != real and not home.is_relative_to(real)
    assert Path(os.environ["XDG_CONFIG_HOME"]).resolve().is_relative_to(home)
    assert not key_dir(Path("/nonexistent-root")).resolve().is_relative_to(real)


def test_real_config_signature_detects_creation_and_change(tmp_path):
    from tests.conftest import _tree_signature

    target = tmp_path / "agentic-fx"
    absent = _tree_signature(target)
    target.mkdir()
    created = _tree_signature(target)
    (target / "api").mkdir()
    (target / "api" / "operator.token").write_text("x")
    changed = _tree_signature(target)
    assert absent is None and created is not None
    assert len({absent, created, changed}) == 3


def _run_inner_pytest(tmp_path, files: dict[str, str], *args: str):
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    inner = tmp_path / "inner"
    inner.mkdir()
    (inner / "conftest.py").write_text(
        "from tests.conftest import (pytest_addoption, pytest_collectreport,\n"
        "                            pytest_runtest_logreport, pytest_sessionfinish)\n")
    for name, body in files.items():
        (inner / name).write_text(body)
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(repo), "HOME": str(tmp_path)}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "--rootdir", str(inner), "-c", "/dev/null", *args],
        cwd=inner, env=env, capture_output=True, text=True, timeout=120)


_PASSING = "def test_ok():\n    assert True\n"
_MODULE_SKIP = "import pytest\npytest.skip('no env', allow_module_level=True)\n"


def test_fail_on_skip_counts_a_module_level_skip(tmp_path):
    proc = _run_inner_pytest(
        tmp_path, {"test_a.py": _PASSING, "test_b.py": _MODULE_SKIP}, "--fail-on-skip")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "test_b.py" in proc.stdout


def test_module_level_skip_is_green_without_the_option(tmp_path):
    proc = _run_inner_pytest(tmp_path, {"test_a.py": _PASSING, "test_b.py": _MODULE_SKIP})
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_fail_on_skip_keeps_a_non_zero_exit_status(tmp_path):
    proc = _run_inner_pytest(tmp_path, {"test_b.py": _MODULE_SKIP}, "--fail-on-skip")
    assert proc.returncode == 5, proc.stdout + proc.stderr


def test_a_deleted_tmp_dir_name_is_not_used_again(tmp_path_factory):
    first = tmp_path_factory.mktemp("reuse")
    first.rmdir()
    second = tmp_path_factory.mktemp("reuse")
    assert second != first and second.is_dir()
    assert tmp_path_factory.mktemp("reuse") not in (first, second)
