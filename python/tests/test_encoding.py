# coding: utf-8
"""encode と decode を指定したデータベース。"""
import gc
import os
import shutil
import sys

import pytest

from delta_trace_db import *

import encoding
from delta_trace_db_disk import *
from delta_trace_db_disk import _coded

B = RawQueryBuilder
K = encoding.functions()
PLAIN = {"encode": None, "decode": None}  # DTDB_TEST_ENCODE を設定しているときも、変換しない


def add(db, items, target="c"):
    r = db.execute_query(B.add(target, items).build())
    assert r.is_success, r.error_message


def data(db):
    return [x["a"] for x in db.to_dict()["collections"]["c"]["data"]]


@pytest.fixture
def path(tmp_path):
    """塊、索引、書き終えたログ、書いている途中のログ、復元の起点の全てがあるデータベース。"""
    p = str(tmp_path / "db")
    with DeltaTraceDiskDatabase(p, compaction="manual", **K) as db:
        db.create_index("c", "a")
        add(db, [{"a": i, "t": f"SECRET {i} " + "x" * 50} for i in range(3000)])
        db.compact()
        add(db, [{"a": 3000, "t": "SECRET"}])
        db.compact()
        db.create_savepoint()
        add(db, [{"a": 3001, "t": "SECRET"}])
        add(db, [{"a": 3002, "t": "SECRET"}])
        db.execute_query(B.search_text("c", "SECRET 12").build())
    return p


def still_open(p):
    """p の中の、このプロセスが開いているファイル。Linux 以外では調べない。"""
    if sys.platform != "linux":
        return []
    fds = [f"/proc/self/fd/{x}" for x in os.listdir("/proc/self/fd")]
    return [os.readlink(x) for x in fds if os.path.exists(x) and os.readlink(x).startswith(p)]


def names(p, end):
    return sorted(n for n in os.listdir(p) if n.endswith(end))


def test_everything_is_converted(path, tmp_path):
    with DeltaTraceDiskDatabase(path, **K) as db:
        assert data(db) == list(range(3003)) and db.verify() == []
        assert db.execute_query(B.search("c", FieldEquals("a", 1500)).build()).hit_count == 1
        db.backup(str(tmp_path / "backup"))
        db.restore_to(str(tmp_path / "restored"), commit_id=3)
        assert len(list(db.history())) == db.commit_id
        db.export_file(str(tmp_path / "plain.json"))
    for p, n in ((path, 3003), (str(tmp_path / "backup"), 3003), (str(tmp_path / "restored"), 3001)):
        for name in os.listdir(p):
            with open(os.path.join(p, name), "rb") as f:
                b = f.read()
            assert name == "LOCK" or b[:8] == _coded.MAGIC, name
            assert b"SECRET" not in b and b"commit" not in b, name
        with DeltaTraceDiskDatabase(p, **K) as db:
            assert data(db) == list(range(n)) and db.verify() == []
    with open(tmp_path / "plain.json", encoding="utf-8") as f:
        assert "SECRET" in f.read()


def test_wrong_functions(path, tmp_path):
    before = {n: os.path.getsize(os.path.join(path, n)) for n in os.listdir(path)}
    with pytest.raises(DecodeError, match="Pass them"):
        DeltaTraceDiskDatabase(path, **PLAIN)
    with pytest.raises(DecodeError, match="key may be wrong"):
        DeltaTraceDiskDatabase(path, **encoding.functions(b"other"))
    xor = {k: lambda b: bytes(x ^ 1 for x in b) for k in ("encode", "decode")}  # 間違いに気づけない decode
    with pytest.raises(DecodeError, match="key may be wrong"):
        DeltaTraceDiskDatabase(path, **{**K, "decode": xor["decode"], "encode": xor["encode"]})
    assert before == {n: os.path.getsize(os.path.join(path, n)) for n in os.listdir(path)}
    plain = str(tmp_path / "plain")
    DeltaTraceDiskDatabase(plain, **PLAIN).close()
    with pytest.raises(DecodeError, match="without encode"):
        DeltaTraceDiskDatabase(plain, **K)
    for k in ({"encode": K["encode"], "decode": None}, {"encode": None, "decode": K["decode"]},
              {"encode": K["encode"], "decode": lambda b: b}):
        with pytest.raises(ValueError):
            DeltaTraceDiskDatabase(str(tmp_path / "new"), **k)
    assert not os.path.exists(tmp_path / "new")


@pytest.mark.parametrize("made", [K, PLAIN])
@pytest.mark.parametrize("opened", [K, PLAIN, encoding.functions(b"other")])
def test_logs_without_the_manifest_are_never_overwritten(tmp_path, made, opened):
    p = str(tmp_path / "db")
    with DeltaTraceDiskDatabase(p, **made) as db:
        add(db, [{"a": 1}])
    for name in ("MANIFEST", "savepoint-0.dts"):
        os.remove(os.path.join(p, name))
    log = os.path.join(p, "log-00000001.dtl")
    size = os.path.getsize(log)
    with pytest.raises(CorruptedError):
        DeltaTraceDiskDatabase(p, **opened)
    assert os.path.getsize(log) == size


