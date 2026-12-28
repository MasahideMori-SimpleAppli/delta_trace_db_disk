# coding: utf-8
"""
履歴を調べることと、1回の確定だけを元に戻すこと。

履歴は、ログに残っている確定の情報（クエリと Cause）と、変更した要素の番号から読み取る。
新しい確定から順に調べるときは、ログのファイルを新しい順に開き、必要な件数が揃ったところで止める。
"""
import json
import os
import re
from collections import deque
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from delta_trace_db import EnumQueryType as T, EnumValueType
from delta_trace_db.query.nodes import comparison_node as cn, logical_node as ln

from delta_trace_db_disk import _format as fmt, _query as qr, _text
from delta_trace_db_disk._format import decode_item, encode_json, encode_row
from delta_trace_db_disk._state import Col, State, read, scan
from delta_trace_db_disk.errors import CorruptedError
from delta_trace_db_disk.queries import HistoryQuery, HistoryResult, UndoQuery, UndoResult

BATCH = 5000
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


def _name(op: list) -> Optional[str]:
    """操作が変えるコレクションの名前。"""
    t = op[0]
    return None if t in ("q", "format") else op[2] if t in ("new", "copy") else op[1]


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
                if op[0] in ("put", "back"):
                    at += sum(op[3])

    def names(self) -> List[str]:
        return list(dict.fromkeys(n for _, op, _, _ in self.ops() if (n := _name(op)) is not None))

    def adds(self, k: int, op: list) -> bool:
        """要素を書く操作が、追加かどうか。"""
        return op[0] == "back" or type(op[2]) is int and not (
            k < len(self.queries) and self.queries[k]["type"] in REPLACE)

    def causes(self) -> List[Dict[str, Any]]:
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
            if t in ("put", "back"):
                o["added" if self.adds(k, op) else "updated"] += len(op[3])
            elif t == "del" and o["deleted"] is not None:
                o["deleted"] += len(op[2])
            elif t in ("clear", "drop"):
                o["deleted"] = None  # 件数はログに無い
            elif t == "copy":
                o["copyOf"] = op[1]
        return list(out.values())

    def entry(self) -> Dict[str, Any]:
        causes = self.causes()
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


# ---------------------------------------------------------------- 検索
def _must_have(node) -> Optional[bytes]:
    """条件に合う要素の JSON が、必ず含むバイト列。分からなければ None"""
    if isinstance(node, ln.AndNode):
        return max(filter(None, map(_must_have, node.conditions)), key=len, default=None)
    if type(node) is cn.FieldEquals and node.v_type == EnumValueType.auto_:
        v = node.value
        if isinstance(v, str) and v:
            return encode_json(v)
        if type(v) is int and 0 <= v < 1 << 50:  # 5.0 とも等しい
            return str(v).encode()
    return None


class _More(Exception):
    """copyCollection の元のコレクションも調べる必要がある。"""

    def __init__(self, name: str):
        self.name = name


class _ItemTracker:
    """条件に一度でも合った要素を、番号で追いかける。"""

    def __init__(self, q: HistoryQuery, names: Set[str], base):
        self.q = q
        self.names = names
        self.must = _must_have(q.item_node)
        self.match = q.item_node.evaluate
        self.alive: Dict[str, Dict[int, Any]] = {n: {} for n in names}  # 番号 -> 今の中身。消えていれば None
        m, files = base
        state = _load(m, files, names)
        for name, c in state.cols.items():
            for ss, ds in scan(c, None if q.with_changes else qr._tops(qr.node_fields(q.item_node))):
                for s, d in zip(ss, ds):
                    if self.match(d):
                        self.alive[name][s] = d

    def feed(self, info: Info) -> List[Tuple[Any, Any, int]]:
        """対象のコレクションの、追いかけている要素の (前, 後, 番号)。この確定で初めて条件に合った要素の前は UNKNOWN"""
        before: Dict[Tuple[int, int], Any] = {}
        gen = 0  # コレクションが作り直されると、番号の意味が変わる
        done: List[Tuple[Any, Any, int]] = []

        def touch(name, s, old=None):
            if name == self.q.target:
                before.setdefault((gen, s), self.alive[name].get(s, old))

        for k, op, f, at in info.ops():
            t, name = op[0], _name(op)
            if name not in self.names:
                continue
            rows = self.alive[name]
            if t in ("put", "back"):
                seqs = range(op[2], op[2] + len(op[3])) if type(op[2]) is int else op[2]
                data = f.read(at, sum(op[3]))
                if self.must is not None and self.must not in data and (type(seqs) is range or not rows):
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


