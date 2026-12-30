# coding: utf-8
"""
履歴を調べることと、1回の確定だけを元に戻すこと。

履歴は、ログに残っている確定の情報（クエリと Cause）と、変更した要素の番号から読み取る。
どの確定がどの要素を変えたかは、ログの目次（_logindex）で調べ、関係のある確定だけを読む。
コレクション全体を変えた確定の取り消しのように、ある時点の全ての要素が要るときだけ、近い起点からログを適用し直す。
"""
import bisect
import heapq
import os
import re
from collections import deque
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from delta_trace_db import EnumQueryType as T, EnumValueType
from delta_trace_db.query.nodes import comparison_node as cn, logical_node as ln

from delta_trace_db_disk import _format as fmt, _query as qr, _text
from delta_trace_db_disk._format import decode_item, decode_values, encode_json, encode_row
from delta_trace_db_disk._logindex import DEL, EDIT, PUT, LogIndex, op_name as _name
from delta_trace_db_disk._state import Below, Col, EMPTY, Grown, Layer, Located, State, read, scan
from delta_trace_db_disk._update import apply_edits
from delta_trace_db_disk.errors import CorruptedError
from delta_trace_db_disk.queries import HistoryQuery, HistoryResult, UndoQuery, UndoResult

BATCH = 5000
REPLAY_COST = 5  # 要素を1つ目次で探す手間が、確定を適用し直す手間の何倍か
MAX_CONFLICTS = 10  # 結果に入れる、重なった変更の数
_ID = re.compile(rb'\{"id":(\d+),')
_AT = re.compile(rb'"at":"([^"]+)"')
# コレクション全体の形や中身を変えるもの。後に他の変更があると、要素ごとには元に戻せない
WHOLE = frozenset({"clear", "clearAdd", "clearAddCsv", "removeCollection", "renameField", "conformToTemplate", "merge",
                   "copyCollection", "import_dict", "collection_from_dict"})
# 要素を置き換えるもの。0.3.0 までは、連続する要素の置き換えを、追加と同じ形で書くことがあった
REPLACE = frozenset({"renameField", "conformToTemplate", "mask"})
UNKNOWN = object()  # 前の中身が、まだ分からない
Commit = List[Tuple[bytes, Any, int]]  # [(情報の JSON, ファイル, 要素の位置)]。最後が DTCM


def _commits(f, size: int, done: int) -> Iterator[Tuple[int, Commit]]:
    """1本のログの中の、done より後の確定を順に返す。"""
    r = fmt.LogReader(f, size)
    parts: Commit = []
    while r.pos < size:
        fr = r.raw_frame_at(r.pos)
        if fr is None:
            raise CorruptedError(f"{os.path.basename(f.path)} is damaged at {r.pos}.")
        r.pos, kind, meta, at = fr
        m = _ID.match(meta)
        n = int(m[1]) if m else fmt.decode_json(meta)["id"]
        if n <= done:
            continue
        parts.append((meta, f, at))
        if kind == fmt.COMMIT:
            yield n, parts
            parts = []


class Info:
    """1回の確定の情報を、読みやすい形にしたもの。"""

    def __init__(self, n: int, parts: Commit):
        self.id = n
        metas = [fmt.decode_json(p[0]) for p in parts]
        self.meta = metas[-1]
        self.at: str = self.meta["at"]
        self.parts = [(m["ops"], f, at) for m, (_, f, at) in zip(metas, parts)]
        q = self.meta.get("q")
        self.kind: str = self.meta.get("kind", "query")
        self.queries: List[Dict[str, Any]] = [] if q is None else q["queries"] if "queries" in q else [q]
        self.undo_of: Optional[int] = self.meta.get("undo")

    def ops(self) -> Iterator[Tuple[int, list, Any, int]]:
        """(何番目のクエリか, 操作, ファイル, 要素の位置)"""
        k = 0
        for ops, f, at in self.parts:
            for op in ops:
                if op[0] == "q":
                    k = op[1]
                yield k, op, f, at
                if op[0] in fmt.ROW_OPS:
                    at += sum(op[3])

    def names(self) -> List[str]:
        return list(dict.fromkeys(n for _, op, _, _ in self.ops() if (n := _name(op)) is not None))

    def adds(self, k: int, op: list) -> bool:
        """要素を書く操作が、追加かどうか。"""
        return op[0] == "back" or op[0] == "put" and type(op[2]) is int and not (
            k < len(self.queries) and self.queries[k]["type"] in REPLACE)

    def causes(self, target: Optional[str] = None) -> List[Dict[str, Any]]:
        if target is not None and "queries" in (self.meta.get("q") or {}):
            return [q["cause"] for q in self.queries if q.get("target") == target and q.get("cause")]
        own = self.meta.get("cause")
        return ([own] if own else []) + [q["cause"] for q in self.queries if q.get("cause")]

    def whole(self, name: str) -> bool:
        """コレクションを丸ごと変えたか。"""
        for k, op, _, _ in self.ops():
            if _name(op) == name and ((self.queries[k]["type"] if k < len(self.queries) else self.kind) in WHOLE
                                      or op[0] == "drop" or op[0] == "new" and self.kind == "undo"):
                return True
        return False

    def operations(self) -> List[Dict[str, Any]]:
        out: Dict[Tuple[int, str], Dict[str, Any]] = {}
        for k, op, _, _ in self.ops():
            name, t = _name(op), op[0]
            if name is None:
                continue
            kind = self.queries[k]["type"] if k < len(self.queries) else self.kind
            o = out.setdefault((k, name), {"type": kind, "target": name, "added": 0, "updated": 0, "deleted": 0})
            if t in fmt.ROW_OPS:
                o["added" if self.adds(k, op) else "updated"] += len(op[3])
            elif t == "del" and o["deleted"] is not None:
                o["deleted"] += len(op[2])
            elif t in ("clear", "drop"):
                o["deleted"] = None  # 件数はログに無い
            elif t == "copy":
                o["copyOf"] = op[1]
        return list(out.values())

    def entry(self, target: Optional[str] = None) -> Dict[str, Any]:
        causes = self.causes(target)
        d: Dict[str, Any] = {"commitId": self.id, "time": self.at, "kind": self.kind, "operations": self.operations(),
                             "cause": causes[0] if causes else None}
        if self.undo_of is not None:
            d["undoOf"] = self.undo_of
        if self.queries:
            qs = []
            for q in self.queries:
                q = {k: v for k, v in q.items() if k != "addData" and (k != "cause" or len(self.queries) > 1)}
                qs.append(q)
            d["query"] = qs[0] if len(qs) == 1 and "queries" not in self.meta["q"] else {
                "className": "TransactionQuery", "queries": qs}
        return d