@pytest.mark.parametrize("end", ["MANIFEST", ".dtc", ".dtl", ".dts"])
def test_damage_is_detected(path, tmp_path, end):
    for name in names(path, end):
        size = os.path.getsize(os.path.join(path, name))
        for at in {0, 9, 20, 30, 34, size // 3, size // 2, size - 1}:
            p = str(tmp_path / "copy")
            shutil.copytree(path, p)
            with open(os.path.join(p, name), "r+b") as f:
                f.seek(at)
                b = f.read(1)[0]
                f.seek(at)
                f.write(bytes([b ^ 0x10]))
            try:
                with DeltaTraceDiskDatabase(p, compaction="manual", **K) as db:
                    if not db.verify():
                        # 最後のログの最後の確定だけは、書きかけと区別できない
                        assert end == ".dtl" and db.stats()["dropped_bytes"] > 0 and data(db) == list(range(3002)), at
            except CorruptedError:
                pass
            assert still_open(p) == [], (name, at)  # Windows では、残っているとフォルダを消せない
            shutil.rmtree(p)


@pytest.mark.parametrize("wrong", [False, True])
def test_a_failing_decode_never_drops_commits(path, wrong):
    def decode(b):
        b = K["decode"](b)
        if b[:4] not in (b"DTCM", b"DTPT"):  # ログのフレームだけを読めなくする
            return b
        if not wrong:
            raise RuntimeError("no key")
        return bytes(len(b))

    log = os.path.join(path, names(path, ".dtl")[-1])
    size = os.path.getsize(log)
    with pytest.raises(DecodeError):
        DeltaTraceDiskDatabase(path, encode=K["encode"], decode=decode)
    assert os.path.getsize(log) == size
    with DeltaTraceDiskDatabase(path, **K) as db:
        assert data(db) == list(range(3003))


def test_a_torn_log_is_repaired(path):
    log = os.path.join(path, names(path, ".dtl")[-1])
    with open(log, "ab") as f:
        f.write(b"DTRC" + bytes(100))
    with DeltaTraceDiskDatabase(path, compaction="manual", **K) as db:
        assert db.stats()["dropped_bytes"] == 104 and data(db) == list(range(3003))
        add(db, [{"a": 3003}])
    with open(log, "r+b") as f:
        f.truncate(os.path.getsize(log) - 5)
    with DeltaTraceDiskDatabase(path, compaction="manual", **K) as db:
        assert data(db) == list(range(3003)) and db.verify() == []


def test_a_failing_encode_changes_nothing(tmp_path):
    fail = [False]

    def encode(b):
        if fail[0]:
            raise RuntimeError("no key")
        return K["encode"](b)

    p = str(tmp_path / "db")
    with DeltaTraceDiskDatabase(p, encode=encode, decode=K["decode"]) as db:
        add(db, [{"a": 0}])
        fail[0] = True
        with pytest.raises(WriteFailedError, match="no key"):
            db.execute_query(B.add("c", [{"a": 1}]).build())
        fail[0] = False
        add(db, [{"a": 2}])
        assert data(db) == [0, 2]
    with DeltaTraceDiskDatabase(p, **K) as db:
        assert data(db) == [0, 2] and db.verify() == [] and db.stats()["dropped_bytes"] == 0


@pytest.mark.skipif(sys.platform != "linux", reason="/proc を使う")
@pytest.mark.parametrize("k", [K, PLAIN])
def test_no_file_stays_open_after_compaction_in_a_thread(tmp_path, k):
    p = str(tmp_path / "db")
    db = DeltaTraceDiskDatabase(p, compaction="thread", **k)
    db.create_index("c", "a")
    for i in range(4):
        add(db, [{"a": i} for i in range(300)])
        db.compact()
    db.close()
    fds = [f"/proc/self/fd/{x}" for x in os.listdir("/proc/self/fd")]
    assert not [x for x in fds if os.path.exists(x) and os.readlink(x).startswith(p)]


@pytest.mark.skipif(sys.platform != "linux", reason="/proc を使う")
@pytest.mark.parametrize("damaged", [False, True])
def test_no_file_stays_open_after_a_failed_decode(path, damaged):
    """Windows では、開いたままのファイルがあると、フォルダを消せない。"""
    k = K if damaged else encoding.functions(b"other")
    if damaged:
        with open(os.path.join(path, "MANIFEST"), "r+b") as f:
            f.seek(-1, os.SEEK_END)
            b = f.read(1)[0]
            f.seek(-1, os.SEEK_END)
            f.write(bytes([b ^ 1]))
    gc.collect()
    gc.disable()  # 後で片付くだけでは足りない
    try:
        with pytest.raises(CorruptedError if damaged else DecodeError):
            DeltaTraceDiskDatabase(path, **k)
        assert still_open(path) == []
    finally:
        gc.enable()
