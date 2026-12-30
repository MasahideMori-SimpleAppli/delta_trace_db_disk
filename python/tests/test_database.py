# coding: utf-8
import errno
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from delta_trace_db import *

import encoding
from delta_trace_db_disk import *
from delta_trace_db_disk import _coded, _engine, _files, _format, _query, _state

B = RawQueryBuilder


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "db")


def add(db, items, target="c", **k):
    r = db.execute_query(B.add(target=target, raw_add_data=items, **k).build())
    assert r.is_success, r.error_message
    return r


def items(db, target="c"):
    return db.collection_to_dict(target)["data"]


def file_of(path, start, last=True):
    """start で始まるファイル。速くするためだけのファイル（.dtx と .dtt）は、壊れても中身に関係しないので除く。"""
    return os.path.join(path, sorted(n for n in os.listdir(path) if n.startswith(start)
                                     and not n.endswith((".dtx", ".dtt")))[-1 if last else 0])


# ---------------------------------------------------------------- 開く、閉じる
def test_reopen(path):
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [{"a": 1}, {"a": 2}])
        assert db.commit_id == 1
    with DeltaTraceDiskDatabase(path, create=False) as db:
        assert items(db) == [{"a": 1}, {"a": 2}] and db.commit_id == 1
        assert db.collection_names == ["c"]


def test_open_errors(path, tmp_path):
    with pytest.raises(FileNotFoundError):
        DeltaTraceDiskDatabase(path, create=False)
    os.makedirs(path)
    with open(os.path.join(path, "memo.txt"), "w") as f:
        f.write("my file")
    with pytest.raises(DiskDatabaseError):
        DeltaTraceDiskDatabase(path)
    assert "memo.txt" in os.listdir(path)
    for bad in ({"compaction": "x"}, {"compact_bytes": 0}, {"cache_blocks": 0}):
        with pytest.raises(ValueError):
            DeltaTraceDiskDatabase(tmp_path / "other", **bad)


def test_only_one_object_can_open(path):
    db = DeltaTraceDiskDatabase(path)
    with pytest.raises(DatabaseLockedError):
        DeltaTraceDiskDatabase(path)
    code = "import sys; from delta_trace_db_disk import *\n" \
           "try: DeltaTraceDiskDatabase(sys.argv[1])\nexcept DatabaseLockedError: print('locked')"
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))
    assert subprocess.run([sys.executable, "-c", code, path], capture_output=True, text=True, env=env).stdout == "locked\n"
    db.close()
    db.close()
    with pytest.raises(DiskDatabaseError):
        add(db, [{}])
    with pytest.raises(DiskDatabaseError):
        db.to_dict()
    DeltaTraceDiskDatabase(path).close()


# ---------------------------------------------------------------- クエリ
def test_failed_query_changes_nothing(path):
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [{"a": 1}, {"a": "x"}])
        before, n = db.to_dict(), db.commit_id
        # 並べ替えられない値の戻り値
        q = B.update(target="c", query_node=FieldNotEquals("a", 5), override_data={"b": 1}, return_data=True,
                     sort_obj=SingleSort("a")).build()
        assert not db.execute_query(q).is_success
        # 空の追加
        assert not db.execute_query(B.add(target="new", raw_add_data=[]).build()).is_success
        t = TransactionQuery([B.clear(target="c").build(), B.add(target="d", raw_add_data=[{}]).build(), q])
        r = db.execute_transaction_query(t)
        assert not r.is_success and r.results == []
        assert db.to_dict() == before and db.commit_id == n


@pytest.mark.parametrize("value", [1 << 63, -(1 << 63) - 1, {1: 2}, (1, 2), b"x", "\ud800"])
def test_values_that_cannot_be_saved(path, value):
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [{"a": 1}])
        for q in (B.add(target="c", raw_add_data=[{"a": value}]).build(),
                  B.update(target="c", query_node=FieldEquals("a", 1), override_data={"a": [value]}).build(),
                  TransactionQuery([B.add(target="c", raw_add_data=[{"a": value}]).build()])):
            assert not db.execute_query_object(q).is_success
        assert items(db) == [{"a": 1}] and db.commit_id == 1
        add(db, [{"a": (1 << 63) - 1}, {"a": -(1 << 63)}, {"a": "9" * 30}])
    with DeltaTraceDiskDatabase(path) as db:
        assert items(db)[1:] == [{"a": (1 << 63) - 1}, {"a": -(1 << 63)}, {"a": "9" * 30}]


def manifest(path):
    with open(os.path.join(path, "MANIFEST"), "rb") as f:
        return json.loads(f.read()[18:])


NAN, INF = float("nan"), float("inf")


