# coding: utf-8
"""delta_trace_db に無い機能: patch、upsert、searchText、履歴の検索、取り消し。"""
import json
import random
import shutil
import time
from datetime import datetime, timedelta, timezone

import pytest

from delta_trace_db import *

from delta_trace_db_disk import *
from delta_trace_db_disk import _text

B = RawQueryBuilder
F = EnumFieldUpdateType
T = EnumQueryType


def cause(why="理由", who="a", **k):
    return Cause(who=Actor(EnumActorType.ai, who), when=TemporalTrace([]), what="w", why=why, from_="unit", **k)


@pytest.fixture
def db(tmp_path):
    with DeltaTraceDiskDatabase(tmp_path / "db", compaction="manual") as d:
        yield d


def add(db, *items, target="c", key="id", **k):
    r = db.execute_query(B.add(target=target, raw_add_data=[{"id": -1, **i} for i in items], serial_key=key, **k).build())
    assert r.is_success
    return db.commit_id


def data(db, target="c"):
    d = db.collection_to_dict(target)
    return None if d is None else d["data"]


def patch(db, node, *ups, **k):
    r = db.execute_query(B.patch("c", node, list(ups), **k).build())
    return r


# ---------------------------------------------------------------- patch
def test_patch_changes_only_what_it_names(db):
    add(db, {"o": {"x": 1, "y": {"z": 1}}, "l": [1, 2, 1], "n": 1, "s": "t"}, {"n": 5})
    r = patch(db, FieldEquals("id", 0), FieldUpdate(F.set_, "o.y.z", [1]), FieldUpdate(F.increment_, "n", 1.5),
              FieldUpdate(F.append_, "l", values=[3, 3]), FieldUpdate(F.appendUnique_, "l", values=[3, 4, 4, True]),
              FieldUpdate(F.removeValues_, "l", values=[1]), FieldUpdate(F.remove_, "s"),
              FieldUpdate(F.append_, "new.list", values=["a"]), FieldUpdate(F.increment_, "new.count", 2), return_data=True)
    assert r.to_dict()["type"] == "patch" and (r.update_count, r.hit_count) == (1, 1)
    assert r.result == data(db)[:1] == [{"id": 0, "o": {"x": 1, "y": {"z": [1]}}, "l": [2, 3, 3, 4, True], "n": 2.5,
                                         "new": {"list": ["a"], "count": 2}}]
    assert data(db)[1] == {"id": 1, "n": 5}
    assert QueryResult.from_dict(json.loads(json.dumps(r.to_dict()))).to_dict() == r.to_dict()


@pytest.mark.parametrize("update,why", [
    (FieldUpdate(F.append_, "n", values=[1]), 'append_: "n" is a number, not a list.'),
    (FieldUpdate(F.increment_, "l", 1), 'increment_: "l" is a list, not a number.'),
    (FieldUpdate(F.increment_, "b", 1), 'increment_: "b" is bool, not a number.'),
    (FieldUpdate(F.increment_, "n", 2 ** 63 - 1), 'increment_: "n" does not fit in 64 bits.'),
    (FieldUpdate(F.set_, "l.x", 1), 'set_: "l" is a list, not a map.'),
])
def test_a_patch_that_cannot_be_applied_changes_nothing(db, update, why):
    add(db, {"x": 1}, {"n": 1, "l": [], "b": True})
    before, commit = db.to_dict(), db.commit_id
    r = patch(db, FieldGreaterThanOrEqual("id", 0), FieldUpdate(F.set_, "x", 9), update)
    assert not r.is_success and r.error_message == why
    assert db.to_dict() == before and db.commit_id == commit


@pytest.mark.parametrize("src,why", [
    ({"type": "append_", "field": "a", "value": 1}, '"values" is required. Rename "value" to it.'),
    ({"type": "append_", "field": "a", "values": "x"}, '"values" (a list) is required'),
    ({"type": "set_", "field": "a"}, '"value" is required'),
    ({"type": "increment_", "field": "a", "value": "1"}, "a number"),
    ({"type": "push", "field": "a"}, "Use one of"),
    ({"type": "set_", "field": "a..b", "value": 1}, "must be a field name"),
])
def test_field_update_explains_a_mistake(src, why):
    with pytest.raises(ValueError) as e:
        FieldUpdate.from_dict(src)
    assert why in str(e.value)


def test_patch_works_as_an_optimistic_lock(db):
    add(db, {"rev": 1, "v": "a"})
    q = lambda v: B.patch_one("c", AndNode([FieldEquals("id", 0), FieldEquals("rev", 1)]), [
        FieldUpdate(F.set_, "v", v), FieldUpdate(F.increment_, "rev", 1)]).build()
    assert db.execute_query(q("x")).is_success and not db.execute_query(q("y")).is_success
    assert data(db) == [{"id": 0, "rev": 2, "v": "x"}]


def test_the_values_of_a_query_are_copied(db):
    add(db, {"v": 0}, {"v": 0})
    v = [1]
    r = patch(db, FieldGreaterThanOrEqual("id", 0), FieldUpdate(F.set_, "v", v), return_data=True)
    r.result[0]["v"].append(2)
    v.append(3)
    assert [d["v"] for d in data(db)] == [[1], [1]] == [r.result[1]["v"], [1]]


def test_extra_queries_in_a_transaction_and_in_json(db):
    add(db, {"n": 1})
    q = TransactionQuery([B.patch("c", FieldEquals("id", 0), [FieldUpdate(F.increment_, "n", 1)]).build(),
                          B.upsert("d", [{"k": 1}], ["k"], cause=cause("トランザクション")).build(),
                          B.search_text("d", "x").build()])
    assert db.execute_query_object(json.loads(json.dumps(q.to_dict()))).is_success
    assert data(db) == [{"id": 0, "n": 2}] and data(db, "d") == [{"k": 1}]
    bad = TransactionQuery([q.queries[0], B.patch("d", FieldEquals("k", 1), [FieldUpdate(F.append_, "k", values=[])]).build()])
    assert not db.execute_query_object(bad).is_success and data(db) == [{"id": 0, "n": 2}]
    h = list(db.history())[-1]
    assert [i.to_dict() for i in h.query.queries][0]["updates"] == q.to_dict()["queries"][0]["updates"]
    assert h.cause.why == "トランザクション"
    n = db.commit_id
    assert db.undo(UndoQuery(n)).is_success and data(db) == [{"id": 0, "n": 1}] and data(db, "d") is None


