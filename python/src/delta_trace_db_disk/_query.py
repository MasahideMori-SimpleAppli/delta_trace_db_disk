# coding: utf-8
"""
クエリの実行。

条件判定、ソート、集計、CSV、マージの式は、delta_trace_db のものをそのまま使う。
ここが受け持つのは、必要な項目だけを読むことと、変更を Tx に積むことだけ。
view は、読み取り用に固定した状態（Snapshot）か、書き込み中の Tx のどちらか。
"""
import copy as _copy_module
import functools
import time
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from delta_trace_db import CsvFormatError, DeltaTraceDatabase, EnumQueryType as T, EnumValueType, MultiSort, Query, \
    QueryResult, SingleSort, UtilCsv, UtilDslEvaluator
from delta_trace_db.db.delta_trace_db_collection import Collection
from delta_trace_db.db.util_duplicate import UtilDuplicate
from delta_trace_db.db.util_mask import UtilMask
from delta_trace_db.db.util_non_finite import UtilNonFinite
from delta_trace_db.db.util_paging import UtilPaging
from delta_trace_db.db.util_result import UtilResult
from delta_trace_db.db.util_schema import UtilSchema
from delta_trace_db.dsl.merge_source_index import MergeSourceIndex
from delta_trace_db.query.aggregate.util_group import UtilGroup
from delta_trace_db.query.nodes import comparison_node as cn, logical_node as ln
from delta_trace_db.query.util_field import UtilField
from delta_trace_db.query.util_query import UtilQuery
from delta_trace_db.query.util_warning import UtilWarning

from delta_trace_db_disk import _text
from delta_trace_db_disk._format import index_key, to_jsonable
from delta_trace_db_disk._state import Col, Tx, lookup, read, scan
from delta_trace_db_disk.errors import DiskDatabaseError

READ = frozenset({T.search, T.searchOne, T.getAll, T.count, T.aggregate, T.getKeys, T.getSchema, T.searchText})
CREATE = frozenset({T.add, T.addCsv, T.clearAdd, T.clearAddCsv})
NOT_IN_TRANSACTION = frozenset({T.removeCollection, T.merge, T.copyCollection})
BATCH = 5000
SCAN_PER_LOOKUP = 20  # 索引を1回引く間に、走査で調べられる要素の数の目安
INF = float("inf")
_scalar = (str, int, float, bool, type(None))


class Snapshot:
    """読み取り用に固定した状態。"""

    def __init__(self, cols: Dict[str, Col], names: List[str]):
        self.cols = cols
        self.names = names  # 固定していないものも含む、全てのコレクションの名前

    def col(self, name: str) -> Optional[Col]:
        return self.cols.get(name)


def copy_json(v: Any, depth: int = 0) -> Any:
    """UtilCopy.jsonable_deep_copy と同じ検査をするコピー。ディスクでは区別できないため、キーは文字列だけを許す。"""
    t = type(v)
    if t is str or t is int or t is float or t is bool or v is None:
        if depth > 100:
            raise ValueError("Exceeded max allowed nesting depth")
        return v
    if depth > 100:
        raise ValueError("Exceeded max allowed nesting depth")
    if isinstance(v, dict):
        for k in v:
            if not isinstance(k, str):
                raise ValueError("The keys must be strings.")
        return {k: copy_json(e, depth + 1) for k, e in v.items()}
    if isinstance(v, list):
        return [copy_json(e, depth + 1) for e in v]
    if isinstance(v, (str, int, float)):
        return v
    raise ValueError("Unsupported type for JSON deep copy")


def slim_cause(d: Dict[str, Any]) -> Dict[str, Any]:
    """ログに残す Cause。無いことを表す null は省く。"""
    d = {k: v for k, v in d.items() if v is not None}
    d["who"] = {k: v for k, v in d["who"].items() if v is not None}
    return d


def slim(q: Query) -> Dict[str, Any]:
    """
    ログに残すクエリ。既定値は省く。追加するデータは同じフレームにあるので、ここには持たない。
    upsert だけは、渡されたデータと書いた要素が違うので、データを持つ。
    """
    has_data = (q.add_data is not None or q.csv_text is not None) and q.type is not T.upsert
    ignored = q.mask_fields is not None and q.type is not T.mask  # 使わないので検査されず、リストでないことがある
    if has_data or ignored:
        q = _copy_module.copy(q)
    if has_data:
        q.add_data = q.csv_text = None
    if ignored:
        q.mask_fields = None
    d = {k: v for k, v in q.to_dict().items() if v is not None}
    for k, default in (("returnData", False), ("resetSerial", False), ("mustAffectAtLeastOne", True),
                       ("addMissingFields", True), ("withWarnings", False)):
        if d.get(k) is default:
            del d[k]
    if has_data:
        d["addData"] = "$rows"
    if "cause" in d:
        d["cause"] = slim_cause(d["cause"])
    return d


# ---------------------------------------------------------------- 使う項目を調べる
def node_fields(n) -> Optional[Set[str]]:
    """条件が見る項目。分からない種類のノードがあれば None（全項目を読む）"""
    if n is None:
        return set()
    if isinstance(n, (ln.AndNode, ln.OrNode)):
        return _union(map(node_fields, n.conditions))
    if isinstance(n, ln.NotNode):
        return node_fields(n.condition)
    f = getattr(n, "field", None)
    return {f} if type(n).__module__ == cn.__name__ and isinstance(f, str) else None


def sort_fields(s) -> Optional[Set[str]]:
    if s is None:
        return set()
    if type(s) is MultiSort:
        return _union(map(sort_fields, s.sort_orders))
    return {s.field} if type(s) is SingleSort and isinstance(s.field, str) else None


