# coding: utf-8
"""
同じランダムなクエリの列を、インメモリ版とディスク版に流して比べる。

クエリの結果、データベースの中身、リスナーの呼び出し、開き直した後の中身、過去の時点への復元、
履歴の再実行、履歴の削除、複製、整理の途中での実行を確かめる。

    python tests/random_queries.py <最初の種> <秒数>
"""
import collections
import json
import logging
import os
import random
import shutil
import sys
import tempfile
import time

from delta_trace_db import *

import encoding
from delta_trace_db_disk import DeltaTraceDiskDatabase, _compact, _engine, _format, _history, _logindex, _query, _state

encoding.install()
B = RawQueryBuilder
T = EnumQueryType
VERBOSE = bool(os.environ.get("VERBOSE"))
FIELDS = ["a", "b", "o.x", "o.y.z", "id", "s"]
NAN, INF = float("nan"), float("inf")
VALUES = [None, True, False, 0, 1, 1.0, 2, 3.5, -1, "", "a", "ab", "abc", "森", "1", "10.50", "2025-01-02T03:04:05Z",
          "2025-01-02", 2 ** 60, [1, 2], [True, 2], {"k": 1}, {"k": True}, "true", "null", "😀", "\uff21", "x" * 70, "x" * 70 + "y", 1e300, -0.0, "a\"\\\n",
          NAN, INF, -INF, [NAN, 1], [INF], {"k": -INF}, 1e16, 1e-7, 1.7976931348623157e308, {"$float": "x"}, "$float",
          "取消", "取り消しの森", "サーバ", "サーバー ABC",
          -1.5e16, 1.5e-5, -1e-6, 5e-324, {"k": [123456789012345680000.0, 1e21, {"k": -2.5e-7}]}]
TYPES = [EnumValueType.auto_] * 6 + list(EnumValueType)


def small_sizes(r: random.Random) -> None:
    """塊や索引の境目を多く踏むよう、大きさの上限を小さくする。"""
    _format.BLOCK_ROWS = r.choice([3, 7, 40])
    _format.BLOCK_BYTES = r.choice([200, 1 << 20])
    _format.INDEX_ROWS = r.choice([2, 5])
    _format.SMALL_ROWS = r.choice([1, 2, 32])
    _format.MAX_SHAPES = r.choice([2, 32])
    _format.KEY_PREFIX = r.choice([1, 64])
    _state.INDEX_IN_MEMORY = r.choice([0, 5, 1000])
    _state.SMALL_LAYER = r.choice([2, 1000])
    _state.BIG_ROW = r.choice([1, 60, 4096])
    _state.EDIT_RATIO = r.choice([0.2, 4])
    _logindex.MANY = r.choice([1, 3, 64])
    _history.REPLAY_COST = r.choice([5, 5, 5, 1 << 40])
    _compact.SORT_ROWS = r.choice([3, 1000])
    _compact.MAX_RUNS = r.choice([2, 6])
    _compact.MAX_PATCHES = r.choice([1, 3, 8])
    _engine.PART_BYTES = r.choice([100, 1 << 20])
    _query.BATCH = r.choice([2, 5, 5000])
    _query.SCAN_PER_LOOKUP = r.choice([0, 1, 10])


def val(r):
    return r.choice(VALUES) if r.random() < .9 else r.choice([NAN, INF, -INF])


def item(r):
    d = {"id": -1}
    if r.random() < .9:
        d["a"] = r.randrange(6) if r.random() < .8 else val(r)
    if r.random() < .9:
        d["b"] = val(r)
    if r.random() < .8:
        d["o"] = {"x": val(r), "y": {"z": r.randrange(5)}} if r.random() < .8 else val(r)
    if r.random() < .8:
        d["s"] = r.choice("abcdef") * r.randrange(1, 3)
    if r.random() < .1:
        d = dict(reversed(d.items()))
    return d


