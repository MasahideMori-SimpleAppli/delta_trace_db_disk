# coding: utf-8
"""
コレクションの状態。

base   : 変更しないファイルにある塊の一覧（MANIFEST の内容）
layers : base より後の変更。古い順に重なり、新しいものが優先される
"""
import bisect
from array import array
from collections import OrderedDict
from threading import Lock
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from delta_trace_db_disk import _format as fmt
from delta_trace_db_disk._format import Block, IndexRun, decode_item, encode_row, has_mark, index_key, is_finite
from delta_trace_db_disk.errors import CorruptedError

SMALL_LAYER = 1000
INDEX_IN_MEMORY = 20_000
MISSING = object()


class Located:
    """ログの中にある要素。中身をメモリに持たない。"""
    __slots__ = ("f", "off", "size")

    def __init__(self, f, off: int, size: int):
        self.f, self.off, self.size = f, off, size


def load_row(v) -> Dict[str, Any]:
    return decode_item(v if type(v) is bytes else v.f.read(v.off, v.size))


class Cache:
    """件数に上限のあるキャッシュ。複数のスレッドから使える。"""

    def __init__(self, limit: int):
        self._d: OrderedDict = OrderedDict()
        self._limit = max(limit, 1)
        self._lock = Lock()

    def get(self, key, make):
        with self._lock:
            if key in self._d:
                self._d.move_to_end(key)
                return self._d[key]
        v = make()
        with self._lock:
            self._d[key] = v
            while len(self._d) > self._limit:
                self._d.popitem(False)
        return v


class Files:
    """番号からデータファイルを得る。名前が消えた後も読めるよう、最初に全て開いておく。"""

    def __init__(self, files: Dict[int, Any], blocks: Cache, indexes: Cache):
        self.open = files
        self._blocks = blocks
        self._indexes = indexes

    def __getitem__(self, fid: int):
        return self.open[fid]

    def block(self, ref) -> Block:
        f = self[ref[0]]
        return self._blocks.get((f.path, ref[1]), lambda: Block(f, ref[1], ref[2], ref[3]))

    def index(self, run: IndexRun, i: int):
        b = run.ref["blocks"][i]
        return self._indexes.get((self[b[0]].path, b[1]), lambda: run.load(i))


class Base:
    """
    変更しない塊の一覧。
    blocks の1行: [ファイル, 位置, 大きさ, CRC, 最初の番号, 最後の番号, 件数, [パッチ...]]
    パッチの1行 : [ファイル, 位置, 大きさ, CRC, 変更の数]  古い順
    """
    __slots__ = ("files", "blocks", "lasts", "runs")

    def __init__(self, files: Optional[Files], blocks: List[list], runs: Dict[str, List[IndexRun]]):
        self.files = files
        self.blocks = blocks
        self.lasts = array("Q", (b[5] for b in blocks))
        self.runs = runs


EMPTY = Base(None, [], {})


class Layer:
    __slots__ = ("rows", "ix", "shared")

    def __init__(self):
        self.rows: Dict[int, Any] = {}  # 番号 -> bytes / Located / None（削除）
        self.ix: Dict[str, Dict[Tuple[int, Any], List[int]]] = {}
        self.shared = False  # True なら、もう変更しない

    def absorb(self, other: "Layer") -> None:
        self.rows.update(other.rows)
        for f, d in other.ix.items():
            mine = self.ix.setdefault(f, {})
            for k, s in d.items():
                if k in mine:
                    mine[k] = mine[k] + s
                else:
                    mine[k] = s


def push(layers: Tuple[Layer, ...], new: Layer) -> Tuple[Layer, ...]:
    """確定した変更を重ねる。読み取り中のクエリが使っている層は変更しない。"""
    if not layers:
        return (new,)
    top = layers[-1]
    if not top.shared:
        top.absorb(new)
        return layers
    if len(top.rows) < SMALL_LAYER:
        both = Layer()
        both.absorb(top)
        both.absorb(new)
        return layers[:-1] + (both,)
    return layers + (new,)