def test_the_history_can_be_executed_again(db, tmp_path):
    add(db, {"k": "a", "l": []})
    db.execute_query(B.upsert("c", [{"id": 9, "k": "a", "x": 1}, {"id": 9, "k": "b"}], ["k"], serial_key="id").build())
    patch(db, FieldEquals("k", "a"), FieldUpdate(F.append_, "l", values=[1]))
    with DeltaTraceDiskDatabase(tmp_path / "again") as e:
        for h in db.history():
            assert e.execute_query_object(json.loads(json.dumps(h.query.to_dict()))).is_success
        assert e.to_dict() == db.to_dict()


# ---------------------------------------------------------------- upsert
def test_upsert(db):
    u = lambda items, keys, **k: db.execute_query(B.upsert("c", items, keys, serial_key="id", return_data=True, **k).build())
    r = u([{"id": -1, "k": "a", "v": 1}, {"id": -1, "k": "b", "v": 1}, {"id": -1, "k": "a", "w": 2}], ["k"])
    assert (r.update_count, r.hit_count, r.db_length) == (2, 0, 2)
    assert r.result == data(db) == [{"id": 0, "k": "a", "v": 1, "w": 2}, {"id": 1, "k": "b", "v": 1}]
    for _ in range(2):  # 索引が無い場合と、ある場合
        r = u([{"id": -1, "k": "b", "v": 5}, {"id": -1, "k": "c", "v": None}], ["k"])
        assert r.is_success and r.result[0] == {"id": 1, "k": "b", "v": 5}
        if not db.list_indexes():
            db.create_index("c", "k")
    assert [d["k"] for d in data(db)] == ["a", "b", "c"] and db.collection_to_dict("c")["serialNum"] == 3
    commit = db.commit_id
    r = u([{"id": -1, "k": "z"}, {"id": -1, "v": 1}], ["k"])
    assert not r.is_success and "addData[1]" in r.error_message and "(k)" in r.error_message
    add(db, {"k": "a"})
    r = u([{"id": -1, "k": "a"}], ["k"])
    assert not r.is_success and "Two or more items" in r.error_message and db.commit_id == commit + 1
    with pytest.raises(ValueError):
        B.upsert("c", [{"k": 1}], []).build()


# ---------------------------------------------------------------- searchText
def find(db, text, **k):
    r = db.execute_query(B.search_text("c", text, **k).build())
    assert r.is_success, r.error_message
    return [(d["id"], s) for d, s in zip(r.result, r.scores)]


def test_search_text_in_japanese_and_english(db):
    add(db, {"t": "取り消しの設計を見直した"}, {"t": "サーバーの起動が遅い"}, {"t": "ｻｰﾊﾞ ＡＢＣ"}, {"t": "Undo Conflict の扱い"},
        {"t": "設計書", "o": {"l": ["取り消す操作"]}}, {"t": "関係ない", "n": 5}, {"t": "delta_trace_db 0.10.1"})
    ids = lambda text, **k: [i for i, _ in find(db, text, **k)]
    assert find(db, "取り消しの設計")[0] == (0, 1.0) and ids("取り消しの設計")[1] == 4  # 言葉の間に空白が無い
    assert ids("さーばー") == [1, 2] and find(db, "サーバー")[0] == (1, 1.0)  # カナの違いと、長音の有無
    assert ids("abc") == ids("ＡＢＣ") == [2] and ids("undo CONFLICT") == [3]
    assert ids("conflct") == [3]  # 打ち間違い
    assert ids("0.10.1") == ids("delta_trace_db") == [6]
    assert ids("設計", text_fields=["t"]) == [4, 0] and ids("取り消す", text_fields=["o.l"]) == [4]  # 短いものが先
    assert ids("設計", query_node=FieldEquals("id", 0)) == [0]
    assert ids("設計", sort_obj=SingleSort("id"), limit=1) == [0] and ids("設計", offset=1, limit=1) == [0]
    assert ids("どこにも無い言葉") == [] and ids("関係な") == [5]
    assert not db.execute_query(B.search_text("c", "、。").build()).is_success
    r = db.execute_query(B.search_text("none", "x").build())
    assert r.is_success and r.to_dict()["scores"] == []


def test_rare_words_count_more(db):
    add(db, *[{"t": f"試験 {i}"} for i in range(20)], {"t": "試験の失敗"}, {"t": "失敗"})
    assert [i for i, _ in find(db, "試験 失敗", limit=3)][:2] == [20, 21]


def test_normalize_all_is_the_same_as_normalize():
    r = random.Random(1)
    chars = "aBİß　Ａｚ！～ァヶヴヵサーバｻﾊﾞﾟﾞｰぱ漢々\0\n😀éÉ"
    for _ in range(3000):
        docs = ["".join(r.choice(chars[r.randrange(3) * 8:]) for _ in range(r.randrange(8))) for _ in range(r.randrange(1, 6))]
        one = [_text.normalize(d) for d in docs]
        assert _text.normalize_all(docs) == (one, "\0".join(one))