def _undone(marks: Iterable[Tuple[int, int, bool]]) -> Dict[int, int]:
    """
    {取り消された確定: それを取り消した確定}。marks は (取り消しの確定, 対象, 一部だけか)。
    取り消しが取り消されていれば、元の確定は生きている。
    """
    out: Dict[int, int] = {}
    for n, target, partial in sorted(marks, reverse=True):
        if n not in out and not partial:
            out[target] = n
    return out


class _Slow(Exception):
    """目次だけでは、過去の中身が分からない。"""


class Past:
    """残っている履歴。始めた後の変更は含まない。"""

    def __init__(self, engine):
        self.engine = engine
        self.bases, logs, self.latest = engine.history_files()
        self.oldest: int = self.bases[0][0]["commit"]
        # 確定の無いログは除く
        self.logs = [(x, *y) for y in logs if y[2] > len(fmt.LOG_HEADER) and (x := self._first(y[1], y[2])) is not None]

    @staticmethod
    def _first(f, size: int) -> Optional[int]:
        start = len(fmt.LOG_HEADER) + fmt.FRAME.size + 4
        if size <= start:
            return None
        b = f.read(start, min(40, size - start))
        if not b:
            return None
        m = _ID.match(b)
        if m is None:
            raise CorruptedError(f"{os.path.basename(f.path)} is damaged.")
        return int(m[1])

    def index(self, i: int) -> LogIndex:
        return self.engine.log_index(*self.logs[i][1:])

    def at(self, commit: int) -> int:
        """確定があるログが、何番目か。"""
        return max(bisect.bisect_right(self.logs, commit, key=lambda x: x[0]) - 1, 0)

    def parts(self, i: int, x: LogIndex, commit: int) -> Commit:
        f, size = self.logs[i][2:]
        r = fmt.LogReader(f, size)
        r.pos = x.frames[commit - x.first]
        out: Commit = []
        while True:
            fr = r.raw_frame_at(r.pos)
            if fr is None:
                raise CorruptedError(f"{os.path.basename(f.path)} is damaged at {r.pos}.")
            r.pos, kind, meta, at = fr
            out.append((meta, f, at))
            if kind == fmt.COMMIT:
                return out

    def info(self, commit: int) -> Info:
        i = self.at(commit)
        return Info(commit, self.parts(i, self.index(i), commit))

    def newest_first(self, before: int) -> Iterator[Tuple[int, Commit]]:
        """before より前の確定を、新しい順に返す。"""
        for i in range(self.at(before - 1), -1, -1):
            x = self.index(i)
            for c in range(min(before - 1, x.last), max(x.first - 1, self.oldest), -1):
                yield c, self.parts(i, x, c)

    def undos(self, after: int) -> List[Tuple[int, int, bool]]:
        """after より後にあった取り消しの (確定, 対象, 一部だけか)"""
        return [tuple(u) for i in range(self.at(after + 1), len(self.logs)) for u in self.index(i).undos if u[0] > after]

    def base(self, before: int) -> Tuple[Dict[str, Any], Any]:
        """before より前で、一番近い起点。"""
        return max((b for b in self.bases if b[0]["commit"] < before), key=lambda b: b[0]["commit"])

    def changed_by(self, name: str, after: int) -> Iterator[int]:
        """after より後の、コレクションを変えた確定を、新しい順に返す。"""
        for i in range(len(self.logs) - 1, self.at(after + 1) - 1, -1):
            x = self.index(i)
            t = x.touches(name)
            if t is not None:
                ops = {*t.op, *(m[0] for m in t.many), *(s[0] for s in t.special if s[1][0] not in ("index", "noindex"))}
                last = 0
                for op in sorted(ops, reverse=True):
                    c = x.commit_of(op)
                    if c <= after:
                        return
                    if c != last:
                        yield c
                    last = c

    def remade(self, name: str, after: int) -> Iterator[int]:
        """after より後の、コレクションを作り直したか消した確定を、新しい順に返す。"""
        for i in range(len(self.logs) - 1, self.at(after + 1) - 1, -1):
            x = self.index(i)
            t = x.touches(name)
            for op, what in reversed(t.special if t is not None else ()):
                if what[0] in ("new", "drop", "copy") and x.commit_of(op) > after:
                    yield x.commit_of(op)

    def last_touch(self, name: str, seq: int, after: int, skip: Set[int]) -> Optional[int]:
        """after より後で、最後に要素を変えた確定。skip の確定は数えない。"""
        for i in range(len(self.logs) - 1, self.at(after + 1) - 1, -1):
            x = self.index(i)
            t = x.touches(name)
            if t is None:
                continue
            ops = [op for _, op, _, _, _ in x.events(self.logs[i][2], name, [seq])]
            ops += [op for op, what in t.special if what[0] not in ("serial", "index", "noindex")]
            for op in sorted(ops, reverse=True):
                c = x.commit_of(op)
                if c <= after:
                    return None
                if c not in skip:
                    return c
        return None

    def around(self, name: str, seqs: Iterable[int], commit: int) -> Tuple[Optional[Col], Optional[Col]]:
        """
        確定の直前と直後の、コレクションの状態。中身が正しいのは seqs の要素だけ。
        ログの目次から、要素ごとに最後の変更を探すので、履歴の長さにほとんど影響されない。
        """
        m, files = self.base(commit)
        state = _load(m, files, {name})
        first, last = self.at(m["commit"] + 1), self.at(commit)
        seqs = set(seqs)
        if len(seqs) * (last - first + 1) * REPLAY_COST > commit - m["commit"] + 20000:
            raise _Slow  # 始めから適用し直すほうが速い
        a = state.cols.get(name)
        b, since = a, (-1, 0)  # 今のコレクションが始まった所
        limits = []
        whole: List[Tuple[int, int, list]] = []
        for i in range(first, last + 1):
            x = self.index(i)
            t = x.touches(name)
            whole += [(i, *s) for s in t.special if x.commit_of(s[0]) > m["commit"]] if t is not None else []
        lo, hi = self.index(last).ops_of(commit)
        for i, op, what in whole:
            if (i, op) >= (last, hi):
                break
            if (i, op) >= (last, lo) and not limits:
                limits.append((b, since))
            if what[0] == "copy":
                raise _Slow
            if what[0] in ("new", "clear", "drop"):
                c = None if what[0] == "drop" else Col(what[1], name) if what[0] == "new" else b.copy()
                if c is not None:
                    c.base = EMPTY
                b, since = c, (i, op)
        if not limits:
            limits.append((b, since))
        limits.append((b, since))
        rows: List[Dict[int, Any]] = [{}, {}]
        for i in range(first, last + 1):
            x, f = self.index(i), self.logs[i][2]
            for s, op, k, at, size in x.events(f, name, seqs):
                if x.commit_of(op) <= m["commit"]:
                    continue
                for j, end in ((0, lo), (1, hi)):
                    c, start = limits[j]
                    if c is None or (i, op) < start or (i, op) >= (last, end):
                        continue
                    now = Located(f, at, size)
                    if k == EDIT:
                        old = rows[j].get(s)
                        now = Grown(old if old is not None else Below(c.base, s), now)
                    rows[j][s] = None if k == DEL else now
        out = []
        for (c, _), r in zip(limits, rows):
            if c is not None:
                c = c.copy()
                c.layers = (Layer(),)
                c.layers[0].rows = r
            out.append(c)
        return out[0], out[1]