def _union(sets: Iterable[Optional[Set[str]]]) -> Optional[Set[str]]:
    out: Set[str] = set()
    for s in sets:
        if s is None:
            return None
        out |= s
    return out


def _tops(fields: Optional[Set[str]]) -> Optional[Set[str]]:
    return None if fields is None else {f.split(".")[0] for f in fields}


# ---------------------------------------------------------------- 索引の使い方を決める
Range = Tuple[str, Tuple[int, Any], Tuple[int, Any], bool, bool]


def _usable(v: Any) -> bool:
    return isinstance(v, _scalar) and v == v


def plans(n, idx) -> List[List[Range]]:
    """
    条件を満たす要素を必ず含む範囲の組を、候補として並べて返す。どれか1つを使えばよい。
    索引で絞れなければ空のリスト。
    """
    if isinstance(n, ln.AndNode):
        out: List[List[Range]] = []
        single: Dict[str, Range] = {}
        for p in (p for c in n.conditions for p in plans(c, idx)):
            if len(p) == 1:  # 同じ項目の範囲は重ねて狭める（a > 1 かつ a < 5 など）
                f, lo, hi, li, hi_in = p[0]
                if f in single:
                    _, lo2, hi2, li2, hi2_in = single[f]
                    lo, li = max((lo, not li), (lo2, not li2))
                    hi, hi_in = min((hi, hi_in), (hi2, hi2_in))
                    li = not li
                single[f] = (f, lo, hi, li, hi_in)
            else:
                out.append(p)
        return [[r] for r in single.values()] + out
    if isinstance(n, ln.OrNode):
        parts = [plans(c, idx) for c in n.conditions]
        if not parts or not all(parts):
            return []
        return [[r for p in parts for r in min(p, key=lambda x: sum(r[1] != r[2] for r in x))]]
    f = getattr(n, "field", None)
    if f not in idx:
        return []
    if type(n) is cn.FieldIn:
        if not isinstance(n.values, (list, tuple)) or not all(map(_usable, n.values)):
            return []
        return [[(f, k, k, True, True) for k in map(index_key, n.values)]]
    if getattr(n, "v_type", None) != EnumValueType.auto_ or not _usable(n.value):
        return []
    k = index_key(n.value)
    if type(n) is cn.FieldEquals:
        return [[(f, k, k, True, True)]]
    if n.value is None:
        return []
    lo, hi = ((2, ""), (3, 0)) if k[0] == 2 else ((1, -INF), (1, INF))
    r = {cn.FieldGreaterThan: (f, k, hi, False, True), cn.FieldGreaterThanOrEqual: (f, k, hi, True, True),
         cn.FieldLessThan: (f, lo, k, True, False), cn.FieldLessThanOrEqual: (f, lo, k, True, True)}.get(type(n))
    return [[r]] if r else []


def candidates(c: Col, node) -> Optional[List[int]]:
    """索引で絞った番号（昇順）。走査するほうが速ければ None"""
    idx = [f for f in c.indexes if f not in c.pending]
    if node is None or not idx:
        return None
    limit = c.length // 8 + 100
    best: Optional[set] = None
    for p in sorted(plans(node, idx), key=lambda x: sum(r[1] != r[2] for r in x)):
        got: set = set()
        if all(lookup(c, *r, got, limit) for r in p):
            best, limit = got, len(got)
            if limit <= 100:
                break
    return None if best is None else sorted(best)


# ---------------------------------------------------------------- 読み取り
def match(c: Col, node, extra: Optional[Set[str]] = frozenset(), one: bool = False,
          keep: bool = True) -> List[Tuple[int, Optional[Dict[str, Any]]]]:
    """条件に合う要素の (番号, 必要な項目だけの辞書)。keep が False なら辞書は返さない。"""
    fields = _tops(_union((node_fields(node), extra)))
    ev = node.evaluate if node is not None else None
    seqs = candidates(c, node)
    if seqs is None:
        source: Iterator = scan(c, fields)
    else:
        source = _batches(c, seqs, fields, True)
    out: List[Tuple[int, Optional[Dict[str, Any]]]] = []
    for ss, ds in source:
        if one:
            for s, d in zip(ss, ds):
                if ev(d):
                    return [(s, d)]
        elif ev is None:
            out.extend(zip(ss, ds) if keep else ((s, None) for s in ss))
        elif keep:
            out.extend((s, d) for s, d in zip(ss, ds) if ev(d))
        else:
            out.extend((s, None) for s, d in zip(ss, ds) if ev(d))
    return out


def _batches(c: Col, seqs: List[int], fields=None, shared: bool = False, exact: bool = False) -> Iterator[Tuple[List[int], List[Dict[str, Any]]]]:
    for i in range(0, len(seqs), BATCH):
        part = seqs[i:i + BATCH]
        got = read(c, part, fields, shared, exact)
        part = [s for s in part if s in got]
        yield part, [got[s] for s in part]


def bodies(c: Col, seqs: List[int]) -> List[Dict[str, Any]]:
    """要素の全体を、seqs の順に返す。"""
    return [d for _, ds in _batches(c, seqs) for d in ds]


class _Lazy:
    """要素を、必要になった分だけ、少しずつ読む。"""

    def __init__(self, c: Col, seqs: List[int], fields: Optional[Set[str]]):
        self.c, self.seqs, self.fields = c, seqs, fields

    def _read(self, back: bool) -> Iterator[Dict[str, Any]]:
        i, n = 0, 20
        while i < len(self.seqs):
            part = self.seqs[len(self.seqs) - i - n if len(self.seqs) > i + n else 0:len(self.seqs) - i] if back else (
                self.seqs[i:i + n])
            ds = [d for _, ds in _batches(self.c, part, self.fields, True, True) for d in ds]
            yield from reversed(ds) if back else ds
            i, n = i + n, min(n * 4, BATCH)

    def __iter__(self) -> Iterator[Dict[str, Any]]:
        return self._read(False)

    def __reversed__(self) -> Iterator[Dict[str, Any]]:
        return self._read(True)