@pytest.mark.skipif(encoding.ON, reason=encoding.PLAIN_ONLY)
@pytest.mark.parametrize("n", [1, 100])
def test_non_finite_numbers(path, tmp_path, n):
    values = [NAN, INF, -INF, [NAN, 1.5], {"k": [INF]}, 1.5, 1.7976931348623157e308, None, "NaN", {"$float": "x"}, {"$float": 1}]
    data = [{"i": i, "v": v, "w": w} for i in range(n) for v, w in zip(values, [1, 2.5, INF] * 9)] + [{"$float": "NaN"}]
    m = DeltaTraceDatabase()
    nodes = [c("v", v) for c in (FieldEquals, FieldNotEquals, FieldGreaterThan, FieldGreaterThanOrEqual, FieldLessThan,
                                 FieldLessThanOrEqual) for v in (NAN, INF, -INF, 1.7976931348623157e308)]
    nodes += [FieldIn("v", [INF, None]), FieldIn("v", [NAN]), FieldEquals("v", {"k": [INF]}), FieldEquals("w", INF)]
    qs = [B.search(target="c", query_node=x).build() for x in nodes]
    qs += [B.get_all(target="c", sort_obj=SingleSort("w"), start_after=data[0], limit=5).build(),
           B.get_all(target="c", end_before=data[3], limit=2).build()]

    def check(db):
        # 結果も中身も、JSON で使える形でメモリ版と一致する
        text = lambda x: json.dumps(x, allow_nan=False)
        for q in qs:
            assert text(db.execute_query(q).to_dict()) == text(m.execute_query(q).to_dict()), q.to_dict()
        assert text(db.to_dict()) == text(m.to_dict()) == text(db.to_memory().to_dict())
        assert db.verify() == []

    with DeltaTraceDiskDatabase(path) as db:
        db.create_index("c", "v")
        assert manifest(path)["format"] == 1
        for x in (m, db):
            add(x, data)
        check(db)
        db.compact()
        check(db)
        for x in (m, db):
            x.execute_query(B.update(target="c", query_node=FieldEquals("v", INF), override_data={"v": -INF, "u": [NAN]}).build())
        check(db)
        db.compact()
        check(db)
        db.compact(full=True)
        check(db)
        assert manifest(path)["format"] == 2
        db.export_file(tmp_path / "e.json")
        with open(tmp_path / "e.json", encoding="utf-8") as f:
            assert json.dumps(DeltaTraceDatabase.from_dict(json.loads(f.read(), parse_constant=int)).to_dict()) == json.dumps(m.to_dict())
        # 履歴のクエリも、JSON にしてから再実行できる
        again = DeltaTraceDatabase()
        for h in db.history():
            if h.query is not None:
                again.execute_query_object(json.loads(json.dumps(h.query.to_dict(), allow_nan=False)))
        assert json.dumps(again.to_dict()) == json.dumps(m.to_dict())
        db.restore_to(tmp_path / "r", commit_id=2)
        db.restore_to(tmp_path / "r0", commit_id=1)
    with DeltaTraceDiskDatabase(path) as db:
        check(db)
    with DeltaTraceDiskDatabase(tmp_path / "r") as db:
        assert repr(items(db)[:3]) == repr(items(DeltaTraceDatabaseOf(data))[:3])


def DeltaTraceDatabaseOf(data):
    m = DeltaTraceDatabase()
    add(m, data)
    return m


def test_a_map_in_the_form_of_nan_is_read_as_a_number(path):
    """メモリ版では保存したときに数値になる。ディスク版では、書いた時点で保存される。"""
    with DeltaTraceDiskDatabase(path) as db:
        db.create_index("c", "a")
        add(db, [{"a": {"$float": "Infinity"}}, {"a": {"$float": "NaN"}}, {"a": 1}])
        for _ in range(2):
            r = db.execute_query(B.search(target="c", query_node=FieldGreaterThan("a", 5)).build())
            assert r.result == [{"a": INF}]
            db.compact()


@pytest.mark.skipif(encoding.ON, reason=encoding.PLAIN_ONLY)
def test_the_format_changes_only_when_needed(path):
    """NaN か無限大を保存するまでは、0.2.0 までの版でも開ける形式のまま。"""
    ops = lambda db: [op for meta, parts in db._e.commits() for op, *_ in parts if op[0] == "format"]
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [{"a": 1.5, "b": {"$float": 1}, "c": "$float"}])
        t = TransactionQuery([B.add(target="c", raw_add_data=[{"a": NAN}]).build(), B.rename_field(
            target="c", rename_before="x", rename_after="y").build()])
        assert not db.execute_query_object(t).is_success  # 取り消した変更では変わらない
        db.compact()
        assert ops(db) == [] and manifest(path)["format"] == 1
        add(db, [{"a": NAN}])
        add(db, [{"a": INF}])
        assert ops(db) == [["format", 2]]
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [{"a": INF}])
        assert len(ops(db)) == 1
        db.compact()
        assert manifest(path)["format"] == 2


def test_paging(path):
    """位置は、要素が見つからなければソートの値で決める。"""
    sort, after = SingleSort("i"), {"i": 2, "v": 0}
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [{"i": i, "v": 9 if i == 2 else 0} for i in (4, 3, 2, 1, 0)])

        def page(**k):
            r = db.execute_query(B.get_all(target="c", limit=2, **k).build())
            return [d["i"] for d in r.result] if r.is_success else r.error_message

        assert page(sort_obj=sort, start_after=after) == [3, 4] and page(sort_obj=sort, end_before=after) == [0, 1]
        assert page(start_after=after) == "The item of startAfter was not found"
        assert page(end_before=after) == "The item of endBefore was not found"
        assert page(start_after={"i": 3, "v": 0}) == [2, 1]
        assert not db.execute_query(B.get_all(target="c", limit=-1).build()).is_success