def _seqs(info: Info, name: str) -> Set[int]:
    """確定が書いた、または消した要素の番号。"""
    out: Set[int] = set()
    for _, op, _, _ in info.ops():
        if _name(op) == name and op[0] in (*fmt.ROW_OPS, "del"):
            out.update(range(op[2], op[2] + len(op[3])) if type(op[2]) is int else op[2])
    return out


def states_of(past: Past, info: Info, names: Set[str]) -> Tuple[Dict[str, Col], Dict[str, Col]]:
    """確定の直前と直後の状態。コレクションを丸ごと変えていなければ、変えた要素だけが正しい。"""
    a, b = {}, {}
    try:
        for n in names:
            if info.whole(n):
                raise _Slow
            x, y = past.around(n, _seqs(info, n), info.id)
            if x is not None:
                a[n] = x
            if y is not None:
                b[n] = y
        return a, b
    except _Slow:
        out: List[Any] = []
        states_around(past, [info.id], names, lambda _, x, y: out.extend((x, y)))
        return out[0], out[1]


# ---------------------------------------------------------------- 検索
def _must_have(node) -> Optional[bytes]:
    """条件に合う要素の JSON が、必ず含むバイト列（項目名と値）。分からなければ None"""
    if isinstance(node, ln.AndNode):
        return max(filter(None, map(_must_have, node.conditions)), key=len, default=None)
    if type(node) is cn.FieldEquals and node.v_type == EnumValueType.auto_:
        v = node.value
        k = encode_json(node.field.split(".")[-1]) + b":"
        if isinstance(v, str) and v:
            return k + encode_json(v)
        if type(v) is int and 0 <= v < 1 << 50:  # 5.0 とも等しい
            return k + str(v).encode() if v else k  # 0 は -0.0 とも等しい
    return None


class _More(Exception):
    """copyCollection の元のコレクションも調べる必要がある。"""

    def __init__(self, name: str):
        self.name = name


