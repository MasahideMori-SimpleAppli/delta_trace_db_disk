# coding: utf-8
"""
ファイルの読み書き。利用者の関数（encode、decode）で変換する場合と、しない場合を、同じ形で扱う。

変換するファイルは、目印の後に「区切り」を並べたもの。区切りは、見出しと、元の CHUNK バイト以下を変換したもの。
上の層が使う位置と大きさは、全て変換する前のもの。形式は docs/FORMAT.md の10章にある。
"""
import bisect
import itertools
import os
import struct
import threading
import zlib
from array import array
from typing import Any, Callable, List, NamedTuple, Optional, Tuple

from delta_trace_db_disk._files import ReadFile, read_file, truncate, write_all, write_file
from delta_trace_db_disk._format import LOG_HEADER
from delta_trace_db_disk._state import Cache
from delta_trace_db_disk.errors import CorruptedError, DecodeError, WriteFailedError

MAGIC = b"DTDBENC1"
MARK = b"DTRC"
_HEAD = struct.Struct("<4sQIIII")  # 目印, 元の位置, 元の大きさ, 変換後の大きさ, 変換後の CRC, ここまでの CRC
CHUNK = 1 << 16
_CACHE = 64  # 元に戻したものを持つ区切りの数
_ids = itertools.count()


class Plain:
    """変換しない。"""
    coded = False

    def check(self, path: str) -> None:
        """MANIFEST が、この読み方で読めるものかを確かめる。"""
        if _first(path) == MAGIC:
            raise DecodeError("This database was made with encode and decode. Pass them to DeltaTraceDiskDatabase.")

    def open(self, path: str, limit: Optional[int] = None) -> ReadFile:
        """読むために開く。書いている途中のログでは、書き終えた大きさを limit に渡す。"""
        return ReadFile(path)

    def read_file(self, path: str) -> bytes:
        return read_file(path)

    def write_file(self, path: str, data: bytes) -> None:
        write_file(path, data)

    def encode(self, data: bytes, pos: int) -> Any:
        """pos に書くデータを、write に渡す形にする。"""
        return data

    def write(self, fd: int, file: ReadFile, data: Any, pos: int) -> None:
        """file の末尾の pos に書く。"""
        write_all(fd, data, pos)

    def truncate(self, fd: int, file: ReadFile, size: int) -> None:
        truncate(fd, size)

    def packer(self) -> Optional["Packer"]:
        return None


PLAIN = Plain()


def _first(path: str) -> bytes:
    """ファイルの先頭の、目印の所。"""
    return ReadFile(path).read(0, len(MAGIC))


class Encoded(NamedTuple):
    data: bytes
    sizes: List[Tuple[int, int]]  # 区切りごとの (元の大きさ, 変換後の大きさ)


class Coded(Plain):
    """利用者の関数で変換する。関数は、複数のスレッドから同時に呼ばれることがある。"""
    coded = True

    def __init__(self, encode: Callable[[bytes], bytes], decode: Callable[[bytes], bytes]):
        self._encode = encode
        self._decode = decode
        self.cache = Cache(_CACHE)
        sample = MAGIC + bytes(range(256))
        if decode(bytes(encode(sample))) != sample:
            raise ValueError("decode must return the bytes that were passed to encode.")

    def check(self, path: str) -> None:
        b = _first(path)
        if b[:7] == b"DTDBMAN":
            raise DecodeError("This database was made without encode and decode. Open it without them, and use import_dict "
                              "to move the contents to a new database.")
        if b != MAGIC:
            raise CorruptedError("MANIFEST is damaged.")
        f = self.open(path)
        if f.length() != f.used():
            raise CorruptedError("MANIFEST is damaged.")
        if f.read(0, 7) != b"DTDBMAN":
            if f.intact(0):
                raise DecodeError("decode returned wrong data for MANIFEST. The key may be wrong.")
            raise CorruptedError("MANIFEST is damaged.")

    def open(self, path: str, limit: Optional[int] = None) -> "CodedFile":
        return CodedFile(path, self, limit)

    def read_file(self, path: str) -> bytes:
        f = self.open(path)
        n = f.length()
        b = f.read(0, n)
        if len(b) != n:
            raise CorruptedError(f"{os.path.basename(path)} is damaged at {len(b)}.")
        return b

    def write_file(self, path: str, data: bytes) -> None:
        write_file(path, MAGIC + self.encode(data, 0).data)

    def encode(self, data: bytes, pos: int) -> Encoded:
        out, sizes = [], []
        for i in range(0, len(data), CHUNK):
            part = bytes(data[i:i + CHUNK])
            try:
                b = bytes(memoryview(self._encode(part)))
            except Exception as e:
                raise WriteFailedError(f"The change was not saved, because encode failed: {e!r}") from e
            h = _HEAD.pack(MARK, pos + i, len(part), len(b), zlib.crc32(b), 0)[:-4]
            out += [h, struct.pack("<I", zlib.crc32(h)), b]
            sizes.append((len(part), len(b)))
        return Encoded(b"".join(out), sizes)

    def decode(self, b: bytes) -> bytes:
        return bytes(memoryview(self._decode(b)))

    def write(self, fd: int, file: "CodedFile", data: Encoded, pos: int) -> None:
        at = file.cut(pos)
        write_all(fd, data.data if at else MAGIC + data.data, at)
        file.extend(data.sizes)

    def truncate(self, fd: int, file: "CodedFile", size: int) -> None:
        truncate(fd, file.cut(size))

    def packer(self) -> "Packer":
        return Packer(self)


