# coding: utf-8
"""
delta_trace_db_disk 0.1.0 と delta-trace-db 0.8.1 で作った、小さなデータベースと、確定ごとの中身。
条件の判定が 0.9.0 で変わったクエリを含む。その2つの版が入った環境で一度だけ実行したもので、作り直さないこと。
"""
import json
import os
import shutil

from delta_trace_db import *

from delta_trace_db_disk import DeltaTraceDiskDatabase

HERE = os.path.dirname(os.path.abspath(__file__))
B = RawQueryBuilder


def main():
    assert Query.version == "10"
    path = os.path.join(HERE, "db_0_1_0")
    shutil.rmtree(path, ignore_errors=True)
    states = [{}]
    with DeltaTraceDiskDatabase(path, compaction="manual") as db:
        def done():
            assert db.commit_id == len(states)
            states.append(db.to_dict()["collections"])

        def run(q):
            assert db.execute_query_object(q).is_success
            done()

        run(B.add(target="c", raw_add_data=[{"id": -1, "v": v} for v in (True, 1, 1.0, False, 0, "True", "true", None, [1], [True])],
                  serial_key="id").build())
        db.create_index("c", "v")
        done()
        run(B.update(target="c", query_node=FieldEquals("v", 1), override_data={"one": "x"}).build())
        db.compact()
        run(TransactionQuery([
            B.update(target="c", query_node=FieldEquals("v", "True", v_type=EnumValueType.string_),
                     override_data={"text": "x"}).build(),
            B.delete_one(target="c", query_node=FieldGreaterThan("v", False)).build()]))
        run(B.delete(target="c", query_node=FieldIn("v", [False, [1]])).build())
    os.remove(os.path.join(path, "LOCK"))
    with open(os.path.join(HERE, "expected_0_1_0.json"), "w", encoding="utf-8") as f:
        json.dump(states, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")


if __name__ == "__main__":
    main()