class _ItemTracker:
    """条件に一度でも合った要素を、番号で追いかける。"""

    def __init__(self, q: HistoryQuery, names: Set[str], past: Past):
        self.q = q
        self.past = past
        self.names = names
        self.must = _must_have(q.item_node)
        self.match = q.item_node.evaluate
        self.alive: Dict[str, Dict[int, Any]] = {n: {} for n in names}  # 番号 -> 今の中身。消えていれば None
        self.tops = qr._tops(qr.node_fields(q.item_node))
        m, files = past.bases[0]
        state = _load(m, files, names)
        for name, c in state.cols.items():
            seqs = [x for ss, ds in scan(c, self.tops) for x, d in zip(ss, ds) if self.match(d)]
            for k in range(0, len(seqs), BATCH):
                self.alive[name].update(read(c, seqs[k:k + BATCH]))

    def feed(self, info: Info) -> List[Tuple[Any, Any, int]]:
        """対象のコレクションの、追いかけている要素の (前, 後, 番号)。この確定で初めて条件に合った要素の前は UNKNOWN"""
        before: Dict[Tuple[int, int], Any] = {}
        gen = 0  # コレクションが作り直されると、番号の意味が変わる
        done: List[Tuple[Any, Any, int]] = []

        def touch(name, s, old=None):
            if name == self.q.target:
                before.setdefault((gen, s), self.alive[name].get(s, old))

        for idx, (k, op, f, at) in enumerate(info.ops()):
            t, name = op[0], _name(op)
            if name not in self.names:
                continue
            rows = self.alive[name]
            if t in ("put", "back"):
                seqs = range(op[2], op[2] + len(op[3])) if type(op[2]) is int else op[2]
                data = f.read(at, sum(op[3]))
                if self.must is not None and self.must not in data and (t == "put" and info.adds(k, op) or not rows):
                    continue
                i = 0
                for s, n in zip(seqs, op[3]):
                    b = data[i:i + n]
                    i += n
                    if s in rows:
                        touch(name, s)
                        rows[s] = decode_item(b)
                    elif self.must is None or self.must in b:
                        d = decode_item(b)
                        if self.match(d):
                            touch(name, s, None if info.adds(k, op) else UNKNOWN)
                            rows[s] = d
            elif t == "edit":
                for s, n in zip(op[2], op[3]):
                    e = decode_values(f.read(at, n))
                    at += n
                    if s in rows:
                        touch(name, s)
                        if rows[s] is not None:
                            rows[s] = apply_edits(decode_item(encode_row(rows[s])), e)
                    elif self.tops is None or any(x[0][0] in self.tops for x in e):
                        d = self.after(info, name, s, idx)  # 変わった所だけでは、条件に合うかどうかが分からない
                        if d is not None and self.match(d):
                            touch(name, s, UNKNOWN)
                            rows[s] = d
            elif t == "del":
                for s in op[2]:
                    if s in rows:
                        touch(name, s)
                        rows[s] = None
            elif t in ("clear", "drop", "new", "copy"):
                for s in [s for s, d in rows.items() if d is not None]:
                    touch(name, s)
                    rows[s] = None
                if t != "clear":
                    if name == self.q.target:
                        done += [(b, None, s) for (_, s), b in before.items()]
                        before.clear()
                        gen += 1
                    rows.clear()
                if t == "copy":
                    if op[1] not in self.names:
                        raise _More(op[1])
                    for s, d in self.alive[op[1]].items():
                        touch(name, s)
                        rows[s] = d
        now = self.alive.get(self.q.target, {})
        done += [(b, now.get(s), s) for (_, s), b in before.items()]
        return [x for x in done if x[0] is not None or x[1] is not None]


    def after(self, info: Info, name: str, seq: int, stop: int) -> Optional[Dict[str, Any]]:
        try:
            a, _ = self.past.around(name, [seq], info.id)
        except _Slow:
            a = states_of(self.past, info, {name})[0].get(name)
        d = read(a, [seq]).get(seq) if a is not None else None
        for idx, (_, op, f, at) in enumerate(info.ops()):
            if idx > stop:
                break
            if _name(op) != name:
                continue
            t = op[0]
            if t in ("put", "back"):
                seqs = range(op[2], op[2] + len(op[3])) if type(op[2]) is int else op[2]
                if type(seqs) is range:
                    if seqs.start <= seq < seqs.stop:
                        j = seq - seqs.start
                        d = decode_item(f.read(at + sum(op[3][:j]), op[3][j]))
                elif seq in seqs:
                    j = seqs.index(seq)
                    d = decode_item(f.read(at + sum(op[3][:j]), op[3][j]))
            elif t == "edit":
                if seq in op[2] and d is not None:
                    j = op[2].index(seq)
                    d = apply_edits(decode_item(encode_row(d)), decode_values(f.read(at + sum(op[3][:j]), op[3][j])))
            elif t == "del":
                if seq in op[2]:
                    d = None
            elif t in ("clear", "drop", "new"):
                d = None
        return d

    def commits(self, i: int) -> Optional[Iterator[int]]:
        """i 番目のログで、feed する必要がある確定。全てなら None"""
        if self.must is None or len(self.must) > (1 << 20) or len(self.names) > 1:
            return None
        return self._commits(i, self.past.index(i))

    def _commits(self, i: int, x: LogIndex) -> Iterator[int]:
        name, rows = self.q.target, self.alive[self.q.target]
        t = x.touches(name)
        if t is None:
            return
        wait = {x.commit_of(s[0]) for s in t.special}
        wait.update(x.commit_of(op) for op, k in zip(t.op, t.kind) if k == EDIT)
        wait.update(x.commit_of(m[0]) for m in t.many if m[1] == EDIT)
        f, size = self.past.logs[i][2:]
        pos, step, n = x.frames[0], 8 << 20, len(self.must)
        number = self.must[-1:].isdigit()
        while pos < size:  # 値が書かれている所を探す
            b = f.read(pos, min(step, size - pos))
            j = b.find(self.must)
            while j >= 0:
                if number and b[j + n:j + n + 1].isdigit():  # 5 を探すときの 57
                    j = b.find(self.must, j + n)
                    continue
                k = bisect.bisect_right(x.frames, pos + j)
                wait.add(x.first + k - 1)
                if k == len(x.frames):
                    break
                j = b.find(self.must, max(x.frames[k] - pos, j + 1))
            pos += max(len(b) - n + 1, 1) if len(b) == step else len(b)
        known: Set[int] = set()

        def follow(after: int) -> None:
            """追いかけている要素の、これより後の変更を加える。"""
            new = [s for s in rows if s not in known]
            known.update(new)
            for _, op, _, _, _ in x.events(f, name, new):
                c = x.commit_of(op)
                if c > after and c not in wait:
                    wait.add(c)
                    heapq.heappush(heap, c)

        heap = sorted(wait)
        follow(0)
        while heap:
            c = heapq.heappop(heap)
            n = len(rows)
            if c > self.past.oldest:
                yield c  # この間に feed される
            if len(rows) != n or known - rows.keys():
                known &= rows.keys()  # コレクションが作り直されると、番号の意味が変わる
                follow(c)


