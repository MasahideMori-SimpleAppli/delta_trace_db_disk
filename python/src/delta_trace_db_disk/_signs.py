# coding: utf-8
"""
塊ごとの、文字の組の印。ゆるい検索で、言葉があり得ない塊を読まずに飛ばすためのもの。

データファイルの横に、同じ名前で拡張子が .dtt の控えを置く。中身は塊から作り直せるので、
無くても、壊れていても、検索が遅くなるだけで結果は変わらない。利用者の文章は入れない。
"""
import os
import struct
import threading
import zlib
from typing import Dict, Optional, Set, Tuple

from delta_trace_db_disk._files import open_to_write, write_all

MAGIC = b"DTDBTXT2"
_REC = struct.Struct("<QII")  # 塊の位置, 大きさ, CRC
LIMIT = 256 << 20  # メモリに持つ印の大きさの上限。超えたら、それ以上は作らない


def _crc(off: int, mark: bytes) -> int:
    """塊の位置と大きさも含めた CRC"""
    return zlib.crc32(mark, zlib.crc32(struct.pack("<QI", off, len(mark))))


def sign_name(data_name: str) -> str:
    return data_name[:-4] + ".dtt"


class Signs:
    def __init__(self):
        self._lock = threading.Lock()
        self._files: Dict[str, Dict[int, bytes]] = {}  # データファイルのパス -> {塊の位置: 印}
        self._new: Set[Tuple[str, int]] = set()
        self._ends: Dict[str, int] = {}
        self.size = 0

    def _load(self, path: str) -> Dict[int, bytes]:
        d = self._files.get(path)
        if d is None:
            d = self._files[path] = {}
            try:
                with open(sign_name(path), "rb") as f:
                    b = f.read()
            except OSError:
                b = b""
            pos = len(MAGIC) if b[:len(MAGIC)] == MAGIC else 0
            while pos and pos + _REC.size <= len(b):
                off, n, crc = _REC.unpack_from(b, pos)
                mark = b[pos + _REC.size:pos + _REC.size + n]
                if len(mark) != n or _crc(off, mark) != crc or n & (n - 1) or not n:
                    break
                d[off] = mark
                self.size += n
                pos += _REC.size + n
            self._ends[path] = pos
        return d

    def get(self, path: str, off: int) -> Optional[bytes]:
        with self._lock:
            return self._load(path).get(off)

    def put(self, path: str, off: int, mark: bytes) -> None:
        with self._lock:
            d = self._load(path)
            if off not in d:
                d[off] = mark
                self.size += len(mark)
                self._new.add((path, off))

    @property
    def full(self) -> bool:
        return self.size >= LIMIT

    def save(self) -> None:
        """新しく作った印を、控えのファイルに加える。書けなくても、検索には影響しない。"""
        with self._lock:
            new, self._new = self._new, set()
            for path in {p for p, _ in new}:
                if path not in self._files or not os.path.exists(path):
                    continue
                end = self._ends[path]
                parts = [] if end else [MAGIC]
                for off in sorted(o for p, o in new if p == path):
                    mark = self._files[path][off]
                    parts += [_REC.pack(off, len(mark), _crc(off, mark)), mark]
                data = b"".join(parts)
                try:
                    fd = open_to_write(sign_name(path), create=True)
                    try:
                        os.ftruncate(fd, end)
                        write_all(fd, data, end)
                    finally:
                        os.close(fd)
                    self._ends[path] = end + len(data)
                except OSError:
                    pass

    def forget(self, path: str) -> None:
        with self._lock:
            for m in self._files.pop(path, {}).values():
                self.size -= len(m)
