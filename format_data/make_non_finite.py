# coding: utf-8
"""
NaN と無限大を含む、形式の版 2 の共通テストデータを作る。形式を変えたとき以外は、作り直さないこと。

    python format_data/make_non_finite.py
"""
import json
import os
import shutil

from delta_trace_db import *

from delta_trace_db_disk import DeltaTraceDiskDatabase

HERE = os.path.dirname(os.path.abspath(__file__))
B = RawQueryBuilder
NAN, INF = float("nan"), float("inf")
VALUES = [NAN, INF, -INF, 1.5, 0, None, "NaN", [NAN, {"a": -INF}], {"a": INF}, {"$float": "x"}, {"$float": 1},
          {"$float": "NaN", "b": 1}]


def main():
    path = os.path.join(HERE, "db_non_finite")
    shutil.rmtree(path, ignore_errors=True)
    with DeltaTraceDiskDatabase(path, compaction="manual") as db:
        def run(b):
            assert db.execute_query(b.build()).is_success

        db.create_index("c", "v")
        run(B.add(target="c", raw_add_data=[{"id": -1, "v": 1}], serial_key="id"))  # ここまでは版 1
        run(B.add(target="c", raw_add_data=[{"id": -1, "v": v, "w": w} for v in VALUES[1:] + VALUES[:1] for w in (1, 2.5, INF)],
                  serial_key="id"))  # 列に分けて保存する件数
        run(B.add(target="few", raw_add_data=[{"v": v} for v in VALUES] + [{"$float": "NaN"}]))  # 行のまま保存する件数
        db.compact()
        run(B.update(target="c", query_node=FieldEquals("id", 5), override_data={"v": -INF}))  # パッチ
        db.compact()
        run(B.update(target="c", query_node=FieldEquals("v", INF), override_data={"u": [NAN]}))  # ログだけにある
        expected = {"commit": db.commit_id, "indexes": db.list_indexes(), "collections": db.to_dict()["collections"]}
        assert db.verify() == []
    os.remove(os.path.join(path, "LOCK"))
    with open(os.path.join(HERE, "expected_non_finite.json"), "w", encoding="utf-8") as f:
        json.dump(expected, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        f.write("\n")


if __name__ == "__main__":
    main()
