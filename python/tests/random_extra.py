# coding: utf-8
"""
delta_trace_db に無い機能（patch、upsert、searchText、履歴の検索、取り消し）を、単純な実装と比べる。

インメモリ版に、確定ごとの全ての中身を持つだけの単純な手本を足し、同じランダムな操作を流して、
結果、中身、過去への復元、整理や開き直しの後の動作が同じであることを確かめる。

    python tests/random_extra.py <最初の種> <秒数>
"""
import collections
import functools
import json
import logging
import os
import random
import shutil
import sys
import tempfile
import time

from delta_trace_db import *
from delta_trace_db.db.util_non_finite import UtilNonFinite
from delta_trace_db.query.util_compare import UtilCompare
from delta_trace_db.query.util_field import UtilField

import random_queries as rq
from delta_trace_db_disk import *
from delta_trace_db_disk import _history, _text
from random_queries import B, content, node, small_sizes, val

F = EnumFieldUpdateType
WHOLE = {"clear", "clearAdd", "clearAddCsv", "removeCollection", "renameField", "conformToTemplate", "merge",
         "copyCollection", "import_dict"}
KEEP = {"update", "updateOne", "renameField", "conformToTemplate", "mask", "patch", "patchOne"}
NAMES = ["c1", "c2", "c3", "c4", "c5", "m1", "m2"]
WORDS = ["森", "abc", "ab", "a", "x", "true", "2025-01", "Ａ", "森 abc", "1", "ア", "zz", "取消", "取り消し", "サーバー", "abc|森", "取消|x サーバ",
         "取り消しの森", "10.50|無い"]
rq_decode = UtilNonFinite.decode_map


def js(d):
    return None if d is None else json.dumps(UtilNonFinite.encode(d), ensure_ascii=False)


def cause(r, k):
    who = r.choice(["ann", "bob", "ケン"])
    return Cause(who=Actor(EnumActorType.ai, who), when=TemporalTrace([]), what=f"step {k}",
                 why=r.choice(["修正した", "test abc", "整理のため", "typo を直す"]), from_="test")


def update(r):
    f = r.choice(["a", "b", "s", "o.x", "o.y.z", "o.n", "l", "o.l", "n.m.k"])
    t = r.choice(list(F))
    if t in (F.append_, F.appendUnique_, F.removeValues_):
        return FieldUpdate(t, r.choice(["l", "o.l", "l", "b", f]), values=[val(r) for _ in range(r.randrange(3))])
    if t is F.increment_:
        return FieldUpdate(t, r.choice(["a", "o.y.z", "c", f]), r.choice([1, -2, 0.5, 2 ** 62]))
    return FieldUpdate(t, f, None if t is F.remove_ else val(r))


def extra(r, k):
    t, rd, m = r.choice(["c1", "c2", "c3"]), r.random() < .5, r.random() < .5
    x = r.random()
    if x < .5:
        make = r.choice([ExtraQuery.patch, ExtraQuery.patch_one])
        n = FieldEquals("a", r.randrange(6)) if r.random() < .6 else node(r)
        return make(t, n, [update(r) for _ in range(r.randrange(1, 4))], return_data=rd, must_affect_at_least_one=m,
                    cause=cause(r, k))
    if x < .8:
        items = [rq.item(r) for _ in range(r.randrange(1, 5))]
        return ExtraQuery.upsert(t, items, r.choice([["a"], ["s"], ["a", "s"], ["b"], ["o.y.z"], ["o"]]),
                                 serial_key=r.choice(["id", "id", None]), return_data=rd, cause=cause(r, k))
    return ExtraQuery.search_text(t, r.choice(WORDS), r.choice([None, ["s"], ["b", "s"], ["o"]]),
                                  node(r) if r.random() < .3 else None, rq.sort(r) if r.random() < .3 else None,
                                  r.choice([None, 0, 1, 5]), r.choice([None, 0, 1, 3]))


class Fail(Exception):
    pass


def change(d, path, f):
    """入れ子の項目を、f(今の値) の結果に置き換えた新しい辞書を返す。f が ... を返したら、項目を無くす。"""
    k, rest = path[0], path[1:]
    if rest:
        old = d.get(k)
        if old is None:
            old = {}
            if f(None) is ...:
                return d
        if not isinstance(old, dict):
            raise Fail
        new = change(old, rest, f)
    else:
        new = f(d.get(k))
        if new is ...:
            return {a: b for a, b in d.items() if a != k}
    return {**d, k: new}


