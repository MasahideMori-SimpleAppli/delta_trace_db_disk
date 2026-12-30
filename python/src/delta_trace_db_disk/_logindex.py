# coding: utf-8
"""
ログの目次。どの確定が、どの要素を、どこに書いたかの表。

履歴の検索と取り消しで、ログを始めから読まずに済ませるためのもの。中身はログから作り直せるので、
無くても、壊れていても、結果は変わらない。利用者の値は入れない（コレクションの名前と、要素の番号だけ）。
"""
import bisect
import os
import struct
import threading
import zlib
from array import array
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from delta_trace_db_disk import _format as fmt
from delta_trace_db_disk._coded import PLAIN, Plain
from delta_trace_db_disk._files import move, point
from delta_trace_db_disk.errors import CorruptedError, DecodeError

MAGIC = b"DTDBIDX2"
_HEAD = struct.Struct("<8sII")  # 目印, CRC, 見出しの長さ
_ROW_BYTES = 25  # Q(8) + I(4) + Q(8) + I(4) + B(1)


def _decompress(b, limit: int) -> bytes:
    d = zlib.decompressobj()
    out = d.decompress(b, limit + 1)
    if len(out) > limit or d.unconsumed_tail or not d.eof:
        raise ValueError("Index chunk is too large or damaged.")
    return out


def _crc(n: int, body) -> int:
    """見出しの長さも含めた CRC"""
    return zlib.crc32(body, zlib.crc32(struct.pack("<I", n)))


PUT, DEL, EDIT = 0, 1, 2
_KINDS = {"put": PUT, "back": PUT, "del": DEL, "edit": EDIT}
MANY = 64  # 1つの操作がこれより多くの要素を書いたら、範囲だけを持ち、必要なときにログを読む


def index_name(n: int) -> str:
    return f"log-{n:08d}.dtx"


def make_index(path: str, n: int, index: "LogIndex", log_size: int, io: Plain = PLAIN) -> None:
    p = os.path.join(path, index_name(n))
    io.write_file(p + ".tmp", index.encode(log_size))
    point("log_indexed")
    move(p + ".tmp", p)


def op_name(op: list) -> Optional[str]:
    """操作が変えるコレクションの名前。"""
    t = op[0]
    return None if t in ("q", "format") else op[2] if t in ("new", "copy") else op[1]


class Touches:
    """1つのコレクションの要素への変更。（番号、操作の順）に並ぶ。"""
    __slots__ = ("seq", "op", "off", "size", "kind", "many", "special")
    KEYS = (("seq", "Q"), ("op", "I"), ("off", "Q"), ("size", "I"), ("kind", "B"))

    def __init__(self):
        for k, t in self.KEYS:
            setattr(self, k, array(t))
        self.many: List[list] = []  # [操作の番号, 種類, 最小の番号, 最大の番号, フレームの位置, フレームの中の何番目の操作か]
        self.special: List[list] = []  # [操作の番号, 操作]  要素ごとではない変更

    def sort(self) -> None:
        order = sorted(range(len(self.seq)), key=self.seq.__getitem__)  # 操作の順は、もう揃っている
        for k, t in self.KEYS:
            a = getattr(self, k)
            setattr(self, k, array(t, map(a.__getitem__, order)))