class Col:
    __slots__ = ("id", "name", "serial", "next", "length", "base", "layers", "indexes", "pending", "token",
                 "back")

    def __init__(self, cid: int, name: str, indexes: Iterable[str] = ()):
        self.id = cid
        self.name = name
        self.serial = 0
        self.next = 1  # 次に使う番号。番号は追加した順に増え、再利用しない
        self.length = 0
        self.base = EMPTY
        self.layers: Tuple[Layer, ...] = ()
        self.indexes: Tuple[str, ...] = tuple(indexes)
        self.pending: Dict[str, object] = {}  # まだ作り終えていない索引。次の整理が作る
        self.token = object()  # 整理を始めた後に、中身が丸ごと置き換わっていないかを見分ける
        self.back: frozenset = frozenset()  # 一度消えて元の位置に戻った番号。塊に無いことがある

    def copy(self) -> "Col":
        c = Col.__new__(Col)
        for k in Col.__slots__:
            setattr(c, k, getattr(self, k))
        return c


def nested(d: Any, path: str) -> Any:
    for k in path.split("."):
        if type(d) is dict and k in d:
            d = d[k]
        else:
            return None
    return d


def merged_rows(layers: Tuple[Layer, ...]) -> Dict[int, Any]:
    if len(layers) == 1:
        return layers[0].rows
    out: Dict[int, Any] = {}
    for layer in layers:
        out.update(layer.rows)
    return out


# ---------------------------------------------------------------- 読み取り
def patched(files: Files, ref, fields=None, exact=False):
    """塊にパッチを重ねて (番号の列, 辞書の列) を返す。"""
    b = files.block(ref)
    seqs, ds = b.seqs, b.dicts(fields, exact)
    if ref[7]:
        gone = set()
        for p in ref[7]:
            pb = files.block(p)
            for s, d in zip(pb.seqs, pb.dicts(fields, exact)):
                ds[b.find(s)] = d
            gone.update(pb.deleted)
        if gone:
            keep = [i for i, s in enumerate(seqs) if s not in gone]
            seqs, ds = [seqs[i] for i in keep], [ds[i] for i in keep]
    return seqs, ds


def overlay(seqs, ds, hit: Dict[int, Any]) -> List[Tuple[int, Dict[str, Any]]]:
    """塊の要素に、後の変更（番号 -> bytes / Located / None）を重ねて (番号, 要素) を順に返す。"""
    left = dict(hit)
    out = []
    for s, d in zip(seqs, ds):
        v = left.pop(s, MISSING)
        if v is MISSING:
            out.append((s, d))
        elif v is not None:
            out.append((s, load_row(v)))
    left = [(s, load_row(v)) for s, v in left.items() if v is not None]
    if left:  # 消えて塊から無くなった後に、元の位置に戻った要素
        out = sorted(out + left, key=lambda r: r[0])
    return out


def scan(col: Col, fields=None, exact=False) -> Iterator[Tuple[List[int], List[Dict[str, Any]]]]:
    """追加した順に、(番号の列, 辞書の列) を塊ごとに返す。"""
    rows = merged_rows(col.layers) if col.layers else {}
    keys = sorted(rows)
    k = 0
    files = col.base.files
    for ref in col.base.blocks:
        e = bisect.bisect_right(keys, ref[5], k)
        seqs, ds = patched(files, ref, fields, exact)
        if e > k:
            done = overlay(seqs, ds, {s: rows[s] for s in keys[k:e]})
            seqs, ds = [s for s, _ in done], [d for _, d in done]
            k = e
        yield seqs, ds
    for i in range(k, len(keys), fmt.BLOCK_ROWS):
        part = [s for s in keys[i:i + fmt.BLOCK_ROWS] if rows[s] is not None]
        yield part, [load_row(rows[s]) for s in part]


