# coding: utf-8
"""OS とのやり取り。書き切り、改名、ロック、読み取り専用ファイル。"""
import os
import sys
import threading
import time

from delta_trace_db_disk.errors import DatabaseLockedError

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

# テストが異常終了を起こす場所。通常は何もしない。
fail_point = None


def point(name: str) -> None:
    if fail_point is not None:
        fail_point(name)


def sync_fd(fd: int) -> None:
    """中身をディスクへ書き切る。"""
    if sys.platform == "darwin":
        # macOS の fsync は、装置の中の一時領域までしか保証しない。
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
        except OSError:
            pass
    getattr(os, "fdatasync", os.fsync)(fd)


def sync_dir(path: str) -> None:
    """ファイルの作成、改名、削除を確定させる。"""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_file(path: str, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)
        f.flush()
        sync_fd(f.fileno())


def replace_file(tmp: str, path: str) -> None:
    os.replace(tmp, path)
    sync_dir(os.path.dirname(path))


def write_all(fd: int, data, pos: int) -> None:
    view = memoryview(data)
    while view:
        n = os.pwrite(fd, view, pos)
        view, pos = view[n:], pos + n


_turn = threading.local()


def give_way() -> None:
    """
    他のスレッドに順番を譲る。

    短い読み取りを繰り返すスレッドがあると、Python のスレッドの切り替え（5ミリ秒ごと）が
    働かず、他のスレッドが何百ミリ秒も待たされることがある。それを防ぐために、時々だけ眠る。
    """
    t = time.perf_counter()
    if t - getattr(_turn, "at", 0.0) > 0.005:
        if threading.active_count() > 1:
            time.sleep(0.00001)
            t = time.perf_counter()
        _turn.at = t


class ReadFile:
    """
    読み取り専用のファイル。参照が全て無くなったときに閉じる。
    ファイル名が消えた後も、読み取り中のクエリは最後まで読める。
    """
    __slots__ = ("path", "fd")

    def __init__(self, path: str):
        self.path = path
        self.fd = os.open(path, os.O_RDONLY)

    def read(self, off: int, size: int) -> bytes:
        b = os.pread(self.fd, size, off)
        while len(b) < size:  # 大きな読み取りは分割されることがある
            more = os.pread(self.fd, size - len(b), off + len(b))
            if not more:
                break
            b += more
        give_way()
        return b

    def __del__(self):
        try:
            os.close(self.fd)
        except (OSError, AttributeError):
            pass


class DirectoryLock:
    """フォルダを1つのプロセスだけが開けるようにする。プロセスが落ちれば自動で外れる。"""

    def __init__(self, path: str):
        if fcntl is None:
            raise NotImplementedError("delta_trace_db_disk supports Linux and macOS.")
        self._f = open(os.path.join(path, "LOCK"), "a+")
        try:
            fcntl.flock(self._f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._f.close()
            raise DatabaseLockedError(f"The database is already open: {path}") from None

    def release(self) -> None:
        self._f.close()