def node(r, depth=0):
    if depth < 2 and r.random() < .35:
        k = r.randrange(3)
        cs = [node(r, depth + 1) for _ in range(r.randrange(1, 4))]
        return AndNode(cs) if k == 0 else OrNode(cs) if k == 1 else NotNode(cs[0])
    f, k = r.choice(FIELDS), r.randrange(14)
    if k < 3:
        return FieldEquals(f, val(r), v_type=r.choice(TYPES))
    if k < 8:
        c = [FieldNotEquals, FieldGreaterThan, FieldLessThan, FieldGreaterThanOrEqual, FieldLessThanOrEqual][k - 3]
        return c(f, r.choice([r.randrange(6), val(r)]), v_type=r.choice(TYPES))
    if k == 8:
        return FieldIn(f, [val(r) for _ in range(r.randrange(4))])
    if k == 9:
        return FieldNotIn(f, [val(r) for _ in range(r.randrange(4))])
    if k == 10:
        return FieldContains(f, val(r))
    if k == 11:
        return r.choice([FieldStartsWith, FieldEndsWith])(f, r.choice(["a", "1", "T", "t", "e"]))
    if k == 12 and depth:  # 無限大を含む範囲
        return r.choice([FieldGreaterThan, FieldGreaterThanOrEqual, FieldLessThan, FieldEquals])(f, r.choice([1, INF, -INF, 1e300]))
    if k == 12:  # 範囲の重ね合わせ
        return AndNode([FieldGreaterThan(f, r.choice([0, 1, "a"])), FieldLessThanOrEqual(f, r.choice([3, 4.5, "b"]))])
    return FieldMatchesRegex(f, r.choice(["a+", "^1", "森", "^true$"]))


def sort(r):
    def one():
        return SingleSort(field=r.choice(FIELDS), reversed_=r.random() < .5,
                          v_type=r.choice(TYPES + [EnumValueType.string_] * 8))

    return None if r.random() < .4 else one() if r.random() < .7 else MultiSort([one(), one()])


def paging(r, prev):
    if r.random() < .3:
        return {}
    if prev and r.random() < .3:  # 真偽値と数値だけが違う要素は、見つからない
        prev = [{k: {True: 1, 1: True}.get(v, v) if isinstance(v, (bool, int)) else v for k, v in d.items()} for d in prev]
    if prev and r.random() < .3:  # 更新や削除で、もう無い要素
        prev = [{**d, r.choice(["a", "b", "zz"]): val(r)} for d in prev]
    p = r.choice([{"offset": r.randrange(5)}, {"start_after": r.choice(prev) if prev else None},
                  {"end_before": r.choice(prev) if prev else None}])
    return p | ({"limit": r.choice([0, 1, 2, 3, 4, 5, 9, -1])} if r.random() < .7 else {})


def skip_keys(r):
    if r.random() < .5:
        return None
    return r.choice([["a"], ["b"], ["a", "s"], ["o.y.z"], ["o"], ["o.x", "b"], ["id"], ["zz"], ["a", "zz"], []])


NAMES = FIELDS + ["ab", "c", "o", "sx", "o.x.y", "ID", "s2"]
WORDS = ["森", "abc", "ab a", "取消", "取り消し", "サーバー|森", "取消|x サーバ", "true 1", "、。", "", "10.50|無い", "a|b|", "2025-01"]


def update(r):
    t = r.choice(list(EnumFieldUpdateType))
    f = r.choice(["a", "b", "s", "o.x", "o.y.z", "o.n", "l", "o.l", "n.m.k"])
    if t.name in ("append_", "appendUnique_", "removeValues_"):
        return FieldUpdate(t, r.choice(["l", "o.l", "b", f]), values=[val(r) for _ in range(r.randrange(3))])
    if t.name == "increment_":
        return FieldUpdate(t, r.choice(["a", "o.y.z", "c", f]), r.choice([1, -2, 0.5, 2 ** 62]))
    return FieldUpdate(t, f, None if t.name == "remove_" else val(r))


def query(r, prev):
    """クエリに、0.11 で加わった指定を、時々加える。"""
    q = _query_of(r, prev)
    if r.random() < .3:
        q.with_warnings = True
    if r.random() < .15:
        q.result_fields = r.sample(NAMES, r.randrange(1, 4))
    if r.random() < .15:
        q.max_result_bytes = r.choice([0, 2, 30, 60, 100, 200, 500, 5000, r.randrange(600), r.randrange(600)])
    return q


def new_query(r, t):
    """0.11 で加わった種類。"""
    m, rd, k = r.random() < .5, r.random() < .5, r.randrange(10)
    n = FieldEquals("a", r.randrange(6)) if r.random() < .5 else node(r)
    if k < 4:
        return r.choice([B.patch, B.patch_one])(t, n, [update(r) for _ in range(r.randrange(1, 4))], return_data=rd,
                                                must_affect_at_least_one=m).build()
    if k < 6:
        return B.upsert(t, [item(r) for _ in range(r.randrange(0, 5))],
                        r.choice([["a"], ["s"], ["a", "s"], ["b"], ["o.y.z"], ["o"], ["id"], ["zz"]]),
                        serial_key=r.choice(["id", "id", None, "zz"]), return_data=rd, must_affect_at_least_one=m).build()
    if k < 9:
        return B.search_text(t, r.choice(WORDS), r.choice([None, ["s"], ["b", "s"], ["o"]]), n if m else None,
                             sort(r) if rd else None, r.choice([None, 0, 1, 5, -1]), r.choice([None, 0, 1, 3, -1])).build()
    return B.get_schema(r.choice(["*", t]), limit=r.choice([None, None, 0, 1, 2, 5, -1])).build()