def _rows(q: Query, c: Col, seqs: List[int]) -> Tuple[List[Dict[str, Any]], bool]:
    """要素を seqs の順に読み、(返す分, maxResultBytes のために省いたか) を返す。resultFields の項目だけを読む。"""
    if q.result_fields is None and q.max_result_bytes is None:
        return bodies(c, seqs), False
    return UtilResult.to_rows(q, _Lazy(c, seqs, _tops(None if q.result_fields is None else set(q.result_fields))))


def _limited(q: Query, items: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], bool]:
    """もう読んである要素の、(返す分, maxResultBytes のために省いたか)"""
    return (items, False) if q.result_fields is None and q.max_result_bytes is None else UtilResult.to_rows(q, items)


def _sorted(s, rows, item=lambda r: r[1]):
    if s is None:
        return rows
    cmp = s.get_comparator()
    return sorted(rows, key=functools.cmp_to_key(lambda a, b: cmp(item(a), item(b))))


def _page(q: Query, c: Col, rows: List[Tuple[int, Optional[Dict[str, Any]]]]) -> Optional[List[int]]:
    """
    offset、startAfter、endBefore、limit を適用し、残った要素の番号を返す。
    結果は UtilPaging と同じ。ページの位置を決められなければ None
    """
    seqs = [s for s, _ in rows]
    if q.offset is not None:
        if q.offset > 0:
            seqs = seqs[q.offset:]
    else:
        after = q.start_after is not None
        cursor = q.start_after if after else q.end_before
        if cursor is not None and seqs:
            at = _index_of(c, seqs, cursor)
            if at is not None:
                at += after
            elif q.sort_obj is None:
                return None
            else:
                cmp = q.sort_obj.get_comparator()
                at = next((i for i, (_, d) in enumerate(rows) if cmp(d, cursor) >= (1 if after else 0)), len(rows))
            seqs = seqs[at:] if after else seqs[:at]
    if q.limit is not None:
        if q.limit < 0:
            raise ValueError("limit must be 0 or greater.")
        if q.offset is None and q.start_after is None and q.end_before is not None:
            seqs = seqs[max(len(seqs) - q.limit, 0):]
        else:
            seqs = seqs[:q.limit]
    return seqs


def _index_of(c: Col, seqs: List[int], cursor: Dict[str, Any]) -> Optional[int]:
    """cursor と同じ内容の、最初の要素の位置。"""
    n = 0
    for _, ds in _batches(c, seqs):
        i = UtilPaging._index_of(ds, cursor)
        if i is not None:
            return n + i
        n += len(ds)
    return None


def collection_dict(c: Col) -> Dict[str, Any]:
    return {"className": Collection.class_name, "version": Collection.version,
            "data": [d for _, ds in scan(c) for d in to_jsonable(ds)], "serialNum": c.serial}


def _aggregate_fields(q: Query) -> Optional[Set[str]]:
    out: Set[str] = set()
    for g in q.group_by or []:
        out.add(g.field)
    for a in q.aggregations or []:
        out.update(a.fields or ())
        if a.field:
            out.add(a.field)
    return _union((out if all(isinstance(f, str) for f in out) else None, node_fields(q.query_node)))


def _aggregate(view, q: Query, c: Col) -> QueryResult:
    fields = _aggregate_fields(q)
    if q.joins is not None:
        # 結合は delta_trace_db の処理に任せ、使う項目だけを渡す
        joins = {j.alias: j for j in q.joins}
        need: Dict[str, Optional[Set[str]]] = {}
        base: Optional[Set[str]] = set(joins)  # 別名と同じ名前の項目が無いことを確かめるため
        used = _union((fields, {j.local_key for j in q.joins}))
        for j in q.joins:
            need[j.collection] = _union((need.get(j.collection, set()), {j.foreign_key.split(".")[0]}))
        if used is None:
            base, need = None, dict.fromkeys(need)
        else:
            for f in used:
                top, _, rest = f.partition(".")
                if top in joins:
                    name = joins[top].collection
                    need[name] = _union((need[name], {rest.split(".")[0]} if rest else None))
                else:
                    base.add(top)
        sources = {n: [d for _, ds in scan(view.col(n), f, True) for d in ds]
                   for n, f in need.items() if view.col(n) is not None}
        rows = [d for _, ds in scan(c, base, True) for d in ds]
        return Collection.from_data(rows, 0).aggregate(q, join_sources=sources)
    items = [d for _, d in match(c, q.query_node, _aggregate_fields(q))]
    try:
        r = UtilGroup.calculate(items, q.group_by or [], q.aggregations or [])
        if q.group_by is not None and q.sort_obj is not None:
            r.sort(key=functools.cmp_to_key(q.sort_obj.get_comparator()))
        r, cut = UtilResult.to_rows(q, r)
    except ValueError as e:
        return QueryResult(False, q.target, q.type, [], c.length, 0, len(items), str(e))
    return QueryResult(True, q.target, q.type, r, c.length, 0, len(items), is_truncated=cut)