def read(col: Col, seqs: Iterable[int], fields=None) -> Dict[int, Dict[str, Any]]:
    """番号で要素を読む。無い番号は結果に含めない。"""
    got: Dict[int, Dict[str, Any]] = {}
    groups: Dict[int, List[int]] = {}
    base = col.base
    for s in seqs:
        for layer in reversed(col.layers):
            v = layer.rows.get(s, MISSING)
            if v is not MISSING:
                if v is not None:
                    got[s] = load_row(v)
                break
        else:
            i = bisect.bisect_left(base.lasts, s)
            if i < len(base.blocks) and base.blocks[i][4] <= s:
                groups.setdefault(i, []).append(s)
    for i, part in groups.items():
        ref = base.blocks[i]
        if len(part) * 12 > ref[6]:  # 多ければ、塊ごと読むほうが速い
            seq, ds = patched(base.files, ref, fields)
            all_rows = dict(zip(seq, ds))
            for s in part:
                if s in all_rows:
                    got[s] = all_rows[s]
            continue
        chain = [base.files.block(p) for p in reversed(ref[7])]
        b = base.files.block(ref)
        for s in part:
            for p in chain:
                j = p.find(s)
                if j >= 0:
                    got[s] = p.row(j, fields)
                    break
                if len(p.deleted) and s in p.deleted:
                    break
            else:
                j = b.find(s)
                if j >= 0:
                    got[s] = b.row(j, fields)
    return got


def lookup(col: Col, field: str, low, high, low_in: bool, high_in: bool, out: set, limit: int) -> bool:
    """索引から候補の番号を out に集める。limit を超えたら False（走査のほうが速い）。"""
    base = col.base
    for run in base.runs.get(field, ()):
        for i in range(run.first_block(low), len(run.heads)):
            if run.heads[i] > high:
                break
            keys, seqs = base.files.index(run, i)
            a = bisect.bisect_left(keys, low) if low_in else bisect.bisect_right(keys, low)
            b = bisect.bisect_right(keys, high) if high_in else bisect.bisect_left(keys, high)
            out.update(seqs[a:b])
            if len(out) > limit:
                return False
    for layer in col.layers:
        d = layer.ix.get(field)
        if not d:
            continue
        if low == high:
            out.update(d.get(low, ()))
        else:
            for k, s in d.items():
                if (low <= k if low_in else low < k) and (k <= high if high_in else k < high):
                    out.update(s)
    return len(out) <= limit


