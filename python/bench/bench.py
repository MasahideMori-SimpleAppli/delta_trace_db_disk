# coding: utf-8
"""
速度の計測。

    python bench/bench.py <件数> [disk|memory]
"""
import json
import os
import random
import resource
import shutil
import sys
import tempfile
import time

from delta_trace_db import *

from delta_trace_db_disk import DeltaTraceDiskDatabase

B = RawQueryBuilder


def item(r, i):
    return {"id": i, "name": f"user{r.randrange(10 ** 9):09}", "age": r.randrange(100), "score": r.random() * 1000,
            "city": r.choice(["東京", "大阪", "名古屋", "札幌", "福岡"]), "active": r.random() < .5,
            "createdAt": f"2026-{r.randrange(1, 13):02}-{r.randrange(1, 29):02}T{r.randrange(24):02}:00:00Z",
            "address": {"zip": f"{r.randrange(10 ** 7):07}", "line": "x" * r.randrange(20, 60)},
            "tags": r.sample(["a", "b", "c", "d", "e"], 2)}


def main(n: int, kind: str) -> None:
    r = random.Random(1)
    out = {}
    root = tempfile.mkdtemp(prefix="bench")
    path = os.path.join(root, "db")

    def ms(name, f, times=5):
        ts = []
        for _ in range(times):
            t = time.perf_counter()
            f()
            ts.append(time.perf_counter() - t)
        out[name] = round(sorted(ts)[len(ts) // 2] * 1000, 3)

    def run(b, ok=True):
        x = db.execute_query(b.build())
        assert x.is_success or not ok, x.error_message
        return x

    db = DeltaTraceDatabase() if kind == "memory" else DeltaTraceDiskDatabase(path)
    t, spent = time.perf_counter(), 0.0
    for i in range(0, n, 10_000):
        part = [item(r, k) for k in range(i, min(n, i + 10_000))]
        t = time.perf_counter()
        run(B.add(target="c", raw_add_data=part))
        spent += time.perf_counter() - t
    out["add all (10000 per query), s"] = round(spent, 2)

    def queries(label):
        ms(label + "search ~1% (age == 7)", lambda: run(B.search(target="c", query_node=FieldEquals("age", 7))))
        ms(label + "search_one, the last item", lambda: run(B.search_one(target="c", query_node=FieldEquals("id", n - 1))))
        ms(label + "update_one by id", lambda: run(
            B.update_one(target="c", query_node=FieldEquals("id", r.randrange(n)), override_data={"score": 1.5})), 9)
        ms(label + "add 1 item, skip duplicates by id", lambda: run(
            B.add(target="c", raw_add_data=[item(r, r.randrange(n))], skip_duplicate_keys=["id"],
                  must_affect_at_least_one=False)))

    if kind == "disk":
        db.compact()
        out["max pause while adding, ms"] = round(db.stats()["max_pause_seconds"] * 1000, 1)
    queries("")
    ms("search ~1%, sort, limit 50", lambda: run(
        B.search(target="c", query_node=FieldEquals("age", 7), sort_obj=SingleSort("score"), limit=50)))
    ms("sort all, limit 50", lambda: run(B.get_all(target="c", sort_obj=SingleSort("score"), limit=50)), 1) if n <= 100_000 else None
    ms("group by city, sum", lambda: run(
        B.aggregate(target="c", aggregations=[Aggregation(type_=EnumAggregateType.sum_, field="score")],
                    group_by=[AggregateGroupKey(field="city")])), 3)
    ms("add 1 item", lambda: run(B.add(target="c2", raw_add_data=[item(r, 1)])), 51)
    if kind == "disk":
        t = time.perf_counter()
        db.create_index("c", "id")
        db.create_index("c", "age")
        out["create 2 indexes, s"] = round(time.perf_counter() - t, 2)
        queries("index: ")
        t = time.perf_counter()
        db.backup(os.path.join(root, "copy"))
        out["backup, s"] = round(time.perf_counter() - t, 2)
        s = db.stats()
        out["data files, MB"] = round(s["data_bytes"] / 1e6, 1)
        out["all files, MB"] = round(s["total_bytes"] / 1e6, 1)
        db.close()
        t = time.perf_counter()
        db = DeltaTraceDiskDatabase(path)
        out["open, ms"] = round((time.perf_counter() - t) * 1000, 1)
        db.close()
        # 開いて検索するだけのプロセスが使うメモリ
        pid = os.fork()
        if pid == 0:
            code = ("import sys;from delta_trace_db import *;from delta_trace_db_disk import *;"
                    "d=DeltaTraceDiskDatabase(sys.argv[1]);"
                    "d.execute_query(RawQueryBuilder.search(target='c',query_node=FieldEquals('score',7)).build());"
                    # ru_maxrss は、fork 元のプロセスの値を引き継ぐので使わない
                    "print('memory of a process that opens and scans, MB:',"
                    "int(open('/proc/self/status').read().split('VmHWM:')[1].split()[0])//1024)")
            os.execve(sys.executable, [sys.executable, "-c", code, path],
                      dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)))
        os.waitpid(pid, 0)
    else:
        out["memory, MB"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    print(kind, n, json.dumps(out, ensure_ascii=False, indent=1))
    shutil.rmtree(root)


if __name__ == "__main__":
    main(int(sys.argv[1]), sys.argv[2] if len(sys.argv) > 2 else "disk")