# ---------------------------------------------------------------- 履歴の検索
def test_history_answers_who_changed_it_and_why(db):
    add(db, {"k": "a"}, {"k": "b"}, cause=cause("最初のデータ", "ann"))
    patch(db, FieldEquals("id", 0), FieldUpdate(F.set_, "v", 1), cause=cause("値の間違いを直した", "bob"))
    patch(db, FieldEquals("id", 1), FieldUpdate(F.set_, "v", 2), cause=cause("ＴＥＳＴのため", "ann", serial="s1"))
    db.compact()
    db.execute_query(B.delete(target="c", query_node=FieldEquals("id", 0), cause=cause("もう要らない", "bob", chain_parent_serial="s1")).build())
    H = lambda **k: [c["commitId"] for c in db.search_history(HistoryQuery(**k)).commits]
    assert H() == [4, 3, 2, 1] and H(oldest_first=True, limit=2) == [1, 2]
    assert H(who="ann") == [3, 1] and H(text="間違い 直し") == [2] and H(text="test") == [3] and H(text="ない言葉") == []
    assert H(serial="s1") == [4, 3] and H(commit_id=2) == [2] and H(before_commit=3, limit=1) == [2]
    assert H(target="none") == []
    r = db.search_history(HistoryQuery("c", item_node=FieldEquals("id", 0), with_changes=True))  # 削除された要素も探せる
    assert [c["commitId"] for c in r.commits] == [4, 2, 1]
    assert r.commits[0]["changes"] == [{"target": "c", "before": {"id": 0, "k": "a", "v": 1}, "after": None}]
    assert r.commits[0]["operations"] == [{"type": "delete", "target": "c", "added": 0, "updated": 0, "deleted": 1}]
    assert r.commits[1]["cause"]["who"]["id"] == "bob" and r.commits[1]["query"]["type"] == "patch"
    assert HistoryResult.from_dict(json.loads(json.dumps(r.to_dict()))).to_dict() == r.to_dict()
    # 途中から条件に合った要素の、前の中身
    r = db.search_history(HistoryQuery("c", item_node=FieldEquals("v", 2), with_changes=True))
    assert [c["changes"][0]["before"] for c in r.commits] == [{"id": 1, "k": "b"}]


def test_history_by_time(db):
    for i in range(3):
        add(db, {"i": i})
        time.sleep(.02)  # Windows の時計は粗いので、続けて行った確定が同じ時刻になることがある
    times = [h.time for h in db.history()]
    H = lambda **k: [c["commitId"] for c in db.search_history(HistoryQuery(**k)).commits]
    jst = timezone(timedelta(hours=9))
    assert H(since=times[1].astimezone(jst).isoformat()) == [3, 2] and H(until=times[1]) == [1]
    with pytest.raises(ValueError):
        HistoryQuery(since="2026-01-01T00:00:00")
    with pytest.raises(ValueError):
        HistoryQuery(item_node=FieldEquals("id", 0))


def test_history_has_no_added_data_and_survives_purge(db):
    add(db, {"secret": "x"})
    assert "secret" not in json.dumps(db.search_history(HistoryQuery()).to_dict())
    sp = db.create_savepoint()
    patch(db, FieldEquals("id", 0), FieldUpdate(F.set_, "secret", "y"))
    db.purge_history(keep_from=sp)
    r = db.search_history(HistoryQuery("c", item_node=FieldEquals("id", 0), with_changes=True))
    assert [c["changes"][0]["before"]["secret"] for c in r.commits] == ["x"]
    db.purge_history()
    assert db.search_history(HistoryQuery()).commits == []


# ---------------------------------------------------------------- 取り消し
def test_undo_keeps_the_changes_of_others(db):
    add(db, {"a": 1, "o": {"x": 1, "y": 1}}, {"a": 2})
    patch(db, FieldGreaterThanOrEqual("id", 0), FieldUpdate(F.set_, "a", 9), FieldUpdate(F.set_, "o.x", 9))
    patch(db, FieldEquals("id", 0), FieldUpdate(F.set_, "o.y", 5), FieldUpdate(F.set_, "b", 5))
    add(db, {"a": 3})
    calls = []
    db.add_listener("c", lambda: calls.append(1))
    r = db.undo(UndoQuery(2, cause=cause("間違えた")))
    assert r.is_success and r.commit_id == 5 and calls == [1]
    assert r.changes == [{"target": "c", "added": 0, "updated": 2, "deleted": 0}]
    assert data(db) == [{"id": 0, "a": 1, "o": {"x": 1, "y": 5}, "b": 5}, {"id": 1, "a": 2}, {"id": 2, "a": 3}]
    h = list(db.history())[-1]
    assert (h.kind, h.undo_of, h.query, h.cause.why) == ("undo", 2, None, "間違えた")
    c = db.search_history(HistoryQuery(commit_id=2)).commits[0]
    assert c["undoneBy"] == 5
    r = db.undo(UndoQuery(2))
    assert not r.is_success and "already been undone by commit 5" in r.error_message
    assert db.undo(UndoQuery(5)).is_success and data(db)[0]["a"] == 9  # 取り消しの取り消し
    assert db.undo(UndoQuery(2)).is_success and data(db)[0]["a"] == 1


def test_undo_reports_conflicts_and_changes_nothing(db):
    add(db, {"a": 1}, {"a": 1}, {"a": 1})
    patch(db, FieldGreaterThanOrEqual("id", 0), FieldUpdate(F.set_, "a", 2), FieldUpdate(F.set_, "b", 2))
    patch(db, FieldEquals("id", 1), FieldUpdate(F.set_, "a", 3), cause=cause("後の変更", "bob"))
    db.execute_query(B.delete(target="c", query_node=FieldEquals("id", 2), cause=cause("消した", "ann")).build())
    before = db.to_dict()
    r = db.undo(UndoQuery(2))
    assert not r.is_success and db.to_dict() == before and db.commit_id == 4 and r.conflict_count == 2
    a, b = r.conflicts
    assert (a["commitId"], a["cause"]["who"]["id"], a["item"], a["fields"]) == (3, "bob", {"id": 1, "a": 3, "b": 2}, ["a"])
    assert (b["commitId"], b["cause"]["why"], b["item"]) == (4, "消した", None) and "fields" not in b
    r = db.undo(UndoQuery(2, skip_conflicts=True))
    assert r.is_success and r.conflict_count == 2 and data(db) == [{"id": 0, "a": 1}, {"id": 1, "a": 3}]
    assert UndoResult.from_dict(json.loads(json.dumps(r.to_dict()))).to_dict() == r.to_dict()


@pytest.mark.parametrize("compact", [False, True])
def test_undo_puts_deleted_items_back_in_place(db, tmp_path, compact):
    db.create_index("c", "v")
    add(db, *[{"v": i % 5} for i in range(100)])
    before = data(db)
    db.execute_query(B.delete(target="c", query_node=FieldLessThan("id", 60)).build())
    if compact:
        db.compact(full=True)
    add(db, {"v": 1})
    r = db.undo(UndoQuery(3))
    assert r.is_success and r.changes[0]["added"] == 60
    now = before + [{"id": 100, "v": 1}]
    q = B.search(target="c", query_node=FieldEquals("v", 1)).build()
    for _ in range(3):
        assert data(db) == now and db.verify() == []
        assert db.execute_query(q).result == [d for d in now if d["v"] == 1]
        db.compact()
        db.backup(tmp_path / f"b{_}")
        with DeltaTraceDiskDatabase(tmp_path / f"b{_}") as e:
            assert data(e) == now
    assert db._e.manifest["format"] == 3


