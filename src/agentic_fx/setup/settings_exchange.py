"""設定 file を候補と入れ替える。どの時点で人が保存しても、その内容を消さない。

候補を同じ dir の別名に書き、2 つの名前を 1 回の操作 (`renameat2` の `RENAME_EXCHANGE`) で
交換する。元の file は別名の側に残るので、照合と交換の間の保存も失われない。
別名は依頼の id から決まり、起動後の始末もその名前だけを見る。
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import secrets
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

SETTINGS_NAME = "settings.yaml"
#: 設定 file として読む上限。候補を行に持つので、際限なく大きいものは扱わない
MAX_BYTES = 1024 * 1024
_RENAME_EXCHANGE = 2


class SettingsUnreadable(OSError):
    """通常の file でないか、大きすぎる。"""


class ExchangeUnsupported(OSError):
    """この file か file system では、入れ替えられない。"""


@dataclass(frozen=True)
class Swap:
    """`kept` は、人の編集か元の file が残っている別名 (無ければ None)。"""
    status: Literal["exchanged", "changed", "failed"]
    kept: str | None = None


def digest(data: bytes | str) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


def kept_name(request_id: int) -> str:
    return f"{SETTINGS_NAME}.apply-{int(request_id)}"


def rename_exchange(dir_fd: int, first: str, second: str) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        call = libc.renameat2
    except AttributeError:
        raise ExchangeUnsupported("renameat2 is missing") from None
    call.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    call.restype = ctypes.c_int
    if call(dir_fd, os.fsencode(first), dir_fd, os.fsencode(second), _RENAME_EXCHANGE) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


@contextmanager
def _directory(path: Path) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        yield fd
    finally:
        os.close(fd)


def _read_all(fd: int) -> tuple[bytes, os.stat_result]:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise SettingsUnreadable("not a regular file")
    chunks, size = [], 0
    while chunk := os.read(fd, 65536):
        chunks.append(chunk)
        size += len(chunk)
        if size > MAX_BYTES:
            raise SettingsUnreadable("file is too large")
    return b"".join(chunks), info


def _read(dir_fd: int, name: str) -> tuple[bytes, os.stat_result]:
    """交換してよい file だけを読む。symlink・hardlink・他人の file は、交換すると別の実体に効く。"""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        data, info = _read_all(fd)
        if info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise ExchangeUnsupported("not a plain file of this user")
        return data, info
    finally:
        os.close(fd)


def _digest_of(dir_fd: int, name: str) -> str | None:
    try:
        return digest(_read(dir_fd, name)[0])
    except OSError:
        return None


def _exists(dir_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _write_new(dir_fd: int, name: str, data: bytes, like: os.stat_result) -> None:
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o600, dir_fd=dir_fd)
    try:
        if os.fstat(fd).st_gid != like.st_gid:
            os.fchown(fd, -1, like.st_gid)
        os.fchmod(fd, stat.S_IMODE(like.st_mode))
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        os.unlink(name, dir_fd=dir_fd)
        raise
    os.close(fd)


def read_settings(path: Path) -> bytes:
    """設定 file を読む。交換しないので、起動と同じく link や他人の file も読む。

    FIFO で止まったり、際限なく読んだりはしない。"""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        return _read_all(fd)[0]
    finally:
        os.close(fd)


def check_supported(path: Path, *,
                    exchange: Callable[[int, str, str], None] = rename_exchange) -> bool:
    """設定 file の形と、同じ dir で名前の交換ができるかを、使い捨ての 2 file で確かめる。"""
    token = secrets.token_hex(8)
    names = tuple(f"{path.name}.apply-probe-{token}-{side}" for side in ("a", "b"))
    made: list[str] = []
    try:
        with _directory(path.parent) as dir_fd:
            try:
                info = _read(dir_fd, path.name)[1]
                for name in names:
                    _write_new(dir_fd, name, name.encode(), info)
                    made.append(name)
                exchange(dir_fd, *names)
                return _read(dir_fd, names[0])[0] == names[1].encode()
            finally:
                for name in made:
                    os.unlink(name, dir_fd=dir_fd)
    except OSError:
        return False


def _drop_if(dir_fd: int, name: str, allowed: set[str]) -> str | None:
    """中身が `allowed` のどれかと分かる file だけを消す。残したらその名前を返す。"""
    if not _exists(dir_fd, name):
        return None
    if _digest_of(dir_fd, name) not in allowed:
        return name
    os.unlink(name, dir_fd=dir_fd)
    os.fsync(dir_fd)
    return None


def swap_in(path: Path, candidate: bytes, *, base_sha256: str, request_id: int,
            exchange: Callable[[int, str, str], None] = rename_exchange) -> Swap:
    """候補を本来の名前に置く。成功なら、元の file が別名に残る。"""
    alias = kept_name(request_id)
    ours = digest(candidate)
    try:
        with _directory(path.parent) as dir_fd:
            try:
                current, info = _read(dir_fd, path.name)
            except FileNotFoundError:
                return Swap("changed")
            if digest(current) != base_sha256:
                return Swap("changed")
            _write_new(dir_fd, alias, candidate, info)
            try:
                exchange(dir_fd, path.name, alias)
            except OSError:
                return Swap("failed", _drop_if(dir_fd, alias, {ours}))
            if _digest_of(dir_fd, alias) != base_sha256:
                return Swap("changed", _put_back(dir_fd, path.name, alias, ours, exchange))
            try:
                os.fsync(dir_fd)
            except OSError:
                return Swap("failed", _put_back(dir_fd, path.name, alias, ours, exchange))
            return Swap("exchanged", alias)
    except OSError:
        return Swap("failed", _left_over(path, alias))


def _left_over(path: Path, alias: str) -> str | None:
    try:
        return alias if (path.parent / alias).is_file() else None
    except OSError:
        return None


def _put_back(dir_fd: int, name: str, alias: str, ours: str,
              exchange: Callable[[int, str, str], None]) -> str | None:
    """本来の名前がまだ候補のままのときだけ戻す。別名に残した file があれば名前を返す。"""
    if _digest_of(dir_fd, name) != ours:
        return alias if _exists(dir_fd, alias) else None
    try:
        exchange(dir_fd, name, alias)
        os.fsync(dir_fd)
    except OSError:
        pass
    # 戻す間に保存されていれば、別名は候補でなく人の編集になっているので残る
    return _drop_if(dir_fd, alias, {ours})


def swap_out(path: Path, *, candidate_sha256: str, request_id: int,
             exchange: Callable[[int, str, str], None] = rename_exchange) -> str | None:
    """`swap_in` を取り消す。別名に file が残ればその名前を返す。"""
    alias = kept_name(request_id)
    try:
        with _directory(path.parent) as dir_fd:
            return _put_back(dir_fd, path.name, alias, candidate_sha256, exchange)
    except OSError:
        return _left_over(path, alias)


def settle_kept(path: Path, *, request_id: int, removable: set[str]) -> str | None:
    """起動の後に別名を片付ける。中身が分かっている file だけを消し、残せば名前を返す。"""
    alias = kept_name(request_id)
    try:
        with _directory(path.parent) as dir_fd:
            return _drop_if(dir_fd, alias, removable)
    except OSError:
        return _left_over(path, alias)