def search(engine, q: HistoryQuery) -> HistoryResult:
    names = {q.target}
    while True:
        try:
            return _search(engine, q, names)
        except _More as e:
            names.add(e.name)


_KANJI = re.compile("[㐀-䶿一-鿿]{1,2}")


def _word_filter(w: _text.Word) -> Optional[Callable[[bytes, bytes], bool]]:
    """
    Cause の JSON（そのままと、小文字にしたもの）を見て、その言葉が無いと言い切れるときに False を返す関数。
    JSON を読む前に、ほとんどの確定を除くため。書き方が1通りに決まらない言葉なら None
    """
    t = w.stem or w.text
    b = t.encode()
    if t.isascii():
        return lambda raw, low: b in low or b"\xef\xbc" in raw or b"\xef\xbd" in raw  # 全角の英数字は、読んで確かめる
    return (lambda raw, low: b in raw) if _KANJI.fullmatch(t) else None


def _search(engine, q: HistoryQuery, names: Set[str]) -> HistoryResult:
    bases, logs, latest = engine.history_files()
    done = bases[0][0]["commit"]
    tracker = _ItemTracker(q, names, bases[0]) if q.item_node is not None else None
    forward = q.oldest_first or tracker is not None
    want = None if q.limit is None else q.limit + 1
    words = [w for w in _text.words(q.text) if not w.phrase] if q.text else []
    if q.text and not words:
        return HistoryResult(False, [], error_message="text has no words to look for.")
    since, until = ((t.isoformat(timespec="microseconds") if t else None) for t in (q.since, q.until))
    need = [encode_json(v) for v in (q.who, q.serial, q.target if tracker is None else None) if v is not None]
    filters = [f for f in map(_word_filter, words) if f is not None]
    marks: List[Tuple[int, int, bool]] = []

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
        for c in info.causes():
            if q.who is not None and c["who"]["id"] != q.who:
                continue
            if q.serial is not None and q.serial not in (c.get("serial"), c.get("chainParentSerial")):
                continue
            if words:
                texts: List[str] = [c["what"], c["why"], c["from"]]
                _text.collect_text(c.get("context"), texts)
                doc = _text.normalize("\n".join(texts))
                # 英数字は名前や番号のことが多いので、似ているだけのものは含めない
                if not all(w.text in doc if w.text.isascii() else w.match(doc) for w in words):
                    continue
            return True
        return False

    def visit(f, size) -> Iterator[Tuple[Info, Any]]:
        for n, parts in _commits(f, size, done):
            info = None
            if b'"kind":"undo"' in parts[-1][0]:
                info = Info(n, parts)
                marks.append((n, info.undo_of, bool(info.meta.get("partial"))))
            changes = None
            if tracker is not None:
                changes = tracker.feed(info or (info := Info(n, parts)))
                if not changes:
                    continue
            if quick(n, parts) and match(info or (info := Info(n, parts))):
                yield info, changes

    if forward and q.oldest_first:
        found = []
        for _, f, size in logs:  # 取り消されたかどうかを知るために、件数が揃っても最後まで調べる
            for x in visit(f, size):
                if want is None or len(found) < want:
                    found.append(x)
    elif forward:
        last: deque = deque(maxlen=want)
        for _, f, size in logs:
            last.extend(visit(f, size))
        found = list(reversed(last))
    else:
        found = []
        for _, f, size in reversed(logs):
            found += reversed(list(visit(f, size)))
            if want is not None and len(found) >= want or q.commit_id is not None and found:
                break
    more = want is not None and len(found) >= want
    if want is not None:
        found = found[:q.limit]
    undone = _undone(marks)
    out = []
    changed = _changes(bases, logs, [i for i, _ in found], q) if q.with_changes and tracker is None else {}
    unknown = [i.id for i, items in found if items and any(b is UNKNOWN for b, _, _ in items)] if q.with_changes else []
    old: Dict[int, Dict[int, Any]] = {}
    if unknown:
        def each(info, before, _):
            seqs = [s for b, _, s in dict((i.id, x) for i, x in found)[info.id] if b is UNKNOWN]
            old[info.id] = read(before[q.target], seqs)
        states_around(bases, logs, unknown, names, each)
    for info, items in found:
        d = info.entry()
        if info.id in undone:
            d["undoneBy"] = undone[info.id]
        if q.with_changes:
            d["changes"] = changed.get(info.id, []) if items is None else [
                {"target": q.target, "before": old[info.id].get(s) if b is UNKNOWN else b, "after": a}
                for b, a, s in items[:q.max_changes]]
        out.append(d)
    return HistoryResult(True, out, more)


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