@pytest.mark.parametrize("index", [False, True])
def test_skip_duplicate_keys(path, monkeypatch, index):
    m = DeltaTraceDatabase()
    calls = []
    with DeltaTraceDiskDatabase(path) as db:
        old = [{"n": i, "k": {"a": f"u{i % 1500}", "b": i % 3}} for i in range(3000)]
        for x in (m, db):
            add(x, old)
        db.compact()
        if index:
            db.create_index("c", "k.a")
        db.add_listener("c", lambda: calls.append(1))

        def both(new, **k):
            q = B.add(target="c", raw_add_data=new, return_data=True, **k).build().to_dict()
            a, b = (x.execute_query_object(json.loads(json.dumps(q))) for x in (m, db))
            assert a.to_dict() == b.to_dict()
            return b

        with monkeypatch.context() as p:
            if index:
                p.setattr(_query, "scan", None)  # 全体を走査したら失敗する
            new = [{"n": -1, "k": {"a": "u7", "b": 1}}, {"n": -2, "k": {"a": "u7", "b": 3}}, {"n": -3, "k": {"a": "x", "b": 0}},
                   {"n": -4, "k": {"a": "x", "b": 0}}, {"n": -5, "k": {"a": None, "b": 0}}, {"n": -6}, {"n": -7}]
            assert [d["n"] for d in both(new, skip_duplicate_keys=["k.b", "k.a"]).result] == [-2, -3, -5, -6, -7]
            assert [d["n"] for d in both(new[:4], skip_duplicate_keys=["k.a"], must_affect_at_least_one=False).result] == []
            n = db.commit_id
            assert not both(new[:4], skip_duplicate_keys=["k.a"]).is_success
            for bad in ([], ["n"]):
                assert "skipDuplicateKeys" in both(new, skip_duplicate_keys=bad, serial_key="n").error_message
            assert db.commit_id == n == (3 if index else 2) and len(calls) == 1
        # 同じトランザクションの中の変更とも比べる
        t = TransactionQuery([B.add(target="c", raw_add_data=[{"k": {"a": "y"}}], skip_duplicate_keys=["k.a"]).build(),
                              B.add(target="c", raw_add_data=[{"k": {"a": "y"}}, {"k": {"a": "z"}}], skip_duplicate_keys=["k.a"]).build(),
                              B.add_csv(target="csv", csv_text="a,b\nx,1\nx,2\ny,3", skip_duplicate_keys=["a"]).build()])
        for x in (m, db):
            assert [r.update_count for r in x.execute_transaction_query(t).results] == [1, 1, 2]
        assert db.to_dict() == m.to_dict()
        # 履歴には、実際に追加した要素だけが残り、再実行すると同じ中身になる
        h = [x.query for x in db.history() if x.query is not None]
        assert [d["n"] for d in h[1].add_data] == [-2, -3, -5, -6, -7] and h[1].skip_duplicate_keys == ["k.b", "k.a"]
        again = DeltaTraceDatabase()
        for q in h:
            assert again.execute_query_object(q.to_dict()).is_success
        assert again.to_dict() == m.to_dict()
    with DeltaTraceDiskDatabase(path) as db:
        assert db.to_dict() == m.to_dict() and db.verify() == []


def test_skip_duplicate_keys_requires_the_read_permission(path):
    with DeltaTraceDiskDatabase(path) as db:
        q = B.add(target="c", raw_add_data=[{"a": 1}], skip_duplicate_keys=["a"]).build()
        for allows, ok in (([EnumQueryType.add], False), ([EnumQueryType.add, EnumQueryType.searchOne], True)):
            assert db.execute_query(q, collection_permissions={"c": Permission(allows)}).is_success is ok


def test_bool_and_number_are_different_with_an_index(path):
    with DeltaTraceDiskDatabase(path) as db:
        db.create_index("c", "a")
        add(db, [{"i": i, "a": v} for i, v in enumerate([True, 1, 1.0, False, 0, "true", None, [1], [True]])])
        for _ in range(2):
            for node, want in ((FieldEquals("a", True), [0]), (FieldEquals("a", 1), [1, 2]), (FieldIn("a", [False, [1]]), [3, 7]),
                               (FieldGreaterThanOrEqual("a", 0), [1, 2, 4]), (FieldLessThan("a", True), []),
                               (FieldEquals("a", "true", v_type=EnumValueType.string_), [0, 5])):
                r = db.execute_query(B.search(target="c", query_node=node).build())
                assert [d["i"] for d in r.result] == want
            db.compact()


def test_permissions(path):
    p = {"c": Permission([EnumQueryType.add])}
    with DeltaTraceDiskDatabase(path) as db:
        q = B.add(target="c", raw_add_data=[{"a": 1}]).build()
        assert db.execute_query_object(q.to_dict(), collection_permissions=p).is_success
        for q in (B.get_all(target="c").build(), B.clear(target="c").build(), B.add(target="d", raw_add_data=[{}]).build()):
            assert db.execute_query(q, collection_permissions=p).error_message == "Operation not permitted."
            assert not db.execute_transaction_query(TransactionQuery([q]), collection_permissions=p).is_success
        assert db.commit_id == 1
        with pytest.raises(ValueError):
            db.execute_query_object({"className": "X"})
        with pytest.raises(ValueError):
            db.execute_query_object(1)


def test_results_are_independent_of_the_database(path):
    with DeltaTraceDiskDatabase(path) as db:
        src = [{"a": {"b": [1]}}, {"a": {"b": [2]}}]
        r = add(db, src, return_data=True)
        src[0]["a"]["b"].append(9)
        r.result[1]["a"]["b"].append(9)
        r = db.execute_query(B.update(target="c", query_node=FieldNotEquals("a", 0), override_data={"n": [0]},
                                      return_data=True).build())
        r.result[0]["n"].append(9)
        assert r.result[1]["n"] == [0]
        assert items(db) == [{"a": {"b": [1]}, "n": [0]}, {"a": {"b": [2]}, "n": [0]}]


