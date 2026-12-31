# coding: utf-8
"""ファイル形式。docs/FORMAT.md が仕様で、ここはその実装。"""
import bisect
import json
import re
import struct
import zlib
from array import array
from itertools import accumulate
from json.encoder import encode_basestring
from math import isfinite
from typing import Any, Dict, Iterator, List, Optional, Tuple

from delta_trace_db.db.util_non_finite import UtilNonFinite

from delta_trace_db_disk.errors import CorruptedError, DecodeError, UnsupportedFormatError

FORMAT_VERSION = 4  # 扱える形式の版
# 作成したときの版。NaN か無限大を初めて保存するときに 2、消した要素を元の位置に初めて戻すときに 3、
# 大きな要素の一部だけを初めて書くときに 4 になる
FIRST_FORMAT = 1
MAX_FILE = 99_999_999  # ログとデータファイルの番号の上限。ファイル名では8桁
ROW_OPS = frozenset({"put", "back", "edit"})  # 要素の部分を持つ操作
BLOCK_ROWS = 1000  # 1つの塊に入れる要素の数の上限
BLOCK_BYTES = 1 << 20  # 1つの塊の大きさの目安。大きな要素では件数より先に区切る
INDEX_ROWS = 1024  # 索引の1つの塊に入れる項目の数
MAX_SHAPES = 32  # 項目の並び方の種類がこれを超えたら、行のまま保存する
MAX_COLUMNS = 200
SMALL_ROWS = 32  # これより少ない要素は、列に分けず行のまま保存する
KEY_PREFIX = 64  # 索引の見出しに持つ文字列の長さ

_encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode
_data_name = re.compile(r"data-[0-9]{8}-[0-9a-f]+\.dtc")  # フォルダの外を指す名前を受け付けないために確かめる
_long_digits = re.compile(rb"[0-9]{19}")


def encode_json(v: Any) -> bytes:
    return _encoder(v).encode()


def decode_json(b) -> Any:
    return json.loads(str(b, "utf-8"))


# NaN と無限大は、delta_trace_db の to_dict と同じ {"$float":"NaN"} の形で保存する。
# ほとんどのデータには含まれないので、目印があるときだけ変換する。
_MARK = b'"$float"'
# delta_trace_db の変換は、値の深さを100までに制限する。ログや履歴には、値の外側にも段があるので、その分を足した深さまで許す。
# 値そのものの深さは、保存する前に確かめている。
_START_DEPTH = -900


def mark_non_finite(v: Any) -> Any:
    """値の中の NaN と無限大を、JSON に書ける形にした複製。"""
    return UtilNonFinite.encode(v, strict=False, depth=_START_DEPTH)


def unmark(v: Any) -> Any:
    """mark_non_finite の逆。"""
    return UtilNonFinite.decode(v, _START_DEPTH)


def unmark_items(v: Any) -> Any:
    """マップの配列に対する unmark。一番外のマップは、必ずマップのまま残す。配列でなければ、そのまま返す。"""
    return [UtilNonFinite.decode_map(i, _START_DEPTH) for i in v] if isinstance(v, list) else v


def has_mark(b: bytes) -> bool:
    return _MARK in b


def is_finite(v: Any) -> bool:
    """NaN と無限大を含まないか。"""
    try:
        _encoder(v)
        return True
    except ValueError:
        return False


def to_jsonable(v: Any) -> Any:
    """値の中の NaN と無限大を、JSON に書ける形にする。無ければ v をそのまま返す。"""
    return v if is_finite(v) else mark_non_finite(v)


def encode_value(v: Any) -> str:
    try:
        return _encoder(v)
    except ValueError:
        return _encoder(mark_non_finite(v))


def decode_item(b: bytes) -> Dict[str, Any]:
    """1つの要素"""
    v = decode_json(b)
    return UtilNonFinite.decode_map(v, _START_DEPTH) if _MARK in b else v