def states_around(bases, logs, wanted: Iterable[int], names: Set[str],
                  each: Callable[[Info, Dict[str, Col], Dict[str, Col]], None]) -> None:
    """wanted の確定ごとに、each(情報, 直前の状態, 直後の状態) を呼ぶ。"""
    left = set(wanted)
    first, last = min(left), max(left)
    names = set(names)
    while True:
        m, files = max((b for b in bases if b[0]["commit"] < first), key=lambda b: b[0]["commit"])
        state = _load(m, files, names)
        try:
            for n, f, size in logs:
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
        seqs: Set[int] = set()
        for op in ops:
            if op[0] in ("put", "back"):
                seqs.update(range(op[2], op[2] + len(op[3])) if type(op[2]) is int else op[2])
            elif op[0] == "del":
                seqs.update(op[2])
        order = sorted(seqs)
        for i in range(0, len(order), BATCH):
            part = order[i:i + BATCH]
            x, y = read(a, part), read(b, part)
            yield [(s, x.get(s), y.get(s)) for s in part if s in x or s in y]
        return
    for c, gone in ((a, True), (b, False)):
        if c is not None:
            for ss, ds in scan(c):
                yield [(s, d, None) if gone else (s, None, d) for s, d in zip(ss, ds)]


def _changes(bases, logs, found: List[Info], q: HistoryQuery) -> Dict[int, List[Dict[str, Any]]]:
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

    names = {q.target} if q.target is not None else {n for i in found for n in i.names()}
    states_around(bases, logs, [i.id for i in found], names, each)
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


