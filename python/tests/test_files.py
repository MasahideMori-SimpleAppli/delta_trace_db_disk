# coding: utf-8
"""OS による違い: 開いているファイルの削除と改名、書き切り、ロック、長いパス。"""
import os
import shutil
import subprocess
import sys
import threading
import time

import pytest

from delta_trace_db import *

import encoding
from delta_trace_db_disk import DatabaseLockedError, DeltaTraceDiskDatabase, DiskDatabaseError, _engine, _files

B = RawQueryBuilder
windows = pytest.mark.skipif(os.name != "nt", reason="Windows only")


def add(db, n=1, **more):
    q = B.add(target="c", raw_add_data=[{"id": -1, "t": "x" * 50, **more} for _ in range(n)], serial_key="id").build()
    assert db.execute_query(q).is_success


def write(path, data):
    with open(path, "wb") as f:
        f.write(data)


def test_a_file_can_be_read_after_it_was_removed_or_replaced(tmp_path):
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    data = bytes(range(256)) * 1000  # 改行の文字も、そのまま読める
    write(a, data)
    f = _files.ReadFile(a)
    assert _files.remove(a) and not os.path.exists(a) and _files.remove(a)
    write(a, b"new")  # 同じ名前を、すぐに使える
    assert f.read(0, len(data)) == data and f.read(10, 5) == data[10:15] and f.read(len(data) - 2, 10) == data[-2:]
    write(b, b"B")
    _files.replace_file(b, a)
    assert _files.read_file(a) == b"B" and not os.path.exists(b)
    with pytest.raises(FileNotFoundError):
        _files.ReadFile(b)
    with pytest.raises(FileNotFoundError):
        _files.replace_file(b, a)


def test_reading_from_many_threads(tmp_path):
    p = str(tmp_path / "a")
    write(p, b"".join(i.to_bytes(4, "big") for i in range(100_000)))
    f, bad = _files.ReadFile(p), []

    def work(k):
        for i in range(k, 60_000, 37):
            if f.read(i * 4, 8) != i.to_bytes(4, "big") + (i + 1).to_bytes(4, "big"):
                bad.append(i)

    ts = [threading.Thread(target=work, args=(k,)) for k in range(6)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert not bad


def test_writing_at_a_position(tmp_path):
    fd = _files.open_to_write(str(tmp_path / "a"), create=True)
    try:
        _files.write_all(fd, b"a\nb\r\nc\x1a", 0)
        _files.write_all(fd, b"XY", 3)
        os.ftruncate(fd, 6)
        _files.write_all(fd, b"\n!", 6)
        _files.sync_fd(fd)
        _files.sync_fd(fd, whole=True)
    finally:
        os.close(fd)
    assert _files.read_file(str(tmp_path / "a")) == b"a\nbXYc\n!"


def test_the_folder_can_be_moved_and_deleted_after_close(tmp_path):
    p = str(tmp_path / "db")
    db = DeltaTraceDiskDatabase(p, compaction="manual")
    db.create_index("c", "id")
    for _ in range(3):
        add(db, 500)
        db.compact()
        db.execute_query(B.search_text("c", "x").build())
        db.purge_history()
    add(db)
    n = db.commit_id
    db.close()
    assert db.commit_id == n  # 閉じたオブジェクトが残っていても、フォルダは使われていない
    if sys.platform == "linux":
        assert not [x for x in os.listdir("/proc/self/fd") if os.path.exists(f"/proc/self/fd/{x}")
                    and os.readlink(f"/proc/self/fd/{x}").startswith(p)]
    os.rename(p, p + "2")
    with DeltaTraceDiskDatabase(p + "2") as db2:
        assert db2.commit_id == n and db2.verify() == []
    shutil.rmtree(p + "2")
    assert not os.path.exists(p + "2")


def test_no_old_files_remain_while_the_database_is_open(tmp_path):
    p = str(tmp_path / "db")
    with DeltaTraceDiskDatabase(p, compaction="manual") as db:
        history = db.history()  # 読みかけの履歴があっても、古いファイルは消える
        for i in range(4):
            add(db, 300, i=i)
            db.compact()
        next(history)
        db.purge_history()
        names = os.listdir(p)
        assert len([n for n in names if n.endswith(".dtc")]) == 1 and len([n for n in names if n.endswith(".dtl")]) == 1
        assert not [n for n in names if n.endswith(".tmp")] and len(list(history)) == 3


def test_a_long_path_with_other_letters(tmp_path):
    p = str(tmp_path / ("森の データ😀" * 4) / ("n" * 120) / "db")
    if sys.platform == "darwin" and len(p) > 900:
        pytest.skip("The path is too long for macOS.")
    try:
        with DeltaTraceDiskDatabase(p) as db:
            assert db.path == p and add(db, 2000) is None
            db.compact()
            db.backup(os.path.join(os.path.dirname(p), "backup"))
            db.export_file(os.path.join(os.path.dirname(p), "e.json"))
        with DeltaTraceDiskDatabase(os.path.join(os.path.dirname(p), "backup")) as db:
            assert db.commit_id == 1 and db.verify() == []
    finally:
        shutil.rmtree(_files.long_path(str(tmp_path)) if os.name != "nt" else "\\\\?\\" + str(tmp_path), ignore_errors=True)


@pytest.mark.skipif(encoding.ON, reason=encoding.PLAIN_ONLY)
def test_the_lock_is_released_when_a_process_is_killed(tmp_path):
    p = str(tmp_path / "db")
    code = "import sys,time; from delta_trace_db_disk import *\n" \
           "d = DeltaTraceDiskDatabase(sys.argv[1]); print('open', flush=True); time.sleep(60)"
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))
    for _ in range(3):
        c = subprocess.Popen([sys.executable, "-c", code, p], stdout=subprocess.PIPE, env=env)
        assert c.stdout.readline().strip() == b"open"
        with pytest.raises(DatabaseLockedError):
            DeltaTraceDiskDatabase(p)
        c.kill()
        c.wait()
        c.stdout.close()
        DeltaTraceDiskDatabase(p).close()


