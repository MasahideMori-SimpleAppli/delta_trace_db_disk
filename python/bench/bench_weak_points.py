# coding: utf-8
"""
0.5.0 で速くした操作。前の版と同じデータで比べるときは、PYTHONPATH に前の版の src を指定する。

    python bench/bench_weak_points.py append <リストの長さ> <追加の回数>
    python bench/bench_weak_points.py text <要素の数>
    python bench/bench_weak_points.py history <要素の数> <確定の数>
"""
import json
import os
import random
import resource
import sys
import tempfile
import time
from datetime import datetime, timezone

from delta_trace_db import *

from delta_trace_db_disk import *

B = RawQueryBuilder
S = EnumFieldUpdateType
WORDS = ["設計", "速さ", "試験", "失敗", "原因", "利用者", "要望", "サーバー", "設定", "索引", "保存", "復元", "画面", "通信", "確認", "timeout", "retry",
         "README", "error", "cache", "を", "が", "の", "で", "に", "変えた", "調べた", "見直した", "測った", "まとめた"]


def cause(i):
    return Cause(who=Actor(EnumActorType.ai, f"agent-{i % 20}"), when=TemporalTrace([TimestampNode(datetime.now(timezone.utc), "x")]),
                 what="patch notes", why=f"{WORDS[i % 20]}を変えた（{i}回目）", from_="bench")


def ms(f, n=1):
    t = time.perf_counter()
    for _ in range(n):
        r = f()
    return round((time.perf_counter() - t) / n * 1000, 3), r


def append(path, size, times):
    out = {}
    with DeltaTraceDiskDatabase(path, sync=False, compaction="manual") as db:
        rows = [{"at": f"2026-12-28T00:00:{i:05d}", "what": f"作業 {i} をした", "n": i} for i in range(size)]
        db.execute_query(B.add(target="logs", raw_add_data=[{"id": i, "title": f"t{i}", "rows": rows if i == 5 else []}
                                                             for i in range(1000)]).build())
        db.create_index("logs", "id")
        db.compact()
        before = db.stats()["log_bytes"]
        i = 0

        def one():
            nonlocal i
            i += 1
            r = db.execute_query(RawQueryBuilder.patch("logs", FieldEquals("id", 5), [
                FieldUpdate(S.append_, "rows", values=[{"at": "2026-12-28T01:00:00", "what": f"追加 {i}", "n": i}]),
                FieldUpdate(S.set_, "updatedAt", i)], cause=cause(i)).build())
            assert r.is_success
        one()
        out[f"append to a list of {size}, ms ({times} times)"] = ms(one, times)[0]
        out["log bytes per append"] = (db.stats()["log_bytes"] - before) // (times + 1)
        out["read the item"], r = ms(lambda: db.execute_query(B.search_one(target="logs", query_node=FieldEquals("id", 5)).build()), 10)
        assert len(r.result[0]["rows"]) == size + times + 1
        out["compact"] = ms(db.compact)[0]
    return out


def text(path, items):
    r = random.Random(1)
    out = {}
    with DeltaTraceDiskDatabase(path, sync=False) as db:
        for i in range(0, items, 10000):
            db.execute_query(B.add(target="notes", raw_add_data=[
                {"id": j, "title": "".join(r.choices(WORDS, k=4)), "body": "".join(r.choices(WORDS, k=20)) + (
                    "。珍しい言葉: 量子ドット" if j % 50000 == 77 else ""), "n": j % 7} for j in range(i, min(i + 10000, items))]).build())
        db.compact()
    with DeltaTraceDiskDatabase(path, sync=False) as db:
        run = lambda s, **k: db.execute_query(RawQueryBuilder.search_text("notes", s, limit=10, **k).build())
        for name, s in (("a rare word", "量子ドット"), ("a word that is nowhere", "鉄道模型"), ("a common word", "索引"),
                        ("a sentence", "試験の失敗と timeout の原因")):
            out[f"searchText, {name}"], x = ms(lambda: run(s))
            out[f"searchText, {name}, again"] = ms(lambda: run(s), 3)[0]
            out[f"hits, {name}"] = x.hit_count
    with DeltaTraceDiskDatabase(path, sync=False) as db:
        out["searchText, a rare word, after opening again"] = ms(lambda: run("量子ドット"))[0]
    return out


def history(path, items, commits):
    r = random.Random(1)
    out = {}
    with DeltaTraceDiskDatabase(path, sync=False) as db:
        for i in range(0, items, 10000):
            db.execute_query(B.add(target="notes", raw_add_data=[{"id": j, "title": f"題 {j}", "body": "".join(r.choices(WORDS, k=20)), "n": 0}
                                                                 for j in range(i, min(i + 10000, items))]).build())
        db.create_index("notes", "id")
        t = time.perf_counter()
        for i in range(commits):
            assert db.execute_query(RawQueryBuilder.patch("notes", FieldEquals("id", r.randrange(items)), [
                FieldUpdate(S.increment_, "n", 1)], cause=cause(i)).build()).is_success
        out["patch by id, ms"] = round((time.perf_counter() - t) / commits * 1000, 3)
        t = time.perf_counter()
        db.compact()
        out["last compaction, ms"] = round((time.perf_counter() - t) * 1000)
        last = db.commit_id
        H = lambda **k: db.search_history(HistoryQuery(**k))
        for name, k in (("one item, all", dict(target="notes", item_node=FieldEquals("id", 7))),
                        ("one item, latest 10 with changes", dict(target="notes", item_node=FieldEquals("id", 7), limit=10, with_changes=True)),
                        ("words that are nowhere", dict(text="見つからない言葉")), ("latest 10", dict(limit=10)),
                        ("one commit in the middle, with changes", dict(commit_id=last // 2, with_changes=True))):
            out[f"history: {name}"], x = ms(lambda: H(**k))
            out[f"found: {name}"] = len(x.commits)
        for name, n in (("latest", last), ("in the middle", last // 2), ("oldest patch", last - commits + 1)):
            out[f"undo the {name}"], x = ms(lambda: db.undo(UndoQuery(n, skip_conflicts=True)))
            out[f"undo the {name}: result"] = x.is_success or x.error_message[:60]
        out["all files, MB"] = round(db.stats()["total_bytes"] / 1e6, 1)
    return out


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=os.environ.get("BENCH_DIR")) as tmp:
        o = globals()[sys.argv[1]](os.path.join(tmp, "db"), *map(int, sys.argv[2:]))
    o["max memory, MB"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    print(" ".join(sys.argv[1:]), json.dumps(o, ensure_ascii=False, indent=1))