def decode_items(b: bytes) -> List[Dict[str, Any]]:
    """要素の配列"""
    v = decode_json(b)
    return unmark_items(v) if _MARK in b else v


def decode_values(b: bytes) -> List[Any]:
    """値の配列"""
    v = decode_json(b)
    return unmark(v) if _MARK in b else v


def _check_int(v: Any) -> None:
    if type(v) is int:
        if not -(1 << 63) <= v < 1 << 63:
            raise ValueError("Integers must fit in 64 bits.")
    elif type(v) is dict:
        for e in v.values():
            _check_int(e)
    elif type(v) is list:
        for e in v:
            _check_int(e)


def encode_row(item: Dict[str, Any]) -> bytes:
    """要素を JSON にする。64ビットを超える整数は ValueError にする。"""
    b = encode_value(item).encode()
    if _long_digits.search(b):
        _check_int(item)
    return b


# ---------------------------------------------------------------- 追記ログ
LOG_HEADER = b"DTDBLOG1"
FRAME = struct.Struct("<4sIQ")  # 目印, CRC32, 本体の長さ
COMMIT = b"DTCM"  # ここまでの変更を確定する
PART = b"DTPT"  # 大きな変更の途中。続く COMMIT が無ければ無効
_U32 = struct.Struct("<I")
_marks = re.compile(b"DTCM|DTPT")


def make_frame(kind: bytes, meta: Dict[str, Any], rows: List[bytes]) -> Tuple[bytes, int]:
    """フレームと、フレームの先頭から見た rows の開始位置を返す。"""
    m = encode_json(meta)
    body = b"".join([_U32.pack(len(m)), m, *rows])
    return FRAME.pack(kind, zlib.crc32(body), len(body)) + body, FRAME.size + 4 + len(m)


class LogReader:
    """ログを1フレームずつ読む。大きなログでも、一度に持つのは1フレームだけ。"""

    def __init__(self, f, size: int):
        self._f = f
        self.size = size
        self.pos = len(LOG_HEADER)

    def header_ok(self) -> bool:
        return self._f.peek(0, len(LOG_HEADER)) == LOG_HEADER

    def frame_at(self, pos: int):
        """(次の位置, 種類, メタ情報, rows の位置) を返す。正しく読めなければ None"""
        fr = self.raw_frame_at(pos)
        return None if fr is None else (fr[0], fr[1], decode_json(fr[2]), fr[3])

    def raw_frame_at(self, pos: int):
        """frame_at と同じだが、メタ情報は JSON のバイト列のまま返す。"""
        h = self._f.peek(pos, FRAME.size)
        if len(h) < FRAME.size:
            return None
        kind, crc, n = FRAME.unpack(h)
        if kind not in (COMMIT, PART) or pos + FRAME.size + n > self.size or n < 4:
            return None
        body = self._f.peek(pos + FRAME.size, n)
        if zlib.crc32(body) != crc:
            return None
        m = _U32.unpack_from(body)[0]
        if 4 + m > n:
            return None
        return pos + FRAME.size + n, kind, body[4:4 + m], pos + FRAME.size + 4 + m

    def check_decoded(self, pos: int) -> None:
        """読めなくなっている pos の内容が、書きかけではなく、decode の誤りによるものなら例外にする。"""
        if self._f.intact(pos) and self._f.peek(pos, 4) not in (COMMIT, PART):
            raise DecodeError(f"decode returned wrong data for {self._f.path} at {pos}, although the file is not damaged. "
                              "Nothing was changed.")

    def was_durable(self, pos: int) -> bool:
        """
        読めなくなっている pos の内容が、一度はディスクに書き切られていたか。
        どのフレームも、書いた時点で書き切りが済んでいた位置 d を持つ。pos より先まで
        書き切られていたと言うフレームが後ろにあれば、書きかけではなく破損。
        """
        step = 1 << 20
        at = pos
        while at < self.size:
            b = self._f.peek(at, step + 3)
            found = sorted(m.start() for m in _marks.finditer(b))
            after = at + step
            for i in found:
                if at + i < after - step or at + i <= pos:
                    continue
                fr = self.frame_at(at + i)
                if fr is not None:
                    if fr[2]["d"] > pos:
                        return True
                    after = fr[0]  # 正しいフレームの中は調べなくてよい
                    break
            at = after
        return False


