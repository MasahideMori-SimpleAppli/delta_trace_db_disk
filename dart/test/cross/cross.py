# coding: utf-8
"""
Python 版のランダムな試験（python/tests/random_queries.py と random_extra.py）を、Dart 版を加えて実行する。

    python dart/test/cross/cross.py <queries|extra> <alternate|twin> <Dart の driver> <最初の種> <秒数>

alternate: 同じデータベースを開き直すたびに、Python 版と Dart 版のどちらかをランダムに使う。
           互いの書いたファイルを、続けて読み書きできることを確かめる。
twin:      全ての操作を、Python 版と Dart 版の別々のデータベースで行い、結果が同じことを確かめる。

driver は dart compile exe dart/test/cross/driver.dart -o <出力> で作る。
"""
import json
import os
import random
import re
import subprocess
import sys
from datetime import datetime

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
sys.path[:0] = [os.path.join(ROOT, "python", "src"), os.path.join(ROOT, "python", "tests")]

import delta_trace_db_disk as disk
from delta_trace_db import Cause, UtilQuery
from delta_trace_db.db.util_non_finite import UtilNonFinite

Python = disk.DeltaTraceDiskDatabase
_dart = None
_rand = random.Random(0)
opened = {"python": 0, "dart": 0}
MESSAGES = {
    "executeQuery": "execute_query",
    "(mustAffectAtLeastOne=true).": "(mustAffectAtLeastOne=True)",
    "key does not exist.": "key does not exist",
    "serialKey does not exist.": "serialKey does not exist",
    "key already exists.": "key already exists",
    "dropIndex or createIndex": "drop_index or create_index",
}


class DartError(Exception):
    pass


def call(op, **args):
    _dart.stdin.write(json.dumps({"op": op, **args}).encode() + b"\n")
    _dart.stdin.flush()
    line = _dart.stdout.readline()
    if not line:
        raise DartError("the driver stopped")
    out = json.loads(line)
    if "error" in out:
        raise DartError(out["error"], out["message"][:3000])
    return out["ok"]


def message(d):
    m = d.get("errorMessage")
    if m:
        for a, b in MESSAGES.items():
            m = m.replace(a, b)
        d["errorMessage"] = m
    return d


class Result:
    """結果のオブジェクトの代わり。"""

    def __init__(self, d):
        self.d = d
        self.is_success = d["isSuccess"]

    def to_dict(self):
        return self.d

    commits = property(lambda s: UtilNonFinite.decode(s.d["commits"]))
    changes = property(lambda s: s.d["changes"])
    has_more = property(lambda s: s.d["hasMore"])
    conflict_count = property(lambda s: s.d["conflictCount"])
    commit_id = property(lambda s: s.d["commitId"])


class Dart:
    def __init__(self, path, *, sync=True, compact_bytes=32 << 20, compaction="process", **_):
        self.path = os.fspath(path)
        self.listeners = {}
        self.id = call("open", path=self.path, sync=sync, compactBytes=compact_bytes,
                       autoCompact=compaction != "manual", seed=_rand.randrange(1 << 30))

    def _(self, op, **args):
        return call(op, db=self.id, **args)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def close(self):
        if self.id is not None:
            self._("close")
        self.id = None

    commit_id = property(lambda s: s._("commit"))
    collection_names = property(lambda s: s._("names"))

    def add_listener(self, target, cb, name=None):
        self.listeners[target] = cb

    def remove_listener(self, target, cb, name=None):
        self.listeners.pop(target, None)

    def execute_query_object(self, q, permissions=None, allow_history=False):
        out = self._("query", query=q if isinstance(q, dict) else q.to_dict(), listen=list(self.listeners),
                     allow=permissions and {k: v.to_dict() for k, v in permissions.items()}, allowHistory=allow_history)
        for n in out["calls"]:
            self.listeners[n]()
        r = out["result"]
        message(r)
        if r["className"] == "DryRunResult":
            message(r["result"])
        for i in r.get("results", r.get("result", {}).get("results", ()) if r["className"] == "DryRunResult" else ()):
            message(i)
        return Result(r)

    execute_query = undo = search_history = execute_query_object

    def to_dict(self):
        return self._("toDict")

    def import_dict(self, src):
        self._("import", src=src)

    def create_index(self, collection, field, wait=True):
        self._("createIndex", collection=collection, field=field)

    def drop_index(self, collection, field):
        self._("dropIndex", collection=collection, field=field)

    def list_indexes(self):
        return self._("listIndexes")

    def compact(self, full=False):
        self._("compact", full=full)

    def create_savepoint(self):
        return self._("savepoint")

    def purge_history(self, keep_from=None):
        return self._("purge", keepFrom=keep_from)

    def verify(self):
        return self._("verify")

    def backup(self, dest, history=True):
        return self._("backup", dest=os.fspath(dest), history=history)

    def export_file(self, path):
        self._("export", dest=os.fspath(path))

    def restore_to(self, dest, commit_id=None, time=None):
        return self._("restore", dest=os.fspath(dest), commit=commit_id, time=time and time.isoformat())

    def history(self, start=None, end=None):
        for h in self._("history", start=start, end=end):
            q = h["query"]
            if q is not None:
                q = UtilQuery.convert_from_json(q)
            yield disk.HistoryEntry(h["commitId"], datetime.fromisoformat(h["time"]), q, h["kind"], h["queryVersion"],
                                    h["undoOf"], Cause.from_dict(h["cause"]) if h["cause"] else None)