class _Items:
    """getSchema が調べる要素。len と、前から順に番号で読むことだけができる。"""

    def __init__(self, c: Col, limit: Optional[int]):
        self.c = c
        # 一部だけを調べるときは、調べる要素だけを読む
        few = limit is not None and 0 <= limit * SCAN_PER_LOOKUP < c.length
        self.seqs = [s for s, _ in match(c, None, keep=False)] if few else None
        self.source = scan(c, None, True)
        self.start, self.part = 0, []

    def __len__(self) -> int:
        return self.c.length

    def __getitem__(self, i: int) -> Dict[str, Any]:
        if self.seqs is not None:
            return read(self.c, [self.seqs[i]], None, True)[self.seqs[i]]
        while i >= self.start + len(self.part):
            self.start += len(self.part)
            self.part = next(self.source)[1]
        return self.part[i - self.start]


def _get_schema(view, q: Query, permissions) -> QueryResult:
    """コレクションの概要。値の例は、利用者がコレクションを検索できる場合だけ含める。"""
    p = permissions
    names = [n for n in view.names if p is None or n in p and T.getSchema in p[n].allows] if q.target == "*" else [q.target]
    cols = [(n, c) for n in names if (c := view.col(n)) is not None]
    rows, cut = UtilResult.to_rows(q, [UtilSchema.collect(n, _Items(c, q.limit), q.limit, p is None or UtilQuery.can_read(n, p))
                                       for n, c in cols])
    length = sum(c.length for _, c in cols)
    return QueryResult(True, q.target, T.getSchema, rows, length, 0, length, is_truncated=cut)


# ---------------------------------------------------------------- 書き込み
def new_collection(tx: Tx, name: str) -> Col:
    tx.do("new", tx.next_cid, name)
    return tx.col(name)


def append(tx: Tx, name: str, items: List[Dict[str, Any]]) -> None:
    for i in range(0, len(items), BATCH):
        part = items[i:i + BATCH]
        start = tx.col(name).next
        tx.put(name, range(start, start + len(part)), part)


def replace_collection(tx: Tx, name: str, src: Dict[str, Any]) -> None:
    """Collection.to_dict の形式の辞書で、コレクションを丸ごと置き換える。"""
    data, serial = src.get("data", []), src.get("serialNum", 0)
    if not isinstance(data, list) or not all(isinstance(d, dict) for d in data) or type(serial) is not int:
        raise ValueError("Invalid format: data must be a list of dicts, and serialNum must be an int.")
    try:
        data = copy_json(UtilNonFinite.decode_items(data))  # NaN などを表す辞書の1段は、深さに数えない
    except RecursionError:
        raise ValueError("Exceeded max allowed nesting depth") from None
    if tx.col(name) is not None:
        tx.do("drop", name)
    new_collection(tx, name)
    if serial:
        tx.do("serial", name, serial)
    append(tx, name, data)


def _merge(tx: Tx, q: Query) -> QueryResult:
    def fail(message: str) -> QueryResult:
        return QueryResult(False, q.target, q.type, [], 0, 0, 0, message)

    p = q.merge_query_params
    if p is None:
        return fail("Argument error")
    if tx.col(p.base) is None:
        return fail("Base collection does not exist.")
    if p.source and any(tx.col(n) is None for n in p.source):
        return fail("Source collection does not exist.")
    if p.serial_base is not None and tx.col(p.serial_base) is None:
        return fail("Serial base collection does not exist.")
    if len(p.source) != len(p.source_keys):
        return fail("The relationKey or relationKeys setting is invalid.")
    if tx.col(p.output) is not None:
        return fail("The output collection already exists.")
    try:
        base = tx.col(p.base).copy()
        serial = tx.col(p.serial_base).serial if p.serial_base is not None else 0
        sources = [MergeSourceIndex((d for _, ds in scan(tx.col(n)) for d in ds), k)
                   for n, k in zip(p.source, p.source_keys)]
        new_collection(tx, p.output)
        missing = False
        assign = p.serial_base is None and p.serial_key is not None
        for _, items in scan(base):
            out = []
            for item in items:
                v = UtilField.get_nested_field_value(item, p.relation_key)
                row = copy_json(UtilDslEvaluator.run(p.dsl_tmp, item, [s.find(v) for s in sources]), 1)
                if not isinstance(row, dict):
                    raise ValueError("The merged item must be a dict.")
                if assign:
                    missing = missing or p.serial_key not in row
                    row[p.serial_key] = serial
                    serial += 1
                out.append(row)
            if not missing:
                append(tx, p.output, out)
        if missing:
            return fail("The target serialKey does not exist")
        if serial:
            tx.do("serial", p.output, serial)
        n = tx.col(p.output).length
        return QueryResult(True, q.target, q.type, [], n, n, 0)
    except (DiskDatabaseError, OSError, MemoryError):
        raise
    except Exception:
        return fail("Merge failed")


def _may_duplicate(c: Col, items: List[Dict[str, Any]], keys: List[str]) -> Iterator[Tuple[int, Dict[str, Any]]]:
    """items と重複しうる既存の要素の (番号, 比べる項目だけの辞書)。索引があれば走査しない。"""
    nodes = []
    for k in keys:
        if k in c.indexes:
            values = [v for v in (UtilField.get_nested_field_value(x, k) for x in items) if v is not None]
            if all(map(_usable, values)):
                values = list(set(values))
                if len(values) * SCAN_PER_LOOKUP <= c.length:
                    nodes.append(cn.FieldIn(k, values))
    fields = _tops(set(keys))
    seqs = candidates(c, ln.AndNode(nodes)) if nodes else None
    for ss, ds in scan(c, fields) if seqs is None else _batches(c, seqs, fields):
        yield from zip(ss, ds)