# ---------------------------------------------------------------- MANIFEST
def encode_manifest(m: Dict[str, Any]) -> bytes:
    body = encode_json(m)
    return b"DTDBMAN1 %08x\n" % zlib.crc32(body) + body


def decode_manifest(b: bytes) -> Dict[str, Any]:
    if len(b) < 18 or b[:7] != b"DTDBMAN":
        raise CorruptedError("MANIFEST is damaged.")
    if b[:9] != b"DTDBMAN1 ":
        raise UnsupportedFormatError("The database was made by a newer version.")
    if b[9:17] != b"%08x" % zlib.crc32(b[18:]):
        raise CorruptedError("MANIFEST is damaged.")
    try:
        m = decode_json(b[18:])
    except (ValueError, UnicodeDecodeError):
        raise CorruptedError("MANIFEST is damaged.") from None
    if not isinstance(m, dict) or type(m.get("format")) is not int or m["format"] < 1:
        raise CorruptedError("MANIFEST is damaged.")
    if m["format"] > FORMAT_VERSION:
        raise UnsupportedFormatError("The database was made by a newer version.")
    # 番号も、ファイル名になる
    files = m.get("files")
    if type(m.get("commit")) is not int or m["commit"] < 0 or any(
            type(m.get(k)) is not int or not 1 <= m[k] <= MAX_FILE for k in ("log", "next_file")) \
            or not isinstance(files, dict) \
            or ("cols" in m and not isinstance(m["cols"], list)) \
            or ("indexes" in m and not isinstance(m["indexes"], dict)) \
            or any(not isinstance(k, str) or not (k.isascii() and k.isdigit()) for k in files) \
            or any(type(n) is not str or not _data_name.fullmatch(n) for n in files.values()):
        raise CorruptedError("MANIFEST is damaged.")
    return m


# ---------------------------------------------------------------- 要素の塊
def _column(values: List[Any]) -> Tuple[bytes, bytes]:
    """値の列を、1つの JSON 配列と、各値の開始位置の表にする。"""
    kinds = set(map(type, values))
    if kinds == {str}:
        parts = list(map(encode_basestring, values))
    elif kinds <= {int, float} and all(map(isfinite, values)):
        parts = list(map(repr, values))
    else:
        parts = list(map(encode_value, values))
    text = ",".join(parts)
    data = text.encode()
    sizes = map(len, parts) if len(data) == len(text) else (len(p.encode()) for p in parts)
    return b"[" + data + b"]", array("I", accumulate((n + 1 for n in sizes), initial=1)).tobytes()


def encode_block(rows: List[Tuple[int, Dict[str, Any]]], deleted: List[int] = ()) -> bytes:
    """
    rows（番号の昇順）を塊にする。項目ごとに値を並べるので、検索では必要な項目だけを読める。
    deleted は、重ねる塊（パッチ）で「消えた」ことを表す番号。
    """
    parts: List[bytes] = []
    pos = 0

    def add(b: bytes) -> List[int]:
        nonlocal pos
        parts.append(b)
        pos += len(b)
        return [pos - len(b), len(b)]

    n = len(rows)
    h: Dict[str, Any] = {"n": n}
    if n and rows[-1][0] - rows[0][0] + 1 == n:
        h["first"] = rows[0][0]  # 番号が連続していれば、先頭だけを持つ
    elif n:
        h["seq"] = add(array("Q", [s for s, _ in rows]).tobytes())
    if deleted:
        h["del"] = add(array("Q", deleted).tobytes())
    shapes: Dict[Tuple[str, ...], int] = {}
    ids = [shapes.setdefault(tuple(d), len(shapes)) for _, d in rows]
    names = dict.fromkeys(k for s in shapes for k in s)
    if n < SMALL_ROWS or len(shapes) > MAX_SHAPES or len(names) > MAX_COLUMNS or not names:
        a, b = _column([d for _, d in rows])
        h["rows"] = [add(a), add(b)]
    else:
        h["shapes"] = [list(s) for s in shapes]
        if len(shapes) > 1:
            h["shape"] = add(bytes(ids))
        h["cols"] = {}
        for k in names:
            a, b = _column([d.get(k) for _, d in rows])
            h["cols"][k] = [add(a), add(b)]
    head = encode_json(h)
    return b"".join([_U32.pack(len(head)), head, *parts])


