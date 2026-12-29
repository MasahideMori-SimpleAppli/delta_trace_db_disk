# coding: utf-8
"""形式の仕様書と実装が一致していることを、仕様書だけから書いた読み取り側と、共通テストデータで確かめる。"""
import json
import os
import shutil
import subprocess
import sys

import pytest

from delta_trace_db import DeltaTraceDatabase, FieldEquals, Query, RawQueryBuilder

import encoding
from delta_trace_db_disk import DeltaTraceDiskDatabase

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "format_data")


def text(v):
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


@pytest.fixture(params=["", "_non_finite", "_undo", "_edit"])  # 形式の版は 1、2、3、4
def name(request):
    return request.param


@pytest.fixture
def expected(name):
    with open(os.path.join(DATA, f"expected{name}.json"), encoding="utf-8") as f:
        return f.read().strip()


@pytest.mark.skipif(encoding.ON, reason=encoding.PLAIN_ONLY)
def test_the_package_reads_the_shared_data(tmp_path, name, expected):
    shutil.copytree(os.path.join(DATA, "db" + name), tmp_path / "db")
    with DeltaTraceDiskDatabase(tmp_path / "db") as db:
        assert text({"commit": db.commit_id, "indexes": db.list_indexes(),
                     "collections": db.to_dict()["collections"]}) == expected
        assert db.verify() == [] and (db.stats()["dropped_bytes"] > 0) is (name == "")
        db.compact(full=True)
        assert read_py(tmp_path / "db") == expected


def read_py(path):
    p = subprocess.run([sys.executable, os.path.join(DATA, "read.py"), str(path)], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def test_the_reader_written_from_the_specification(name, expected):
    assert read_py(os.path.join(DATA, "db" + name)) == expected


def test_the_shared_data_is_the_same_as_the_memory_version():
    """NaN と無限大の書き方は、インメモリ版の to_dict と同じ。"""
    with open(os.path.join(DATA, "expected_non_finite.json"), encoding="utf-8") as f:
        cols = json.load(f)["collections"]
    m = DeltaTraceDatabase.from_dict({"className": "DeltaTraceDatabase", "version": "16", "collections": cols})
    assert text(m.to_dict()["collections"]) == text(cols)
    assert m.collection("c").raw[1]["v"] == float("inf")


@pytest.mark.skipif(encoding.ON, reason=encoding.PLAIN_ONLY)
def test_a_database_made_by_0_1_0(tmp_path):
    """比較の規則が変わる前の版で作ったデータベースも、中身と過去の状態が変わらずに読める。"""
    shutil.copytree(os.path.join(DATA, "db_0_1_0"), tmp_path / "db")
    with open(os.path.join(DATA, "expected_0_1_0.json"), encoding="utf-8") as f:
        states = [text(s) for s in json.load(f)]
    with DeltaTraceDiskDatabase(tmp_path / "db") as db:
        assert text(db.to_dict()["collections"]) == states[-1] and db.verify() == []
        for i, state in enumerate(states):
            db.restore_to(tmp_path / f"r{i}", commit_id=i)
            with DeltaTraceDiskDatabase(tmp_path / f"r{i}") as r:
                assert text(r.to_dict()["collections"]) == state
        with DeltaTraceDiskDatabase(tmp_path / "r2") as r:  # 0.1.0 が作った索引でも、新しい規則で検索する
            q = lambda v: [d["id"] for d in r.execute_query(
                RawQueryBuilder.search(target="c", query_node=FieldEquals("v", v)).build()).result]
            assert q(1) == [1, 2] and q(True) == [0] and q([True]) == [9]
        history = list(db.history())
        assert [h.query_version for h in history] == ["10", None, "10", "10", "10"]
        # 記録されたクエリを今の版で実行し直すと、当時と違う結果になる。query_version で見分けられる
        m = DeltaTraceDatabase()
        for h in history[:3]:
            if h.query is not None:
                m.execute_query_object(h.query)
        assert text(m.to_dict()["collections"]) != states[3]
        db.execute_query(RawQueryBuilder.add(target="c", raw_add_data=[{"id": -1}], serial_key="id").build())
        assert list(db.history())[-1].query_version == Query.version != "10"


def test_the_reader_written_in_dart(name):
    dart = os.environ.get("DART") or shutil.which("dart")
    if not dart:
        pytest.skip("Dart is not installed.")
    p = subprocess.run([dart, os.path.join(DATA, "read.dart"), os.path.join(DATA, "db" + name),
                        os.path.join(DATA, f"expected{name}.json")], capture_output=True, text=True)
    assert p.returncode == 0 and "OK" in p.stdout, p.stdout + p.stderr