# ---------------------------------------------------------------- 変更
class Tx:
    """
    1回の確定ぶんの変更。捨てれば何も変わらない。
    ops と rows が、そのままログのフレームになる。
    """

    def __init__(self, state: "State", spill=None):
        self.state = state
        self.cols: Dict[str, Optional[Col]] = {}
        self.next_cid = state.next_cid
        self.indexes = state.indexes
        self.format = state.format
        self.ops: List[list] = []
        self.rows: List[bytes] = []
        self.bytes = 0
        self.spill = spill  # 大きな変更を、確定の前にログへ流す関数
        self.changed: List[str] = []

    def col(self, name: str) -> Optional[Col]:
        return self.cols[name] if name in self.cols else self.state.cols.get(name)

    def _write(self, name: str) -> Col:
        c = self.cols.get(name)
        if c is None:
            c = self.state.cols[name].copy()
            c.layers = c.layers + (Layer(),)
            self.cols[name] = c
        return c

    def do(self, *op) -> None:
        self.ops.append(list(op))
        self.apply(op)

    def apply(self, op) -> None:
        """要素の中身を伴わない変更。ログの再生でも同じものを使う。"""
        t = op[0]
        if t == "q":  # トランザクションの何番目のクエリの変更か
            return
        if t == "format":  # ここから先に、この版の形式でしか正しく読めない値がある
            if op[1] > fmt.FORMAT_VERSION:
                raise fmt.UnsupportedFormatError("The database was made by a newer version.")
            self.format = op[1]
            return
        if t == "new":  # コレクションを作る
            c = Col(op[1], op[2], self.indexes.get(op[2], ()))
            c.layers = (Layer(),)
            self.cols[op[2]] = c
            self.next_cid = op[1] + 1
        elif t == "drop":
            self.cols[op[1]] = None
        elif t == "clear":
            c = self._write(op[1])
            c.base, c.layers, c.length, c.token, c.back = EMPTY, (Layer(),), 0, object(), frozenset()
        elif t == "serial":
            self._write(op[1]).serial = op[2]
        elif t == "next":  # 作り直したコレクションで、前に使った番号を再び使わないようにする
            self._write(op[1]).next = op[2]
        elif t == "del":
            c = self._write(op[1])
            c.length -= len(op[2])
            rows = c.layers[-1].rows
            for s in op[2]:
                rows[s] = None
        elif t == "copy":  # 塊は変わらないので、一覧を共有するだけで複製できる
            a = self.col(op[1])
            for layer in a.layers:
                layer.shared = True
            b = a.copy()
            b.id, b.name, b.token = op[3], op[2], object()
            b.layers = a.layers + (Layer(),)
            b.indexes = ()
            b.base = Base(a.base.files, a.base.blocks, {})
            self.cols[op[2]] = b
            self.next_cid = op[3] + 1
            b.pending = {}
            for f in self.indexes.get(op[2], ()):
                self._build_index(b, f)
        elif t == "index":
            self.indexes = {**self.indexes, op[1]: [*self.indexes.get(op[1], ()), op[2]]}
            if self.col(op[1]) is not None:
                self._build_index(self._write(op[1]), op[2])
        elif t == "noindex":
            self.indexes = {**self.indexes, op[1]: [f for f in self.indexes.get(op[1], ()) if f != op[2]]}
            if self.col(op[1]) is not None:
                c = self._write(op[1])
                c.indexes = tuple(f for f in c.indexes if f != op[2])
                c.pending = {f: t for f, t in c.pending.items() if f != op[2]}
        else:
            raise fmt.UnsupportedFormatError(f"Unknown operation: {t}")

    def _build_index(self, c: Col, field: str) -> None:
        c.indexes = c.indexes + (field,)
        c.base = Base(c.base.files, c.base.blocks, {f: r for f, r in c.base.runs.items() if f != field})
        if c.length > INDEX_IN_MEMORY:
            # 大きなコレクションの索引は、メモリを使い過ぎないよう、整理のときに区切って作る
            c.pending = {**c.pending, field: object()}
            return
        d: Dict[Tuple[int, Any], List[int]] = {}
        for seqs, ds in scan(c, {field.split(".")[0]}):
            for s, r in zip(seqs, ds):
                k = index_key(nested(r, field))
                if k is not None:
                    d.setdefault(k, []).append(s)
        c.layers[-1].ix[field] = d

    def need_format_3(self) -> None:
        if self.format < 3:
            self.do("format", 3)  # 0.3.0 までの版では、開かずにエラーになる

    @staticmethod
    def put_back(c: Col, seqs) -> None:
        """今は無い番号の要素を戻す準備をする。中身は、この後に set_row で書く。"""
        # c.next 以上の番号（作り直したコレクション）は、set_row が数える
        c.length += sum(s < c.next for s in seqs)
        c.back = c.back.union(seqs)

    def set_row(self, c: Col, seq: int, value, item: Optional[Dict[str, Any]] = None) -> None:
        if seq >= c.next:
            c.next = seq + 1
            c.length += 1
        layer = c.layers[-1]
        layer.rows[seq] = value
        if c.indexes:
            if item is None:
                item = load_row(value)
            for f in c.indexes:
                k = index_key(nested(item, f))
                if k is not None:
                    layer.ix.setdefault(f, {}).setdefault(k, []).append(seq)

    def put(self, name: str, seqs, items: List[Dict[str, Any]], back: bool = False) -> None:
        """
        要素を書く。seqs が range なら追加、リストなら既存の要素の置き換え。
        back が True なら、今は無い番号の要素を、その番号の位置に戻す。
        """
        c = self._write(name)
        data = [encode_row(x) for x in items]
        if any(map(has_mark, data)):
            # 索引を、後で読んだときの値と同じ値で作る
            items = [decode_item(b) if has_mark(b) else x for b, x in zip(data, items)]
            if self.format < 2 and not is_finite(items):
                self.do("format", 2)  # 0.2.0 までの版では、開かずにエラーになる
        if back:
            self.need_format_3()
        sizes = list(map(len, data))
        append = type(seqs) is range and seqs.start >= c.next
        op = ["back" if back else "put", name, seqs.start if append and not back else list(seqs), sizes]
        if back:
            self.put_back(c, seqs)
        for s, b, x in zip(seqs, data, items):
            self.set_row(c, s, b, x)
        self.ops.append(op)
        self.rows += data
        self.bytes += sum(sizes)
        if self.spill is not None:
            self.spill(self)