class Block:
    """1つの塊を読む。最初に開くときに全体の CRC を確かめ、その後は必要な部分だけを読む。"""
    __slots__ = ("f", "base", "end", "h", "seqs", "deleted", "n")

    def __init__(self, f, off: int, size: int, crc: int):
        b = f.read(off, size)
        if len(b) != size or size < 4 or zlib.crc32(b) != crc:
            raise CorruptedError(f"A block is damaged: {f.path} at {off}")
        m = _U32.unpack_from(b)[0]
        if 4 + m > size:
            raise CorruptedError(f"A block is damaged: {f.path} at {off}")
        try:
            self.h = h = decode_json(b[4:4 + m])
        except (ValueError, UnicodeDecodeError):
            raise CorruptedError(f"A block is damaged: {f.path} at {off}") from None
        self.f = f
        self.base = off + 4 + m
        self.end = off + size
        self.n = h["n"]

        def part(p):
            if p[0] < 0 or p[1] < 0 or 4 + m + p[0] + p[1] > size or p[1] % 8:
                raise CorruptedError(f"A block is damaged: {f.path} at {off}")
            return b[4 + m + p[0]:4 + m + p[0] + p[1]]

        self.seqs = array("Q", part(h["seq"])) if "seq" in h else range(h.get("first", 0), h.get("first", 0) + self.n)
        self.deleted = array("Q", part(h["del"])) if "del" in h else ()

    def _part(self, p) -> bytes:
        if p[0] < 0 or p[1] < 0 or self.base + p[0] + p[1] > self.end:
            raise CorruptedError(f"A block is damaged: {self.f.path} at {self.base}")
        return self.f.read(self.base + p[0], p[1])

    def find(self, seq: int) -> int:
        """seq の行。無ければ -1"""
        q = self.seqs
        if type(q) is range:
            return seq - q.start if q.start <= seq < q.stop else -1
        i = bisect.bisect_left(q, seq)
        return i if i < len(q) and q[i] == seq else -1

    def dicts(self, fields=None, exact: bool = False) -> List[Dict[str, Any]]:
        """
        全行の辞書。fields（一番外側の項目名）を指定すると、その項目だけを読む。
        exact が False なら、無い項目を null として入れてよい（条件判定、ソート、集計は両者を区別しない）。
        """
        h = self.h
        if "rows" in h:
            return decode_items(self._part(h["rows"][0]))
        cols = h["cols"]
        shapes = h["shapes"]
        names = list(cols) if fields is None else [f for f in cols if f in fields]
        if not names:
            return [{} for _ in range(self.n)]
        data = [decode_values(self._part(cols[k][0])) for k in names]
        if len(shapes) > 1 and (exact or fields is None):
            at = {k: i for i, k in enumerate(names)}
            use = [[(k, data[at[k]]) for k in s if k in at] for s in shapes]
            return [{k: c[i] for k, c in use[s]} for i, s in enumerate(self._part(h["shape"]))]
        if len(shapes) == 1 and fields is None:
            names = shapes[0]  # 元の項目の並び順
            data = [data[list(cols).index(k)] for k in names]
        if len(names) == 1:
            k = names[0]
            return [{k: v} for v in data[0]]
        return [dict(zip(names, v)) for v in zip(*data)]

    def row(self, i: int, fields=None) -> Dict[str, Any]:
        """1行だけを、位置の表を使って読む。"""
        h = self.h

        def cell(p) -> bytes:
            pos = self.base + p[1][0] + 4 * i
            if p[1][0] < 0 or pos + 8 > self.end:
                raise CorruptedError(f"A block is damaged: {self.f.path} at {self.base}")
            ab = self.f.read(pos, 8)
            if len(ab) != 8:
                raise CorruptedError(f"A block is damaged: {self.f.path} at {self.base}")
            a, b = struct.unpack("<II", ab)
            if b <= a or p[0][0] < 0 or b - 1 > p[0][1] or self.base + p[0][0] + b - 1 > self.end:
                raise CorruptedError(f"A block is damaged: {self.f.path} at {self.base}")
            return self.f.read(self.base + p[0][0] + a, b - a - 1)

        if "rows" in h:
            return decode_item(cell(h["rows"]))
        shape = self.f.read(self.base + h["shape"][0] + i, 1)[0] if "shape" in h else 0
        names = h["shapes"][shape]
        if fields is not None:
            names = [k for k in names if k in fields]
        return decode_item(b"{" + b",".join(
            encode_basestring(k).encode() + b":" + cell(h["cols"][k]) for k in names) + b"}")