def test_a_folder_that_cannot_be_locked(tmp_path):
    with pytest.raises(FileNotFoundError):
        _files.try_lock(str(tmp_path / "none"))


@pytest.mark.parametrize("code", [32, 5])
def test_files_used_by_another_program_for_a_short_time(tmp_path, monkeypatch, code):
    """Windows で、他のプログラムがファイルを短い間だけ開いているとき（エラーの番号を模擬して、どの OS でも試す）。"""
    left = [3]

    class Busy(PermissionError):
        winerror = code

    def run():
        left[0] -= 1
        if left[0] >= 0:
            raise Busy(13, "busy")
        return "done"

    assert _files.retry(run) == "done"
    left[0] = 1 << 30
    t = time.monotonic()
    with pytest.raises(PermissionError):
        _files.retry(run, .1)
    assert .1 <= time.monotonic() - t < 2
    with pytest.raises(ZeroDivisionError):
        _files.retry(lambda: 1 // 0)


@windows
def test_a_file_that_another_program_keeps_open(tmp_path):
    """消せないファイルが残っても使い続けられ、次の機会に消える。"""
    p = str(tmp_path / "db")
    with DeltaTraceDiskDatabase(p, compaction="manual") as db:
        add(db, 500)
        db.compact()
        old = [n for n in os.listdir(p) if n.endswith(".dtc")]
        with open(os.path.join(p, old[0]), "rb"):  # 削除を許さない開き方
            for _ in range(2):
                add(db, 500)
                with pytest.raises(DiskDatabaseError, match=old[0]):  # 履歴の削除だけは、消せなかったことを伝える
                    db.purge_history()
            assert old[0] in os.listdir(p) and db.verify() == []
        add(db)
        db.compact()
        assert old[0] not in os.listdir(p) and db.execute_query(B.count(target="c").build()).db_length == 1501
        with open(os.path.join(p, "MANIFEST"), "rb") as f:
            threading.Timer(.3, f.close).start()
            add(db)
            db.compact()  # 閉じられるまで待つ
        with open(os.path.join(p, "MANIFEST"), "rb"):
            add(db)
            with pytest.raises(PermissionError):
                db.compact()
        db.compact()
        assert db.verify() == [] and not [n for n in os.listdir(p) if n.endswith(".tmp")]


def test_a_compaction_that_could_not_be_installed(tmp_path, monkeypatch):
    p = str(tmp_path / "db")
    with DeltaTraceDiskDatabase(p, compaction="manual") as db:
        add(db, 500)

        def busy(*_):
            raise PermissionError(13, "busy")

        monkeypatch.setattr(_engine, "replace_file", busy)
        with pytest.raises(PermissionError):
            db.compact()
        monkeypatch.undo()
        assert not [n for n in os.listdir(p) if n.endswith((".tmp", ".dtc"))]
        add(db, 5)  # 書き込みも整理も続けられる
        db.compact()
        assert db.verify() == [] and db.execute_query(B.count(target="c").build()).db_length == 505


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_macos_writes_through_the_cache_of_the_device(tmp_path):
    fd = os.open(tmp_path, os.O_RDONLY)
    assert _files._sync_device(fd)  # フォルダにも使える
    os.close(fd)
    fd = _files.open_to_write(str(tmp_path / "a"), create=True)
    assert _files._sync_device(fd)
    os.close(fd)


def test_compaction_does_not_start_the_application_again(tmp_path, monkeypatch):
    """1つの実行ファイルにまとめたアプリでは、sys.executable はアプリ自身になる。"""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(_engine.subprocess, "Popen", None)
    with DeltaTraceDiskDatabase(tmp_path / "db", compaction="process") as db:
        add(db, 3000)
        db.compact()
        assert db.stats()["log_bytes"] < 100