def search(engine, q: HistoryQuery, only_target: Optional[str] = None) -> HistoryResult:
    names = {q.target}
    while True:
        try:
            return _search(engine, q, names, only_target)
        except _More as e:
            names.add(e.name)


_KANJI = re.compile("[㐀-䶿一-鿿]{1,2}")


def _word_filter(w: _text.Word) -> Optional[Callable[[bytes, bytes], bool]]:
    """
    Cause の JSON（そのままと、小文字にしたもの）を見て、その言葉が無いと言い切れるときに False を返す関数。
    JSON を読む前に、ほとんどの確定を除くため。書き方が1通りに決まらない言葉なら None
    """
    if isinstance(w, _text.Group):
        return None
    if w.kanji:  # 取消と取り消し
        need = [k.encode() for k in w.kanji]
        return lambda raw, low: all([k in raw for k in need])
    t = w.stem or w.text
    b = t.encode()
    if t.isascii():
        return lambda raw, low: b in low or b"\xef\xbc" in raw or b"\xef\xbd" in raw  # 全角の英数字は、読んで確かめる
    return (lambda raw, low: b in raw) if _KANJI.fullmatch(t) else None


def _search(engine, q: HistoryQuery, names: Set[str], only_target: Optional[str] = None) -> HistoryResult:
    if q.text and (error := _text.too_long(q.text)):
        return HistoryResult(False, [], error_message=error)
    past = Past(engine)
    done = past.oldest
    tracker = _ItemTracker(q, names, past) if q.item_node is not None else None
    want = None if q.limit is None else min(q.limit, max(past.latest - done, 0)) + 1
    words = [w for w in _text.words(q.text) if not w.phrase] if q.text else []
    if q.text and not words:
        return HistoryResult(False, [], error_message="text has no words to look for.")
    since, until = ((t.isoformat(timespec="microseconds") if t else None) for t in (q.since, q.until))
    need = [encode_json(v) for v in (q.who, q.serial, q.target if tracker is None else None) if v is not None]
    filters = [f for f in map(_word_filter, words) if f is not None]

    def quick(n: int, parts: Commit) -> bool:
        """JSON を読まずに分かる範囲で、合わないものを除く。"""
        if q.commit_id is not None and n != q.commit_id:
            return False
        if q.before_commit is not None and (n <= q.before_commit if q.oldest_first else n >= q.before_commit):
            return False
        meta = parts[-1][0]
        if since is not None or until is not None:
            at = _AT.search(meta)[1].decode()
            if since is not None and at < since or until is not None and at >= until:
                return False
        if filters:
            low = meta.lower()
            if not all(f(meta, low) for f in filters):
                return False
        return all(b in meta or len(parts) > 1 and any(b in p[0] for p in parts) for b in need)

    def match(info: Info) -> bool:
        if q.target is not None and tracker is None and q.target not in info.names():
            return False
        if q.who is None and q.serial is None and not words:
            return True
        for c in info.causes(only_target):
            if q.who is not None and c["who"]["id"] != q.who:
                continue
            if q.serial is not None and q.serial not in (c.get("serial"), c.get("chainParentSerial")):
                continue
            if words:
                texts: List[str] = [c["what"], c["why"], c["from"]]
                _text.collect_text(c.get("context"), texts)
                doc = _text.normalize("\n".join(texts))
                if not all(w.strict(doc) for w in words):
                    continue
            return True
        return False

    def visit(i: int) -> Iterator[Tuple[Info, Any]]:
        """i 番目のログの、合う確定を古い順に返す。"""
        some = tracker.commits(i) if tracker is not None else None
        if some is None:
            source = _commits(*past.logs[i][2:], done)
        else:
            x = past.index(i)
            source = ((c, past.parts(i, x, c)) for c in some)
        for n, parts in source:
            info = changes = None
            if tracker is not None:
                changes = tracker.feed(info := Info(n, parts))
                if not changes:
                    continue
            if quick(n, parts) and match(info or (info := Info(n, parts))):
                yield info, changes

    found: List[Tuple[Info, Any]] = []
    if tracker is not None or q.oldest_first:
        last: deque = deque(maxlen=None if q.oldest_first else want)
        for i in range(len(past.logs)):  # 要素を追いかけるには、始めから順に調べる必要がある
            for x in visit(i):
                last.append(x)
                if q.oldest_first and len(last) == want:
                    break
            if q.oldest_first and len(last) == want:
                break
        found = list(last) if q.oldest_first else list(reversed(last))
    else:
        before = min(x for x in (past.latest + 1, q.before_commit, q.commit_id and q.commit_id + 1) if x is not None)
        for n, parts in past.newest_first(before) if before > done + 1 and q.commit_id != 0 else ():
            if since is not None and _AT.search(parts[-1][0])[1].decode() < since:
                break  # 時刻は後戻りしない
            if quick(n, parts) and match(info := Info(n, parts)):
                found.append((info, None))
                if len(found) == want:
                    break
            if q.commit_id is not None:
                break
    more = want is not None and len(found) >= want
    if want is not None:
        found = found[:q.limit]
    undone = _undone(past.undos(min(i.id for i, _ in found))) if found else {}
    out = []
    changed = _changes(past, [i for i, _ in found], q) if q.with_changes and tracker is None else {}
    old: Dict[int, Dict[int, Any]] = {}
    for info, items in found if q.with_changes else ():
        seqs = [s for b, _, s in items or () if b is UNKNOWN]
        if seqs:
            col = states_of(past, info, {q.target})[0].get(q.target)
            old[info.id] = read(col, seqs) if col is not None else {}
    for info, items in found:
        d = info.entry(only_target)
        if info.id in undone:
            d["undoneBy"] = undone[info.id]
        if q.with_changes:
            d["changes"] = changed.get(info.id, []) if items is None else [
                {"target": q.target, "before": old[info.id].get(s) if b is UNKNOWN else b, "after": a}
                for b, a, s in items[:q.max_changes]]
        out.append(d)
    return HistoryResult(True, out, more)