# ---------------------------------------------------------------- 索引
def index_key(v: Any) -> Optional[Tuple[int, Any]]:
    """索引での並び順。null、数値、文字列の順。リスト、マップ、NaN は索引に入れない（None）。"""
    if v is None:
        return 0, 0
    if isinstance(v, str):
        return 2, v
    if isinstance(v, (bool, int, float)):
        return (1, v + 0) if v == v else None  # NaN は、どの値とも等しくなく、大小も無い
    return None


def encode_index_block(entries: List[Tuple[Tuple[int, Any], int]]) -> bytes:
    return encode_value([[None if k[0] == 0 else k[1] for k, _ in entries], [s for _, s in entries]]).encode()


def index_head(key: Tuple[int, Any]) -> Any:
    """塊の最初のキーを、MANIFEST に持つ形（文字列は先頭だけ）にする。"""
    return None if key[0] == 0 else key[1][:KEY_PREFIX] if key[0] == 2 else to_jsonable(key[1])


class IndexRun:
    """並べ替え済みの索引1本。古い項目が残っていてもよい（候補は必ず条件で再判定される）。"""
    __slots__ = ("files", "ref", "heads")

    def __init__(self, files, ref: Dict[str, Any]):
        self.files = files
        self.ref = ref
        self.heads = [index_key(unmark(h)) for h in ref["heads"]]

    def load(self, i: int) -> Tuple[List[Tuple[int, Any]], List[int]]:
        fid, off, size, crc = self.ref["blocks"][i]
        f = self.files[fid]
        b = f.read(off, size)
        if len(b) != size or zlib.crc32(b) != crc:
            raise CorruptedError(f"An index is damaged: {f.path} at {off}")
        keys, seqs = decode_values(b)
        return [index_key(k) for k in keys], seqs

    def entries(self) -> Iterator[Tuple[Tuple[int, Any], int]]:
        for i in range(len(self.heads)):
            keys, seqs = self.load(i)
            yield from zip(keys, seqs)

    def first_block(self, low: Tuple[int, Any]) -> int:
        """low 以上の項目が現れうる最初の塊。"""
        i = bisect.bisect_left(self.heads, low) - 1
        # 見出しが low の先頭部分と同じだけの場合、本当の先頭は low より後ろかもしれない。
        while i > 0 and low[0] == 2 and self.heads[i][0] == 2 and len(self.heads[i][1]) >= KEY_PREFIX \
                and low[1].startswith(self.heads[i][1]):
            i -= 1
        return max(i, 0)
