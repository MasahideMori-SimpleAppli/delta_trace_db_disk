# coding: utf-8
"""OS とのやり取り。読み書き、書き切り、改名、削除、ロック。"""
import errno
import os
import sys
import threading
import time
from typing import Any, Callable, Optional

from delta_trace_db_disk.errors import DatabaseLockedError

WINDOWS = sys.platform == "win32"
if WINDOWS:
    from delta_trace_db_disk import _windows
else:
    import fcntl
BINARY = getattr(os, "O_BINARY", 0)  # Windows の os.open は、指定しないと改行を書き換える

# Windows で、他のプログラム（ウイルス対策ソフト、検索の索引作成、バックアップ）が、短い間ファイルを開いているときの
# エラー。少し待てば成功することが多い。
# ERROR_ACCESS_DENIED, SHARING_VIOLATION, LOCK_VIOLATION, DELETE_PENDING, USER_MAPPED_FILE
_BUSY = {5, 32, 33, 303, 1224}

# テストが異常終了を起こす場所。通常は何もしない。
fail_point = None


def point(name: str) -> None:
    if fail_point is not None:
        fail_point(name)


def is_busy(e: OSError) -> bool:
    code = getattr(e, "winerror", None)
    return code in _BUSY or WINDOWS and code is None and e.errno == errno.EACCES  # open は、Windows の番号を伝えない


def retry(run: Callable[[], Any], limit: float = 2.0) -> Any:
    """run を行う。Windows で他のプログラムに邪魔されたときは、limit 秒までやり直す。"""
    end, wait = None, 0.001
    while True:
        try:
            return run()
        except OSError as e:
            t = time.monotonic()
            end = end or t + limit
            if not is_busy(e) or t >= end:
                raise
        time.sleep(wait)
        wait = min(wait * 2, 0.064)


def long_path(path: str) -> str:
    """絶対パスを、Windows で 260 文字を超えるファイルも扱える形にする。path はフォルダでもよい。"""
    if not WINDOWS or len(path) < 180 or path.startswith("\\\\?\\"):
        return path
    return "\\\\?\\UNC" + path[1:] if path.startswith("\\\\") else "\\\\?\\" + path


def _sync_device(fd: int) -> bool:
    """macOS の fsync は、装置の中の一時領域までしか保証しない。その先まで書き切る。使えない場所では False"""
    try:
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
        return True
    except OSError:
        return False


def sync_fd(fd: int, whole: bool = False) -> None:
    """中身をディスクへ書き切る。whole では、更新した時刻などの情報も含める。"""
    if sys.platform == "darwin" and _sync_device(fd):
        return
    (os.fsync if whole else getattr(os, "fdatasync", os.fsync))(fd)


def sync_dir(path: str) -> None:
    """
    ファイルの作成、改名、削除を確定させる。

    Windows にはこの操作が無い。作成はファイルの書き切りで、改名は replace_file で確定する。
    """
    if WINDOWS:
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        if not (sys.platform == "darwin" and _sync_device(fd)):
            os.fsync(fd)
    finally:
        os.close(fd)


def open_to_write(path: str, create: bool = False) -> int:
    return retry(lambda: os.open(path, os.O_RDWR | BINARY | (os.O_CREAT if create else 0), 0o644))


def write_file(path: str, data: bytes) -> None:
    with retry(lambda: open(path, "wb")) as f:
        f.write(data)
        f.flush()
        sync_fd(f.fileno())


def read_file(path: str) -> bytes:
    def run():
        with open(path, "rb") as f:
            return f.read()

    return retry(run)


def move(src: str, dest: str) -> None:
    """改名する。既にあるファイルは置き換える。"""
    if WINDOWS:
        retry(lambda: _windows.move(src, dest), 5.0)
    else:
        os.replace(src, dest)


def replace_file(tmp: str, path: str) -> None:
    move(tmp, path)
    sync_dir(os.path.dirname(path))


