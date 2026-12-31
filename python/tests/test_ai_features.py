# coding: utf-8
"""
delta_trace_db 0.11 で加わった機能と、0.11.3 までに直された不具合のうち、ディスク保存版で確かめること。
結果がインメモリ版と同じことは、compat/ の公開テストと random_queries.py で確かめている。
"""
import json
import threading
import time

import pytest

from delta_trace_db import *
from delta_trace_db.db import util_text
from delta_trace_db.query.query_format_error import QueryFormatError

from delta_trace_db_disk import *
from delta_trace_db_disk import _text

B = RawQueryBuilder
T = EnumQueryType


@pytest.fixture
def db(tmp_path):
    with DeltaTraceDiskDatabase(tmp_path / "db", compaction="manual") as d:
        yield d


def add(db, items, target="c", **k):
    assert db.execute_query(B.add(target=target, raw_add_data=items, **k).build()).is_success


# ---------------------------------------------------------------- ゆるい検索
def test_the_length_of_the_text_is_limited(db):
    add(db, [{"t": "漢字"}])
    for c in ("漢", "ー", "😀"):
        for q in (lambda t: B.search_text("c", t).build(), lambda t: HistoryQuery(text=t)):
            assert db.execute_query_object(q(c * 1000)).is_success
            r = db.execute_query_object(q(c * 1001))
            assert not r.is_success and r.error_message == "text must be 1000 characters or less."