def patched(d, ups):
    def number(v, x):
        if v is None:
            v = 0
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise Fail
        v += x
        if isinstance(v, int) and abs(v) >= 2 ** 63 and v != -2 ** 63:
            raise Fail
        return v

    def lst(v):
        if v is not None and not isinstance(v, list):
            raise Fail
        return v or []

    def unique(v, xs):
        for x in xs:
            if not any(UtilCompare.equals(x, y) for y in v):
                v = v + [x]
        return v

    for u in ups:
        f = {F.set_: lambda v: u.value, F.remove_: lambda v: ..., F.increment_: lambda v: number(v, u.value),
             F.append_: lambda v: lst(v) + u.values, F.appendUnique_: lambda v: unique(lst(v), u.values),
             F.removeValues_: lambda v: ... if v is None else [
                 x for x in lst(v) if not any(UtilCompare.equals(x, y) for y in u.values)]}[u.type]
        # 無い項目から値を除くときは、何もしない。null の項目は null のまま
        if u.type is F.removeValues_ and UtilField.get_nested_field_value(d, u.field) is None:
            parent = u.field.rpartition(".")[0]
            while parent:
                v = UtilField.get_nested_field_value(d, parent)
                if v is not None and not isinstance(v, dict):
                    raise Fail
                parent = parent.rpartition(".")[0]
            continue
        d = change(d, u.field.split("."), f)
    return d


class Gen:
    """コレクションの、ある時点の中身。uid は追加した順の番号。"""

    def __init__(self, gen, serial, rows):
        self.gen, self.serial, self.rows = gen, serial, rows