def last_change(engine, name: str, node) -> Optional[Dict[str, Any]]:
    """条件に合う、ただ1つの要素を最後に変えた確定。履歴に無いか、1つに決まらなければ None"""
    c = engine.snapshot([name]).get(name)
    found = qr.match(c, node, keep=False) if c is not None else []
    if len(found) != 1:
        return None
    past = Past(engine)
    n = past.last_touch(name, found[0][0], past.oldest, frozenset()) if past.logs else None
    return past.info(n).entry() if n else None


# ---------------------------------------------------------------- 過去の中身
def _load(m: Dict[str, Any], files, names: Optional[Set[str]]) -> State:
    """MANIFEST の時点の状態。索引は使わない。"""
    s = State()
    s.load({**m, "indexes": {}, "cols": [{**c, "indexes": [], "runs": {}} for c in m["cols"]
                                         if names is None or c["name"] in names]}, files)
    return s


def _replay(state: State, info: Info, names: Set[str]) -> None:
    """対象のコレクションの変更だけを適用する。"""
    tx = state.begin()
    for _, op, f, at in info.ops():
        if op[0] in ("q", "index", "noindex", "format") or _name(op) not in names:
            continue
        if op[0] == "copy" and op[1] not in names:
            raise _More(op[1])
        state.replay(tx, [op], f, at)
    state.publish(tx)
    state.commit_id = info.id


def _fixed(state: State) -> Dict[str, Col]:
    out = {n: c.copy() for n, c in state.cols.items()}
    for c in out.values():
        if c.layers:
            c.layers[-1].shared = True
    return out


def states_around(past: Past, wanted: Iterable[int], names: Set[str],
                  each: Callable[[Info, Dict[str, Col], Dict[str, Col]], None]) -> None:
    """wanted の確定ごとに、each(情報, 直前の状態, 直後の状態) を呼ぶ。近い起点から、全てのログを適用する。"""
    left = set(wanted)
    first, last = min(left), max(left)
    names = set(names)
    while True:
        m, files = past.base(first)
        state = _load(m, files, names)
        try:
            for _, n, f, size in past.logs:
                if n < m["log"]:
                    continue
                for c, parts in _commits(f, size, m["commit"]):
                    info = Info(c, parts)
                    before = _fixed(state) if c in left else None
                    _replay(state, info, names)
                    if before is not None:
                        each(info, before, _fixed(state))
                    if c >= last:
                        return
            raise CorruptedError(f"Commit {last} is missing.")
        except _More as e:
            names.add(e.name)


def item_changes(info: Info, name: str, a: Optional[Col], b: Optional[Col]) -> Iterator[List[Tuple[int, Any, Any]]]:
    """1つのコレクションの (番号, 前, 後) を、まとまりごとに返す。"""
    if a is not None and b is not None and a.id == b.id:
        ops = [op for _, op, _, _ in info.ops() if _name(op) == name]
        if any(op[0] == "clear" for op in ops):
            for ss, ds in scan(a):
                yield [(s, d, None) for s, d in zip(ss, ds)]
            for ss, ds in scan(b):
                yield [(s, None, d) for s, d in zip(ss, ds)]
            return
        order = sorted(_seqs(info, name))
        for i in range(0, len(order), BATCH):
            part = order[i:i + BATCH]
            x, y = read(a, part), read(b, part)
            yield [(s, x.get(s), y.get(s)) for s in part if s in x or s in y]
        return
    for c, gone in ((a, True), (b, False)):
        if c is not None:
            for ss, ds in scan(c):
                yield [(s, d, None) if gone else (s, None, d) for s, d in zip(ss, ds)]


