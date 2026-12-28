# coding: utf-8
"""
0.4.0 で加えた機能の速さ。

    python bench/bench_extra.py <要素の数> <確定の数>
"""
import json
import os
import random
import resource
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

from delta_trace_db import *

from delta_trace_db_disk import *

B = RawQueryBuilder
S = EnumFieldUpdateType
TEXT = ["設計を見直した", "速さを測った", "試験が失敗した原因を調べた", "利用者の要望をまとめた", "retry after timeout", "fix typo in README",
        "サーバーの設定を変えた", "索引を追加した"]


def cause(i):
    return Cause(who=Actor(EnumActorType.ai, f"agent-{i % 20}"), when=TemporalTrace([TimestampNode(datetime.now(timezone.utc), "x")]),
                 what="patch notes", why=f"{TEXT[i % 8]}（{i}回目）", from_="bench")


def ms(f, n=1):
    t = time.perf_counter()
    for _ in range(n):
        r = f()
    return round((time.perf_counter() - t) / n * 1000, 2), r


def main(items, commits):
    r = random.Random(1)
    with tempfile.TemporaryDirectory(dir=os.environ.get("BENCH_DIR")) as tmp:
        with DeltaTraceDiskDatabase(os.path.join(tmp, "db"), sync=False) as db:
            for i in range(0, items, 10000):
                db.execute_query(B.add(target="notes", raw_add_data=[
                    {"id": -1, "title": f"{r.choice(TEXT)} {j}", "body": "".join(r.choice(TEXT) for _ in range(5)),
                     "tags": ["a"], "n": 0} for j in range(i, min(i + 10000, items))], serial_key="id").build())
            db.create_index("notes", "id")
            out = {}

            def patch(i):
                q = RawQueryBuilder.patch("notes", FieldEquals("id", r.randrange(items)), [
                    FieldUpdate(S.increment_, "n", 1), FieldUpdate(S.appendUnique_, "tags", values=[f"t{i % 9}"])], cause=cause(i)).build()
                assert db.execute_query(q).is_success

            t = time.perf_counter()
            for i in range(commits):
                patch(i)
            out[f"patch by id (index), ms ({commits} times)"] = round((time.perf_counter() - t) / max(commits, 1) * 1000, 3)
            out["upsert 1 item (index)"] = ms(lambda: db.execute_query(RawQueryBuilder.upsert(
                "notes", [{"id": 5, "n": 1}], ["id"], cause=cause(1)).build()), 50)[0]
            out["upsert 1 item (no index)"] = ms(lambda: db.execute_query(RawQueryBuilder.upsert(
                "notes", [{"id": -1, "title": "x"}], ["title"], cause=cause(1)).build()), 3)[0]
            # 最初の数回は、塊の目印を作りながら探す
            first = [ms(lambda: db.execute_query(RawQueryBuilder.search_text("notes", "サーバー", limit=10).build()), 1)[0] for _ in range(9)]
            out["searchText, 1 word, the first 9"] = first
            out["searchText, 1 word"] = ms(lambda: db.execute_query(RawQueryBuilder.search_text("notes", "サーバー", limit=10).build()))[0]
            out["searchText, a sentence"] = ms(lambda: db.execute_query(RawQueryBuilder.search_text(
                "notes", "試験の失敗と timeout の原因", ["title", "body"], limit=10).build()))[0]
            last = db.commit_id
            H = lambda **k: db.search_history(HistoryQuery(**k))
            out["history: latest 10"] = ms(lambda: H(limit=10))[0]
            out["history: latest 10 of one actor"] = ms(lambda: H(who="agent-3", limit=10))[0]
            out["history: words, latest 10"] = ms(lambda: H(text="索引", limit=10))[0]
            out["history: words that are nowhere"], x = ms(lambda: H(text="見つからない言葉"))
            assert not x.commits
            out["history: an actor who is nowhere"] = ms(lambda: H(who="nobody"))[0]
            out["history: one item, all"], x = ms(lambda: H(target="notes", item_node=FieldEquals("id", 7)))
            out["history: one item, commits found"] = len(x.commits)
            out["history: latest 10 with changes"] = ms(lambda: H(limit=10, with_changes=True))[0]
            out["undo the latest commit"], x = ms(lambda: (patch(1), db.undo(UndoQuery(db.commit_id)))[1])
            assert x.is_success, x.error_message
            out["undo a commit in the middle"], x = ms(lambda: db.undo(UndoQuery(last // 2, skip_conflicts=True)))
            db.compact()
            out["undo the last commit after compaction"], x = ms(lambda: db.undo(UndoQuery(db.commit_id)))
            assert x.is_success, x.error_message
            out["max memory, MB"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
            out["all files, MB"] = round(db.stats()["total_bytes"] / 1e6, 1)
    print(items, "items,", commits, "commits", json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main(int(sys.argv[1]), int(sys.argv[2]))