def _add(tx: Tx, q: Query, changed: List[str]) -> QueryResult:
    t = q.type
    c = tx.col(q.target)
    n = c.length if c is not None else 0
    clear = t in (T.clearAdd, T.clearAddCsv)
    skip = None if clear else q.skip_duplicate_keys
    if skip is not None and (not skip or q.serial_key in skip):
        return QueryResult(False, q.target, t, [], n, 0, 0,
                           "skipDuplicateKeys must not be empty or contain the serialKey.")
    if q.add_data is None:
        raise ValueError("add_data is required.") if clear else TypeError("add_data is required.")
    items = copy_json(q.add_data)
    if q.serial_key is not None and any(q.serial_key not in x for x in items):
        return QueryResult(False, q.target, t, [], n, 0, 0, "The target serialKey does not exist")
    if skip is not None:
        items = UtilDuplicate.skip_duplicates(
            items, (d for _, d in _may_duplicate(c, items, skip)) if c is not None else [], skip)
    if c is None:
        c = new_collection(tx, q.target)
    serial, before = c.serial, 0
    if clear:
        before, n = n, 0
        tx.do("clear", q.target)
        if q.reset_serial:
            serial = 0
    if q.serial_key is not None:
        for x in items:
            x[q.serial_key] = serial
            serial += 1
    if serial != c.serial:
        tx.do("serial", q.target, serial)
    append(tx, q.target, items)
    if items or clear:
        changed.append(q.target)
    rows, cut = _limited(q, items) if q.return_data else ([], False)
    return QueryResult(True, q.target, t, rows, n + len(items), before + len(items), before, is_truncated=cut)


def _update(tx: Tx, q: Query, c: Col, changed: List[str]) -> QueryResult:
    seqs = [s for s, _ in match(c, q.query_node, one=q.type == T.updateOne, keep=False)]
    out: List[Dict[str, Any]] = []
    if seqs:
        new = copy_json(q.override_data, 1)
        if new is None:
            raise TypeError("override_data is required.")
        deep = any(isinstance(v, (list, dict)) for v in new.values())
        for ss, ds in _batches(c, seqs):
            for d in ds:
                d.update(copy_json(new, 1) if deep and q.return_data else new)
            tx.put(q.target, ss, ds)
            if q.return_data:
                out += ds
        out = _sorted(q.sort_obj, out, lambda d: d)
        changed.append(q.target)
    out, cut = _limited(q, out)
    return QueryResult(True, q.target, q.type, out, c.length, len(seqs), len(seqs), is_truncated=cut)


def _patch(tx: Tx, q: Query, c: Col, changed: List[str]) -> QueryResult:
    if q.updates is None:
        raise ValueError("updates is required.")
    seqs = [s for s, _ in match(c, q.query_node, one=q.type == T.patchOne, keep=False)]
    out: List[Dict[str, Any]] = []
    for part in (seqs[i:i + BATCH] for i in range(0, len(seqs), BATCH)):
        try:
            out += tx.patch(q.target, part, q.updates, copy_json, q.return_data)
        except ValueError as e:
            return QueryResult(False, q.target, q.type, [], c.length, 0, 0, str(e))
    if seqs:
        changed.append(q.target)
    out, cut = _limited(q, out)
    return QueryResult(True, q.target, q.type, out, c.length, len(seqs), len(seqs), is_truncated=cut)


def _upsert(tx: Tx, q: Query, changed: List[str]) -> QueryResult:
    c = tx.col(q.target)
    n = c.length if c is not None else 0

    def fail(message: str) -> QueryResult:
        return QueryResult(False, q.target, q.type, [], n, 0, 0, message)

    if q.add_data is None or q.match_keys is None:
        raise ValueError("addData and matchKeys are required.")
    if q.serial_key in q.match_keys:
        return fail("matchKeys must not contain the serialKey.")
    items = copy_json(q.add_data)
    serial_key = q.serial_key
    if serial_key is not None and any(serial_key not in x for x in items):
        return fail("The target serialKey does not exist")
    keys = [UtilDuplicate._key_values(x, q.match_keys) for x in items]
    for i, k in enumerate(keys):
        if k is None or any(UtilDuplicate._has_nan(UtilField.get_nested_field_value(items[i], f)) for f in q.match_keys):
            return fail(f"addData[{i}] must have a value for all of the matchKeys ({', '.join(q.match_keys)}).")
    wanted = set(keys)
    found: Dict[Any, int] = {}
    for s, d in _may_duplicate(c, items, q.match_keys) if c is not None else ():
        k = UtilDuplicate._key_values(d, q.match_keys)
        if k in wanted:
            if k in found:
                return fail(f"Two or more items match the matchKeys of addData[{keys.index(k)}]. "
                            "Delete the duplicates first, or use other matchKeys.")
            found[k] = s
    old = read(c, found.values()) if found else {}
    if c is None:
        c = new_collection(tx, q.target)
    serial = c.serial
    done: Dict[Any, Dict[str, Any]] = {}  # 同じクエリの中で合うものは、同じ要素にまとめる
    fresh: List[Dict[str, Any]] = []
    for k, x in zip(keys, items):
        row = done.get(k)
        if row is None and k in found:
            row = old[found[k]]
        if row is None:
            if serial_key is not None:
                x[serial_key] = serial
                serial += 1
            fresh.append(x)
            done[k] = x
            continue
        row.update({f: v for f, v in x.items() if f != serial_key})
        done[k] = row
    if serial != c.serial:
        tx.do("serial", q.target, serial)
    if old:
        seqs = sorted(old)
        tx.put(q.target, seqs, [old[s] for s in seqs])
    append(tx, q.target, fresh)
    if done:
        changed.append(q.target)
    rows, cut = _limited(q, list(done.values())) if q.return_data else ([], False)
    return QueryResult(True, q.target, q.type, rows, n + len(fresh), len(old) + len(fresh), len(old), is_truncated=cut)