class Model:
    def __init__(self):
        self.m = DeltaTraceDatabase()
        self.now = {}  # 名前 -> Gen
        self.snaps = {0: {}}
        self.info = {}  # 確定 -> (種類の集まり {名前: {種類}}, 取り消した確定, 一部だけか)
        self.count = 0

    def new(self):
        self.count += 1
        return self.count

    def state(self):
        return {n: [d for _, d in g.rows] for n, g in self.now.items()}

    def execute(self, q):
        """(結果の辞書, 変わったか)"""
        before = self.m.to_dict()
        uids = {n: [(u, id(x)) for (u, _), x in zip(g.rows, self.m.find_collection(n).raw)] for n, g in self.now.items()}
        a = self._run(q)
        if not a["isSuccess"]:
            self.m = DeltaTraceDatabase.from_dict(before)
            return a
        self._align(q, uids)
        return a

    def _align(self, q, uids):
        """in-memory の中身に、番号を付け直す。"""
        qs = q.queries if isinstance(q, TransactionQuery) else [q]
        assert len(qs) == 1
        t = qs[0].type.name
        if t in ("search", "searchOne", "getAll", "getKeys", "count", "aggregate", "searchText"):
            return
        cols = {n: d for n, d in self.m.to_dict()["collections"].items()}
        for n in [n for n in self.now if n not in cols]:
            del self.now[n]
        for n, d in cols.items():
            raw, items = self.m.find_collection(n).raw, [rq_decode(x) for x in d["data"]]
            old = self.now.get(n)
            target = qs[0].copy_to if t == "copyCollection" else qs[0].merge_query_params.output if t == "merge" else qs[0].target
            if old is None:
                src = self.now[qs[0].target] if t == "copyCollection" else None
                ids = [u for u, _ in src.rows] if src else [self.new() for _ in items]
                self.now[n] = Gen(self.new(), d["serialNum"], list(zip(ids, items)))
            elif n != target:
                continue
            elif t in KEEP:
                self.now[n] = Gen(old.gen, d["serialNum"], [(u, x) for (u, _), x in zip(old.rows, items)])
            elif t in ("delete", "deleteOne"):
                left = {i: u for u, i in uids[n]}
                self.now[n] = Gen(old.gen, d["serialNum"], [(left[id(x)], y) for x, y in zip(raw, items)])
            elif t in ("add", "addCsv", "upsert"):
                k = len(old.rows)
                self.now[n] = Gen(old.gen, d["serialNum"], [(u, x) for (u, _), x in zip(old.rows, items[:k])] +
                                  [(self.new(), x) for x in items[k:]])
            else:
                self.now[n] = Gen(old.gen, d["serialNum"], [(self.new(), x) for x in items])

    def load(self, state):
        """中身を丸ごと置き換える。"""
        self.now = state
        cols = {n: {"className": "Collection", "version": "17", "data": [json.loads(js(d)) for _, d in g.rows],
                    "serialNum": g.serial} for n, g in state.items()}
        self.m = DeltaTraceDatabase.from_dict({"className": "DeltaTraceDatabase", "version": "15", "collections": cols})

    def commit(self, n, kinds, undo_of=None, partial=False):
        self.snaps[n] = dict(self.now)
        self.info[n] = (kinds, undo_of, partial)

    # ------------------------------------------------------------ クエリ
    def _run(self, q):
        if not isinstance(q, ExtraQuery):
            return self.m.execute_query_object(q).to_dict()
        t = q.type.name
        c = self.m.find_collection(q.target)
        n = c.length if c is not None else 0

        def result(ok, rows=(), updated=0, hit=0, scores=None):
            d = QueryResult(ok, q.target, EnumQueryType.search, list(rows), n, updated, hit).to_dict()
            d["type"] = t
            if scores is not None:
                d["scores"] = scores
            return d

        if t == "searchText":
            if c is None:
                return result(True, scores=[])
            s = _text.TextSearch(q.text)
            found = []
            for d in c.raw:
                if q.query_node is None or q.query_node.evaluate(d):
                    out = []
                    for v in d.values() if q.text_fields is None else [
                            UtilField.get_nested_field_value(d, f) for f in q.text_fields]:
                        _text.collect_text(v, out)
                    doc = _text.normalize("\n".join(out))
                    m = tuple(w.match(doc) for w in s.words)  # まとめて調べる処理や、塊の印は使わない
                    s.count += 1
                    if any(m):
                        s.found.append((m, len(doc)))
                        s.df = [n + (x >= 0.9) for n, x in zip(s.df, m)]
                        found.append(d)
            ranked = [(found[i], x) for i, x in s.ranked()]
            if q.sort_obj is not None:
                cmp = q.sort_obj.get_comparator()
                try:
                    sorted(ranked, key=functools.cmp_to_key(lambda a, b: cmp(a[0], b[0])))
                except Exception:  # 比べられない型
                    return result(False)
                ranked = sorted(ranked, key=functools.cmp_to_key(lambda a, b: -1 if a[1] > b[1] else 1 if a[1] < b[1] else cmp(a[0], b[0])))
            page = ranked[q.offset or 0:][:q.limit]
            return result(True, [d for d, _ in page], 0, len(ranked), [x for _, x in page])
        if t == "upsert":
            if q.serial_key is not None and any(q.serial_key not in x for x in q.add_data):
                return result(False)
            get = lambda d: [UtilField.get_nested_field_value(d, k) for k in q.match_keys]
            if any(v is None or not UtilCompare.equals(v, v) for x in q.add_data for v in get(x)):
                return result(False)
            same = lambda a, b: all(x is not None and UtilCompare.equals(x, y) for x, y in zip(get(a), get(b)))
            if c is not None and any(sum(same(x, d) for d in c.raw) > 1 for x in q.add_data):
                return result(False)
            col = self.m.collection(q.target)
            serial = col.get_serial_num()
            done = []  # (キー, 行)
            old = list(col.raw)
            hits = fresh = 0
            for x in q.add_data:
                x = json_copy(x)
                key = x
                row = next((d for k, d in done if same(k, key)), None)
                if row is None:
                    row = next((d for d in old if same(d, x)), None)
                    if row is not None:
                        hits += 1
                    else:
                        fresh += 1
                        if q.serial_key is not None:
                            x[q.serial_key] = serial
                            serial += 1
                        col.raw.append(x)
                        done.append((json_copy(key), x))
                        continue
                    done.append((json_copy(key), row))
                for f, v in x.items():
                    if f != q.serial_key:
                        row[f] = v
            data = col.to_dict()
            data["serialNum"] = serial
            self.m.collection_from_dict(q.target, data)
            n = self.m.find_collection(q.target).length
            return result(True, [json_copy(d) for _, d in done] if q.return_data else [], hits + fresh, hits)
        # patch
        hit = [i for i, d in enumerate(c.raw if c is not None else ()) if q.query_node.evaluate(d)]
        if t == "patchOne":
            hit = hit[:1]
        try:
            new = [patched(json_copy(c.raw[i]), json_copy_updates(q.updates)) for i in hit]
        except Fail:
            return result(False)
        if not hit and q.must_affect_at_least_one:
            return result(False)
        for i, d in zip(hit, new):
            c.raw[i] = json_copy(d)
        return result(True, new if q.return_data else [], len(hit), len(hit))

    # ------------------------------------------------------------ 取り消し
    def undone(self):
        out = {}
        for n in sorted(self.info, reverse=True):
            _, target, partial = self.info[n]
            if target is not None and not partial and n not in out:
                out[target] = n
        return out

    def undo(self, n, first, skip):
        """期待する、取り消した後の状態。できなければ None"""
        latest = max(self.snaps)
        if not first < n <= latest:
            return None, False
        done = self.undone()
        kinds = self.info[n][0]
        if n in done or not kinds or "index" in kinds:
            return None, False
        dead = {x for a, b in done.items() if a > n for x in (a, b)}
        later = [k for k in range(n + 1, latest + 1) if k not in dead]
        touched = {x for k in later for x in self.info[k][0]}
        a, b = self.snaps[n - 1], self.snaps[n]
        out = dict(self.now)
        bad = changed = False
        for name, types in kinds.items():
            x, y, cur = a.get(name), b.get(name), out.get(name)
            gen = lambda k: self.snaps[k][name].gen if name in self.snaps[k] else None
            again = any(gen(k) != gen(k - 1) for k in later)
            if types & (WHOLE | {"new"}):
                rows = lambda g: g and [(u, js(e)) for u, e in g.rows]
                # 後の変更があっても、結局は同じ中身なら取り消せる。作り直されたときは、空のときだけ
                if rows(y) != rows(cur) or again and rows(y):
                    return None, False
                changed = changed or x is None or y is None or x.gen != y.gen or rows(x) != rows(cur) or x.serial > cur.serial
                if x is None:
                    out.pop(name, None)
                else:
                    out[name] = Gen(cur.gen if cur is not None and y is not None and x.gen == y.gen else self.new(),
                                    max(x.serial, cur.serial if cur else 0), x.rows)
                continue
            # 作り直されたコレクションは、番号が違うので戻せない
            if cur is None or again and cur.gen != y.gen:
                bad = True
                continue
            before, after, rows = dict(x.rows) if x else {}, dict(y.rows), dict(cur.rows)
            for u in {**before, **after}:
                p, r, c = before.get(u), after.get(u), rows.get(u)
                if js(p) == js(r) or js(c) == js(p):
                    continue
                if js(c) == js(r):
                    new = p
                elif None in (p, r, c):
                    bad = True
                    continue
                else:
                    e = []
                    new = _history.merge_back(p, r, c, "", e)
                    if e:
                        bad = True
                        if not skip:
                            continue
                    if js(new) == js(c):
                        continue
                changed = True
                if new is None:
                    del rows[u]
                else:
                    rows[u] = new
            if x is None and not rows and name not in touched:
                changed = True
                del out[name]
            else:
                out[name] = Gen(cur.gen, cur.serial, sorted(rows.items(), key=lambda e: e[0]))
        if bad and not skip or not changed:
            return None, bad
        return out, bad