def alternate(path, **options):
    if _rand.random() < .5:
        opened["python"] += 1
        return Python(path, **options)
    opened["dart"] += 1
    return Dart(path, **options)


def plain(d):
    """時刻と、その書き方の違いを除いた、比べられる形。"""
    if isinstance(d, dict):
        d = {k: plain(v) for k, v in d.items() if k != "time"}
        if "changes" in d and "commitId" in d:  # 1回の確定の中の、要素の順番は決まっていない
            d["changes"].sort(key=lambda c: json.dumps(UtilNonFinite.encode(c), sort_keys=True))
        return d
    if isinstance(d, (list, tuple)):
        return [plain(v) for v in d]
    return re.sub(r"(\.\d*?)0*(\+00:00|Z)$", r"\1Z", d) if isinstance(d, str) else d


class Twin:
    """Python 版と Dart 版の両方で行い、結果を比べて、Python 版の結果を返す。"""

    def __init__(self, path, **options):
        path = os.fspath(path)
        self.a, self.b = Python(path, **options), Dart(path + "_dart", **options)

    def __getattr__(self, name):
        x = getattr(self.a, name)
        if not callable(x):
            self.same(name, x, getattr(self.b, name))
            return x

        def run(*args, **kw):
            def of(f, dart):
                if name == "add_listener":
                    args_ = (args[0], args[1] if not dart else lambda: None)
                    return f(*args_, name=kw["name"])
                if name in ("backup", "restore_to", "export_file") and dart:
                    return f(args[0] + "_dart", *args[1:], **{k: v for k, v in kw.items() if k != "time"}, **time)
                return f(*args, **kw)

            time = {}
            if kw.get("time"):  # 時刻は両者で違うので、番号に直す
                kw["commit_id"] = next(h.commit_id for h in list(self.a.history())[::-1] if h.time <= kw["time"])
                kw["time"] = None
            r, s = of(getattr(self.a, name), False), of(getattr(self.b, name), True)
            if name == "history":
                r = list(r)
                s = list(s)
                conv = lambda h: (h.commit_id, h.kind, h.query_version, h.undo_of, h.query and h.query.to_dict(),
                                  h.cause and h.cause.to_dict())
                self.same(name, [conv(h) for h in r], [conv(h) for h in s])
            else:
                f = lambda v: v.to_dict() if hasattr(v, "to_dict") else v
                self.same(name + str(args and (f(args[0]))), f(r), f(s))
            return r

        return run

    @staticmethod
    def same(what, a, b):
        if what.startswith("execute") and not a.get("isSuccess", True) and not b.get("isSuccess", True):
            return  # 失敗する要素が2つ以上あると、どれを知らせるかが違うことがある
        x, y = (json.dumps(UtilNonFinite.encode(plain(v)), ensure_ascii=False, sort_keys=True) for v in (a, b))
        if x != y:
            i = next(i for i, (p, q) in enumerate(zip(x + "$", y + "$")) if p != q)
            raise AssertionError(f"{what[:1500]}\npython: {x[max(0, i - 300):i + 300]}\ndart:   {y[max(0, i - 300):i + 300]}")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def main(kind, mode, driver, seed, seconds):
    global _dart, _rand
    _rand = random.Random(seed)
    _dart = subprocess.Popen([driver], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    cls = alternate if mode == "alternate" else Twin
    import random_queries
    random_queries.DeltaTraceDiskDatabase = cls
    # 絵文字と全角文字の前後は、インメモリ版でも Python と Dart で違う（コードポイント順と UTF-16 順）
    random_queries.VALUES[random_queries.VALUES.index("😀")] = "å"
    # 1e16 と 1e-7 は、JSON での書き方（文字数）が言語で違うので、maxResultBytes で省かれる数も違う
    sized = seed % 2 == 0
    if sized:
        for a, b in ((1e16, 1e15), (1e-7, 0.25)):
            random_queries.VALUES[random_queries.VALUES.index(a)] = b
    make, small_sizes = random_queries.query, random_queries.small_sizes

    def sizes(r):
        small_sizes(r)
        disk._format.KEY_PREFIX = 64  # 形式で決まっている大きさ

    random_queries.small_sizes = sizes

    def query(r, prev):
        # Python では、同じ NaN のオブジェクトどうしが等しい扱いになることがあり、JSON を通すと変わる
        q = make(r, prev)
        if not sized:
            q.max_result_bytes = None
        if q.skip_duplicate_keys and "NaN" in json.dumps(q.to_dict()):
            q.skip_duplicate_keys = None
        if q.merge_query_params is not None:
            q.merge_query_params.relation_key, q.merge_query_params.source_keys = "id", ["id"]
        return q

    random_queries.query = query
    if kind == "extra":
        import random_extra
        random_extra.small_sizes = sizes
        random_extra.DeltaTraceDiskDatabase = cls
        random_extra.main(seed, seconds)
    else:
        random_queries.main(seed, seconds)
    print(kind, mode, opened)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), float(sys.argv[5]))
