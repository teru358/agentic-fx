"""鍵 lifecycle: init / rotate / revoke と `.ready` の commit marker。"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentic_fx.ops import keys
from agentic_fx.ops.contracts import INITIAL_PRINCIPALS, Principal


def _root(tmp_path: Path, name: str = "root") -> Path:
    root = tmp_path / name
    (root / "data").mkdir(parents=True)
    return root


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def _token(directory: Path, principal: Principal) -> str:
    return (directory / keys.key_file_name(principal)).read_text().strip()


class Crash(Exception):
    pass


def _crash_at(step: str):
    def hook(name: str) -> None:
        if name == step:
            raise Crash(step)
    return hook


# ---------------------------------------------------------------- AC-27

def test_ac27_first_init_creates_instance_dir_0700_and_two_keys_and_ready_0600(tmp_path):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    assert directory == Path.home() / ".config" / "agentic-fx" / "api" / keys.instance_id(root)
    created = keys.initialize(directory, root=root)
    assert set(created) == set(INITIAL_PRINCIPALS)
    assert _mode(directory) == 0o700
    for principal in INITIAL_PRINCIPALS:
        path = directory / keys.key_file_name(principal)
        assert _mode(path) == 0o600
        token = _token(directory, principal)
        assert len(token) == 64 and int(token, 16) >= 0  # 256 bit
    assert _mode(directory / keys.READY_NAME) == 0o600
    ready = json.loads((directory / keys.READY_NAME).read_text())
    for principal in INITIAL_PRINCIPALS:
        entry = ready["principals"][principal.value]
        assert entry["state"] == "active" and entry["generation"] == 1
    loaded = keys.load_keyset(directory)
    for principal in INITIAL_PRINCIPALS:
        assert loaded.authenticate(_token(directory, principal)) is principal
    assert loaded.authenticate("0" * 64) is None
    assert loaded.authenticate("") is None


def test_ac27_keyset_holds_digests_not_plaintext(tmp_path):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    loaded = keys.load_keyset(directory)
    blob = repr(loaded) + repr(vars(loaded) if hasattr(loaded, "__dict__") else "")
    for slot in getattr(type(loaded), "__slots__", ()):
        blob += repr(getattr(loaded, slot))
    for principal in INITIAL_PRINCIPALS:
        assert _token(directory, principal) not in blob


def test_ac46_key_file_owned_by_another_uid_is_not_read(tmp_path, monkeypatch):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    fd = keys._open_dir(directory)
    try:
        actual = keys.os.fstat
        # 後片付けも os.fstat を使うので、差し替えはこの中だけにする
        with monkeypatch.context() as patched:
            patched.setattr(
                keys.os, "fstat",
                lambda opened: SimpleNamespace(
                    st_mode=actual(opened).st_mode,
                    st_uid=os.getuid() + 1),
            )
            with pytest.raises(OSError, match="key file check failed"):
                keys._read_checked(fd, keys.key_file_name(Principal.OPERATOR))
    finally:
        os.close(fd)


def test_ac27_roots_get_separate_key_dirs(tmp_path):
    first, second = _root(tmp_path, "a"), _root(tmp_path, "b")
    assert keys.instance_id(first) != keys.instance_id(second)
    keys.initialize(keys.key_dir(first), root=first)
    keys.initialize(keys.key_dir(second), root=second)
    a = _token(keys.key_dir(first), Principal.APPROVER)
    b = _token(keys.key_dir(second), Principal.APPROVER)
    assert a != b
    assert keys.load_keyset(keys.key_dir(second)).authenticate(a) is None


@pytest.mark.parametrize("step", ["key_written:operator", "key_linked:operator",
                                  "key_written:approver", "keys_dir_synced",
                                  "ready_written", "ready_renamed"])
def test_ac27_crashed_first_init_completes_only_the_missing_parts(tmp_path, step):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    with pytest.raises(Crash):
        keys.initialize(directory, root=root, hook=_crash_at(step))
    before = {}
    for principal in INITIAL_PRINCIPALS:
        path = directory / keys.key_file_name(principal)
        if path.exists():
            before[principal] = (path.read_bytes(), path.stat().st_mtime_ns)
    keys.initialize(directory, root=root)
    for principal, (content, mtime) in before.items():
        path = directory / keys.key_file_name(principal)
        assert path.read_bytes() == content
        assert path.stat().st_mtime_ns == mtime
    loaded = keys.load_keyset(directory)
    for principal in INITIAL_PRINCIPALS:
        assert loaded.authenticate(_token(directory, principal)) is principal
    leftovers = [p.name for p in directory.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == [] or all(name.startswith(".") for name in leftovers)


def test_ac27_missing_key_after_ready_is_not_completed_and_load_fails(tmp_path):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    (directory / keys.key_file_name(Principal.OPERATOR)).unlink()
    with pytest.raises(keys.KeySetError) as err:
        keys.load_keyset(directory)
    assert err.value.code == "key_missing"
    # init は .ready の後を補完しない
    with pytest.raises(keys.KeySetError):
        keys.initialize(directory, root=root)
    assert not (directory / keys.key_file_name(Principal.OPERATOR)).exists()


def test_ac27_digest_mismatch_after_ready_fails_closed(tmp_path):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    path = directory / keys.key_file_name(Principal.APPROVER)
    path.write_text("f" * 64 + "\n")
    with pytest.raises(keys.KeySetError) as err:
        keys.load_keyset(directory)
    assert err.value.code == "digest_mismatch"


def test_ac27_key_commands_refuse_while_instance_running(tmp_path, capsys):
    from agentic_fx.store.instance_lock import acquire_instance_lock
    root = _root(tmp_path)
    assert keys.run_keys_command(root, "init") == 0
    directory = keys.key_dir(root)
    snapshot = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in directory.iterdir()}
    held = acquire_instance_lock(root / "data")
    try:
        for action, principal in (("init", None), ("rotate", "operator"),
                                  ("revoke", "approver")):
            assert keys.run_keys_command(root, action, principal) == 1
    finally:
        held.close()
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
            for p in directory.iterdir()} == snapshot


@pytest.mark.parametrize("bad_home", ["/etc", "/proc", "venv"])
def test_ac27_ac5_invalid_token_dir_is_never_created(tmp_path, monkeypatch, bad_home):
    root = _root(tmp_path)
    home = sys.prefix if bad_home == "venv" else bad_home
    monkeypatch.setenv("HOME", home)
    directory = keys.key_dir(root)
    with pytest.raises(keys.KeySetError) as err:
        keys.check_token_dir(directory, root=root)
    assert err.value.code == "token_dir_in_sandbox"
    assert keys.run_keys_command(root, "init") == 1
    assert not directory.exists()


def test_ac5_token_dir_under_worker_allowlist_is_rejected(tmp_path):
    root = _root(tmp_path)
    import agentic_fx
    code_root = Path(agentic_fx.__file__).resolve().parent
    for inside in (code_root / "x", root / "plugins" / "k", Path("/usr/lib/afx-keys"),
                   Path("/dev/afx")):
        with pytest.raises(keys.KeySetError) as err:
            keys.check_token_dir(inside, root=root)
        assert err.value.code == "token_dir_in_sandbox"
    keys.check_token_dir(keys.key_dir(root), root=root)


def test_ac27_service_and_manual_init_share_one_generator(tmp_path, monkeypatch):
    calls = []
    original = keys.new_token

    def spy() -> str:
        calls.append(1)
        return original()

    monkeypatch.setattr(keys, "new_token", spy)
    root = _root(tmp_path)
    assert keys.run_keys_command(root, "init") == 0
    assert len(calls) == 2
    other = _root(tmp_path, "other")
    keys.ensure_initialized(keys.key_dir(other), root=other)
    assert len(calls) == 4


# ---------------------------------------------------------------- AC-6

def test_ac6_world_readable_key_disables_only_that_principal(tmp_path):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    os.chmod(directory / keys.key_file_name(Principal.OPERATOR), 0o644)
    loaded = keys.load_keyset(directory)
    assert loaded.authenticate(_token(directory, Principal.OPERATOR)) is None
    assert loaded.authenticate(_token(directory, Principal.APPROVER)) is Principal.APPROVER
    assert Principal.OPERATOR in loaded.disabled


def test_ac6_symlinked_key_is_not_followed(tmp_path):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    real = directory / keys.key_file_name(Principal.OPERATOR)
    token = real.read_text().strip()
    outside = tmp_path / "outside.token"
    outside.write_text(token + "\n")
    os.chmod(outside, 0o600)
    real.unlink()
    real.symlink_to(outside)
    loaded = keys.load_keyset(directory)
    assert loaded.authenticate(token) is None


def test_ac6_key_dir_with_wrong_mode_fails(tmp_path):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    os.chmod(directory, 0o755)
    with pytest.raises(keys.KeySetError) as err:
        keys.load_keyset(directory)
    assert err.value.code == "key_dir_invalid"


# ---------------------------------------------------------------- AC-46

_ROTATE_STEPS = ["preparing:written", "preparing:renamed", "preparing:dir_synced",
                 "key:written", "key:renamed", "key:dir_synced",
                 "ready:written", "ready:renamed", "ready:dir_synced"]


@pytest.mark.parametrize("step", _ROTATE_STEPS)
def test_ac46_rotate_crash_points_never_reenable_old_token(tmp_path, step):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    old = _token(directory, Principal.OPERATOR)
    with pytest.raises(Crash):
        keys.rotate(directory, Principal.OPERATOR, hook=_crash_at(step))
    try:
        loaded = keys.load_keyset(directory)
    except keys.KeySetError as err:
        assert err.code == "ready_not_committed"
    else:
        if step in ("ready:renamed", "ready:dir_synced"):
            # commit 済み (dir fsync の前後どちらで落ちても): 新世代だけが有効
            assert loaded.authenticate(old) is None
            assert loaded.authenticate(_token(directory, Principal.OPERATOR)) \
                is Principal.OPERATOR
            return
        # preparing の commit 前に落ちた: rotate は始まっておらず旧鍵のまま
        assert step == "preparing:written"
        assert loaded.authenticate(old) is Principal.OPERATOR
    # 同じ command の再実行で完了させる
    keys.rotate(directory, Principal.OPERATOR)
    loaded = keys.load_keyset(directory)
    new = _token(directory, Principal.OPERATOR)
    assert new != old
    assert loaded.authenticate(old) is None
    assert loaded.authenticate(new) is Principal.OPERATOR
    ready = json.loads((directory / keys.READY_NAME).read_text())
    assert ready["principals"]["operator"] == {
        "generation": 2, "state": "active",
        "sha256": ready["principals"]["operator"]["sha256"]}


@pytest.mark.parametrize("operation", ["rotate", "revoke"])
def test_ac46_commit_rename_is_followed_by_a_directory_fsync_before_the_hook(
        tmp_path, monkeypatch, operation):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    events: list[str] = []
    real_fsync = os.fsync

    def spy(fd):
        events.append("dir_fsync" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file_fsync")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy)
    getattr(keys, operation)(directory, Principal.OPERATOR, hook=events.append)
    renamed = events.index("ready:renamed")
    synced = events.index("ready:dir_synced")
    assert "dir_fsync" in events[renamed:synced]


def test_ac46_rotate_then_only_new_token_succeeds(tmp_path):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    old_approver = _token(directory, Principal.APPROVER)
    old_operator = _token(directory, Principal.OPERATOR)
    keys.rotate(directory, Principal.APPROVER)
    loaded = keys.load_keyset(directory)
    assert loaded.authenticate(old_approver) is None
    assert loaded.authenticate(_token(directory, Principal.APPROVER)) is Principal.APPROVER
    assert loaded.authenticate(old_operator) is Principal.OPERATOR


_REVOKE_STEPS = ["preparing:written", "preparing:renamed", "preparing:dir_synced",
                 "tombstone:written", "tombstone:renamed", "tombstone:dir_synced",
                 "ready:written", "ready:renamed", "ready:dir_synced"]


@pytest.mark.parametrize("step", _REVOKE_STEPS)
def test_ac46_revoke_crash_points_and_completion(tmp_path, step):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    old = _token(directory, Principal.APPROVER)
    with pytest.raises(Crash):
        keys.revoke(directory, Principal.APPROVER, hook=_crash_at(step))
    try:
        loaded = keys.load_keyset(directory)
    except keys.KeySetError as err:
        assert err.code == "ready_not_committed"
    else:
        assert step in ("preparing:written", "ready:renamed", "ready:dir_synced")
        assert (loaded.authenticate(old) is Principal.APPROVER) == (
            step == "preparing:written")
    keys.revoke(directory, Principal.APPROVER)
    loaded = keys.load_keyset(directory)
    assert loaded.authenticate(old) is None
    assert Principal.APPROVER in loaded.disabled
    assert old not in (directory / keys.key_file_name(Principal.APPROVER)).read_text()
    # 既に revoked の revoke は同じ状態を返す
    ready_before = (directory / keys.READY_NAME).read_bytes()
    keys.revoke(directory, Principal.APPROVER)
    assert (directory / keys.READY_NAME).read_bytes() == ready_before


def test_ac46_revoked_principal_can_be_reissued_by_rotate(tmp_path):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    keys.revoke(directory, Principal.OPERATOR)
    keys.rotate(directory, Principal.OPERATOR)
    loaded = keys.load_keyset(directory)
    assert loaded.authenticate(_token(directory, Principal.OPERATOR)) is Principal.OPERATOR


def test_ac46_owner_or_mode_violation_in_ready_is_not_accepted(tmp_path):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    os.chmod(directory / keys.READY_NAME, 0o644)
    with pytest.raises(keys.KeySetError) as err:
        keys.load_keyset(directory)
    assert err.value.code == "ready_invalid"


def test_ac46_symlinked_ready_is_not_followed(tmp_path):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    ready = directory / keys.READY_NAME
    copy = tmp_path / "ready.copy"
    copy.write_bytes(ready.read_bytes())
    os.chmod(copy, 0o600)
    ready.unlink()
    ready.symlink_to(copy)
    with pytest.raises(keys.KeySetError) as err:
        keys.load_keyset(directory)
    assert err.value.code == "ready_invalid"


def test_ac46_keys_cli_rotate_and_revoke_via_entry(tmp_path, monkeypatch, capsys):
    from agentic_fx.entry import main
    root = _root(tmp_path)
    monkeypatch.chdir(root)
    assert main(["keys", "init"]) == 0
    directory = keys.key_dir(root)
    old = _token(directory, Principal.OPERATOR)
    assert main(["keys", "rotate", "operator"]) == 0
    assert _token(directory, Principal.OPERATOR) != old
    assert main(["keys", "revoke", "approver"]) == 0
    loaded = keys.load_keyset(directory)
    assert Principal.APPROVER in loaded.disabled
    out = capsys.readouterr()
    assert old not in out.out + out.err
    assert _token(directory, Principal.OPERATOR) not in out.out + out.err
    with pytest.raises(SystemExit):
        main(["keys", "rotate", "nobody"])


def test_keys_cli_does_not_load_dotenv(tmp_path, monkeypatch):
    from agentic_fx import config as config_mod
    from agentic_fx.entry import main
    root = _root(tmp_path)
    (root / ".env").write_text("AFX_KEYS_PROBE=1\n")
    monkeypatch.chdir(root)
    called = []
    monkeypatch.setattr(config_mod, "load_env_file", lambda *a: called.append(a))
    monkeypatch.delenv("AFX_KEYS_PROBE", raising=False)
    assert main(["keys", "init"]) == 0
    assert called == [] and "AFX_KEYS_PROBE" not in os.environ


def test_ac27_first_init_leaves_only_the_two_keys_and_ready(tmp_path):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    assert sorted(os.listdir(directory)) == sorted(
        [keys.READY_NAME] + [keys.key_file_name(p) for p in INITIAL_PRINCIPALS])


def test_ac46_key_dir_owned_by_another_uid_is_refused(tmp_path, monkeypatch):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    actual = keys.os.fstat

    def fstat(opened):
        st = actual(opened)
        if not stat.S_ISDIR(st.st_mode):
            return st
        return SimpleNamespace(st_mode=st.st_mode, st_uid=os.getuid() + 1)

    with monkeypatch.context() as patched:
        patched.setattr(keys.os, "fstat", fstat)
        with pytest.raises(keys.KeySetError) as err:
            keys.load_keyset(directory)
    assert err.value.code == "key_dir_invalid"


@pytest.mark.parametrize("mode", [0o711, 0o750, 0o500], ids=["0711", "0750", "0500"])
def test_ac6_key_dir_mode_other_than_0700_fails(tmp_path, mode):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    os.chmod(directory, mode)
    try:
        with pytest.raises(keys.KeySetError) as err:
            keys.load_keyset(directory)
        assert err.value.code == "key_dir_invalid"
    finally:
        os.chmod(directory, 0o700)


@pytest.mark.parametrize("tamper", ["state", "generation", "extra_principal", "version"])
def test_ac46_ready_with_unexpected_content_is_refused(tmp_path, tamper):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    path = directory / keys.READY_NAME
    ready = json.loads(path.read_text())
    operator = ready["principals"]["operator"]
    if tamper == "state":
        operator["state"] = "enabled"
    elif tamper == "generation":
        operator["generation"] = "1"
    elif tamper == "extra_principal":
        ready["principals"]["intruder"] = dict(operator)
    else:
        ready["version"] = keys.READY_VERSION + 1
    path.write_text(json.dumps(ready))
    assert _mode(path) == 0o600
    with pytest.raises(keys.KeySetError) as err:
        keys.load_keyset(directory)
    assert err.value.code == "ready_invalid"


def test_ac46_rotate_does_not_take_over_an_unfinished_revoke(tmp_path):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    old = _token(directory, Principal.APPROVER)
    with pytest.raises(Crash):
        keys.revoke(directory, Principal.APPROVER, hook=_crash_at("tombstone:renamed"))
    with pytest.raises(keys.KeySetError) as err:
        keys.rotate(directory, Principal.APPROVER)
    assert err.value.code == "invalid_state"
    keys.revoke(directory, Principal.APPROVER)
    loaded = keys.load_keyset(directory)
    assert Principal.APPROVER in loaded.disabled
    assert loaded.authenticate(old) is None


def _dir_snapshot(directory: Path) -> dict:
    snap = {}
    for p in sorted(directory.iterdir()):
        st = p.lstat()
        snap[p.name] = (st.st_mtime_ns, st.st_size, p.read_bytes() if p.is_file() else None)
    return snap


@pytest.mark.parametrize("step", ["key:written", "key:renamed"])
def test_ac46_revoke_does_not_take_over_an_unfinished_rotate(tmp_path, step):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys.initialize(directory, root=root)
    old = _token(directory, Principal.APPROVER)
    with pytest.raises(Crash):
        keys.rotate(directory, Principal.APPROVER, hook=_crash_at(step))
    before = _dir_snapshot(directory)
    with pytest.raises(keys.KeySetError) as err:
        keys.revoke(directory, Principal.APPROVER)
    assert err.value.code == "invalid_state"
    assert _dir_snapshot(directory) == before
    keys.rotate(directory, Principal.APPROVER)
    loaded = keys.load_keyset(directory)
    assert loaded.authenticate(_token(directory, Principal.APPROVER)) is Principal.APPROVER
    assert loaded.authenticate(old) is None


# ------------------------------------------------- 強制終了で残る一時 file

_CRASH_CHILD = """
import os, sys
from agentic_fx.ops import keys
from agentic_fx.ops.contracts import Principal
directory, root, op, step = sys.argv[1:5]
def hook(name):
    if name == step:
        os._exit(9)
