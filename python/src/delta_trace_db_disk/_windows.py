# coding: utf-8
"""
Windows の API のうち、Python の標準の機能では指定できないもの。

開いていても消せるファイル、すぐに確定する改名、ファイル全体のロック。
"""
import ctypes
import msvcrt
import os
from ctypes import wintypes
from typing import Optional

_k = ctypes.WinDLL("kernel32", use_last_error=True)


class _Overlapped(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t), ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]


def _function(name: str, result, *args):
    f = getattr(_k, name)
    f.restype, f.argtypes = result, args
    return f


_create_file = _function("CreateFileW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                         wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
_close_handle = _function("CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_move_file = _function("MoveFileExW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
_lock_file = _function("LockFileEx", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                       wintypes.DWORD, ctypes.POINTER(_Overlapped))
_unlock_file = _function("UnlockFileEx", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                         wintypes.DWORD, ctypes.POINTER(_Overlapped))

_READ, _WRITE = 0x80000000, 0x40000000  # GENERIC_READ, GENERIC_WRITE
_SHARE_ALL = 1 | 2 | 4  # 読み、書き、削除
_OPEN_EXISTING, _OPEN_ALWAYS = 3, 4
_NORMAL = 0x80
_INVALID = wintypes.HANDLE(-1).value
_REPLACE, _WRITE_THROUGH = 1, 8
_EXCLUSIVE_NOW = 2 | 1  # 排他、待たない
_ALL = 0xFFFFFFFF
_LOCKED = (32, 33)  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION


def _error(path: str) -> OSError:
    code = ctypes.get_last_error()
    return OSError(None, ctypes.FormatError(code).strip(), path, code)


def open_shared(path: str) -> int:
    """読み取り専用で開く。開いている間も、他の処理がこのファイルを消せる。戻り値は os.read などで使う番号。"""
    h = _create_file(path, _READ, _SHARE_ALL, None, _OPEN_EXISTING, _NORMAL, None)
    if h == _INVALID:
        raise _error(path)
    try:
        return msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        _close_handle(h)
        raise


def move(src: str, dest: str) -> None:
    """改名する。既にあるファイルは置き換える。戻ったときには、ディスクへの書き切りも終わっている。"""
    if not _move_file(src, dest, _REPLACE | _WRITE_THROUGH):
        raise _error(src)


class Lock:
    """ファイル全体の排他ロック。Dart版と同じ範囲をロックする。"""

    def __init__(self, handle: int):
        self._h: Optional[int] = handle

    def release(self) -> None:
        h, self._h = self._h, None
        if h is not None:
            # 閉じるだけだと、ロックが外れるまでに時間がかかることがある
            _unlock_file(h, 0, _ALL, _ALL, ctypes.byref(_Overlapped()))
            _close_handle(h)

    def __del__(self):
        self.release()


def try_lock(path: str) -> Optional[Lock]:
    """待たずにロックする。他が持っていれば None"""
    h = _create_file(path, _READ | _WRITE, _SHARE_ALL, None, _OPEN_ALWAYS, _NORMAL, None)
    if h == _INVALID:
        raise _error(path)
    if not _lock_file(h, _EXCLUSIVE_NOW, 0, _ALL, _ALL, ctypes.byref(_Overlapped())):
        e = _error(path)
        _close_handle(h)
        if e.winerror in _LOCKED:
            return None
        raise e
    return Lock(h)
