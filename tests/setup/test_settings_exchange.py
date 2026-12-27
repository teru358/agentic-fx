"""設定 file の交換。本物の file system と本物の renameat2 で確かめる。"""
from __future__ import annotations

import errno
import os
import stat

import pytest

from agentic_fx.setup import settings_exchange as X

BASE, CANDIDATE, HUMAN = b"base: 1\n", b"candidate: 2\n", b"human: 3\n"
KEPT = "settings.yaml.apply-7"


@pytest.fixture
def path(tmp_path):
    target = tmp_path / "settings.yaml"
    target.write_bytes(BASE)
    target.chmod(0o640)
    return target


def swap(path, **kw):
    return X.swap_in(path, CANDIDATE, base_sha256=X.digest(BASE), request_id=7, **kw)


def files(path):
    return {item.name: item.read_bytes() for item in path.parent.iterdir()}


def racing(path, *, before=None, after=None, second=None):
    """1 回目の交換の直前・直後と、2 回目の直前に人の保存を差し込む。"""
    calls = []

    def exchange(dir_fd, first, other):
        calls.append(1)
        if len(calls) == 1 and before:
            before()
        if len(calls) == 2 and second:
            second()
        X.rename_exchange(dir_fd, first, other)
        if len(calls) == 1 and after:
            after()
    exchange.calls = calls
    return exchange


def save(path, data=HUMAN):
    """editor の保存と同じく、別の inode で置き換える。"""
    def run():
        temporary = path.parent / "editor.tmp"
        temporary.write_bytes(data)
        os.replace(temporary, path)
    return run


def test_swap_keeps_the_original_and_its_mode(path):
    assert swap(path) == X.Swap("exchanged", KEPT)
    assert files(path) == {"settings.yaml": CANDIDATE, KEPT: BASE}
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_file_changed_before_the_swap_is_left_alone(path):
    path.write_bytes(HUMAN)
    assert swap(path) == X.Swap("changed")
    assert files(path) == {"settings.yaml": HUMAN}


def test_missing_file_is_a_change(path):
    path.unlink()
    assert swap(path) == X.Swap("changed")
    assert files(path) == {}


def test_edit_between_check_and_exchange_is_put_back(path):
    exchange = racing(path, before=save(path))
    assert swap(path, exchange=exchange) == X.Swap("changed")
    assert files(path) == {"settings.yaml": HUMAN}


def test_edits_on_both_sides_of_the_exchange_both_survive(path):
    exchange = racing(path, before=save(path), after=save(path, b"human: 4\n"))
    assert swap(path, exchange=exchange) == X.Swap("changed", KEPT)
    assert files(path) == {"settings.yaml": b"human: 4\n", KEPT: HUMAN}
    assert len(exchange.calls) == 1


def test_edit_during_put_back_survives(path):
    exchange = racing(path, before=save(path), second=save(path, b"human: 4\n"))
    assert swap(path, exchange=exchange) == X.Swap("changed", KEPT)
    assert files(path) == {"settings.yaml": HUMAN, KEPT: b"human: 4\n"}


def test_failed_exchange_leaves_nothing(path):
    def broken(*_args):
        raise OSError(errno.EINVAL, "no")
    assert swap(path, exchange=broken) == X.Swap("failed")
    assert files(path) == {"settings.yaml": BASE}


def test_failed_put_back_names_the_kept_file(path):
    calls = []

    def exchange(dir_fd, first, other):
        calls.append(1)
        if len(calls) == 2:
            raise OSError(errno.EIO, "no")
        save(path)()
        X.rename_exchange(dir_fd, first, other)
    assert swap(path, exchange=exchange) == X.Swap("changed", KEPT)
    assert files(path) == {"settings.yaml": CANDIDATE, KEPT: HUMAN}


def test_existing_alias_is_never_overwritten(path):
    (path.parent / KEPT).write_bytes(HUMAN)
    assert swap(path) == X.Swap("failed", KEPT)
    assert files(path) == {"settings.yaml": BASE, KEPT: HUMAN}


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory", "fifo"])
def test_unusual_files_are_refused(path, kind):
    real = path.parent / "real.yaml"
    path.rename(real)
    if kind == "symlink":
        path.symlink_to(real)
    elif kind == "hardlink":
        os.link(real, path)
    elif kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    if kind in ("symlink", "hardlink"):
        assert X.read_settings(path) == BASE, "読むだけなら、起動と同じに読める"
    else:
        with pytest.raises(OSError):
            X.read_settings(path)
    assert X.check_supported(path) is False
    assert swap(path) == X.Swap("failed")
    assert real.read_bytes() == BASE
    assert {item.name for item in path.parent.iterdir()} == {"settings.yaml", "real.yaml"}


def test_a_file_of_another_user_is_read_but_not_exchanged(path, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: path.stat().st_uid + 1)
    assert X.read_settings(path) == BASE
    assert X.check_supported(path) is False and swap(path) == X.Swap("failed")


def test_a_settings_file_over_the_limit_is_not_read(path, monkeypatch):
    monkeypatch.setattr(X, "MAX_BYTES", len(BASE) - 1)
    with pytest.raises(X.SettingsUnreadable):
        X.read_settings(path)


def test_support_probe_leaves_no_file(path):
    assert X.check_supported(path) is True

    def broken(*_args):
        raise OSError(errno.EINVAL, "no")
    assert X.check_supported(path, exchange=broken) is False
    assert files(path) == {"settings.yaml": BASE}


def test_swap_out_restores_only_an_untouched_candidate(path):
    swap(path)
    assert X.swap_out(path, candidate_sha256=X.digest(CANDIDATE), request_id=7) is None
    assert files(path) == {"settings.yaml": BASE}

    swap(path)
    save(path)()
    assert X.swap_out(path, candidate_sha256=X.digest(CANDIDATE), request_id=7) == KEPT
    assert files(path) == {"settings.yaml": HUMAN, KEPT: BASE}


def test_settle_removes_only_known_content(path):
    swap(path)
    known = {X.digest(BASE), X.digest(CANDIDATE)}
    (path.parent / KEPT).write_bytes(HUMAN)  # 開いたままの editor が元の inode へ書いた形
    assert X.settle_kept(path, request_id=7, removable=known) == KEPT
    (path.parent / KEPT).write_bytes(BASE)
    assert X.settle_kept(path, request_id=7, removable=known) is None
    assert files(path) == {"settings.yaml": CANDIDATE}
    assert X.settle_kept(path, request_id=7, removable=known) is None