def test_read_during_a_transaction_sees_its_own_changes(path):
    with DeltaTraceDiskDatabase(path) as db:
        db.create_index("c", "a")
        add(db, [{"a": i} for i in range(10)])
        r = db.execute_transaction_query(TransactionQuery([
            B.update(target="c", query_node=FieldLessThan("a", 3), override_data={"a": 100}).build(),
            B.search(target="c", query_node=FieldEquals("a", 100)).build(),
            B.delete(target="c", query_node=FieldEquals("a", 100)).build(),
            B.count(target="c").build()]))
        assert r.is_success and len(r.results[1].result) == 3 and r.results[3].db_length == 7


def test_listeners(path):
    calls = []
    with DeltaTraceDiskDatabase(path) as db:
        f = lambda: calls.append(db.commit_id)
        db.add_listener("c", f)
        db.add_listener("c", lambda: calls.append("named"), name="n")
        db.add_listener("c", lambda: 1 / 0, name="broken")
        assert db.collection_names == []
        add(db, [{"a": 1}])
        assert calls == [1, "named"]  # 保存が終わった後に呼ばれる
        db.execute_query(B.update(target="c", query_node=FieldEquals("a", 5), override_data={"a": 1}).build())
        db.execute_query(B.get_all(target="c").build())
        db.execute_transaction_query(TransactionQuery([B.clear(target="c").build(), B.clear(target="x").build()]))
        assert len(calls) == 2
        db.execute_transaction_query(TransactionQuery([B.add(target="c", raw_add_data=[{}]).build()] * 3))
        assert calls[2:] == [2, "named"]
        db.remove_listener("c", f)
        db.remove_listener("c", f, name="n")
        add(db, [{"a": 1}])
        assert len(calls) == 4


def test_listeners_can_be_changed_in_a_listener(path):
    calls = []
    third = lambda: calls.append("third")
    with DeltaTraceDiskDatabase(path) as db:
        def first():
            calls.append("first")
            db.remove_listener("c", None, name="second")
            db.add_listener("c", third, name="third")

        db.add_listener("c", lambda: calls.append("second"), name="second")
        db.add_listener("c", first)
        add(db, [{}])
        assert calls == ["first"]
        add(db, [{}])
        assert calls == ["first", "first", "third"]


def test_no_notification_if_the_collection_is_empty(path):
    calls = []
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [], must_affect_at_least_one=False)
        db.add_listener("c", lambda: calls.append(1))
        for q in (B.rename_field(target="c", rename_before="a", rename_after="b", must_affect_at_least_one=False),
                  B.conform_to_template(target="c", template={"a": 1}, must_affect_at_least_one=False)):
            assert db.execute_query(q.build()).is_success
        assert calls == []


def test_listener_can_execute_a_query(path):
    with DeltaTraceDiskDatabase(path) as db:
        db.add_listener("c", lambda: add(db, [{"n": db.commit_id}], "log"))
        add(db, [{}])
        assert items(db, "log") == [{"n": 1}]


# ---------------------------------------------------------------- 索引
def test_index_is_used_and_gives_the_same_result(path, monkeypatch):
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [{"a": i % 1000, "s": f"{i:05}", "o": {"x": -i}} for i in range(5000)])
        nodes = [FieldEquals("a", 7), FieldIn("a", [7, 9, None]), FieldEquals("s", "00012"), FieldLessThan("a", 3),
                 AndNode([FieldGreaterThan("a", 10), FieldLessThanOrEqual("a", 12)]), FieldGreaterThanOrEqual("o.x", -5),
                 OrNode([FieldEquals("a", 1), FieldEquals("s", "00002")]), FieldEquals("a", True),
                 AndNode([FieldContains("s", "9"), FieldEquals("a", 9)]), FieldGreaterThan("s", "04990")]
        qs = [B.search(target="c", query_node=n).build() for n in nodes]
        want = [db.execute_query(q).to_dict() for q in qs]
        for f in ("a", "s", "o.x"):
            db.create_index("c", f)
        assert db.list_indexes() == {"c": ["a", "s", "o.x"]}
        for _ in range(2):
            with monkeypatch.context() as m:
                m.setattr(_query, "scan", None)  # 全体を走査したら失敗する
                assert [db.execute_query(q).to_dict() for q in qs] == want
            db.compact()
        with pytest.raises(ValueError):
            db.create_index("c", "a")
        db.drop_index("c", "a")
        with pytest.raises(ValueError):
            db.drop_index("c", "a")
        assert db.execute_query(qs[0]).to_dict() == want[0]
    with DeltaTraceDiskDatabase(path) as db:
        assert db.list_indexes() == {"c": ["s", "o.x"]}


@pytest.mark.parametrize("wait", [True, False])
def test_large_index_is_built_by_compaction(path, monkeypatch, wait):
    monkeypatch.setattr(_state, "INDEX_IN_MEMORY", 100)
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [{"a": i} for i in range(3000)])
        db.create_index("c", "a", wait=wait)
        assert len(db.execute_query(B.search(target="c", query_node=FieldLessThan("a", 5)).build()).result) == 5
        until = time.time() + 20
        while db._e.state.cols["c"].pending and time.time() < until:
            time.sleep(.01)
        monkeypatch.setattr(_query, "scan", None)
        assert len(db.execute_query(B.search(target="c", query_node=FieldLessThan("a", 5)).build()).result) == 5


