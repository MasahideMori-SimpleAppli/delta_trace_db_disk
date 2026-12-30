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

from delta_trace_db_disk._coded import PLAIN, Plain
from delta_trace_db_disk._files import open_to_write
from delta_trace_db_disk.errors import DiskDatabaseError

MAGIC = b"DTDBTXT2"
_REC = struct.Struct("<QII")  # 塊の位置, 大きさ, CRC
MAX_MARK = 1 << 15  # 1つの印の大きさの上限（SIGN_BITS // 8）
LIMIT = 256 << 20  # メモリに持つ印の大きさの上限。超えたら、それ以上は作らない


def _crc(off: int, mark: bytes) -> int:
    """塊の位置と大きさも含めた CRC"""
    return zlib.crc32(mark, zlib.crc32(struct.pack("<QI", off, len(mark))))


def sign_name(data_name: str) -> str:
    return data_name[:-4] + ".dtt"


class Signs:
    def __init__(self, io: Plain = PLAIN):
        self._io = io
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
                b = self._io.read_file(sign_name(path))
            except (OSError, DiskDatabaseError):
                b = b""
            pos = len(MAGIC) if b[:len(MAGIC)] == MAGIC else 0
            while pos and pos + _REC.size <= len(b):
                off, n, crc = _REC.unpack_from(b, pos)
                mark = b[pos + _REC.size:pos + _REC.size + n]
                if len(mark) != n or _crc(off, mark) != crc or n & (n - 1) or not 0 < n <= MAX_MARK:
                    break
                if off in d:
                    self.size -= len(d[off])
                d[off] = mark
                self.size += n
                pos += _REC.size + n
            if self._io.coded and pos < len(b):  # 途中からは書き足せないので、作り直す
                self.size -= sum(map(len, d.values()))
                d.clear()
                pos = 0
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
                    f = None
                    try:
                        f = self._io.open(sign_name(path))
                        self._io.truncate(fd, f, end)
                        self._io.write(fd, f, self._io.encode(data, end), end)
                    finally:
                        if f is not None:
                            f.close()
                        os.close(fd)
                    self._ends[path] = end + len(data)
                except (OSError, DiskDatabaseError):
                    pass

    def forget(self, path: str) -> None:
        with self._lock:
            for m in self._files.pop(path, {}).values():
                self.size -= len(m)
            self._ends.pop(path, None)
            self._new = {(p, o) for p, o in self._new if p != path}
