# coding: utf-8
"""
共通テストデータを作る。形式を変えたとき以外は、作り直さないこと。

    python format_data/make.py
"""
import json
import os
import shutil

from delta_trace_db import *

from delta_trace_db_disk import DeltaTraceDiskDatabase, _engine, _state

HERE = os.path.dirname(os.path.abspath(__file__))
B = RawQueryBuilder


def main():
    path = os.path.join(HERE, "db")
    shutil.rmtree(path, ignore_errors=True)
    _state.INDEX_IN_MEMORY = 100
    db = DeltaTraceDiskDatabase(path, compaction="manual")

    def run(*qs):
        q = qs[0].build() if len(qs) == 1 else TransactionQuery([x.build() for x in qs])
        assert db.execute_query_object(q).is_success

    db.create_index("users", "age")
    # 並び方が3種類、null と項目なしの区別、連続しない seq
    run(B.add(target="users", serial_key="id", raw_add_data=[
        {"id": 0, "name": f"利用者{i}", "age": i % 50, **({"memo": None if i % 6 else "改行\n\"引用\"😀"} if i % 3 else {}),
         "o": {"x": i / 8, "l": [i, True, None]}} for i in range(1500)]))
    run(B.delete(target="users", query_node=FieldEquals("age", 13)))
    # 値の種類
    run(B.add(target="値", raw_add_data=[
        {"v": v} for v in (0, 1, 1.0, -0.0, 1e300, 1.5e-7, (1 << 63) - 1, -(1 << 63), True, False, None, "", "\u0001",
                           "a/b\\", [], {}, [[{}]], {"a": {"b": [1.0]}})] * 2 + [{}, {"": 0}, {"a.b": 1, "v": 2}]))
    run(B.add(target="empty", raw_add_data=[], must_affect_at_least_one=False))
    run(B.add(target="gone", raw_add_data=[{"a": 1}]))
    db.compact()
    # パッチ（置き換えと削除）
    run(B.update(target="users", query_node=FieldIn("id", [3, 700, 1499]), override_data={"age": 99, "added": "x"}))
    run(B.delete(target="users", query_node=FieldIn("id", [0, 701])))
    db.create_savepoint()
    run(B.update(target="users", query_node=FieldIn("id", [3, 5]), override_data={"age": 98}))
    db.compact()
    # ここから後はログだけにある
    run(B.copy_collection(target="users", copy_to="copied"))
    run(B.remove_collection(target="gone"))
    run(B.add(target="users", raw_add_data=[{"id": 0, "name": "追加"}], serial_key="id"),
        B.update(target="users", query_node=FieldEquals("name", "追加"), override_data={"age": -1}),
        B.delete_one(target="copied", query_node=FieldGreaterThan("age", 10)))
    run(B.clear_add(target="empty", raw_add_data=[{"n": 5}, {"n": 5}], serial_key="n"))
    db.create_index("値", "v")
    db.create_index("none", "x")
    db.drop_index("none", "x")
    _engine.PART_BYTES = 1000  # 途中のフレーム（DTPT）を使わせる
    run(B.mask(target="copied", mask_fields=["name", "o.x"], mask_value="*"))
    expected = {"commit": db.commit_id, "indexes": db.list_indexes(), "collections": db.to_dict()["collections"]}
    assert db.verify() == []
    db.close()
    os.remove(os.path.join(path, "LOCK"))
    log = sorted(n for n in os.listdir(path) if n.startswith("log-"))[-1]
    with open(os.path.join(path, log), "ab") as f:  # 書きかけの末尾
        f.write(b"DTCM\x01\x02\x03\x04\xff\x00\x00\x00\x00\x00\x00\x00half of a frame")
    with open(os.path.join(HERE, "expected.json"), "w", encoding="utf-8") as f:
        json.dump(expected, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")


if __name__ == "__main__":
    main()