@pytest.mark.parametrize("make", [
    lambda n: "あ" * n, lambda n: "漢" * n, lambda n: "漢" * n + "abc", lambda n: "a" * n, lambda n: "a|" * (n // 2),
    lambda n: "取り" * (n // 2) + "abc", lambda n: "あ" + "_" * n + "あ", lambda n: "ア" * n + "漢", lambda n: "a." * (n // 2)])
def test_a_long_text_does_not_take_the_square_of_its_length(make):
    """0.5.0 は、2万文字で6秒かかっていた。検索の言葉は利用者が書くので、サーバーを止められてしまう。"""
    t = time.perf_counter()
    _text.words(make(50000))
    assert time.perf_counter() - t < 2


@pytest.mark.parametrize("text", [
    "取り消し|undo", "a|b|", "|a|b", "a||b c", "取消｜キャンセル サーバー", "漢字とカナ 取り消しの森abc", "、。|x", "｜", "漢り漢り漢",
    "あ__あ", "-a-b-", "ｻｰﾊﾞｰの取り消し処理", "x 取り消し|取消|undo y"])
def test_the_words_are_the_same_as_the_memory_version(text):
    a, b = _text.TextSearch(text), util_text.TextSearch(text)
    assert [w.text for w in a.words] == [w.text for w in b.words]
    docs = ["取消", "取り消し", "undo a", "b", "サーバ", "漢字", "森 abc x", "", "カナ", text]
    assert a.add(docs)[0] == b.add(docs) and a.ranked() == b.ranked()


# ---------------------------------------------------------------- 取り込み
def test_importing_nan_at_the_maximum_depth(db):
    """toDict の NaN は1段深い書き方になる。0.5.0 は、自分で書き出したものを取り込めないことがあった。"""
    v = float("nan")
    for _ in range(98):
        v = [v]
    add(db, [{"v": v}])
    d = db.to_dict()
    db.import_dict(json.loads(json.dumps(d)))
    assert json.dumps(db.to_dict()) == json.dumps(d)
    db.collection_from_dict("d", d["collections"]["c"])
    assert json.dumps(db.collection_to_dict("d")) == json.dumps(d["collections"]["c"])


# ---------------------------------------------------------------- 試し実行
def test_a_dry_run_changes_nothing_and_writes_nothing(db):
    add(db, [{"id": -1, "v": i} for i in range(3)], serial_key="id")
    calls = []
    db.add_listener("c", lambda: calls.append(1))
    size, commit, before = db.stats()["log_bytes"], db.commit_id, db.to_dict()
    q = TransactionQuery([
        B.add(target="c", raw_add_data=[{"id": -1, "v": 9}], serial_key="id").build(),
        B.delete(target="c", query_node=FieldEquals("v", 0)).build(),
        B.patch("c", FieldEquals("v", 1), [FieldUpdate(EnumFieldUpdateType.set_, "x", 1)]).build(),
        B.upsert("new", [{"k": 1}], ["k"]).build()])
    r = db.execute_query_object(json.loads(json.dumps(DryRunQuery(q).to_dict())))
    assert r.is_success and isinstance(r, DryRunResult)
    assert [(c["collection"], c["added"], c["changed"], c["deleted"], c["isCreated"]) for c in r.changes] == [
        ("c", 1, 1, 1, False), ("new", 1, 0, 0, True)]
    assert r.changes[0]["examples"] == [
        {"before": {"id": 0, "v": 0}, "after": None}, {"before": {"id": 1, "v": 1}, "after": {"id": 1, "v": 1, "x": 1}},
        {"before": None, "after": {"id": 3, "v": 9}}]
    assert (db.stats()["log_bytes"], db.commit_id, db.to_dict(), calls) == (size, commit, before, [])
    allowed = {"c": Permission([T.delete])}  # 検索できない利用者には、数だけを返す
    r = db.execute_dry_run(DryRunQuery(q.queries[1]), allowed)
    assert r.is_success and r.changes[0]["deleted"] == 1 and r.changes[0]["examples"] == []
    assert not db.execute_dry_run(DryRunQuery(q.queries[0]), allowed).is_success
    assert db.execute_query_object(q).is_success and calls == [1] and db.commit_id == commit + 1


def test_a_dry_run_does_not_wait_for_a_change(db):
    add(db, [{"v": 1}])
    inside, go = threading.Event(), threading.Event()

    def slow(tx):
        inside.set()
        go.wait(10)
        return None, None

    t = threading.Thread(target=lambda: db._e.write(slow))
    t.start()
    inside.wait(10)
    try:
        assert db.execute_dry_run(DryRunQuery(B.clear(target="c").build())).changes[0]["deleted"] == 1
        assert not go.is_set()
    finally:
        go.set()
        t.join()


# ---------------------------------------------------------------- 警告
def test_a_wrong_query_with_warnings_does_not_leave_a_change_behind(db):
    q = {"className": "Query", "type": "add", "target": "users", "addData": [{"name": "a"}], "withWarnings": True,
         "maskFields": [1], "limt": 1}
    r = db.execute_query_object(q)
    assert r.is_success and db.commit_id == 1 and "limt" in [w["name"] for w in r.warnings]
    r = db.execute_query(B.update(target="users", query_node=FieldEquals("nmae", "a"), override_data={"x": 1},
                                  must_affect_at_least_one=False).set_with_warnings().build())
    assert [(w["code"], w["name"], w["candidates"]) for w in r.warnings] == [("unknownField", "nmae", ["name"])]
    r = db.execute_query(B.search(target="user", query_node=FieldEquals("name", "a")).set_with_warnings().build())
    assert r.warnings[0]["candidates"] == ["users"]


# ---------------------------------------------------------------- 結果の大きさと、概要
def test_only_what_fits_is_returned(db):
    add(db, [{"id": i, "t": "x" * 50, "o": {"a": i, "b": 0}} for i in range(1000)])
    db.compact()
    seen, offset = [], 0
    while offset is not None:
        q = B.search(target="c", query_node=FieldGreaterThanOrEqual("id", 0), offset=offset).build()
        q.result_fields, q.max_result_bytes = ["id", "o.a"], 2000
        r = db.execute_query(q)
        assert len(json.dumps(r.result, separators=(",", ":"))) <= 2000 and r.is_truncated == (r.next_offset is not None)
        seen += r.result
        offset = r.next_offset
    assert seen == [{"id": i, "o": {"a": i}} for i in range(1000)]


def test_floats_are_counted_as_the_dart_version_writes_them(db):
    """Dart版の同じ名前の試験と、同じ値。塊に整理する前と後の両方で確かめる。"""
    nan, inf = float("nan"), float("inf")
    values = [1e16, -1.5e20, 1e21, 1.5e-5, 1e-6, -1e-7, -0.0, nan, -inf, {"a": [1e16, {"b": 1.5e-10}]}, "1e16"]
    sizes = [19, 24, 5, 8, 8, 5, 4, 16, 22, 41, 6]
    add(db, [{"v": v} for v in values])
    for _ in range(2):
        total = 2
        for i, size in enumerate(sizes):
            total += size + 6 + (i > 0)  # {"v":} と、区切り
            for b, n in ((total - 1, i), (total, i + 1)):
                r = db.execute_query(B.get_all(target="c").set_max_result_bytes(b).build())
                assert (len(r.result), r.is_truncated) == (n, n < len(values)), (values[i], b)
                assert r.next_offset == (n if 0 < n < len(values) else None)
        db.compact()


def test_schema_and_its_permissions(db):
    add(db, [{"k": i, "kind": "ab"[i % 2]} for i in range(1000)])
    add(db, [{"s": 1}], target="secret")
    db.compact()
    schema = lambda t, p=None, **k: db.execute_query(B.get_schema(t, **k).build(), p)
    r = schema("*")
    assert [(c["collection"], c["length"]) for c in r.result] == [("c", 1000), ("secret", 1)]
    # 周期的に並ぶ値も、一部を調べるだけで見つかる
    kinds = next(f for f in schema("c", limit=10).result[0]["fields"] if f["name"] == "kind")
    assert sorted(kinds["examples"]) == ["a", "b"]
    p = {"c": Permission([T.getSchema])}
    r = schema("*", p)
    assert [c["collection"] for c in r.result] == ["c"] and "examples" not in r.result[0]["fields"][0]
    assert not schema("secret", p).is_success
    assert "examples" in schema("c", {"c": Permission([T.getSchema, T.search])}).result[0]["fields"][0]


# ---------------------------------------------------------------- 履歴のクエリの JSON
@pytest.mark.parametrize("src,why", [
    ({"className": "HistoryQuery", "withChanges": "false"}, "HistoryQuery.withChanges: must be true or false."),
    ({"className": "HistoryQuery", "oldestFirst": 0}, "HistoryQuery.oldestFirst: must be true or false."),
    ({"className": "HistoryQuery", "target": 1}, "HistoryQuery.target: must be a string."),
    ({"className": "HistoryQuery", "target": "c", "itemNode": "x"}, "HistoryQuery.itemNode: must be a map."),
    ({"className": "UndoQuery", "commitId": 1, "skipConflicts": "false"}, "UndoQuery.skipConflicts: must be true or false."),
    ({"className": "UndoQuery", "commitId": 1, "cause": []}, None),
    ({"className": "HistoryQuery", "maxChanges": None}, None),
])
def test_a_wrong_value_in_the_json_of_a_history_query(db, src, why):
    """文字列の "false" が、真とみなされていた。取り消しでは、重なった変更を飛ばす指定になってしまう。"""
    add(db, [{"v": 1}])
    if why is None:
        assert db.execute_query_object(src).is_success
        return
    with pytest.raises(QueryFormatError) as e:
        db.execute_query_object(src)
    assert str(e.value) == why and db.commit_id == 1


def test_the_deepest_data_can_be_returned_as_history(db):
    """要素の深さの上限に、履歴の結果の外側の段は数えない。"""
    v = float("inf")
    for _ in range(98):
        v = {"d": v}
    add(db, [{"id": 1}])
    assert db.execute_query(B.update("c", FieldEquals("id", 1), {"x": v}).build()).is_success
    r = db.execute_query_object({"className": "HistoryQuery", "target": "c"})
    src = json.dumps(r.to_dict())
    assert json.dumps(HistoryResult.from_dict(json.loads(src)).to_dict()) == src
    assert db.execute_query_object({"className": "UndoQuery", "commitId": db.commit_id}).to_dict()["isSuccess"]


def test_history_continues_after_a_query_that_cannot_be_restored(db):
    """以前の版は、今の delta_trace_db が断る値を保存できた。その確定だけを error にして、続きを返す。"""
    add(db, [{"id": 1}])
    q = B.add("c", [{"id": 2}]).build()
    q.return_data = "false"
    q.cause = Cause(who=Actor(EnumActorType.human, "u"), when=TemporalTrace(), what="w", why="y", from_="f")
    assert db.execute_query(q).is_success
    q = B.add("c", [{"id": 3}]).build()
    q.cause = Cause(who=Actor(EnumActorType.human, 5), when=TemporalTrace(), what="w", why="y", from_="f")
    assert db.execute_query(q).is_success
    add(db, [{"id": 4}])
    h = list(db.history())
    assert [x.commit_id for x in h] == [1, 2, 3, 4] and [x.query is None for x in h] == [False, True, True, False]
    assert h[1].cause.why == "y" and h[2].cause is None
    assert [x.error for x in h] == [None, "QueryFormatError: Query.returnData: must be true or false.",
                                    "QueryFormatError: Actor.id: must be a string.", None]