def test_undo_of_changes_of_a_whole_collection(db):
    add(db, {"a": 1}, {"a": 2})
    before = db.to_dict()
    for q in (B.clear(target="c", reset_serial=True), B.clear_add(target="c", raw_add_data=[{"id": -1}], serial_key="id"),
              B.rename_field(target="c", rename_before="a", rename_after="b"), B.remove_collection(target="c"),
              B.conform_to_template(target="c", template={"z": 1}), B.mask(target="c", mask_fields=["a"], mask_value="*"),
              B.copy_collection(target="c", copy_to="d"),
              B.merge(merge_query_params=MergeQueryParams(base="c", source=[], relation_key="id", source_keys=[], output="m",
                                                          dsl_tmp={"x": "base.a"}))):
        assert db.execute_query(q.build()).is_success
        n = db.commit_id
        assert db.undo(UndoQuery(n)).is_success
        d = db.to_dict()
        d["collections"]["c"]["serialNum"] = 2  # clearAdd が使った番号は、もう使わない
        assert d == before, q
    db.import_dict({"collections": {"c": {"data": [{"q": 1}], "serialNum": 0}}})
    n = db.commit_id
    add(db, {"a": 5})
    r = db.undo(UndoQuery(n))  # 後に変更があれば、丸ごとは戻せない
    assert not r.is_success and "changed a whole collection" in r.error_message and r.conflicts[0]["commitId"] == n + 1
    assert db.undo(UndoQuery(n + 1)).is_success and db.undo(UndoQuery(n)).is_success and data(db) == before["collections"]["c"]["data"]


def test_undo_ignores_later_commits_that_changed_nothing(db):
    """後の確定で中身が変わっていなければ、「後から変更された」とは言わない。言うと、どちらも取り消せなくなる。"""
    add(db, {"a": 1})
    db.execute_query(B.clear(target="c").build())
    n = db.commit_id
    db.execute_query(B.clear(target="c").build())
    db.execute_query(B.clear_add(target="c", raw_add_data=[]).build())
    assert not db.undo(UndoQuery(n + 1)).is_success or data(db) == []
    assert db.undo(UndoQuery(n)).is_success and data(db) == [{"id": 0, "a": 1}]


def test_undo_after_undos_in_another_order(db):
    """追加と削除を、追加、削除の順に取り消すと、削除した要素だけが残る。それを、変更が無いとみなさない。"""
    add(db, {"a": 0})
    assert db.undo(UndoQuery(1)).is_success and data(db) is None
    add(db, {"a": 1}, {"a": 2})
    db.execute_query(B.delete(target="c", query_node=FieldEquals("a", 1)).build())
    assert db.undo(UndoQuery(3)).is_success and db.undo(UndoQuery(4)).is_success and [d["a"] for d in data(db)] == [1]
    r = db.undo(UndoQuery(2))
    assert not r.is_success and "changed again later" in r.error_message and r.conflicts[0]["commitId"] == 6
    assert [d["a"] for d in data(db)] == [1]


def test_undo_that_is_not_possible(db):
    db.create_index("c", "a")
    add(db, {"a": 1})
    for n, why in ((1, "did not change any item"), (9, "does not exist")):
        r = db.undo(UndoQuery(n))
        assert not r.is_success and why in r.error_message
    db.purge_history()
    r = db.undo(UndoQuery(2))
    assert not r.is_success and "purged" in r.error_message
    patch(db, FieldEquals("id", 0), FieldUpdate(F.set_, "a", 1))  # 値が変わらない更新
    r = db.undo(UndoQuery(3))
    assert not r.is_success and "already have" in r.error_message


def test_undo_does_not_reuse_the_numbers_of_items(db):
    """作り直したコレクションで、別の要素を取り消しの対象と取り違えない。"""
    add(db, {"a": 1})
    n = add(db, {"a": 2})
    db.execute_query(B.delete(target="c", query_node=FieldEquals("a", 2)).build())
    db.execute_query(B.remove_collection(target="c").build())
    assert db.undo(UndoQuery(db.commit_id)).is_success
    add(db, {"a": 7})
    assert db.undo(UndoQuery(3)).is_success
    assert [d["a"] for d in data(db)] == [1, 2, 7] and [d["id"] for d in data(db)] == [0, 1, 2]
    assert db.undo(UndoQuery(n)).is_success and [d["a"] for d in data(db)] == [1, 7]
    db.compact(full=True)
    assert [d["a"] for d in data(db)] == [1, 7] and db.verify() == []


# ---------------------------------------------------------------- 権限
def test_permissions_of_the_extra_queries(db):
    add(db, {"k": 1})
    P = lambda *t: {"c": Permission(list(t))}
    ok = lambda q, *t, h=False: db.execute_query_object(q, P(*t), allow_history=h).is_success
    up = [FieldUpdate(F.set_, "v", 1)]
    q = B.patch("c", FieldEquals("k", 1), up).build()
    assert ok(q, T.patch) and not ok(q, T.update, T.updateOne, T.patchOne)
    q = B.patch_one("c", FieldEquals("k", 1), up).build()
    assert ok(q, T.patchOne) and not ok(q, T.update, T.updateOne, T.patch)
    q = B.upsert("c", [{"k": 1}], ["k"]).build()
    assert ok(q, T.upsert) and not ok(q, T.update, T.add)
    q = B.search_text("c", "x").build()
    assert ok(q, T.searchText) and not ok(q, T.search, T.searchOne, T.getAll)
    q = HistoryQuery("c")
    assert ok(q, T.search, h=True) and not ok(q, T.search) and not ok(q, T.update, h=True)
    assert not ok(HistoryQuery(), T.search, h=True)  # 全てのコレクションの履歴は見せない
    deny = {"c": Permission([T.search], deny_regex=True)}
    for node, expected in ((FieldEquals("k", 1), True), (NotNode(FieldMatchesRegex("k", "1")), False)):
        for q in (HistoryQuery("c", item_node=node), B.search("c", node).build()):
            assert db.execute_query_object(q, deny, allow_history=True).is_success == expected
            assert ok(q, T.search, h=True)
    n = 2
    assert not ok(UndoQuery(n), T.search, T.update) and not ok(UndoQuery(n), T.search, T.add, h=True)
    assert ok(UndoQuery(n), T.search, T.update, h=True)
    db.execute_query_object(TransactionQuery([B.add(target="c", raw_add_data=[{}]).build(), B.add(target="secret", raw_add_data=[{}]).build()]))
    assert "secret" not in json.dumps(db.execute_query_object(HistoryQuery("c"), P(T.search), allow_history=True).to_dict())
    assert not ok(UndoQuery(db.commit_id), T.search, T.delete, h=True)