def merge_back(x: Dict[str, Any], y: Dict[str, Any], c: Dict[str, Any], path: str, bad: List[str]) -> Dict[str, Any]:
    """
    c（今）から、x（前）→ y（後）の変更だけを元に戻したものを返す。
    y の後に変わった項目は戻せないので、名前を bad に加える。マップは中の項目ごとに、それ以外は値ごとに比べる。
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
    bases, logs, latest = engine.history_files()
    oldest = bases[0][0]["commit"]
    if n > latest:
        raise _Refused(f"Commit {n} does not exist. The last commit is {latest}.")
    if n <= oldest:
        raise _Refused(f"Commit {n} cannot be undone, because the history up to commit {oldest} has been purged.")
    info: Optional[Info] = None
    later: List[Tuple[int, str, List[str], bool, Any]] = []  # 後の確定の (番号, 時刻, 名前, 作り直しを含むか, Cause)
    marks = []
    start = max((i for i, (_, f, size) in enumerate(logs) if (x := next(_commits(f, size, oldest), None)) and x[0] <= n),
                default=0)
    for _, f, size in logs[start:]:
        for c, parts in _commits(f, size, max(n - 1, oldest)):
            i = Info(c, parts)
            if c == n:
                info = i
                continue
            names = list(dict.fromkeys(x for _, op, _, _ in i.ops()
                                       if (x := _name(op)) and op[0] not in ("index", "noindex")))
            again = any(op[0] in ("new", "drop", "copy") for _, op, _, _ in i.ops())
            later.append((c, i.at, names, again, (i.causes() or [None])[0]))
            if i.undo_of is not None:
                marks.append((c, i.undo_of, bool(i.meta.get("partial"))))
    if info is None:
        raise CorruptedError(f"Commit {n} is missing.")
    undone = _undone(marks)
    if n in undone:
        raise _Refused(f"Commit {n} has already been undone by commit {undone[n]}.")
    if info.kind in ("create_index", "drop_index"):
        raise _Refused(f"Commit {n} ({info.kind}) did not change any item. Use drop_index or create_index.")
    # 後の確定どうしで取り消し合ったものは、無かったのと同じ
    canceled = {x for target, by in undone.items() if target > n for x in (target, by)}
    alive = [x for x in later if x[0] not in canceled]

    def last_change(name: str, only_again: bool = False):
        return next((x for x in reversed(alive) if name in x[2] and (x[3] or not only_again)), None)

    def conflict(name: str, by, item=None, fields=None) -> Dict[str, Any]:
        d = {"target": name, "commitId": by[0] if by else None, "time": by[1] if by else None,
             "cause": by[4] if by else None, "item": item}
        return {**d, "fields": fields} if fields else d

    names = info.names()
    whole = {x for x in names if info.whole(x)}
    blocked: List[Dict[str, Any]] = []
    around: Dict[str, Dict[str, Col]] = {}

    def each(_, before, after):
        around["before"], around["after"] = before, after

    states_around(bases, logs, [n], set(names), each)
    conflicts: List[Tuple[str, int, Any, Any]] = []  # (名前, 番号, 今の中身, 重なった項目)
    report: List[Dict[str, Any]] = []

    def need(name: str, what: str) -> None:
        if not allowed(name, what):
            raise _Refused("Operation not permitted.")

    def run(tx):
        settled = set()
        for name in names:
            if name in whole:
                if _same_contents(around["after"].get(name), tx.col(name), last_change(name, True) is not None):  # 後の変更があっても、結局は同じ中身
                    settled.add(name)
                elif last_change(name) or engine.state.cols.get(name) is seen.get(name):
                    # 取り消し合った確定だけでも、入れ違いに取り消すと、変更が残ることがある
                    by = last_change(name) or next((x for x in reversed(later) if name in x[2]), None)
                    blocked.append(conflict(name, by))
                else:
                    raise _Again
        if blocked:
            return None, None
        for name in names:
            a, b, cur = around["before"].get(name), around["after"].get(name), tx.col(name)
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
                    tx.need_format_3()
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
                    tx.do("serial", name, a.serial)
                gone = a is None and unchanged and c.length == 0
                if gone:  # この確定が作り、他に使われていない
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
    last = _last_touch(logs[start:], n, {x[0] for x in alive}, {(x[0], x[1]) for x in conflicts[:MAX_CONFLICTS]})
    by = {x[0]: x for x in alive}
    details = [conflict(x, by.get(last.get((x, s))) or last_change(x), item, fields)
               for x, s, item, fields in conflicts[:MAX_CONFLICTS]]
    if commit is None:
        changed.clear()
        if conflicts:
            return UndoResult(False, conflicts=details, conflict_count=len(conflicts), error_message=(
                f"{len(conflicts)} item(s) changed by commit {n} were changed again later, so nothing was undone. "
                "Undo the later commits first, or set skipConflicts to undo only what was not changed later."))
        return UndoResult(False, error_message=f"The items changed by commit {n} already have their previous contents.")
    return UndoResult(True, commit, report, details, len(conflicts))


def _last_touch(logs, n: int, alive: Set[int], wanted: Set[Tuple[str, int]]) -> Dict[Tuple[str, int], int]:
    """wanted の (名前, 番号) ごとに、n より後で最後にそれを変えた確定の番号。"""
    out: Dict[Tuple[str, int], int] = {}
    if not wanted:
        return out
    by_name: Dict[str, Set[int]] = {}
    for name, seq in wanted:
        by_name.setdefault(name, set()).add(seq)
    for _, f, size in logs:
        for c, parts in _commits(f, size, n):
            if c not in alive:
                continue
            for _, op, _, _ in Info(c, parts).ops():
                seqs = by_name.get(_name(op))
                if not seqs or op[0] in ("serial", "index", "noindex"):
                    continue
                if op[0] in ("put", "back", "del"):
                    seqs = {s for s in seqs if op[2] <= s < op[2] + len(op[3])} if type(op[2]) is int else seqs.intersection(op[2])
                for s in seqs:
                    out[_name(op), s] = c
    return out
