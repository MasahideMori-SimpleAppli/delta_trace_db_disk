# coding: utf-8
"""
大きな要素の一部だけを変えた、形式の版 4 の共通テストデータを作る。形式を変えたとき以外は、作り直さないこと。

    python format_data/make_edit.py
"""
import json
import os
import shutil

from delta_trace_db import *

from delta_trace_db_disk import *

HERE = os.path.dirname(os.path.abspath(__file__))
B = RawQueryBuilder
F = EnumFieldUpdateType


def main():
    path = os.path.join(HERE, "db_edit")
    shutil.rmtree(path, ignore_errors=True)
    with DeltaTraceDiskDatabase(path, compaction="manual") as db:
        def run(b):
            assert db.execute_query_object(b.build() if hasattr(b, "build") else b).is_success

        def patch(name, *updates):
            run(RawQueryBuilder.patch(name, FieldEquals("id", 1), list(updates)).build())

        rows = [{"n": i, "t": f"記録 {i}"} for i in range(300)]
        run(B.add(target="c", raw_add_data=[{"id": i, "v": i, "rows": rows if i == 1 else [], "m": None} for i in range(3)]))
        db.create_index("c", "v")
        patch("c", FieldUpdate(F.append_, "rows", values=[{"n": 300}, "森"]))  # ログの中の要素
        db.compact()
        patch("c", FieldUpdate(F.append_, "rows", values=[[1]]), FieldUpdate(F.set_, "v", 7), FieldUpdate(F.set_, "m.a.b", 1.5))
        db.compact()
        patch("c", FieldUpdate(F.increment_, "m.a.b", 1), FieldUpdate(F.remove_, "id2"))  # 塊の中の要素
        run(B.copy_collection(target="c", copy_to="d"))
        patch("d", FieldUpdate(F.append_, "m.l", values=[float("inf")]), FieldUpdate(F.remove_, "v"))  # 元のコレクションには影響しない
        patch("c", FieldUpdate(F.append_, "rows", values=[None]))
        run(RawQueryBuilder.patch("c", FieldEquals("id", 1), [FieldUpdate(F.remove_, "none")]).build())  # 何も変わらない
        expected = {"commit": db.commit_id, "indexes": db.list_indexes(), "collections": db.to_dict()["collections"]}
        assert db.verify() == []
    for n in os.listdir(path):
        if n == "LOCK" or n.endswith((".dtx", ".dtt")):  # 無くてもよいもの
            os.remove(os.path.join(path, n))
    with open(os.path.join(HERE, "expected_edit.json"), "w", encoding="utf-8") as f:
        json.dump(expected, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        f.write("\n")


if __name__ == "__main__":
    main()