# ---------------------------------------------------------------- 0.5.0 で直した弱い点
def test_only_the_changed_part_of_a_large_item_is_written(tmp_path):
    rows = [{"n": i, "t": "あ" * 10} for i in range(2000)]
    with DeltaTraceDiskDatabase(tmp_path / "db", compaction="manual") as db:
        add(db, {"rows": rows, "v": 0}, {"rows": [], "v": 0})
        db.create_index("c", "v")
        patch(db, FieldEquals("id", 1), FieldUpdate(F.append_, "rows", values=[1]))
        db.compact()
        assert db._e.manifest["format"] == 1  # 小さな要素は、これまでの形で書く
        size = db.stats()["log_bytes"]
        for i in range(50):
            r = patch(db, FieldEquals("v", i), FieldUpdate(F.append_, "rows", values=[{"n": i}]), FieldUpdate(F.increment_, "v", 1),
                      cause=cause(), return_data=True)
            assert r.update_count == (2 if i == 0 else 2) and len(r.result[0]["rows"]) == 2001 + i
            r.result[0]["rows"].clear()  # 返したものを書き換えられても、影響しない
        assert db.stats()["log_bytes"] - size < 50 * 1500
        want = [{"id": 0, "rows": rows + [{"n": i} for i in range(50)], "v": 50},
                {"id": 1, "rows": [1] + [{"n": i} for i in range(50)], "v": 50}]
        assert data(db) == want and db.verify() == []
    with DeltaTraceDiskDatabase(tmp_path / "db", compaction="manual") as db:
        assert data(db) == want
        n = db.commit_id
        c = db.search_history(HistoryQuery("c", item_node=FieldEquals("id", 0), with_changes=True, limit=1)).commits[0]
        assert c["changes"][0]["after"] == want[0] and c["operations"][0]["updated"] == 2
        assert len(c["changes"][0]["before"]["rows"]) == 2049
        assert db.undo(UndoQuery(n - 10)).conflict_count == 2  # v は、後の確定も変えている
        patch(db, FieldEquals("id", 0), FieldUpdate(F.append_, "rows", values=["x"]))
        patch(db, FieldEquals("id", 0), FieldUpdate(F.append_, "rows", values=["y"]))
        assert db.undo(UndoQuery(n + 1)).is_success  # 後から加わったものは残る
        want[0]["rows"].append("y")
        assert data(db) == want
        db.restore_to(tmp_path / "r", commit_id=n - 25)
        db.compact(full=True)
        assert data(db) == want and db._e.manifest["format"] == 4
        assert db.execute_query(B.search(target="c", query_node=FieldEquals("v", 50)).build()).hit_count == 2
    with DeltaTraceDiskDatabase(tmp_path / "r") as db:
        assert len(data(db)[0]["rows"]) == 2025


def test_a_large_item_is_rewritten_when_the_changes_grow(tmp_path):
    """変更を重ね続けても、読む手間が増え続けない。"""
    with DeltaTraceDiskDatabase(tmp_path / "db", compaction="manual", sync=False) as db:
        add(db, {"rows": ["x" * 100] * 50})
        for i in range(300):
            patch(db, FieldEquals("id", 0), FieldUpdate(F.append_, "rows", values=["y" * 50]))
            v = db._e.state.cols["c"].layers[-1].rows[1]
            assert type(v) is bytes or v.extra <= v.size
        assert data(db)[0]["rows"] == ["x" * 100] * 50 + ["y" * 50] * 300


def test_undo_of_an_append_keeps_what_was_appended_later(db):
    add(db, {"l": [1]}, {"n": None})
    a = db.execute_query(B.patch("c", FieldGreaterThanOrEqual("id", 0), [FieldUpdate(F.append_, "l", values=[2, 3])]).build()) and db.commit_id
    patch(db, FieldGreaterThanOrEqual("id", 0), FieldUpdate(F.append_, "l", values=[4]))
    b = db.commit_id
    assert db.undo(UndoQuery(a)).is_success
    assert [d["l"] for d in data(db)] == [[1, 4], [4]]
    patch(db, FieldEquals("id", 0), FieldUpdate(F.set_, "l", [0, 1, 4]))
    r = db.undo(UndoQuery(b))
    assert not r.is_success and [c["fields"] for c in r.conflicts] == [["l"], ["l"]]  # 加えた所より前が変わっている


def _history_answers(db):
    out = [db.search_history(HistoryQuery("c", item_node=FieldEquals("id", i), with_changes=True)).to_dict() for i in (0, 7, 19)]
    out.append(db.search_history(HistoryQuery(limit=5, with_changes=True, before_commit=40)).to_dict())
    return out + [db.search_history(HistoryQuery(commit_id=n, with_changes=True)).to_dict() for n in (1, 2, 30, 60)]


