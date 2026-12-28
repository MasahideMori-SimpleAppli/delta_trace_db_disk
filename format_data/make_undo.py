# coding: utf-8
"""
取り消しで元の位置に戻した要素を含む、形式の版 3 の共通テストデータを作る。形式を変えたとき以外は、作り直さないこと。

    python format_data/make_undo.py
"""
import json
import os
import shutil

from delta_trace_db import *

from delta_trace_db_disk import *

HERE = os.path.dirname(os.path.abspath(__file__))
B = RawQueryBuilder


def main():
    path = os.path.join(HERE, "db_undo")
    shutil.rmtree(path, ignore_errors=True)
    with DeltaTraceDiskDatabase(path, compaction="manual") as db:
        def run(b):
            assert db.execute_query_object(b.build() if hasattr(b, "build") else b).is_success
            return db.commit_id

        def undo(n):
            assert db.undo(UndoQuery(n)).is_success

        db.create_index("c", "v")
        run(B.add(target="c", raw_add_data=[{"id": -1, "v": i % 7, "w": "森"} for i in range(100)], serial_key="id"))
        db.compact()
        a = run(B.delete(target="c", query_node=FieldLessThan("id", 40)))
        db.compact()  # 塊から消えた後に
        undo(a)       # 元の位置に戻す
        db.compact()
        a = run(B.delete(target="c", query_node=FieldGreaterThan("id", 97)))
        b = run(B.remove_collection(target="c"))
        undo(b)       # コレクションを、番号の続きも含めて作り直す
        run(B.add(target="c", raw_add_data=[{"id": -1, "v": 9}], serial_key="id"))
        db.compact()
        undo(a)       # ログだけにある
        run(RawQueryBuilder.patch("c", FieldEquals("id", 98), [FieldUpdate(EnumFieldUpdateType.append_, "l", values=[1])]).build())
        expected = {"commit": db.commit_id, "indexes": db.list_indexes(), "collections": db.to_dict()["collections"]}
        assert [d["id"] for d in expected["collections"]["c"]["data"]] == list(range(101)) and db.verify() == []
    os.remove(os.path.join(path, "LOCK"))
    with open(os.path.join(HERE, "expected_undo.json"), "w", encoding="utf-8") as f:
        json.dump(expected, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        f.write("\n")


if __name__ == "__main__":
    main()