# ---------------------------------------------------------------- 整理
@pytest.mark.parametrize("compaction", ["process", "thread"])
def test_automatic_compaction(path, compaction):
    with DeltaTraceDiskDatabase(path, compaction=compaction, compact_bytes=20_000, sync=False) as db:
        for i in range(300):
            add(db, [{"i": i, "t": "x" * 300}])
            db.execute_query(B.update(target="c", query_node=FieldEquals("i", i // 2), override_data={"u": i}).build())
        until = time.time() + 20
        while db.stats()["compaction_running"] and time.time() < until:
            time.sleep(.01)
        s = db.stats()
        assert "worker_seconds" in s["last_compaction"] and s["data_bytes"] > 0
        assert [d["i"] for d in items(db)] == list(range(300))
        assert db.verify() == []


def test_compaction_without_a_python_executable(path, monkeypatch):
    for k in ("executable", "_base_executable"):  # Windows では、後のほうを使う
        monkeypatch.setattr(sys, k, "/bin/false")
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [{"i": i} for i in range(3000)])
        db.compact()  # プロセスを使えなければ、スレッドで行う
        assert db.stats()["log_bytes"] < 100 and len(items(db)) == 3000


def test_compaction_failure_keeps_the_data(path, monkeypatch):
    with DeltaTraceDiskDatabase(path, compact_bytes=1000, sync=False) as db:
        def stopped(**_):
            raise MemoryError

        monkeypatch.setattr(_engine, "_WORKER", "import os; os.kill(os.getpid(), 9)")
        monkeypatch.setattr(_engine, "compact", stopped)  # Windows では止められたことが分からず、スレッドでやり直す
        for i in range(50):
            add(db, [{"i": i, "t": "x" * 100}])
        with pytest.raises((DiskDatabaseError, MemoryError)):
            db.compact()
        while db._e._running:
            time.sleep(.01)
        assert "error" in db.stats()["last_compaction"]
        monkeypatch.undo()
        assert len(items(db)) == 50
        db.compact()
        assert len(items(db)) == 50 and not [n for n in os.listdir(path) if n.endswith(".tmp")]


def test_close_stops_compaction(path):
    db = DeltaTraceDiskDatabase(path, sync=False, compact_bytes=1 << 20)
    for i in range(20):
        add(db, [{"i": k, "t": "x" * 100} for k in range(3000)])
    db.close()
    with DeltaTraceDiskDatabase(path) as db:
        assert db.execute_query(B.count(target="c").build()).db_length == 60_000


def test_readers_and_writers_in_threads(path):
    """読み取りは、常にどれか1つの確定の直後の状態を見る。"""
    errors, stop = [], threading.Event()
    with DeltaTraceDiskDatabase(path, compact_bytes=300_000, sync=False) as db:
        db.create_index("a", "k")
        add(db, [{"k": i, "v": 0} for i in range(200)], "a")
        add(db, [{"v": 0}], "b")

        def reader():
            try:
                while not stop.is_set():
                    r = db.execute_transaction_query(TransactionQuery([
                        B.search(target="a", query_node=FieldGreaterThanOrEqual("k", 0)).build(),
                        B.get_all(target="b").build(),
                        B.search(target="a", query_node=FieldEquals("k", 3)).build()]))
                    v = {d["v"] for q in r.results for d in q.result}
                    assert len(v) == 1 and len(r.results[0].result) == 200, v
            except BaseException as e:
                errors.append(e)

        def writer(n):
            try:
                for i in range(60):
                    v = f"{n}-{i}"
                    assert db.execute_transaction_query(TransactionQuery([
                        B.update(target="a", query_node=FieldGreaterThanOrEqual("k", 0), override_data={"v": v}).build(),
                        B.update(target="b", query_node=FieldNotEquals("v", 0.5), override_data={"v": v}).build()
                    ])).is_success
            except BaseException as e:
                errors.append(e)

        rs = [threading.Thread(target=reader) for _ in range(2)]
        ws = [threading.Thread(target=writer, args=(n,)) for n in range(3)]
        for t in rs + ws:
            t.start()
        for t in ws:
            t.join()
        stop.set()
        for t in rs:
            t.join()
        assert not errors, errors[0]
        assert db.commit_id == 3 + 180 and db.verify() == []


def test_snapshot_survives_compaction_and_purge(path):
    """読み取りの途中でファイルが消えても、最後まで読める。"""
    from delta_trace_db_disk._state import scan
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [{"i": i} for i in range(5000)])
        db.compact()
        it = scan(db._e.snapshot(["c"])["c"])
        seqs, ds = next(it)
        db.execute_query(B.clear_add(target="c", raw_add_data=[{"i": -1}]).build())
        db.purge_history()
        assert ds + [d for _, x in it for d in x] == [{"i": i} for i in range(5000)]


# ---------------------------------------------------------------- 復元、履歴、複製
def test_restore_by_commit_and_time(path, tmp_path):
    with DeltaTraceDiskDatabase(path) as db:
        for i in range(5):
            add(db, [{"i": i}])
            if i == 2:
                assert db.create_savepoint() == 3
            time.sleep(.02)  # Windows の時計は粗いので、続けて行った確定が同じ時刻になることがある
        h = list(db.history())
        assert [x.commit_id for x in h] == [1, 2, 3, 4, 5] and [x.commit_id for x in db.history(2, 3)] == [2, 3]
        for n in range(6):
            assert db.restore_to(tmp_path / f"r{n}", commit_id=n) == n
            with DeltaTraceDiskDatabase(tmp_path / f"r{n}") as r:
                assert [d["i"] for d in (items(r) if n else [])] == list(range(n))
                add(r, [{"i": "new"}])
                assert r.commit_id == n + 1
        t = h[1].time
        assert db.restore_to(tmp_path / "t0", time=t) == 2
        assert db.restore_to(tmp_path / "t1", time=t.astimezone(timezone(timedelta(hours=9)))) == 2
        assert db.restore_to(tmp_path / "t2", time=t - timedelta(microseconds=1)) == 1
        assert db.restore_to(tmp_path / "t3", time=t + timedelta(days=1)) == 5
        for bad in ({}, {"commit_id": 1, "time": t}, {"commit_id": 6}, {"commit_id": -1}, {"time": datetime(2000, 1, 1)},
                    {"time": t - timedelta(days=1)}):
            with pytest.raises(ValueError):
                db.restore_to(tmp_path / "bad", **bad)
        with pytest.raises(FileExistsError):
            db.restore_to(tmp_path / "t0", commit_id=1)


def test_history_can_be_executed_on_the_memory_version(path):
    cause = Cause(who=Actor(EnumActorType.human, "u1"), when=TemporalTrace([]), what="w", why="y", from_="f")
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [{"id": 0, "a": i} for i in range(3)], serial_key="id", cause=cause)
        db.execute_query(B.add_csv(target="csv", csv_text="a,b\n1,2\n").build())
        db.execute_transaction_query(TransactionQuery([
            B.add(target="c", raw_add_data=[{"id": 0, "a": 9}], serial_key="id").build(),
            B.search(target="c", query_node=FieldEquals("a", 9)).build(),
            B.update(target="c", query_node=FieldEquals("a", 1), override_data={"a": 5}).build(),
            B.add(target="d", raw_add_data=[{"x": 1}, {"x": 2}]).build()]))
        db.execute_query(B.clear_add(target="d", raw_add_data=[{"x": 3}], serial_key="x", reset_serial=True).build())
        h = list(db.history())
        assert h[0].query.cause.to_dict() == cause.to_dict() and h[0].kind == "query"
        m = DeltaTraceDatabase()
        for x in h:
            assert m.execute_query_object(x.query).is_success
        assert m.to_dict() == db.to_dict()