def test_history_is_the_same_without_the_index_of_the_log(tmp_path):
    """目次は控えなので、無くても、壊れていても、答えは同じ。無ければ、次の整理で作る。"""
    path = tmp_path / "db"
    with DeltaTraceDiskDatabase(path, compaction="manual") as db:
        add(db, *[{"n": 0} for _ in range(100)])
        for i in range(80):
            patch(db, FieldEquals("id", i % 20), FieldUpdate(F.increment_, "n", 1), cause=cause(f"{i} 回目"))
            if i % 25 == 24:
                db.compact()
        want = _history_answers(db)
        assert want[1]["commits"][0]["changes"] == [{"target": "c", "before": {"id": 7, "n": 3}, "after": {"id": 7, "n": 4}}]
    names = sorted(p.name for p in path.glob("*.dtx"))
    assert names == ["log-00000001.dtx", "log-00000002.dtx", "log-00000003.dtx"]
    (path / names[0]).unlink()
    (path / names[1]).write_bytes(b"x" * 50)
    (path / names[2]).write_bytes((path / names[2]).read_bytes()[:-1])
    with DeltaTraceDiskDatabase(path, compaction="manual") as db:
        assert _history_answers(db) == want
        patch(db, FieldEquals("id", 0), FieldUpdate(F.increment_, "n", 1))
        db.compact()
        assert (path / names[0]).exists()
        db.purge_history()
        assert not [p for p in path.glob("*.dtx") if p.name <= "log-00000004.dtx"]


def test_loose_search_ignores_okurigana_and_long_vowels(db):
    add(db, {"t": "取り消しの手順"}, {"t": "予約の取消"}, {"t": "打合せの記録"}, {"t": "サーバの設定"}, {"t": "消しゴム"}, {"t": "無関係"})
    find = lambda s: [d["id"] for d in db.execute_query(B.search_text("c", s).build()).result]
    assert find("取消") == [1, 0] and find("取り消し")[:2] == [0, 1] and find("打ち合わせ")[0] == 2 and find("サーバー") == [3]
    r = db.execute_query(B.search_text("c", "undo|取消|キャンセル").build())
    assert [d["id"] for d in r.result] == [1, 0] and r.scores == [1.0, 0.9]
    db.execute_query(B.patch("c", FieldEquals("id", 5), [FieldUpdate(F.set_, "x", 1)], cause=cause("undo を直した")).build())
    assert len(db.search_history(HistoryQuery(text="取消|undo")).commits) == 1
    assert not db.search_history(HistoryQuery(text="取消|redo")).commits


def test_the_signs_of_blocks_do_not_change_the_results():
    r = random.Random(2)
    chars = "取り消し打合せ見直すサーバーab1 。森"
    make = lambda n: "".join(r.choice(chars) for _ in range(r.randrange(n)))
    skipped = 0
    for _ in range(3000):
        docs = [make(12) for _ in range(r.randrange(1, 4))]
        ws = _text.words("|".join(make(6) for _ in range(r.randrange(1, 3))) + " " + make(6))
        one, joined = _text.normalize_all(docs)
        for w in ws:
            m = [w.match(d) for d in one]
            assert (w.match_all(one, joined) or [0.0] * len(one)) == m
            assert not any(m) or _text.may_match([w], _text.signature(joined))
            skipped += not _text.may_match([w], _text.signature(joined))
    assert skipped > 1000


def test_blocks_without_the_words_are_skipped(tmp_path):
    path = tmp_path / "db"
    with DeltaTraceDiskDatabase(path, compaction="manual") as db:
        add(db, *[{"t": f"記録 {i}" + ("量子" if i == 2500 else "")} for i in range(5000)])
        db.compact()
        q = lambda s="量子", **k: db.execute_query(B.search_text("c", s, **k).build())
        first = q()
        assert [d["id"] for d in first.result] == [2500] and list(path.glob("*.dtt"))
        patch(db, FieldEquals("id", 10), FieldUpdate(F.set_, "t", "量子"))  # 飛ばす塊の中の、後からの変更
        patch(db, FieldEquals("id", 2500), FieldUpdate(F.set_, "t", "無い"))
        assert [d["id"] for d in q().result] == [10]
        db.compact()
        assert [d["id"] for d in q().result] == [10] and q(text_fields=["x"]).hit_count == 0
    for p in path.glob("*.dtt"):
        p.write_bytes(p.read_bytes()[:-3])
    with DeltaTraceDiskDatabase(path, compaction="manual") as db:
        assert q().scores == [1.0] and q(query_node=FieldLessThan("id", 5)).hit_count == 0
        db.purge_history()
        assert not list(path.glob("*.dtt"))


def test_a_damaged_sidecar_does_not_change_the_results(tmp_path):
    """.dtx と .dtt のどのビットが反転しても、見つけて捨てる。"""
    r, path, copy = random.Random(3), tmp_path / "db", tmp_path / "copy"
    answers = lambda d: [d.search_history(HistoryQuery("c", item_node=FieldEquals("id", 3), with_changes=True)).to_dict(),
                         [d.execute_query(B.search_text("c", s).build()).to_dict() for s in ("量子", "無い")]]
    with DeltaTraceDiskDatabase(path, compaction="manual", sync=False) as db:
        add(db, *[{"t": f"記録 {i}" + ("量子" if i == 1500 else ""), "n": 0} for i in range(2000)])
        for i in range(60):
            patch(db, FieldEquals("id", i % 6), FieldUpdate(F.increment_, "n", 1))
            if i % 30 == 29:
                db.compact()
        want = answers(db)
        assert answers(db) == want
    names = [p.name for p in path.iterdir() if p.suffix in (".dtx", ".dtt")]
    assert {n[-4:] for n in names} == {".dtx", ".dtt"}
    for i in range(80):
        shutil.rmtree(copy, ignore_errors=True)
        shutil.copytree(path, copy)
        p = copy / names[i % len(names)]
        b = bytearray(p.read_bytes())
        pos = r.randrange(min(len(b), 40) if i % 2 else len(b))  # 見出しは念入りに
        b[pos] ^= 1 << r.randrange(8)
        p.write_bytes(b)
        with DeltaTraceDiskDatabase(copy, compaction="manual", sync=False) as db:
            assert answers(db) == want, (p.name, pos)


def test_last_change(db):
    add(db, {"a": 1}, {"a": 1})
    assert patch(db, FieldEquals("id", 1), FieldUpdate(F.set_, "a", 2), cause=cause("直した", "bob")).is_success
    c = db.last_change("c", FieldEquals("id", 1))
    assert c["commitId"] == 2 and c["cause"]["who"]["id"] == "bob" and db.last_change("c", FieldEquals("id", 0))["commitId"] == 1
    assert db.last_change("c", FieldGreaterThan("id", -1)) is None and db.last_change("none", FieldEquals("id", 1)) is None
    db.purge_history()
    assert db.last_change("c", FieldEquals("id", 1)) is None