def _query_of(r, prev):
    t = r.choice(["c1", "c2", "c3"] if r.random() < .97 else ["c11", "cc", "zz"])
    if r.random() < .2:
        return new_query(r, t)
    m, rd, k = r.random() < .5, r.random() < .5, r.randrange(20)
    one_of = lambda *fs: r.choice(fs)().build()
    if k < 4:
        return B.add(target=t, raw_add_data=[item(r) for _ in range(r.randrange(0, 9))],
                     serial_key=r.choice(["id", "id", "s", None]), return_data=rd, must_affect_at_least_one=m,
                     skip_duplicate_keys=skip_keys(r)).build()
    if k == 4:
        return B.update(target=t, query_node=node(r), override_data={r.choice(["a", "b", "o"]): val(r)}, return_data=rd,
                        sort_obj=sort(r) if rd else None, must_affect_at_least_one=m).build()
    if k == 5:
        return B.update_one(target=t, query_node=node(r), override_data={"a": val(r)}, return_data=rd,
                            must_affect_at_least_one=m).build()
    if k == 6:
        return B.delete(target=t, query_node=AndNode([node(r), node(r)]), return_data=rd,
                        sort_obj=sort(r) if rd else None, must_affect_at_least_one=m).build()
    if k == 7:
        return B.delete_one(target=t, query_node=node(r), return_data=rd, must_affect_at_least_one=m).build()
    if k in (8, 9, 10):
        return B.search(target=t, query_node=node(r), sort_obj=sort(r), **paging(r, prev)).build()
    if k == 11:
        return B.search_one(target=t, query_node=node(r)).build()
    if k == 12:
        return B.get_all(target=t, sort_obj=sort(r), **paging(r, prev)).build()
    if k == 13:
        return one_of(
            lambda: B.get_keys(target=t), lambda: B.count(target=t),
            lambda: B.mask(target=t, mask_fields=r.sample(["o.x", "b", "zz", "o", "a"], r.randrange(1, 3)),
                           mask_value=r.choice(["*", None, {"m": 1}]), add_missing_fields=rd, return_data=m),
            lambda: B.copy_collection(target=t, copy_to=r.choice(["c4", "c5"])))
    if k == 14:
        return one_of(lambda: B.rename_field(target=t, rename_before="s", rename_after="s2", return_data=rd),
                      lambda: B.rename_field(target=t, rename_before="id", rename_after=r.choice(["s", "id2"]),
                                             return_data=rd),
                      lambda: B.conform_to_template(target=t, template={"id": 0, "a": 1, "n": {"q": []}}))
    if k == 15:
        return one_of(lambda: B.clear(target=t, reset_serial=m),
                      lambda: B.clear(target=t, reset_serial=m, must_affect_at_least_one=rd),
                      lambda: B.clear_add(target=t, raw_add_data=[item(r) for _ in range(r.choice([0, 4]))],
                                          serial_key="id", reset_serial=m, return_data=rd,
                                          must_affect_at_least_one=r.random() < .5),
                      lambda: B.remove_collection(target=r.choice(["c4", "c5", "m1", t])))
    if k == 16:
        csv = r.choice(["a,b\n1,2\n3,\"x,y\"\n", "a,a\n1,2\n", "a,b\n1\n", "s\n森\n", ""])
        return one_of(lambda: B.add_csv(target=t, csv_text=csv, return_data=rd, must_affect_at_least_one=m,
                                        skip_duplicate_keys=skip_keys(r)),
                      lambda: B.clear_add_csv(target=t, csv_text=csv, return_data=rd))
    if k == 17:
        return B.merge(merge_query_params=MergeQueryParams(
            base=t, source=[r.choice(["c1", "c2"])], relation_key=r.choice(["a", "b", "id", "o"]),
            source_keys=[r.choice(["a", "b", "id", "o"])], output=r.choice(["m1", "m2"]),
            dsl_tmp={"x": "base.a", "y": r.choice(["0.s", "0", "0", "popped.0[a]", "[0.a]", "[base.a, 0.b]"]),
                     "k": r.choice(["int(0)", "float(NaN)"]), "id": r.choice(["int(0)", "base.b"])},
            serial_base=r.choice([None, None, "c1"]), serial_key=r.choice([None, "id", "none"]))).build()
    if k == 18:
        return B.aggregate(
            target=t, query_node=r.choice([None, node(r), FieldGreaterThan("j.a", 1)]),
            joins=[AggregateJoin(collection=r.choice(["c1", "c2", "c9"]), local_key="id", foreign_key="id",
                                 alias=r.choice(["j", "j", "a", "s"]))],
            aggregations=[Aggregation(type_=EnumAggregateType.count_),
                          Aggregation(type_=EnumAggregateType.max_, field="j.id")],
            group_by=[AggregateGroupKey(field="j.s")] if m else None).build()
    return B.aggregate(target=t, query_node=node(r),
                       aggregations=[Aggregation(type_=EnumAggregateType.count_),
                                     Aggregation(type_=EnumAggregateType.sum_, field="o.y.z")],
                       group_by=[AggregateGroupKey(field="a")] if m else None,
                       sort_obj=SingleSort(field="a") if m and rd else None).build()