@pytest.mark.skipif(encoding.ON, reason=encoding.PLAIN_ONLY)
def test_purge_removes_old_values_from_the_files(path):
    def remains(word):
        out = []
        for n in os.listdir(path):
            if n == "LOCK":  # Windows では、ロックされているファイルは読めない
                continue
            with open(os.path.join(path, n), "rb") as f:
                if word.encode() in f.read():
                    out.append(n)
        return out

    with DeltaTraceDiskDatabase(path) as db:
        db.create_index("c", "name")
        add(db, [{"i": i, "name": f"secret{i}", "memo": f"private{i}"} for i in range(3000)])
        db.compact()
        db.execute_query(B.delete(target="c", query_node=FieldEquals("name", "secret7")).build())
        db.execute_query(B.update(target="c", query_node=FieldEquals("i", 8), override_data={"name": "x", "memo": 0}).build())
        db.compact()
        for w in ("secret7\"", "private8\""):
            assert remains(w)
        assert db.purge_history() == db.commit_id
        for w in ("secret7\"", "private7\"", "secret8\"", "private8\""):
            assert not remains(w), w
        assert remains("secret9\"") and len(items(db)) == 2999
        assert list(db.history()) == [] and db.verify() == []
        add(db, [{"i": -1}])
        assert len(list(db.history())) == 1
        assert list(db.list_savepoints()) == [db.commit_id - 1]


def test_purge_to_a_savepoint(path, tmp_path):
    with DeltaTraceDiskDatabase(path) as db:
        for i in range(9):
            add(db, [{"i": i}])
            if i in (2, 5):
                db.create_savepoint()
        assert list(db.list_savepoints()) == [0, 3, 6]
        assert db.purge_history(keep_from=5) == 3
        assert list(db.list_savepoints()) == [3, 6]
        with pytest.raises(ValueError):
            db.purge_history(keep_from=2)
        with pytest.raises(ValueError):
            db.restore_to(tmp_path / "x", commit_id=2)
        assert db.restore_to(tmp_path / "y", commit_id=4) == 4
        assert [h.commit_id for h in db.history()] == [4, 5, 6, 7, 8, 9]


@pytest.mark.parametrize("history", [True, False])
def test_backup_while_writing(path, tmp_path, history):
    with DeltaTraceDiskDatabase(path, compact_bytes=5000, sync=False) as db:
        stop, errors = threading.Event(), []

        def writer():
            try:
                i = 0
                while not stop.is_set():
                    db.execute_transaction_query(TransactionQuery([
                        B.add(target=t, raw_add_data=[{"i": i, "t": "x" * 50}]).build() for t in ("a", "b")]))
                    i += 1
            except BaseException as e:
                errors.append(e)

        t = threading.Thread(target=writer)
        t.start()
        got = []
        while len(got) < 8 or got[-1] < 200:
            time.sleep(.02)
            got.append(db.backup(tmp_path / f"b{len(got)}", history=history))
        stop.set()
        t.join()
        assert not errors
    for k, n in enumerate(got):
        with DeltaTraceDiskDatabase(tmp_path / f"b{k}") as b:
            assert b.commit_id == n and b.verify() == []
            for c in ("a", "b"):
                assert [d["i"] for d in items(b, c)] == list(range(n)) if n else b.collection_names == []
            assert (len(list(b.history())) == n) or not history