# ---------------------------------------------------------------- 古い版との関係
def test_the_format_changes_only_when_it_is_needed(tmp_path):
    with DeltaTraceDiskDatabase(tmp_path / "db", compaction="manual") as db:
        add(db, {"a": 1})
        patch(db, FieldEquals("id", 0), FieldUpdate(F.set_, "a", 2))
        db.undo(UndoQuery(db.commit_id))  # 更新と追加の取り消しは、これまでの形式で書ける
        db.undo(UndoQuery(add(db, {"a": 5})))
        db.compact()
        assert db._e.manifest["format"] == 1
        db.execute_query(B.delete(target="c", query_node=FieldEquals("id", 0)).build())
        db.undo(UndoQuery(db.commit_id))
        db.compact()
        assert db._e.manifest["format"] == 3


def test_kept_files_are_released(db, tmp_path):
    """履歴を調べた後に、開いたファイルが残らない。"""
    import gc
    import os
    add(db, {"a": 1})
    db.create_savepoint()
    count = lambda: gc.collect() and 0 or len(os.listdir("/proc/self/fd")) if os.path.exists("/proc/self/fd") else 0
    db.search_history(HistoryQuery(with_changes=True))
    n = count()
    for _ in range(20):
        db.search_history(HistoryQuery("c", item_node=FieldEquals("a", 1), with_changes=True))
    assert count() <= n


def test_undo_permissions_no_leak_or_bypass(db):
    from delta_trace_db import EnumQueryType as T, Permission
    add(db, {"ssn": "123-45-6789", "role": "user"}, target="secret")
    assert db.execute_query(B.update(target="secret", query_node=FieldEquals("id", 0),
                                     override_data={"role": "admin"}, cause=cause("promote", "root")).build()).is_success
    assert db.execute_query(B.update(target="secret", query_node=FieldEquals("id", 0),
                                     override_data={"role": "owner"}, cause=cause("owner-change", "root")).build()).is_success
    # 権限ゼロで衝突コミットの取り消しを試みても、要素や原因が漏れない
    r = db.undo(UndoQuery(2), collection_permissions={}, allow_history=True)
    assert not r.is_success and r.error_message == "Operation not permitted." and r.conflicts == []
    assert "123-45-6789" not in json.dumps(r.to_dict()) and "secret" not in json.dumps(r.to_dict())
    # 全体変更（clear）の衝突も漏れない
    assert db.execute_query(B.clear(target="secret", cause=cause("wipe", "root")).build()).is_success
    add(db, {"ssn": "999"}, target="secret")
    r = db.undo(UndoQuery(4), collection_permissions={}, allow_history=True)
    assert not r.is_success and r.error_message == "Operation not permitted." and r.conflicts == []
    # 空コレクション作成の取り消しで、権限なしに drop できない
    db.execute_query(B.add(target="empty_col", raw_add_data=[], must_affect_at_least_one=False).build())
    c_empty = db.commit_id
    assert not db.undo(UndoQuery(c_empty), collection_permissions={}, allow_history=True).is_success
    assert "empty_col" in db.collection_names
    # removeCollection 権限なしでは、作成コミットの取り消しでコレクションを削除できない
    add(db, {"k": 1}, target="owned")
    c_owned = db.commit_id
    no_rm = {"owned": Permission([T.search, T.delete])}
    assert not db.undo(UndoQuery(c_owned), collection_permissions=no_rm, allow_history=True).is_success
    assert "owned" in db.collection_names
    with_rm = {"owned": Permission([T.search, T.delete, T.removeCollection])}
    assert db.undo(UndoQuery(c_owned), collection_permissions=with_rm, allow_history=True).is_success
    assert "owned" not in db.collection_names
    # 空コレクションの clear(reset_serial=True) 取り消しで、権限なしに連番を変えられない
    add(db, {"k": 1}, target="ser")
    assert db.execute_query(B.delete(target="ser", query_node=FieldEquals("k", 1)).build()).is_success
    assert db.execute_query(B.clear(target="ser", reset_serial=True, must_affect_at_least_one=False).build()).is_success
    c_clear = db.commit_id
    assert db.collection_to_dict("ser")["serialNum"] == 0
    assert not db.undo(UndoQuery(c_clear), collection_permissions={"ser": Permission([T.search])}, allow_history=True).is_success
    assert db.collection_to_dict("ser")["serialNum"] == 0


def test_history_permissions_no_cross_collection_leak(db):
    from delta_trace_db import EnumQueryType as T, Permission
    db.execute_query_object(TransactionQuery([
        B.add(target="secret", raw_add_data=[{"v": 1}], cause=cause("TOP_SECRET_WHY", "admin")).build(),
        B.add(target="public", raw_add_data=[{"v": 2}]).build(),
    ]))
    perms = {"public": Permission([T.search])}
    # secret 側の Cause を検索オラクルとしてヒットさせない
    r = db.search_history(HistoryQuery("public", text="TOP_SECRET_WHY"), perms, allow_history=True)
    assert r.is_success and r.commits == []
    r = db.search_history(HistoryQuery("public"), perms, allow_history=True)
    assert r.is_success and len(r.commits) == 1
    assert "TOP_SECRET_WHY" not in json.dumps(r.to_dict()) and "secret" not in json.dumps(r.to_dict())
    # copyCollection で secret から複製した先を調べても、コピー元名が漏れない
    db.execute_query(B.copy_collection(target="secret", copy_to="pub_copy").build())
    r = db.search_history(HistoryQuery("pub_copy"), {"pub_copy": Permission([T.search])}, allow_history=True)
    assert r.is_success and "secret" not in json.dumps(r.to_dict())