def json_copy(v):
    return rq_decode(json.loads(js(v))) if isinstance(v, dict) else rq_decode({"v": json.loads(js({"v": v}))["v"]})["v"]


def json_copy_updates(ups):
    return [FieldUpdate.from_dict(json.loads(json.dumps(u.to_dict()))) for u in ups]


def one_sequence(seed, root, count, steps=50):
    r = random.Random(seed)
    small_sizes(r)
    path = os.path.join(root, "db")
    shutil.rmtree(root, ignore_errors=True)
    options = {"sync": False, "compact_bytes": r.choice([300, 1500, 6000, 1 << 24]), "compaction": "thread"}

    def check(ok, *why):
        if not ok:
            raise AssertionError(f"seed {seed}: " + " ".join(map(str, why))[:4000])

    m, d = Model(), DeltaTraceDiskDatabase(path, **options)
    if seed % 2 == 0:
        for f in ("a", "s", "o.y.z"):
            d.create_index("c1", f)
            m.commit(d.commit_id, {"index": set()})
    first = 0
    states = {i: content(d.to_dict()) for i in range(d.commit_id + 1)}
    for step in range(steps):
        x = r.random()
        was = d.commit_id
        if x < .30 and was > first:  # 取り消し
            n = r.randrange(max(first, was - r.choice([1, 2, 4, 50])), was + 1) or 1
            skip = r.random() < .3
            want, bad = m.undo(n, first, skip)
            calls = []
            for c in NAMES:
                d.add_listener(c, lambda c=c: calls.append(c), name="t")
            got = d.undo(UndoQuery(n, skip, cause(r, step) if r.random() < .5 else None))
            for c in NAMES:
                d.remove_listener(c, None, name="t")
            count["undo"] += 1
            check(got.is_success == (want is not None), "undo", step, n, "skip", skip, got.to_dict(),
                  want and {k: [js(e) for _, e in g.rows] for k, g in want.items()}, d.to_dict())
            check(bool(got.conflict_count) == bad or want is None, "conflicts", n, got.to_dict())
            UndoResult.from_dict(json.loads(json.dumps(got.to_dict())))
            if want is not None:
                count["undone"] += 1
                count["undone partly"] += bad
                kinds = {o["target"]: set(m.info[n][0].get(o["target"], ())) & {"none"} | {"undo"} | (
                    {"new"} if (o["target"] in want) != (o["target"] in m.now) or o["target"] in want and
                    want[o["target"]].gen != m.now[o["target"]].gen else set()) for o in got.changes}
                m.load(want)
                check(got.commit_id == d.commit_id == was + 1, "the commit of undo")
                m.commit(d.commit_id, kinds, n, bad)
                check(set(calls) == {o["target"] for o in got.changes}, "listeners of undo")
            else:
                check(d.commit_id == was and not calls, "a failed undo made a commit")
        elif x < .60:
            q = extra(r, step)
            a = m.execute(q.clone())
            b = d.execute_query_object(json.loads(json.dumps(q.to_dict()))).to_dict()
            count["extra " + q.type.name] += 1
            count["extra failed"] += not a["isSuccess"]
            if not a["isSuccess"]:
                check(not b["isSuccess"] and d.commit_id == was, "should fail", step, q.to_dict(), b)
            else:
                check(json.dumps(a) == json.dumps(b), "result", step, q.to_dict(), a, b)
        else:
            q = rq.query(r, [])
            if q.type.name not in ("search", "getAll", "searchOne", "getKeys", "count", "aggregate"):
                q.cause = cause(r, step)
            a = m.execute(q.clone())
            b = d.execute_query_object(q.clone()).to_dict()
            count["queries"] += 1
            check(a["isSuccess"] == b["isSuccess"], "result", step, q.to_dict(), a, b)
        if x >= .30 or was <= first:
            if d.commit_id > was:
                ops = d.search_history(HistoryQuery(commit_id=d.commit_id)).commits[0]["operations"]
                m.commit(d.commit_id, {o["target"]: {o["type"]} for o in ops} if ops else {})
        check(content(d.to_dict()) == content(m.m.to_dict()), "contents", step, d.to_dict(), m.m.to_dict())
        states[d.commit_id] = content(d.to_dict())
        y = r.random()
        if y < .06:
            d.close()
            for x in os.listdir(path):  # 目次は、無くても壊れていても、結果を変えない
                if x.endswith(".dtx") and r.random() < .3:
                    if r.random() < .5:
                        os.remove(os.path.join(path, x))
                    else:
                        with open(os.path.join(path, x), "r+b") as f:
                            f.truncate(r.randrange(60))
            d = DeltaTraceDiskDatabase(path, **options)
            count["reopened"] += 1
        elif y < .12:
            d.compact(full=r.random() < .3)
            count["compacted"] += 1
        elif y < .14:
            d.create_savepoint()
        elif y < .15:
            first = d.purge_history()
        elif y < .16:
            first = max(first, d.purge_history(keep_from=r.randrange(first, d.commit_id + 1)))
        elif y < .18:
            src = json.loads(json.dumps({"c2": m.m.to_dict()["collections"].get("c1", {"data": [], "serialNum": 3})}))
            d.import_dict({"collections": src})
            m.now = {**m.now, "c2": Gen(m.new(), src["c2"]["serialNum"], [(m.new(), rq_decode(e)) for e in src["c2"]["data"]])}
            m.load(m.now)
            m.commit(d.commit_id, {"c2": {"import_dict"}})
            count["imports"] += 1
        check(content(d.to_dict()) == content(m.m.to_dict()), "contents after an operation", step, y)
        states[d.commit_id] = content(d.to_dict())
    check(d.verify() == [], "verify", d.verify())

    for _ in range(3):  # 過去への復元
        i = r.randrange(first, d.commit_id + 1)
        dest = os.path.join(root, f"r{i}")
        if not os.path.exists(dest):
            d.restore_to(dest, commit_id=i)
            with DeltaTraceDiskDatabase(dest, **options) as e:
                check(content(e.to_dict()) == states[i], "restored", i)
            count["restored"] += 1
    check([h.commit_id for h in d.history()] == list(range(first + 1, d.commit_id + 1)), "history")

    # 履歴の検索
    undone = m.undone()
    for _ in range(4):
        name, n = r.choice(["c1", "c2", "c3"]), None if r.random() < .3 else node(r)
        got = d.search_history(HistoryQuery(name, item_node=n, with_changes=True, oldest_first=True, max_changes=10 ** 6))
        check(got.is_success, "history search")
        seen = {}  # 名前 -> 条件に一度でも合った番号
        ever = lambda c: seen.setdefault(c, set())
        for c, g in m.snaps[first].items():
            ever(c).update((g.gen, u) for u, e in g.rows if n is None or n.evaluate(e))
        want = {}
        for i in range(first + 1, d.commit_id + 1):
            for c in {*m.snaps[i - 1], *m.snaps[i]}:
                a, b = m.snaps[i - 1].get(c), m.snaps[i].get(c)
                p = {(a.gen, u): e for u, e in a.rows} if a else {}
                s = {(b.gen, u): e for u, e in b.rows} if b else {}
                if "copyCollection" in m.info.get(i, ({},))[0].get(c, ()) and a is None:
                    src = d.search_history(HistoryQuery(commit_id=i)).commits[0]["operations"][0]["copyOf"]
                    ids = {u for g, u in ever(src) if g == m.snaps[i][src].gen}
                    ever(c).update((b.gen, u) for u, _ in b.rows if u in ids)
                ever(c).update(k for k, e in s.items() if n is None or n.evaluate(e))
                if c == name:
                    diff = sorted(str((js(p.get(k)), js(s.get(k)))) for k in {**p, **s}
                                  if k in ever(c) and js(p.get(k)) != js(s.get(k)))
                    if diff:
                        want[i] = diff
        have = {}
        for e in got.commits:
            diff = sorted(str((js(z["before"]), js(z["after"]))) for z in e["changes"] if js(z["before"]) != js(z["after"]))
            if diff:
                have[e["commitId"]] = diff
            check(e.get("undoneBy") == undone.get(e["commitId"]), "undoneBy", e, undone)
        check(have == want, "changes of", name, n and n.to_dict(), {k: (have.get(k), want.get(k)) for k in {**have, **want}
                                                                     if have.get(k) != want.get(k)})
        all_ = [e["commitId"] for e in got.commits]
        # 新しい順と、続きの取得
        paged, before = [], None
        while True:
            p = d.search_history(HistoryQuery(name, item_node=n, before_commit=before, limit=3))
            paged += [e["commitId"] for e in p.commits]
            if not p.has_more:
                break
            before = paged[-1]
        check(paged == all_[::-1], "paging", paged, all_)
        for who in ("ann", "ケン"):
            p = d.search_history(HistoryQuery(name, who=who, text=r.choice([None, "修正", "TEST"])))
            check(all(e["cause"]["who"]["id"] == who for e in p.commits), "who")
        count["history searches"] += 1
    d.close()
    with DeltaTraceDiskDatabase(path, **options) as d:
        check(content(d.to_dict()) == content(m.m.to_dict()), "last contents")
    count["sequences"] += 1


def main(seed, seconds):
    logging.disable(logging.CRITICAL)
    count = collections.Counter()
    end = time.time() + seconds
    with tempfile.TemporaryDirectory() as tmp:
        while time.time() < end:
            one_sequence(seed, os.path.join(tmp, "s"), count)
            seed += 1000
    print(dict(count))


if __name__ == "__main__":
    main(int(sys.argv[1]), float(sys.argv[2]))