class State:
    """MANIFEST とログから作られる、データベース全体の状態。本体と整理用のプロセスが共に使う。"""

    def __init__(self):
        self.cols: Dict[str, Col] = {}
        self.indexes: Dict[str, List[str]] = {}
        self.next_cid = 1
        self.commit_id = 0
        self.at = ""  # 最後の確定の時刻
        self.format = fmt.FIRST_FORMAT

    def load(self, m: Dict[str, Any], files: Files) -> None:
        self.next_cid = m["next_cid"]
        self.commit_id = m["commit"]
        self.at = m["at"]
        self.format = m["format"]
        self.indexes = m["indexes"]
        for d in m["cols"]:
            c = Col(d["id"], d["name"], d["indexes"])
            c.serial, c.next, c.length = d["serial"], d["next"], d["length"]
            c.base = Base(files, d["blocks"], {f: [IndexRun(files, r) for r in rs] for f, rs in d["runs"].items()})
            self.cols[c.name] = c

    def begin(self, spill=None) -> Tx:
        return Tx(self, spill)

    def publish(self, tx: Tx) -> None:
        """変更を状態に反映する。"""
        cols = dict(self.cols)
        for name, c in tx.cols.items():
            if c is None:
                cols.pop(name, None)
                continue
            c.layers = push(c.layers[:-1], c.layers[-1])
            cols[name] = c
        self.cols = cols
        self.next_cid = tx.next_cid
        self.indexes = tx.indexes
        self.format = tx.format

    def replay_log(self, f, size: int) -> Tuple[int, int, bool]:
        """
        ログを1本適用する。(正しく読めた位置, 適用した確定の数, 最後まで読めたか) を返す。
        確定されていない PART は適用しない。位置は、最後に確定したフレームの終わりを指す。
        """
        r = fmt.LogReader(f, size)
        good, count, tx = r.pos, 0, None
        while r.pos < size:
            fr = r.frame_at(r.pos)
            if fr is None:
                return good, count, False
            r.pos, kind, meta, at = fr
            if meta["id"] <= self.commit_id:  # MANIFEST に含まれている
                good = r.pos
                continue
            if meta["id"] != self.commit_id + 1:
                raise CorruptedError(f"Commit {self.commit_id + 1} is missing in {f.path}")
            if tx is None:
                tx = self.begin()
            self.replay(tx, meta["ops"], f, at)
            if kind == fmt.COMMIT:
                self.publish(tx)
                self.commit_id += 1
                self.at = meta["at"]
                good, count, tx = r.pos, count + 1, None
        return good, count, tx is None

    def replay(self, tx: Tx, ops, f, pos: int) -> int:
        """ログの1フレームの変更を適用する。要素は、ログの中の位置だけを覚える。"""
        for op in ops:
            if op[0] not in ("put", "back"):
                tx.apply(op)
                continue
            c = tx._write(op[1])
            if op[0] == "back":
                tx.put_back(c, op[2])
            seqs = range(op[2], op[2] + len(op[3])) if type(op[2]) is int else op[2]
            for s, n in zip(seqs, op[3]):
                tx.set_row(c, s, Located(f, pos, n))
                pos += n
        return pos