def _changes(past: Past, found: List[Info], q: HistoryQuery) -> Dict[int, List[Dict[str, Any]]]:
    out: Dict[int, List[Dict[str, Any]]] = {}
    if not found or q.max_changes == 0:
        return out

    def each(info: Info, before, after):
        got = out[info.id] = []
        for name in info.names():
            if q.target is not None and name != q.target:
                continue
            for part in item_changes(info, name, before.get(name), after.get(name)):
                got += [{"target": name, "before": x, "after": y} for _, x, y in part[:q.max_changes - len(got)]]
                if len(got) >= q.max_changes:
                    return

    used = lambda i: {q.target} if q.target is not None else set(i.names())
    slow = []
    for i in found:
        try:
            if any(map(i.whole, used(i))):
                raise _Slow
            cols = {n: past.around(n, _seqs(i, n), i.id) for n in used(i)}
            each(i, {n: a for n, (a, _) in cols.items()}, {n: b for n, (_, b) in cols.items()})
        except _Slow:
            slow.append(i)
    if slow:  # 同じログを何度も適用し直さないよう、まとめて調べる
        states_around(past, [i.id for i in slow], {n for i in slow for n in used(i)}, each)
    return out


# ---------------------------------------------------------------- 取り消し
class _Again(Exception):
    pass


class _Refused(Exception):
    pass


def _same(a, b) -> bool:
    return (a is None) == (b is None) and (a is None or encode_row(a) == encode_row(b))


def _same_contents(a: Optional[Col], b: Optional[Col], again: bool) -> bool:
    """同じ中身か。間に作り直されたとき（番号が 0 から付け直される）は、両方が空のときだけ同じとみなす。"""
    if a is None or b is None or a.length != b.length:
        return a is b
    if again:
        return a.length == 0

    def rows(c):
        for ss, ds in scan(c):
            yield from zip(ss, ds)

    return all(s == t and _same(x, y) for (s, x), (t, y) in zip(rows(a), rows(b)))


_NONE = object()


def _extends(a: List[Any], b: List[Any]) -> bool:
    """b が、a の末尾に加えただけのものか。"""
    return len(a) <= len(b) and _same({"v": a}, {"v": b[:len(a)]})


def merge_back(x: Dict[str, Any], y: Dict[str, Any], c: Dict[str, Any], path: str, bad: List[str]) -> Dict[str, Any]:
    """
    c（今）から、x（前）→ y（後）の変更だけを元に戻したものを返す。
    y の後に変わった項目は戻せないので、名前を bad に加える。マップは中の項目ごとに、それ以外は値ごとに比べる。
    リストの末尾への追加だけは、後からさらに加わっていても戻せる。
    """
    out = dict(c)
    for k in {**y, **x}:
        a, b, now = x.get(k, _NONE), y.get(k, _NONE), c.get(k, _NONE)
        if a is not _NONE and b is not _NONE and _same({"v": a}, {"v": b}):
            continue
        if now is b or now is not _NONE and b is not _NONE and _same({"v": now}, {"v": b}):
            if a is _NONE:
                out.pop(k, None)
            else:
                out[k] = a
        elif type(a) is dict and type(b) is dict and type(now) is dict:
            out[k] = merge_back(a, b, now, f"{path}{k}.", bad)
        elif (a is _NONE or type(a) in (list, type(None))) and type(b) is list and type(now) is list and _extends(
                a or [] if a is not _NONE else [], b) and _extends(b, now):
            # リストの末尾に加えただけなら、その後に加わったものを残して、加えたものだけを除ける
            out[k] = now[:len(a) if type(a) is list else 0] + now[len(b):]
        elif not (now is a or now is not _NONE and a is not _NONE and _same({"v": now}, {"v": a})):
            bad.append(path + k)
    return out


def undo(engine, q: UndoQuery, allowed: Callable[[str, str], bool], changed: List[str]) -> UndoResult:
    """allowed(コレクション, 操作) は、add、update、delete、removeCollection の権限があるか。"""
    for _ in range(10):
        try:
            return _undo(engine, q, allowed, changed)
        except _Again:  # 調べている間に、対象が変わった
            changed.clear()
        except _Refused as e:
            return UndoResult(False, error_message=str(e))
    return UndoResult(False, error_message="The collection is being changed by others. Try again later.")