def test_history_tracker_multi_op_transactions(db):
    # 1) 未存在コレクションに add(不一致) + update(一致) を1トランザクションで実行
    db.execute_query_object(TransactionQuery([
        B.add(target="orders", raw_add_data=[{"id": 1, "status": "draft"}]).build(),
        B.update(target="orders", query_node=FieldEquals("id", 1), override_data={"status": "paid"}).build(),
    ]))
    r = db.search_history(HistoryQuery("orders", item_node=FieldEquals("status", "paid"), with_changes=True))
    assert r.is_success and len(r.commits) == 1
    assert r.commits[0]["changes"][0]["before"] is None
    assert r.commits[0]["changes"][0]["after"]["status"] == "paid"
    # 2) 大要素への patch(一致) + delete を1トランザクションで実行
    add(db, {"status": "draft", "tags": ["a"], "pad": "x" * 5000}, target="big")
    assert db.execute_query_object(TransactionQuery([
        B.patch("big", FieldEquals("id", 0), [FieldUpdate(F.set_, "status", "paid")]).build(),
        B.delete(target="big", query_node=FieldEquals("id", 0)).build(),
    ])).is_success
    r = db.search_history(HistoryQuery("big", item_node=FieldEquals("status", "paid"), with_changes=True))
    assert r.is_success and len(r.commits) == 1 and r.commits[0]["changes"][0]["after"] is None
    # 3) 大要素への2回 patch で二重適用されない
    add(db, {"status": "draft", "tags": ["a"], "pad": "y" * 5000}, target="big2")
    assert db.execute_query_object(TransactionQuery([
        B.patch("big2", FieldEquals("id", 0), [FieldUpdate(F.set_, "status", "paid")]).build(),
        B.patch("big2", FieldEquals("id", 0), [FieldUpdate(F.append_, "tags", values=["b"])]).build(),
    ])).is_success
    r = db.search_history(HistoryQuery("big2", item_node=FieldEquals("status", "paid"), with_changes=True))
    assert r.is_success and len(r.commits) == 1
    assert r.commits[0]["changes"][0]["after"]["tags"] == ["a", "b"]


def test_dry_run_and_patch_do_not_corrupt_grown_or_share_nested(tmp_path):
    import threading
    from delta_trace_db import DryRunQuery
    with DeltaTraceDiskDatabase(tmp_path / "db", compaction="manual") as db:
        add(db, {"nested": {"x": 1}, "v": 0, "pad": "a" * 5000}, target="a")
        # Grown を作り、別コレクションへ複製して同じ Grown を共有させる
        assert db.execute_query(B.patch("a", FieldEquals("id", 0), [FieldUpdate(F.set_, "v", 1)]).build()).is_success
        assert db.execute_query(B.copy_collection(target="a", copy_to="b").build()).is_success
        # puts 経路へ落ちる大きな patch で return_data=True の戻り値を書き換えても b に影響しない
        r = db.execute_query(B.patch("a", FieldEquals("id", 0), [FieldUpdate(F.set_, "pad", "b" * 5000)], return_data=True).build())
        assert r.is_success
        r.result[0]["nested"]["x"] = 999
        assert data(db, "b")[0]["nested"]["x"] == 1
        # dry_run と本番 patch の並行実行で dry_run の変更が本番に混入しない
        assert db.execute_query(B.patch("a", FieldEquals("id", 0), [FieldUpdate(F.set_, "v", 2)]).build()).is_success
        stop = threading.Event()
        dry_q = DryRunQuery(B.patch("a", FieldEquals("id", 0), [FieldUpdate(F.set_, "dry_leak", True)]).build())

        def runner():
            while not stop.is_set():
                db.execute_dry_run(dry_q)

        t = threading.Thread(target=runner)
        t.start()
        try:
            for i in range(3, 40):
                assert db.execute_query(B.patch("a", FieldEquals("id", 0), [FieldUpdate(F.set_, "v", i)]).build()).is_success
        finally:
            stop.set()
            t.join()
        got = data(db, "a")[0]
        assert "dry_leak" not in got and got["v"] == 39


def test_crafted_dtx_and_query_edge_cases(tmp_path):
    import os
    import struct
    import zlib
    from delta_trace_db_disk import _format as fmt, _logindex
    with DeltaTraceDiskDatabase(tmp_path / "db", compaction="manual") as db:
        add(db, {"k": 1}, target="c")
        db.compact()
        # 1) 巨大な展開になる細工された .dtx（zlib ボム）は破棄され、ログから正しく読める
        bomb = zlib.compress(bytes(50 << 20))
        head = fmt.encode_json({"first": 1, "size": os.path.getsize(tmp_path / "db" / "log-00000001.dtl"),
                                "ops": 1, "undos": [], "frames": [0, len(bomb)], "starts": [0, len(bomb)], "names": {}})
        body = head + bomb
        raw = _logindex._HEAD.pack(_logindex.MAGIC, _logindex._crc(len(head), body), len(head)) + body
        (tmp_path / "db" / "log-00000001.dtx").write_bytes(raw)
        assert _logindex.LogIndex.load(str(tmp_path / "db" / "log-00000001.dtx"),
                                       os.path.getsize(tmp_path / "db" / "log-00000001.dtl")) is None
        r = db.search_history(HistoryQuery("c"))
        assert r.is_success and len(r.commits) == 1
        # 2) DB フォルダ内に無関係な log-*.dtl があっても compact / stats が落ちない
        (tmp_path / "db" / "log-bad.dtl").write_bytes(b"")
        (tmp_path / "db" / "log-0000000².dtl").write_bytes(b"")
        db.compact()
        assert db.stats()["commit_id"] == 1
        # 3) 巨大な limit でも OverflowError にならない
        r = db.search_history(HistoryQuery("c", item_node=FieldEquals("k", 1), limit=10**30))
        assert r.is_success and len(r.commits) == 1
    # 4) HistoryQuery の日付範囲外と max_changes=None は ValueError
    with pytest.raises(ValueError):
        HistoryQuery.from_dict({"since": "0001-01-01T00:00:00+09:00"})
    with pytest.raises(ValueError):
        HistoryQuery(max_changes=None)


def test_copy_with_damaged_or_missing_savepoint(tmp_path):
    from delta_trace_db_disk import CorruptedError
    with DeltaTraceDiskDatabase(tmp_path / "db", compaction="manual") as db:
        add(db, {"k": 1}, target="c")
        sp = tmp_path / "db" / "savepoint-0.dts"
        sp.write_bytes(b"broken")
        with pytest.raises(CorruptedError):
            db.backup(tmp_path / "b1")
        with pytest.raises(CorruptedError):
            db.restore_to(tmp_path / "r1", commit_id=1)
        sp.unlink()
        with pytest.raises(CorruptedError):
            db.restore_to(tmp_path / "r2", commit_id=1)