def dump(d):
    return json.dumps({k: [v["data"], v["serialNum"]] for k, v in d["collections"].items()}, ensure_ascii=False)


def content(d):
    """コレクションの並び順だけを無視した中身。"""
    return {k: json.dumps([v["data"], v["serialNum"]], ensure_ascii=False) for k, v in d["collections"].items()}


class Failure(Exception):
    pass


def one_sequence(seed: int, root: str, count: collections.Counter, steps: int = 60) -> None:
    r = random.Random(seed)
    small_sizes(r)
    path = os.path.join(root, "db")
    shutil.rmtree(root, ignore_errors=True)
    options = {"sync": False, "compact_bytes": r.choice([300, 1500, 6000, 1 << 24]), "compaction": "thread"}

    def check(ok, *why):
        if not ok:
            raise Failure(f"seed {seed}: " + " ".join(map(str, why))[:3000])

    m, d = DeltaTraceDatabase(), DeltaTraceDiskDatabase(path, **options)
    if seed % 2 == 0:
        for f in ("a", "b", "o.x"):
            d.create_index("c1", f)
    states, prev = {0: "{}"}, []
    first = 0
    for step in range(steps):
        q = query(r, prev)
        if r.random() < .15:
            q = TransactionQuery([q, query(r, prev)])
        before = m.to_dict()
        allow = None
        if r.random() < .1:
            allow = {c: Permission(r.sample(list(T), 18)) for c in ("c1", "c2", "c3", "c4", "m1") if r.random() < .9}
        calls = [], []
        for c in m.raw:  # インメモリ版の登録は空のコレクションを作るので、今あるものにだけ登録する
            for db, out in zip((m, d), calls):
                db.add_listener(c, lambda out=out, c=c: out.append(c), name="test")
        was = d.commit_id
        if r.random() < .3:
            dry = DryRunQuery(q.clone(), r.choice([0, 1, 3, 100]))
            a = m.execute_query_object(dry, allow).to_dict()
            b = d.execute_query_object(dry, allow).to_dict()
            count["dry runs"] += 1
            count["dry runs with changes"] += bool(a["changes"])
            check(json.dumps(a) == json.dumps(b), "dry run", step, dry.to_dict(), a, b)
            check(d.commit_id == was and content(d.to_dict()) == content(before), "changed by a dry run")
        a = m.execute_query_object(q.clone(), allow).to_dict()
        b = d.execute_query_object(q.clone(), allow).to_dict()
        for c in before["collections"]:
            d.remove_listener(c, None, name="test")
        count["queries"] += 1
        count["listeners called"] += len(calls[0])
        if not a["isSuccess"]:
            count["failed"] += 1
            check(d.commit_id == was, "a failed query made a commit", q.to_dict())
            check(not calls[1], "a failed query called a listener")
            check(not calls[0], "a failed query called a listener of the memory version", q.to_dict())
            if content(m.to_dict()) != content(before):
                count["failed queries that changed the memory version"] += 1
                if VERBOSE:
                    print("the memory version was changed by", q.to_dict(), before, m.to_dict())
                m = DeltaTraceDatabase.from_dict(before)
        else:
            check(sorted(calls[0]) == sorted(calls[1]), "listeners", step, q.to_dict(), calls)
        check(json.dumps(a) == json.dumps(b), "result", step, q.to_dict(), a, b)
        state = dump(m.to_dict())
        check(content(d.to_dict()) == content(m.to_dict()), "contents", step, q.to_dict(), d.to_dict(), m.to_dict())
        states[d.commit_id] = state
        if a.get("result") and q.type in (T.search, T.getAll):
            prev = a["result"][:5]
        x = r.random()
        if x < .05:
            d.close()
            d = DeltaTraceDiskDatabase(path, **options)
            count["reopened"] += 1
        elif x < .08:
            d.compact(full=r.random() < .3)
            count["compacted"] += 1
        elif x < .10:
            d.create_savepoint()
            count["savepoints"] += 1
        elif x < .11:
            first = d.purge_history()
            check(first == d.commit_id, "purge")
            count["purged"] += 1
        elif x < .12:
            first = max(first, d.purge_history(keep_from=r.randrange(first, d.commit_id + 1)))
            count["purged to a savepoint"] += 1
        elif x < .14:
            c, f = r.choice(["c1", "c2", "c4"]), r.choice(FIELDS)
            if f in d.list_indexes().get(c, []):
                d.drop_index(c, f)
            else:
                d.create_index(c, f, wait=r.random() < .5)
            count["index changes"] += 1
        elif x < .15:
            src = json.loads(json.dumps({"c2": m.to_dict()["collections"].get("c1", {"data": [], "serialNum": 3})}))
            d.import_dict({"collections": src})
            for n, v in src.items():
                m.collection_from_dict(n, v)
            state = dump(m.to_dict())
            count["imports"] += 1
        states[d.commit_id] = state
        if x < .15:
            check(content(d.to_dict()) == content(m.to_dict()), "contents after an operation", step, x)
    check(d.verify() == [], "verify", d.verify())

    history = list(d.history())
    check([h.commit_id for h in history] == list(range(first + 1, d.commit_id + 1)), "history")
    parse = lambda s: {k: json.dumps(v, ensure_ascii=False) for k, v in json.loads(s).items()}
    for i in {first, d.commit_id, r.randrange(first, d.commit_id + 1), r.randrange(first, d.commit_id + 1)}:
        dest = os.path.join(root, f"r{i}")
        by_time = r.random() < .5 and i > first
        if by_time:  # 時計が粗いと、続けて行った確定が同じ時刻になる。そのときは最後のもの
            i = max(h.commit_id for h in history if h.time == history[i - first - 1].time)
            dest = os.path.join(root, f"r{i}")
            shutil.rmtree(dest, ignore_errors=True)
        got = d.restore_to(dest, **({"time": history[i - first - 1].time} if by_time else {"commit_id": i}))
        check(got == i, "restored commit", got, i)
        with DeltaTraceDiskDatabase(dest, **options) as e:
            check(e.commit_id == i, "commit_id")
            # 索引の作成などで作られた番号には、記録した中身が無い
            k = max(j for j in states if j <= i)
            check(content(e.to_dict()) == parse(states[k]), "restored contents", i)
            check(e.verify() == [], "verify of the restored")
            e.execute_query(B.add(target="new", raw_add_data=[{"x": 1}]).build())
        count["restored"] += 1
    if first == 0 :  # 履歴のクエリを、インメモリ版で再実行する
        k = DeltaTraceDatabase()
        ok = True
        for h in history:
            if h.query is not None:
                ok = k.execute_query_object(json.loads(json.dumps(h.query.to_dict()))).is_success
                check(ok, "replay", h.query.to_dict())
            elif h.kind == "import_dict":
                ok = False
                break
        if ok:
            check(content(k.to_dict()) == content(m.to_dict()), "replayed contents")
            count["replayed"] += 1
    dest = os.path.join(root, "backup")
    d.backup(dest, history=r.random() < .5)
    out = os.path.join(root, "export.json")
    d.export_file(out)
    with open(out, encoding="utf-8") as f:
        check(json.load(f) == d.to_dict(), "export")
    now = content(m.to_dict())
    d.close()
    for p in (path, dest):
        with DeltaTraceDiskDatabase(p, **options) as e:
            check(content(e.to_dict()) == now, "last contents of", p)
    count["sequences"] += 1
    count["sequences with NaN or infinity"] += '{"$float": "' in "".join(states.values())


def main(seed: int, seconds: float) -> None:
    logging.disable(logging.CRITICAL)
    count: collections.Counter = collections.Counter()
    end = time.time() + seconds
    with tempfile.TemporaryDirectory() as tmp:
        while time.time() < end:
            one_sequence(seed, os.path.join(tmp, "s"), count)
            seed += 1000
    print(dict(count))


if __name__ == "__main__":
    main(int(sys.argv[1]), float(sys.argv[2]))