def _texts(ds: List[Dict[str, Any]], fields: Optional[List[str]] = None) -> List[str]:
    """要素ごとの、探す対象の文字列。"""
    out = []
    for d in ds:
        texts: List[str] = []
        if fields is None:
            _text.collect_text(d, texts)
        else:
            for f in fields:
                _text.collect_text(UtilField.get_nested_field_value(d, f), texts)
        out.append("\n".join(texts))
    return out


class _Skip:
    """言葉があり得ない塊を見分ける。印の無い塊には、検索の時間が2倍を超えない範囲で、印を付けていく。"""

    def __init__(self, files, words):
        self.files = files
        self.words = words
        self.start = time.perf_counter()
        self.spent = 0.0
        self.made = False

    def _may(self, ref) -> bool:
        signs = self.files.signs
        path = self.files[ref[0]].path
        mark = signs.get(path, ref[1])
        if mark is None:
            t = time.perf_counter()
            if signs.full or self.spent > (t - self.start) / 2 + 0.01:
                return True
            mark = _text.signature(_text.normalize_all(_texts(self.files.block(ref).dicts()))[1])
            signs.put(path, ref[1], mark)
            self.made = True
            self.spent += time.perf_counter() - t
        return _text.may_match(self.words, mark)

    def __call__(self, ref) -> bool:
        return not any([self._may(r) for r in (ref, *ref[7])])


def _search_text(q: Query, c: Col) -> QueryResult:
    """言葉で探す。点は、条件に合う全ての要素の中での珍しさで決まる。"""
    if q.text is None:
        raise ValueError("text is required.")
    for name, v in (("offset", q.offset), ("limit", q.limit)):
        if v is not None and v < 0:
            raise ValueError(f"{name} must be 0 or greater.")
    if error := _text.too_long(q.text):
        return QueryResult(False, q.target, q.type, [], c.length, 0, 0, error)
    search = _text.TextSearch(q.text)
    if not search.words:
        return QueryResult(False, q.target, q.type, [], c.length, 0, 0, "text has no words to look for.")
    tops = _tops(None if q.text_fields is None else set(q.text_fields))
    used = _union((node_fields(q.query_node), tops, sort_fields(q.sort_obj)))
    rows: List[Tuple[int, Optional[Dict[str, Any]]]] = []
    ev = q.query_node.evaluate if q.query_node is not None else None
    keep = _tops(sort_fields(q.sort_obj))
    seqs = candidates(c, q.query_node)
    skip = None
    if seqs is None:
        if ev is None and c.base.files is not None and c.base.files.signs is not None:
            skip = _Skip(c.base.files, search.words)
        source = scan(c, _tops(used), skip=skip)
    else:
        source = _batches(c, seqs, _tops(used))
    for ss, ds in source:
        if ev is not None:
            hit = [(s, d) for s, d in zip(ss, ds) if ev(d)]
            ss, ds = [s for s, _ in hit], [d for _, d in hit]
        for i in search.add(_texts(ds, q.text_fields))[0]:
            rows.append((ss[i], None if q.sort_obj is None else ds[i] if keep is None else {
                k: ds[i][k] for k in keep if k in ds[i]}))
    if skip is not None:
        search.count = c.length  # 飛ばした塊の要素も数える
        if skip.made:
            c.base.files.signs.save()
    start, stop = q.offset or 0, None if q.limit is None else (q.offset or 0) + q.limit
    if q.sort_obj is None:
        page = [(rows[k][0], score) for k, score in search.ranked(stop)[start:stop]]
    else:  # 点が同じものだけを並べ替える
        ranked = [(rows[k][0], score, rows[k][1]) for k, score in search.ranked()]
        ranked = sorted(_sorted(q.sort_obj, ranked, lambda r: r[2]), key=lambda r: -r[1])
        page = [r[:2] for r in ranked[start:stop]]
    out, cut = _rows(q, c, [s for s, _ in page])
    return QueryResult(True, q.target, q.type, out, c.length, 0, len(rows), is_truncated=cut,
                       next_offset=UtilResult.next_offset(q, len(out), len(rows)), scores=[x for _, x in page[:len(out)]])


def _delete(tx: Tx, q: Query, c: Col, changed: List[str]) -> QueryResult:
    seqs = [s for s, _ in match(c, q.query_node, one=q.type == T.deleteOne, keep=False)]
    out: List[Dict[str, Any]] = []
    cut = False
    if seqs:
        if q.return_data:
            if q.type == T.delete and q.sort_obj is not None:
                out, cut = _limited(q, _sorted(q.sort_obj, bodies(c, seqs), lambda d: d))
            else:
                out, cut = _rows(q, c, seqs)
        tx.do("del", q.target, seqs)
        changed.append(q.target)
    return QueryResult(True, q.target, q.type, out, c.length - len(seqs), len(seqs), len(seqs), is_truncated=cut)