def test_import_and_export(path, tmp_path):
    m = DeltaTraceDatabase()
    m.execute_query(B.add(target="森", raw_add_data=[{"id": 0, "t": "\"\n😀"}] * 2500, serial_key="id").build())
    m.execute_query(B.add(target="empty", raw_add_data=[], must_affect_at_least_one=False).build())
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [{"a": 1}])
        add(db, [{"a": 1}], "森")
        db.import_dict(m.to_dict())
        assert db.commit_id == 3 and set(db.collection_names) == {"c", "森", "empty"}
        db.execute_query(B.remove_collection(target="c").build())
        assert db.to_dict() == m.to_dict() == db.to_memory().to_dict()
        db.compact()
        db.export_file(tmp_path / "e.json")
        with open(tmp_path / "e.json", encoding="utf-8") as f:
            assert DeltaTraceDatabase.from_dict(json.load(f)).to_dict() == m.to_dict()
        db.collection_from_dict("森", {"data": [{"x": 1}], "serialNum": 9})
        assert db.collection_to_dict("森")["serialNum"] == 9
        n = db.commit_id
        for bad in ({}, {"collections": []}, {"collections": {"a": 1}}, {"collections": {"a": {"data": [1]}}},
                    {"collections": {"a": {"data": [], "serialNum": "1"}}}):
            with pytest.raises(ValueError):
                db.import_dict(bad)
        assert db.commit_id == n and db.collection_to_dict("none") is None
        assert [h.kind for h in db.history()] == ["query", "query", "import_dict", "query", "collection_from_dict"]
        assert [h.query_version for h in db.history()] == [Query.version, Query.version, None, Query.version, None]


# ---------------------------------------------------------------- 大きな要素
def test_large_items(path):
    big = [{"id": i, "t": chr(97 + i) * (3 << 20), "n": list(range(1000))} for i in range(12)]
    with DeltaTraceDiskDatabase(path, compact_bytes=4 << 20) as db:
        db.create_index("c", "t")
        add(db, big)  # 1回の確定で約36MB。途中でログへ流す大きさ
        for x in big[:3]:
            add(db, [x])
        db.compact()
        assert db.execute_query(B.search(target="c", query_node=FieldEquals("t", "b" * (3 << 20))).build()).result \
               == [big[1], big[1]]
        db.execute_query(B.update_one(target="c", query_node=FieldEquals("id", 5), override_data={"t": "z"}).build())
    with DeltaTraceDiskDatabase(path) as db:
        big[5] = {**big[5], "t": "z"}
        assert items(db) == big + big[:3] and db.verify() == []


# ---------------------------------------------------------------- 破損、書き込みの失敗
def flip(path, pos):
    with open(path, "r+b") as f:
        f.seek(pos)
        b = f.read(1)
        f.seek(pos)
        f.write(bytes([b[0] ^ 0x10]))


def prepared(path):
    with DeltaTraceDiskDatabase(path) as db:
        db.create_index("c", "a")
        add(db, [{"a": i, "t": "x"} for i in range(2000)])
        db.compact()
        for i in range(5):
            add(db, [{"a": -i, "t": "y"}])
        return db.to_dict()


@pytest.mark.skipif(encoding.ON, reason=encoding.PLAIN_ONLY)
def test_damage_in_every_file_is_detected(path, tmp_path):
    import random
    import shutil
    r = random.Random(1)
    want = prepared(path)
    names = {"MANIFEST": 20, "data-": 60, "log-00000001": 30, "log-00000002": 60}
    for start, times in names.items():
        size = os.path.getsize(file_of(path, start))
        for _ in range(times):
            copy = str(tmp_path / "copy")
            shutil.rmtree(copy, ignore_errors=True)
            shutil.copytree(path, copy)
            pos = r.randrange(size)
            flip(file_of(copy, start), pos)
            try:
                with DeltaTraceDiskDatabase(copy, compaction="manual") as db:
                    bad = db.verify()
                    if start == "log-00000002" and not bad:
                        # 最後の確定だけは、書きかけと区別できない。捨てたことは分かる
                        assert db.stats()["dropped_bytes"] > 0 and db.commit_id == 6
                        continue
                    assert bad, (start, pos)
                    if start == "data-":
                        try:
                            got = db.to_dict()
                        except CorruptedError:
                            continue
                        assert got == want  # 索引側の破損。要素は読める
            except CorruptedError:
                pass


def test_missing_files_are_detected(path, tmp_path):
    import shutil
    prepared(path)
    for start in ("MANIFEST", "data-", "log-00000002"):
        copy = str(tmp_path / start)
        shutil.copytree(path, copy)
        os.remove(file_of(copy, start))
        with pytest.raises(CorruptedError):
            DeltaTraceDiskDatabase(copy)