class Packer:
    """続けて書くデータを、区切りの大きさにまとめて変換する。"""

    def __init__(self, io: Coded):
        self._io = io
        self._rest = bytearray()
        self._pos = 0
        self._start = MAGIC

    def _take(self, n: int) -> bytes:
        b = self._start + self._io.encode(self._rest[:n], self._pos).data
        self._start = b""
        self._pos += n
        del self._rest[:n]
        return b

    def add(self, b: bytes) -> bytes:
        """b を加え、書けるようになった分を返す。"""
        self._rest += b
        n = len(self._rest) // CHUNK * CHUNK
        return self._take(n) if n else b""

    def flush(self) -> bytes:
        return self._take(len(self._rest)) if self._rest else b""


class CodedFile(ReadFile):
    """
    変換したファイル。どの位置がどの区切りにあるかを、必要になった所まで調べて覚える。
    見出しが壊れている所は、次の正しい見出しまでを「穴」とする。穴は読めない。
    """
    __slots__ = ("_io", "_id", "_limit", "_starts", "_sizes", "_at", "_lens", "_size", "_rest", "_done", "_scanning", "_last")

    def __init__(self, path: str, io: Coded, limit: Optional[int]):
        super().__init__(path)
        self._io = io
        self._id = next(_ids)
        self._limit = limit
        self._starts = array("Q")  # 区切りごとの、元の位置
        self._sizes = array("Q")  # 元の大きさ
        self._at = array("Q")  # ファイルの中の位置。穴なら 0
        self._lens = array("I")  # 変換後の大きさ
        self._size = 0
        self._rest = 0  # 末尾の、区切りとして読めない部分の大きさ
        self._done = False
        self._scanning = threading.Lock()
        self._last = (0, 0, b"")  # 最後に読んだ区切りの (最初, 終わり, 中身)

    # ------------------------------------------------------------ 区切りを調べる
    def _add(self, n: int, at: int, m: int) -> None:
        self._sizes.append(n)
        self._at.append(at)
        self._lens.append(m)
        self._starts.append(self._size)
        self._size += n  # 他のスレッドは、これが増えてから使う

    def _end(self) -> int:
        """調べ終えた所の、ファイルの中の位置。何も無ければ 0"""
        return self._at[-1] + self._lens[-1] if self._at else 0

    @staticmethod
    def _head(b: bytes, i: int) -> Optional[Tuple[int, int, int]]:
        """正しい見出しなら (元の位置, 元の大きさ, 変換後の大きさ)"""
        mark, off, n, m, _, crc = _HEAD.unpack_from(b, i)
        ok = mark == MARK and 0 < n <= CHUNK and zlib.crc32(b[i:i + _HEAD.size - 4]) == crc
        return (off, n, m) if ok else None

    def _scan(self, until: Optional[int]) -> None:
        """元の位置で until まで（None なら最後まで）を調べる。"""
        with self._scanning:
            if self._done:
                return
            total = os.fstat(self.fd).st_size
            while not self._done and (until is None or self._size < until):
                pos = self._end()
                if not pos:
                    if super().read(0, len(MAGIC)) != MAGIC:
                        self._skip(0, total)
                        continue
                    pos = len(MAGIC)
                b = super().read(pos, 1 << 16)
                if not b:
                    self._done = True
                i = 0
                while i < len(b) and not self._done:
                    if i and i + _HEAD.size > len(b):
                        break  # 続きを読む
                    h = self._head(b, i) if i + _HEAD.size <= len(b) else None
                    at = pos + i + _HEAD.size
                    if h is None or h[0] != self._size or at + h[2] > total:
                        self._skip(pos + i, total)
                        break
                    self._add(h[1], at, h[2])
                    i += _HEAD.size + h[2]
                    self._done = self._limit is not None and self._size >= self._limit

    def _skip(self, pos: int, total: int) -> None:
        """pos から後の、次の正しい見出しを探す。"""
        step = 1 << 20
        for start in range(pos, total, step):
            b = super().read(start, step + _HEAD.size - 1)
            i = b.find(MARK)
            while 0 <= i <= len(b) - _HEAD.size:
                h = self._head(b, i)
                if h is not None and h[0] > self._size and start + i + _HEAD.size + h[2] <= total:
                    self._add(h[0] - self._size, 0, 0)
                    self._add(h[1], start + i + _HEAD.size, h[2])
                    return
                i = b.find(MARK, i + 1)
        self._rest = total - pos
        self._done = True

    def length(self) -> int:
        self._scan(None)
        return self._size + self._rest

    def used(self) -> int:
        self._scan(None)
        if not self._size and super().read(0, len(LOG_HEADER)) == LOG_HEADER:
            return self._rest  # 変換していないログ。書きかけではない
        return self._size

    def physical(self, size: int) -> int:
        self._scan(size)
        i = bisect.bisect_left(self._starts, size) - 1
        return self._at[i] + self._lens[i]

    # ------------------------------------------------------------ 読む
    def _chunk(self, i: int) -> bytes:
        return self._io.cache.get((self._id, i), lambda: self._load(i))

    def _load(self, i: int) -> bytes:
        """区切りを読み、元に戻す。"""
        where, why = f"{os.path.basename(self.path)} at {self._starts[i]}", None
        try:
            if self._at[i]:
                try:
                    b = self._io.decode(super().read(self._at[i], self._lens[i]))
                    if len(b) == self._sizes[i]:
                        return b
                    why = ValueError(f"{len(b)} bytes were returned instead of {self._sizes[i]}.")
                except Exception as e:
                    why = e
                if self._intact(i):
                    raise DecodeError(f"decode could not read {where}, although it is not damaged. "
                                      f"The key may be wrong: {why!r}") from why
            raise CorruptedError(f"A file is damaged: {where}") from why
        finally:
            why = None  # 例外とこの関数が互いを指し、ファイルが開いたまま残るのを防ぐ

    def _intact(self, i: int) -> bool:
        """変換後のデータが、書いたときのままか。"""
        n = self._lens[i] + 8
        b = super().read(self._at[i] - 8, n) if self._at[i] else b""
        return len(b) == n and zlib.crc32(b[8:]) == int.from_bytes(b[:4], "little")

    def intact(self, pos: int) -> bool:
        self._scan(pos + 1)
        return pos < self._size and self._intact(bisect.bisect_right(self._starts, pos) - 1)

    def _read_parts(self, off: int, size: int, loose: bool) -> bytes:
        start, stop, b = self._last
        if start <= off and off + size <= stop:
            return b[off - start:off - start + size]
        if off + size > self._size:
            self._scan(off + size)
        end = min(off + size, self._size)
        parts = []
        i = bisect.bisect_right(self._starts, off) - 1
        while off < end:
            start = self._starts[i]
            stop = min(start + self._sizes[i], end)
            try:
                b = self._chunk(i)
                self._last = (start, start + len(b), b)
                parts.append(b[off - start:stop - start])
            except CorruptedError:
                if not loose:
                    raise
                parts.append(bytes(stop - off))
            off = stop
            i += 1
        return parts[0] if len(parts) == 1 else b"".join(parts)

    def read(self, off: int, size: int) -> bytes:
        return self._read_parts(off, size, False)

    def peek(self, off: int, size: int) -> bytes:
        return self._read_parts(off, size, True)

    # ------------------------------------------------------------ 書く側が使う
    def cut(self, size: int) -> int:
        """元の位置で size より後を忘れ、ファイルの中の位置を返す。size は、区切りの境目であること。"""
        self._scan(None)
        with self._scanning:
            if self._size > size:
                self._last = (0, 0, b"")
                self._id = next(_ids)  # 同じ番号の区切りの中身が変わる
            while self._size > size:
                for a in (self._sizes, self._at, self._lens):
                    a.pop()
                self._size = self._starts.pop()
            if self._size != size:
                raise CorruptedError(f"{os.path.basename(self.path)} is damaged at {size}.")
            self._rest = 0
            return self._end()

    def extend(self, sizes: List[Tuple[int, int]]) -> None:
        """末尾に書いた区切りを加える。"""
        at = self._end() or len(MAGIC)
        for n, m in sizes:
            at += _HEAD.size
            self._add(n, at, m)
            at += m