def _rewrite(tx: Tx, q: Query, c: Col, changed: List[str]) -> QueryResult:
    """全ての要素を対象にする変更。塊ごとに読んで書くので、全件をメモリに載せない。"""
    t, n = q.type, c.length

    def fail(message: str) -> QueryResult:
        return QueryResult(False, q.target, t, [], n, 0, 0, message)

    if t == T.renameField:
        a, b = q.rename_before, q.rename_after
        if a is None or b is None:
            raise ValueError("rename_before and rename_after are required.")
        for _, ds in scan(c, {a, b}, True):
            for d in ds:
                if a not in d:
                    return fail("The renameBefore key does not exist")
                if b in d:
                    return fail("An existing key was specified as the new key")

        def apply(ds):
            for d in ds:
                d[b] = d.pop(a)
            return ds
    elif t == T.mask:
        if not isinstance(q.mask_fields, list):
            raise ValueError("maskFields must be a list")
        if n:
            left = dict.fromkeys(q.mask_fields)
            for _, ds in scan(c, {f.split(".")[0] for f in left}, True):
                for f in [f for f in left if any(UtilField.has_field(d, f) for d in ds)]:
                    del left[f]
                if not left:
                    break
            if left:
                return fail(f"The field specified in maskFields does not exist in any item: {next(iter(left))}")
        copy_json(q.mask_value)

        def apply(ds):
            return UtilMask.mask_items(ds, q.mask_fields, q.mask_value, q.add_missing_fields)

        apply([])  # 値と項目の検査は、要素が無くても行われる
    else:
        template = copy_json(q.template, 1)

        def apply(ds):
            for d in ds:
                for k in [k for k in d if k not in template]:
                    del d[k]
                for k, v in template.items():
                    if k not in d:
                        d[k] = v
            return ds

    count, out = 0, []
    for ss, ds in scan(c):
        if not ss:
            continue
        done = apply(ds)
        if len(done) == len(ds):
            tx.put(q.target, ss, ds)
        elif done:
            ids = set(map(id, done))
            tx.put(q.target, [s for s, d in zip(ss, ds) if id(d) in ids], done)
        count += len(done)
        if q.return_data and t != T.conformToTemplate:
            out += done
    if count:
        changed.append(q.target)
    out, cut = _limited(q, out)
    return QueryResult(True, q.target, t, out, n, count, count, is_truncated=cut)


# ---------------------------------------------------------------- 入口
def run(view, q: Query, changed: List[str], permissions=None) -> QueryResult:
    """
    1つの許可されたクエリを実行する。changed には、内容が変わったコレクションの名前を加える。
    permissions は、getSchema で返す範囲を決めるために使う。
    """
    t = q.type
    if t in (T.addCsv, T.clearAddCsv):
        try:
            items = UtilCsv.to_items(q.csv_text)
        except CsvFormatError as e:
            c = view.col(q.target)
            return QueryResult(False, q.target, t, [], c.length if c is not None else 0, 0, 0, str(e))
        q = _copy_module.copy(q)
        q.add_data = items
    r = _run(view, q, changed) if t != T.getSchema else _get_schema(view, q, permissions)
    if t not in READ and r.is_success and q.must_affect_at_least_one and r.update_count == 0:
        n = r.db_length
        if t == T.merge:
            c = view.col(q.target) if q.target != q.merge_query_params.output else None
            n = c.length if c is not None else 0
        return QueryResult(False, q.target, t, [], n, 0, r.hit_count,
                           "No data matched the condition (mustAffectAtLeastOne=True)")
    return r


def _run(view, q: Query, changed: List[str]) -> QueryResult:
    t = q.type
    if t in CREATE:
        return _add(view, q, changed)
    if t == T.upsert:
        return _upsert(view, q, changed)
    if t == T.merge:
        r = _merge(view, q)
        if r.is_success:
            changed.append(q.merge_query_params.output)
        return r
    c = view.col(q.target)
    if t == T.removeCollection:
        if c is not None:
            view.do("drop", q.target)
        return QueryResult(True, q.target, t, [], 0, int(c is not None), 0)
    if t == T.copyCollection:
        error = None
        if not isinstance(q.copy_to, str):
            error = "Argument error"
        elif c is None:
            error = "The target collection does not exist."
        elif view.col(q.copy_to) is not None:
            error = "The copyTo collection already exists."
        else:
            view.do("copy", q.target, q.copy_to, view.next_cid)
            changed.append(q.copy_to)
        return QueryResult(error is None, q.target, t, [], c.length if c is not None else 0, int(error is None), 0,
                           error)
    if c is None and t == T.aggregate:
        return _aggregate(view, q, Col(0, q.target))
    if c is None:
        # 存在しないコレクションへのクエリの結果は、空のデータベースでの結果と同じ
        q = _copy_module.copy(q)
        q.must_affect_at_least_one = q.with_warnings = False
        return DeltaTraceDatabase().execute_query(q)
    if t == T.searchText:
        return _search_text(q, c)
    if t in (T.search, T.searchOne, T.getAll, T.update, T.updateOne, T.delete, T.deleteOne, T.patch, T.patchOne):
        if t != T.getAll and q.query_node is None:
            if c.length:
                raise AttributeError("query_node is required.")
            return QueryResult(True, q.target, t, [], 0, 0, 0)
    if t == T.count:
        return QueryResult(True, q.target, t, [], c.length, 0, c.length)
    if t in (T.search, T.getAll):
        rows = match(c, q.query_node if t == T.search else None, sort_fields(q.sort_obj), keep=q.sort_obj is not None)
        page = _page(q, c, _sorted(q.sort_obj, rows))
        if page is None:
            name = "startAfter" if q.start_after is not None else "endBefore"
            return QueryResult(False, q.target, t, [], c.length, 0, 0, f"The item of {name} was not found")
        out, cut = _rows(q, c, page)
        return QueryResult(True, q.target, t, out, c.length, 0, len(rows), is_truncated=cut,
                           next_offset=UtilResult.next_offset(q, len(out), len(rows)))
    if t == T.searchOne:
        rows = match(c, q.query_node, one=True)
        out, cut = _rows(q, c, [s for s, _ in rows])
        return QueryResult(True, q.target, t, out, c.length, 0, len(rows), is_truncated=cut)
    if t == T.getKeys:
        keys: Dict[str, None] = {}
        for _, ds in scan(c):
            keys.update(dict.fromkeys(UtilField.collect_keys(ds)))
        return QueryResult(True, q.target, t, [{"keys": list(keys)}], c.length, 0, c.length)
    if t == T.aggregate:
        return _aggregate(view, q, c)
    if t == T.clear:
        n = c.length
        view.do("clear", q.target)
        if q.reset_serial:
            view.do("serial", q.target, 0)
        changed.append(q.target)
        return QueryResult(True, q.target, t, [], 0, n, n)
    c = c.copy()  # 変更の途中の状態を読まないよう、始めの状態を固定する
    if t in (T.update, T.updateOne):
        return _update(view, q, c, changed)
    if t in (T.patch, T.patchOne):
        return _patch(view, q, c, changed)
    if t in (T.delete, T.deleteOne):
        return _delete(view, q, c, changed)
    return _rewrite(view, q, c, changed)