@pytest.mark.skipif(encoding.ON, reason=encoding.PLAIN_ONLY)
def test_newer_format_is_refused(path):
    prepared(path)
    p = os.path.join(path, "MANIFEST")
    with open(p, "rb") as f:
        b = f.read()
    with open(p, "wb") as f:
        f.write(b.replace(b"DTDBMAN1", b"DTDBMAN2", 1))
    with pytest.raises(UnsupportedFormatError):
        DeltaTraceDiskDatabase(path)


@pytest.mark.parametrize("change", [
    {"files": {"1": "../data-00000001-0a.dtc"}}, {"files": {"1": "/data-00000001-0a.dtc"}},
    {"files": {"1": "data-00000001-0a.dtc\n"}}, {"files": {"1": 1}}, {"commit": "x/../../evil"},
    {"log": 100000000}, {"log": -1}, {"log": "1"}, {"next_file": 100000000}, {"next_file": 0}])
def test_names_outside_the_directory_are_refused(change):
    m = {"format": 1, "commit": 0, "log": 1, "next_file": 2, "files": {"1": "data-00000001-0a.dtc"}}
    assert _format.decode_manifest(_format.encode_manifest(m)) == m
    with pytest.raises(CorruptedError):
        _format.decode_manifest(_format.encode_manifest({**m, **change}))


@pytest.mark.skipif(sys.platform == "win32", reason="Making symbolic links needs a privilege on Windows.")
def test_symbolic_links_are_refused(path, tmp_path):
    victim = tmp_path / "victim"
    for name in ("LOCK", "MANIFEST", "manifest.0.tmp", "MANIFEST.0.tmp",
                 "savepoint-0.dts", "log-00000001.dtl", "data-00000001-0a.dtt",
                 "log-100000000.dtl", "other"):
        os.makedirs(path)
        os.symlink("../victim", os.path.join(path, name))
        with pytest.raises(DiskDatabaseError, match="symbolic link"):
            DeltaTraceDiskDatabase(path)
        assert os.listdir(path) == [name] and not victim.exists()
        os.remove(os.path.join(path, name))
        os.rmdir(path)
    prepared(path)
    os.symlink(path, tmp_path / "link")  # フォルダ自体はリンクでもよい
    DeltaTraceDiskDatabase(tmp_path / "link").close()


def test_disk_full_keeps_the_database_usable(path, monkeypatch):
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [{"a": 1}])
        real = _coded.write_all

        def full(fd, data, pos):
            real(fd, data[:20], pos)
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(_coded, "write_all", full)
        with pytest.raises(WriteFailedError):
            add(db, [{"a": 2}])
        assert items(db) == [{"a": 1}]
        monkeypatch.undo()
        add(db, [{"a": 3}])
    with DeltaTraceDiskDatabase(path) as db:
        assert items(db) == [{"a": 1}, {"a": 3}] and db.stats()["dropped_bytes"] == 0


@pytest.mark.parametrize("error", [OSError(errno.EIO, "x"), KeyboardInterrupt()])
def test_writes_stop_after_an_unknown_failure(path, monkeypatch, error):
    with DeltaTraceDiskDatabase(path) as db:
        add(db, [{"a": 1}])

        def fail(fd):
            raise error

        monkeypatch.setattr(_engine, "sync_fd", fail)
        with pytest.raises((WriteFailedError, KeyboardInterrupt)):
            add(db, [{"a": 2}])
        monkeypatch.undo()
        with pytest.raises(WriteFailedError):  # 書けたかどうかが分からないので、開き直すまで書かない
            add(db, [{"a": 3}])
        with pytest.raises(WriteFailedError):
            db.compact()
        assert items(db) == [{"a": 1}]
    with DeltaTraceDiskDatabase(path) as db:
        assert items(db) in ([{"a": 1}], [{"a": 1}, {"a": 2}])
        add(db, [{"a": 3}])


def test_unsynced_writes_are_synced_regularly(path, monkeypatch):
    calls = []
    real = _files.sync_fd
    monkeypatch.setattr(_engine, "sync_fd", lambda fd, **k: (calls.append(1), real(fd)))
    monkeypatch.setattr(_engine, "UNSYNCED_SECONDS", .05)
    with DeltaTraceDiskDatabase(path, sync=False) as db:
        for i in range(20):
            add(db, [{"a": i}])
        first = len(calls)
        time.sleep(.06)
        add(db, [{"a": 1}])
        assert first < 5 and len(calls) == first + 1


# ---------------------------------------------------------------- 時間のかかるテストの短い版
def test_random_queries_short(tmp_path, monkeypatch):
    import collections

    import random_queries as rq
    from delta_trace_db_disk import _compact, _format
    for m in (_compact, _engine, _format, _query, _state):  # 変更した上限を、テストの後で戻す
        for k in dir(m):
            if k.isupper():
                monkeypatch.setattr(m, k, getattr(m, k))
    count = collections.Counter()
    for seed in range(12):
        rq.one_sequence(seed, str(tmp_path / "s"), count)
    assert count["queries"] == 720


def test_power_loss_short():
    run_script("power_loss.py", "3")


def test_kill_processes_short():
    run_script("kill_processes.py", "3")


def run_script(name, seconds):
    here = os.path.dirname(os.path.abspath(__file__))
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([here, *sys.path]))
    p = subprocess.run([sys.executable, os.path.join(here, name), "5", seconds], capture_output=True, text=True, env=env)
    assert p.returncode == 0, p.stderr[-3000:]