def remove(path: str, limit: float = 0.05) -> bool:
    """消す。既に無ければ何もしない。Windows で、他のプログラムが開いていて消せなければ False"""
    try:
        retry(lambda: os.remove(path), limit)
    except FileNotFoundError:
        pass
    except OSError as e:
        if not is_busy(e):
            raise
        return False
    return True


def write_all(fd: int, data, pos: int) -> None:
    """位置を指定して書く。同じ fd には、同時に1つのスレッドだけが書くこと。"""
    view = memoryview(data)
    if WINDOWS:
        os.lseek(fd, pos, os.SEEK_SET)
    while view:
        n = os.write(fd, view) if WINDOWS else os.pwrite(fd, view, pos)
        view, pos = view[n:], pos + n


def truncate(fd: int, size: int) -> None:
    os.ftruncate(fd, size)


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
    __slots__ = ("path", "fd", "_lock")

    def __init__(self, path: str):
        self.path = path
        if WINDOWS:
            self._lock = threading.Lock()
            self.fd = retry(lambda: _windows.open_shared(path))
        else:
            self.fd = os.open(path, os.O_RDONLY)

    def _read(self, off: int, size: int) -> bytes:
        if not WINDOWS:
            return os.pread(self.fd, size, off)
        with self._lock:  # 位置を指定して読む機能が無いので、位置を変えてから読む
            os.lseek(self.fd, off, os.SEEK_SET)
            return os.read(self.fd, size)

    def read(self, off: int, size: int) -> bytes:
        b = self._read(off, size)
        while len(b) < size:  # 大きな読み取りは分割されることがある
            more = self._read(off + len(b), size - len(b))
            if not more:
                break
            b += more
        give_way()
        return b

    def peek(self, off: int, size: int) -> bytes:
        """read と同じ。ただし、変換したファイルの壊れている所は、エラーにせず 0 にする。"""
        return self.read(off, size)

    def length(self) -> int:
        """大きさ。末尾の書きかけの部分も含む。"""
        return os.fstat(self.fd).st_size

    def used(self) -> int:
        """大きさ。変換したファイルでは、末尾の読めない部分を除く。"""
        return self.length()

    def intact(self, pos: int) -> bool:
        """pos を含む区切りが、変換したファイルの中で壊れずに残っているか。変換しないファイルでは分からない。"""
        return False

    def physical(self, size: int) -> int:
        """先頭から size バイトまでの分が、ファイルの中で占める大きさ。"""
        return size

    def close(self) -> None:
        fd = getattr(self, "fd", -1)
        if fd >= 0:
            self.fd = -1
            try:
                os.close(fd)
            except OSError:
                pass

    def __del__(self):
        self.close()


class _PosixLock:
    def __init__(self, f):
        self._f = f

    def release(self) -> None:
        if not self._f.closed:
            fcntl.flock(self._f, fcntl.LOCK_UN)  # 閉じるだけだと、起動中の子プロセスが複製を持つ間は残る
            self._f.close()


def try_lock(path: str) -> Optional[Any]:
    """データベースのフォルダを、待たずにロックする。他が開いていれば None。外すときは release を呼ぶ。"""
    name = os.path.join(path, "LOCK")
    if WINDOWS:
        return retry(lambda: _windows.try_lock(name))
    f = open(name, "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return _PosixLock(f)


class DirectoryLock:
    """フォルダを1つのプロセスだけが開けるようにする。プロセスが落ちれば自動で外れる。"""

    def __init__(self, path: str):
        # Windows では、強制終了したプロセスのロックが外れるまでに、少し時間がかかることがある
        end = time.monotonic() + (0.3 if WINDOWS else 0)
        while (lock := try_lock(path)) is None:
            if time.monotonic() >= end:
                raise DatabaseLockedError(f"The database is already open: {path}")
            time.sleep(0.02)
        self._lock = lock

    def release(self) -> None:
        self._lock.release()