# ---------------------------------------------------------------- 警告
def _named(q: Query) -> Optional[Set[str]]:
    """警告のために調べる項目を、全て含む集まり。分からなければ None"""
    if q.type is T.addCsv:
        return None  # CSV の列の名前は、変換するまで分からない
    out = {*(q.skip_duplicate_keys or ()), *(q.match_keys or ()), *(q.text_fields or ()), *(q.mask_fields or ()),
           *(q.result_fields or ()), *(q.override_data or ()), *(q.template or ()), q.rename_before,
           *(u.field for u in q.updates or ()), *(k for d in q.add_data or () for k in d),
           *(j.local_key for j in q.joins or ()), *(g.field for g in q.group_by or ()),
           *(f for a in q.aggregations or () for f in (a.field, *(a.fields or ())))} - {None}
    if not all(isinstance(f, str) for f in out):
        return None
    out = _union((out, node_fields(q.query_node), sort_fields(q.sort_obj)))
    return None if out is None else out | _tops(out)  # 「.」を含む名前の項目もある


class _Raw:
    """UtilWarning が調べる要素。名前が正しければ、始めの要素を読むだけで終わる。"""

    def __init__(self, c: Col, q: Query):
        self.c, self.q, self.first = c, q, True

    @property
    def raw(self) -> "_Raw":
        return self

    def __bool__(self) -> bool:
        return self.c.length > 0

    def __iter__(self) -> Iterator[Dict[str, Any]]:
        # 1回目はクエリにある名前を探し、2回目（無い名前があったとき）は全ての名前を集める
        fields = _named(self.q) if self.first else None
        self.first = False
        return (d for _, ds in scan(self.c, fields, True) for d in ds)


def warnings(view, q: Query, permissions) -> List[Dict[str, Any]]:
    """許可されたクエリの警告。実行する前に呼ぶ。"""
    cols: Dict[str, Any] = dict.fromkeys(view.names)
    c = view.col(q.target)
    if c is not None:
        cols[q.target] = _Raw(c, q)
    return UtilWarning.check(q, cols, permissions)


# ---------------------------------------------------------------- 試し実行
def touched_names(queries: List[Query]) -> List[str]:
    """クエリが変えうるコレクションの名前。順番は、インメモリ版の試し実行と同じ。"""
    out: Dict[str, None] = {}
    for q in queries:
        out.update(dict.fromkeys([q.target, *(j.collection for j in q.joins or ())]))
        if q.copy_to is not None:
            out[q.copy_to] = None
        m = q.merge_query_params
        if m is not None:
            out.update(dict.fromkeys([m.base, *m.source, m.output, *([m.serial_base] if m.serial_base is not None else [])]))
    return list(out)


def difference(tx: Tx, name: str, examples: int) -> Optional[Dict[str, Any]]:
    """tx で起きた、1つのコレクションの違い。無ければ None"""
    if name not in tx.cols:
        return None
    old, new = tx.state.cols.get(name), tx.cols[name]
    count = {"added": 0, "changed": 0, "deleted": 0}
    out: List[Dict[str, Any]] = []

    def every(kind: str, c: Optional[Col]) -> None:
        if c is None:
            return
        count[kind] += c.length
        for _, ds in scan(c) if len(out) < examples else ():
            out.extend({"before": d, "after": None} if kind == "deleted" else {"before": None, "after": d}
                       for d in ds[:examples - len(out)])
            if len(out) >= examples:
                break

    ops = [op for op in tx.ops if len(op) > 1 and op[1] == name and op[0] != "q"]
    if old is None or new is None or any(op[0] == "clear" for op in ops):
        every("deleted", old)
        every("added", new)
    else:
        seqs: Set[int] = set()
        for op in ops:
            if op[0] in ("put", "edit", "del"):
                seqs.update(range(op[2], op[2] + len(op[3])) if type(op[2]) is int else op[2])
        order = sorted(seqs)
        for i in range(0, len(order), BATCH):
            part = order[i:i + BATCH]
            x, y = read(old, part), read(new, part)
            for s in part:
                a, b = x.get(s), y.get(s)
                kind = ("added" if a is None else "deleted" if b is None else
                        None if DeltaTraceDatabase._is_same_item(a, b) else "changed")
                if kind and (a is not None or b is not None):
                    count[kind] += 1
                    if len(out) < examples:
                        out.append({"before": a, "after": b})
    created, removed = old is None and new is not None, old is not None and new is None
    if not any(count.values()) and not created and not removed:
        return None
    return {"collection": name, **count, "isCreated": created, "isRemoved": removed, "examples": out}