if op == "init":
    keys.initialize(directory, root=root, hook=hook)
else:
    getattr(keys, op)(directory, Principal.APPROVER, hook=hook)
"""

_HEX = "0123456789abcdef" * 2


def _crash_child(tmp_path: Path, directory: Path, root: Path, op: str, step: str):
    # 子の操作は dir の file を消すので、実の鍵 dir でないことを先に確かめる。
    assert directory.resolve().is_relative_to(tmp_path.resolve())
    env = {**os.environ, "HOME": str(tmp_path / "home"),
           "XDG_CONFIG_HOME": str(tmp_path / "home" / ".config")}
    done = subprocess.run(
        [sys.executable, "-c", _CRASH_CHILD, str(directory), str(root), op, step],
        env=env, capture_output=True, timeout=60)
    assert done.returncode == 9, done.stderr.decode()


def _temps(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p.name.endswith(".tmp"))


def _snapshot(directory: Path) -> dict:
    return {p.name: (p.lstat().st_mode, p.lstat().st_mtime_ns,
                     p.read_bytes() if p.is_file() else None)
            for p in directory.iterdir()}


@pytest.mark.parametrize("op, step", [
    ("init", "key_written:operator"),
    ("init", "key_linked:operator"),
    ("init", "ready_written"),
    ("rotate", "preparing:written"),
    ("rotate", "key:written"),
    ("rotate", "ready:written"),
    ("revoke", "tombstone:written"),
])
def test_next_operation_removes_temp_left_by_hard_crash(tmp_path, op, step):
    root = _root(tmp_path)
    directory = tmp_path / "keys"
    if op != "init":
        keys.initialize(directory, root=root)
    _crash_child(tmp_path, directory, root, op, step)
    assert len(_temps(directory)) == 1

    if op == "init":
        keys.initialize(directory, root=root)
    else:
        getattr(keys, op)(directory, Principal.APPROVER)

    assert _temps(directory) == []
    keys.load_keyset(directory)


def _leftover_dir(tmp_path: Path) -> tuple[Path, Path]:
    root = _root(tmp_path)
    directory = tmp_path / "keys"
    keys.initialize(directory, root=root)
    assert directory.resolve().is_relative_to(tmp_path.resolve())
    return root, directory


def test_cleanup_keeps_everything_that_is_not_its_own_temp(tmp_path):
    _, directory = _leftover_dir(tmp_path)
    ours = [f".operator.token.{_HEX}.tmp", f"..ready.{_HEX}.tmp",
            f".ops-web-write.token.{_HEX}.tmp"]
    kept = [f".other.token.{_HEX}.tmp", f".operator.token.{_HEX[:-1]}.tmp",
            f".operator.token.{_HEX}0.tmp", f".operator.token.{_HEX.upper()}.tmp",
            f"operator.token.{_HEX}.tmp", f".operator.token.{_HEX}.tmp.bak",
            f".operatorXtoken.{_HEX}.tmp", "notes.tmp"]
    for name in ours + kept:
        (directory / name).write_text("x")
    outside = tmp_path / "outside"
    outside.write_text("keep")
    link = f".approver.token.{_HEX}.tmp"
    (directory / link).symlink_to(outside)
    folder = f".{Principal.OPS_BOT.value}.token.{_HEX}.tmp"
    (directory / folder).mkdir()

    keys.rotate(directory, Principal.APPROVER)

    names = set(os.listdir(directory))
    assert names.isdisjoint(ours)
    assert names >= {*kept, link, folder}
    assert outside.read_text() == "keep"


def test_cleanup_keeps_temp_owned_by_another_uid(tmp_path, monkeypatch):
    _, directory = _leftover_dir(tmp_path)
    theirs = f".operator.token.{_HEX}.tmp"
    (directory / theirs).write_text("x")
    actual = os.stat

    def stat_as_other(path, *args, **kwargs):
        st = actual(path, *args, **kwargs)
        if path != theirs:
            return st
        return SimpleNamespace(st_mode=st.st_mode, st_uid=os.getuid() + 1)

    with monkeypatch.context() as patch:
        patch.setattr(keys.os, "stat", stat_as_other)
        keys.rotate(directory, Principal.APPROVER)

    assert (directory / theirs).exists()


@pytest.mark.parametrize("call, code", [
    (lambda d: keys.enroll(d, Principal.OPS_WEB_WRITE), "principal_retired"),
    (lambda d: keys.rotate(d, Principal.OPS_BOT), "not_enrolled"),
    (lambda d: keys.enroll(d, Principal.APPROVER), None),
])
def test_refused_or_noop_change_leaves_dir_untouched(tmp_path, call, code):
    _, directory = _leftover_dir(tmp_path)
    (directory / f".operator.token.{_HEX}.tmp").write_text("x")
    before = _snapshot(directory)

    if code is None:
        assert call(directory) is False
    else:
        with pytest.raises(keys.KeySetError) as err:
            call(directory)
        assert err.value.code == code

    assert _snapshot(directory) == before


def test_invalid_state_and_other_residue_leave_dir_untouched(tmp_path):
    _, directory = _leftover_dir(tmp_path)
    keys.revoke(directory, Principal.APPROVER)
    (directory / f".operator.token.{_HEX}.tmp").write_text("x")
    before = _snapshot(directory)
    with pytest.raises(keys.KeySetError) as err:
        keys.enroll(directory, Principal.APPROVER)
    assert err.value.code == "invalid_state"
    assert _snapshot(directory) == before

    with pytest.raises(Crash):
        keys.rotate(directory, Principal.APPROVER, hook=_crash_at("preparing:renamed"))
    (directory / f".operator.token.{_HEX}.tmp").write_text("x")
    before = _snapshot(directory)
    with pytest.raises(keys.KeySetError) as err:
        keys.rotate(directory, Principal.OPERATOR)
    assert err.value.code == "invalid_state"
    assert _snapshot(directory) == before


def test_initialized_dir_is_not_cleaned_by_startup(tmp_path):
    root, directory = _leftover_dir(tmp_path)
    (directory / f".operator.token.{_HEX}.tmp").write_text("x")
    before = _snapshot(directory)
    assert keys.initialize(directory, root=root) == []
    assert _snapshot(directory) == before


def test_first_creation_that_is_refused_keeps_the_leftover(tmp_path):
    root = _root(tmp_path)
    directory = keys.key_dir(root)
    keys._make_dirs(directory)
    leftover = directory / (".operator.token." + "a" * 32 + ".tmp")
    leftover.write_bytes(b"x")
    leftover.chmod(0o600)
    bad = directory / keys.key_file_name(Principal.OPERATOR)
    bad.write_bytes(b"not a key")
    bad.chmod(0o600)
    with pytest.raises(keys.KeySetError) as err:
        keys.initialize(directory, root=root)
    assert err.value.code == "key_file_invalid"
    assert leftover.exists()
    bad.unlink()
    keys.initialize(directory, root=root)
    assert not leftover.exists()