class LogIndex:
    """
    1本のログの目次。
    操作には、ログの先頭からの通し番号を付ける。確定の番号は、それぞれの最初の操作の番号から分かる。
    """

    def __init__(self, first: int = -1):
        self.pos = len(fmt.LOG_HEADER)  # ここまで調べた
        self.first = first  # 最初の確定の番号
        self.frames = array("Q")  # 確定ごとの、最初のフレームの位置
        self.starts = array("I")  # 確定ごとの、最初の操作の番号
        self.ops = 0
        self.undos: List[list] = []  # [確定, 取り消した確定, 一部だけか]
        self.names: Dict[str, Touches] = {}
        self._parts = 0
        self._packed: Dict[str, Any] = {}
        self._unsorted: set = set()
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 作る
    def add(self, kind: bytes, meta: Dict[str, Any], pos: int, at: int, end: int) -> None:
        """フレームを1つ加える。pos から end まで。at は要素の位置。"""
        if self.first < 0:
            self.first = meta["id"]
        if not self._parts:
            self.frames.append(pos)
            self.starts.append(self.ops)
        self._parts += 1
        for i, op in enumerate(meta["ops"]):
            t, name = op[0], op_name(op)
            if name is not None:
                k = _KINDS.get(t)
                x = self.names.get(name)
                if x is None:
                    x = self.names[name] = Touches()
                if k is None:
                    x.special.append([self.ops, op])
                else:
                    run = type(op[2]) is int
                    n = len(op[3]) if k != DEL else len(op[2])
                    if n > MANY:
                        lo, hi = (op[2], op[2] + n - 1) if run else (min(op[2]), max(op[2]))
                        x.many.append([self.ops, k, lo, hi, pos, i])
                    else:
                        x.seq.extend(range(op[2], op[2] + n) if run else op[2])
                        x.op.extend([self.ops] * n)
                        x.kind.extend([k] * n)
                        if k == DEL:
                            x.off.extend([0] * n)
                            x.size.extend([0] * n)
                        else:
                            p = at
                            for m in op[3]:
                                x.off.append(p)
                                p += m
                            x.size.extend(op[3])
                    if k != DEL:
                        at += sum(op[3])
            self.ops += 1
        if kind == fmt.COMMIT:
            if meta.get("kind") == "undo":
                self.undos.append([meta["id"], meta["undo"], bool(meta.get("partial"))])
            self._parts = 0
            self.pos = end

    def extend(self, f, size: int) -> "LogIndex":
        """ログの、まだ調べていない所を加えたものを返す。"""
        if self.pos >= size:
            return self
        r = fmt.LogReader(f, size)
        r.pos = self.pos
        while r.pos < size:
            pos = r.pos
            fr = r.frame_at(pos)
            if fr is None:
                raise CorruptedError(f"{os.path.basename(f.path)} is damaged at {pos}.")
            r.pos, kind, meta, at = fr
            self.add(kind, meta, pos, at, r.pos)
        return self

    # ------------------------------------------------------------ 保存と読み込み
    def encode(self, log_size: int) -> bytes:
        parts: List[bytes] = []
        pos = 0

        def add(b: bytes) -> List[int]:
            nonlocal pos
            parts.append(zlib.compress(b, 1))
            pos += len(parts[-1])
            return [pos - len(parts[-1]), len(parts[-1])]

        h = {"first": self.first, "size": log_size, "ops": self.ops, "undos": self.undos,
             "frames": add(self.frames.tobytes()), "starts": add(self.starts.tobytes()), "names": {}}
        for n, x in self.names.items():
            x.sort()
            h["names"][n] = [add(b"".join(getattr(x, k).tobytes() for k, _ in x.KEYS)), len(x.seq),
                             add(fmt.encode_json([x.many, x.special]))]
        head = fmt.encode_json(h)
        body = head + b"".join(parts)
        return _HEAD.pack(MAGIC, _crc(len(head), body), len(head)) + body

    @classmethod
    def load(cls, path: str, log_size: int, io: Plain = PLAIN) -> Optional["LogIndex"]:
        """無い、壊れている、別のログのもの、のどれかなら None"""
        try:
            b = io.read_file(path)
        except (OSError, CorruptedError, DecodeError):
            return None
        if len(b) < _HEAD.size:
            return None
        magic, crc, n = _HEAD.unpack_from(b)
        body = memoryview(b)[_HEAD.size:]
        if magic != MAGIC or n > len(body) or _crc(n, body) != crc:
            return None
        try:
            h = fmt.decode_json(bytes(body[:n]))
            if not isinstance(h, dict) or h.get("size") != log_size or type(h.get("first")) is not int \
                    or type(h.get("ops")) is not int or not isinstance(h.get("undos"), list) \
                    or not isinstance(h.get("names"), dict):
                return None
            x = cls(h["first"])
            data = body[n:]
            limit = max(log_size * 20, 4 << 20)

            def cut(p) -> bytes:
                if not isinstance(p, list) or len(p) != 2 or type(p[0]) is not int or type(p[1]) is not int \
                        or p[0] < 0 or p[1] < 0 or p[0] + p[1] > len(data):
                    raise ValueError("Index range is out of bounds.")
                return _decompress(data[p[0]:p[0] + p[1]], limit)

            fb, sb = cut(h["frames"]), cut(h["starts"])
            if len(fb) % 8 or len(sb) % 4 or len(fb) // 8 != len(sb) // 4 or not fb:
                return None
            x.pos, x.ops, x.undos = log_size, h["ops"], h["undos"]
            x.frames, x.starts = array("Q", fb), array("I", sb)
            x._packed = {k: (v, cut) for k, v in h["names"].items()}
            return x
        except (ValueError, KeyError, TypeError, IndexError, OverflowError, zlib.error, struct.error):
            return None

    # ------------------------------------------------------------ 使う
    @property
    def last(self) -> int:
        return self.first + len(self.frames) - 1

    def touches(self, name: str) -> Optional[Touches]:
        """（番号、操作の順）に並んだ変更。"""
        with self._lock:
            x = self.names.get(name)
            if x is None and name in self._packed:
                try:
                    (columns, n, rest), cut = self._packed[name]
                    if type(n) is not int or n < 0:
                        raise ValueError("Invalid touch count.")
                    b = cut(columns)
                    if len(b) != n * _ROW_BYTES:
                        raise ValueError("Invalid touch length.")
                    x = Touches()
                    pos = 0
                    for k, t in x.KEYS:
                        a = array(t)
                        a.frombytes(b[pos:pos + n * a.itemsize])
                        pos += n * a.itemsize
                        setattr(x, k, a)
                    x.many, x.special = fmt.decode_json(cut(rest))
                    self.names[name] = x
                    del self._packed[name]
                except (ValueError, KeyError, TypeError, IndexError, OverflowError, zlib.error) as e:
                    raise CorruptedError(f"Log index is damaged: {e}") from None
            elif name in self._unsorted:
                x.sort()
                self._unsorted.discard(name)
            return x

    def commit_of(self, op: int) -> int:
        return self.first + bisect.bisect_right(self.starts, op) - 1

    def ops_of(self, commit: int) -> Tuple[int, int]:
        """確定の操作の番号の範囲。"""
        i = commit - self.first
        return self.starts[i], self.starts[i + 1] if i + 1 < len(self.starts) else self.ops

    def snapshot(self) -> "LogIndex":
        """作りかけの目次の、後で変わらない複製。"""
        out = LogIndex(self.first)
        out.pos, out.ops, out.undos = self.pos, self.ops, self.undos[:]
        out.frames, out.starts = self.frames[:], self.starts[:]
        for n, x in self.names.items():
            y = out.names[n] = Touches()
            for k in x.__slots__:
                setattr(y, k, getattr(x, k)[:])
        out._unsorted = set(out.names)
        return out

    def events(self, f, name: str, seqs: Iterable[int]) -> Iterator[Tuple[int, int, int, int, int]]:
        """seqs の要素への変更の (番号, 操作の番号, 種類, 位置, 大きさ)。番号ごとに操作の順。"""
        x = self.touches(name)
        if x is None:
            return
        cache: List[Any] = [None, None]
        for s in seqs:
            out = []
            i = bisect.bisect_left(x.seq, s)
            while i < len(x.seq) and x.seq[i] == s:
                out.append((s, x.op[i], x.kind[i], x.off[i], x.size[i]))
                i += 1
            for op, k, lo, hi, pos, at in x.many:
                if lo <= s <= hi and (r := self._row(f, pos, at, s, cache)) is not None:
                    out.append((s, op, k, *r))
            yield from sorted(out, key=lambda r: r[1])

    @staticmethod
    def _row(f, pos: int, i: int, seq: int, cache: List[Any]) -> Optional[Tuple[int, int]]:
        """多くの要素を書いた操作の中の、要素の (位置, 大きさ)。"""
        if cache[0] != (pos, i):
            fr = fmt.LogReader(f, 1 << 62).frame_at(pos)
            if fr is None:
                raise CorruptedError(f"{os.path.basename(f.path)} is damaged at {pos}.")
            _, _, meta, at = fr
            for op in meta["ops"][:i]:
                if op[0] in fmt.ROW_OPS:
                    at += sum(op[3])
            op = meta["ops"][i]
            where: Dict[int, Tuple[int, int]] = {}
            for s, n in zip(range(op[2], op[2] + len(op[3])) if type(op[2]) is int else op[2],
                            op[3] if op[0] != "del" else [0] * len(op[2])):
                where[s] = (at, n)
                at += n
            cache[0], cache[1] = (pos, i), where
        return cache[1].get(seq)