def _undo(engine, q: UndoQuery, allowed, changed: List[str]) -> UndoResult:
    n = q.commit_id
    seen = engine.state.cols  # この辞書は、確定のたびに新しいものに置き換わる
    past = Past(engine)
    oldest, latest = past.oldest, past.latest
    if n > latest:
        raise _Refused(f"Commit {n} does not exist. The last commit is {latest}.")
    if n <= oldest:
        raise _Refused(f"Commit {n} cannot be undone, because the history up to commit {oldest} has been purged.")
    info = past.info(n)
    names = info.names()

    def need(name: str, what: str) -> None:
        if not allowed(name, what):
            raise _Refused("Operation not permitted.")

    for name in names:
        need(name, "search")
    undone = _undone(past.undos(n))
    if n in undone:
        raise _Refused(f"Commit {n} has already been undone by commit {undone[n]}.")
    if info.kind in ("create_index", "drop_index"):
        raise _Refused(f"Commit {n} ({info.kind}) did not change any item. Use drop_index or create_index.")
    # 後の確定どうしで取り消し合ったものは、無かったのと同じ
    canceled = {x for target, by in undone.items() if target > n for x in (target, by)}

    def last_change(name: str, only_again: bool = False) -> Optional[int]:
        """name を最後に変えた確定。only_again が True なら、作り直したものだけを数える。"""
        return next((c for c in (past.remade(name, n) if only_again else past.changed_by(name, n)) if c not in canceled), None)

    def conflict(name: str, by: Optional[int], item=None, fields=None) -> Dict[str, Any]:
        i = past.info(by) if by else None
        d = {"target": name, "commitId": by, "time": i.at if i else None,
             "cause": (i.causes(name) or [None])[0] if i else None, "item": item}
        return {**d, "fields": fields} if fields else d

    whole = {x for x in names if info.whole(x)}
    blocked: List[Dict[str, Any]] = []
    before, after = states_of(past, info, set(names))
    conflicts: List[Tuple[str, int, Any, Any]] = []  # (名前, 番号, 今の中身, 重なった項目)
    report: List[Dict[str, Any]] = []

    def run(tx):
        settled = set()
        for name in names:
            if name in whole:
                if _same_contents(after.get(name), tx.col(name), last_change(name, True) is not None):  # 後の変更があっても、結局は同じ中身
                    settled.add(name)
                elif last_change(name) or engine.state.cols.get(name) is seen.get(name):
                    # 取り消し合った確定だけでも、入れ違いに取り消すと、変更が残ることがある
                    by = last_change(name) or next(past.changed_by(name, n), None)
                    blocked.append(conflict(name, by))
                else:
                    raise _Again
        if blocked:
            return None, None
        for name in names:
            a, b, cur = before.get(name), after.get(name), tx.col(name)
            unchanged = name in settled or engine.state.cols.get(name) is seen.get(name) and not last_change(name)
            count = {"target": name, "added": 0, "updated": 0, "deleted": 0}
            gone = False
            if not unchanged and a is None and not last_change(name):
                raise _Again
            if name in whole and (a is None or b is None or a.id != b.id):
                if cur is not None:
                    need(name, "removeCollection")
                    count["deleted"] = cur.length
                    tx.do("drop", name)
                if a is not None:
                    need(name, "add")
                    qr.new_collection(tx, name)
                    tx.need_format(3)
                    tx.do("next", name, a.next)
                    for ss, ds in scan(a):
                        if ss:
                            tx.put(name, ss, ds, back=True)
                            count["added"] += len(ss)
                    serial = max(a.serial, cur.serial if cur is not None else 0)
                    if serial:
                        tx.do("serial", name, serial)
            else:
                if name not in settled and (cur is None or cur.id != (b or a).id and last_change(name, True)):
                    conflicts.append((name, 0, None, None))
                    continue
                for part in item_changes(info, name, a, b):
                    now = read(cur, [s for s, _, _ in part])
                    dels, puts, backs = [], [], []
                    for s, x, y in part:
                        c = now.get(s)
                        if _same(x, y) or _same(c, x):
                            continue
                        if not _same(c, y):
                            bad: List[str] = []
                            if x is not None and y is not None and c is not None:  # 他の項目の変更は残す
                                back = merge_back(x, y, c, "", bad)
                                if not _same(back, c) and (not bad or q.skip_conflicts):
                                    puts.append((s, back))
                                if not bad:
                                    continue
                            conflicts.append((name, s, c, bad))
                        elif x is None:
                            dels.append(s)
                        else:
                            (backs if c is None else puts).append((s, x))
                    if dels:
                        need(name, "delete")
                        tx.do("del", name, dels)
                    if puts:
                        need(name, "update")
                        tx.put(name, [s for s, _ in puts], [d for _, d in puts])
                    if backs:
                        need(name, "add")
                        tx.put(name, [s for s, _ in backs], [d for _, d in backs], back=True)
                    count["deleted"] += len(dels)
                    count["updated"] += len(puts)
                    count["added"] += len(backs)
                c = tx.col(name)
                if name in whole and a.serial > c.serial:  # 連番は、clear で 0 に戻していたときだけ元に戻す
                    need(name, "add")
                    tx.do("serial", name, a.serial)
                gone = a is None and unchanged and c.length == 0
                if gone:  # この確定が作り、他に使われていない
                    need(name, "removeCollection")
                    tx.do("drop", name)
            if count["added"] or count["updated"] or count["deleted"] or name in whole or gone:
                report.append(count)
                changed.append(name)
        if conflicts and not q.skip_conflicts or not tx.cols:
            return None, None
        meta: Dict[str, Any] = {"kind": "undo", "undo": n}
        if conflicts:
            meta["partial"] = True
        if q.cause is not None:
            meta["cause"] = qr.slim_cause(q.cause.to_dict())
        return engine.state.commit_id + 1, meta

    commit = engine.write(run)
    if blocked:
        kinds = ", ".join(dict.fromkeys(o["type"] for o in info.operations() if o["target"] in whole))
        return UndoResult(False, conflicts=blocked, conflict_count=len(blocked), error_message=(
            f"Commit {n} ({kinds}) changed a whole collection, and the collection was changed again later. "
            "Undo the later commits first."))
    details = [conflict(x, past.last_touch(x, s, n, canceled) or last_change(x), item, fields)
               for x, s, item, fields in conflicts[:MAX_CONFLICTS]]
    if commit is None:
        changed.clear()
        if conflicts:
            return UndoResult(False, conflicts=details, conflict_count=len(conflicts), error_message=(
                f"{len(conflicts)} item(s) changed by commit {n} were changed again later, so nothing was undone. "
                "Undo the later commits first, or set skipConflicts to undo only what was not changed later."))
        return UndoResult(False, error_message=f"The items changed by commit {n} already have their previous contents.")
    return UndoResult(True, commit, report, details, len(conflicts))
