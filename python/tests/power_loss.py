# coding: utf-8
"""
電源断の模擬。

OS へのファイル操作を全て記録し、任意の時点で電源が落ちたときに起こりうるフォルダの状態を作って開く。
書き切り（fsync）を待っていない書き込みは、4096 バイトごとに残ったり消えたりする。

作成、改名、削除は、2通りの決まりで試す。
posix: フォルダの書き切りを待っていなければ、途中までしか残らない。
ntfs:  フォルダの書き切りは無い。操作は順に記録され、改名か、どれかのファイルの書き切りを待つと、そこまでが残る
       （ntfs の動きの想定で、実機で確かめたものではない）。

    python tests/power_loss.py <種> <秒数>
"""
import builtins
import collections
import logging
import os
import random
import shutil
import sys
import tempfile
import threading
import time

from delta_trace_db import *

import kill_processes as kp
from delta_trace_db_disk import CorruptedError, DeltaTraceDiskDatabase, _compact, _engine, _files, _logindex, _signs, _state

PAGE = 4096
_move = _files._windows.move if _files.WINDOWS else os.replace
MODULES = (_files, _engine, _compact, _logindex, _signs)
COMMITS = 90  # 61 回目からは、取り消しも行う


class Abandoned(BaseException):
    pass


class Recorder:
    """対象のモジュールが使う os と open を差し替え、操作を順番に記録する。"""

    def __init__(self, root: str):
        self.root = root
        self.events = []
        self.fds = {}  # fd -> inode の番号
        self.names = {}  # ファイル名 -> inode の番号
        self.next = 0
        self.at = {}  # fd -> 次に書く位置（lseek で変えたもの）
        self.lock = threading.RLock()

    def __getattr__(self, name):  # 記録の要らない関数は、本物の os に渡す
        return getattr(os, name)

    def add(self, *event):
        with self.lock:
            self.events.append(event)

    def _opened(self, path, fd, created):
        name = os.path.relpath(path, self.root)
        with self.lock:
            if created:
                self.next += 1
                self.names[name] = self.next
                self.add("create", name, self.next)
            self.fds[fd] = self.names.get(name)

    def open(self, path, flags, *a):
        with self.lock:
            fd = os.open(path, flags, *a)
            self._opened(path, fd, bool(flags & os.O_CREAT) and os.path.relpath(path, self.root) not in self.names)
            return fd

    def builtin_open(self, path, mode="r", *a, **k):
        if "w" not in mode:
            return builtins.open(path, mode, *a, **k)
        with self.lock:
            f = builtins.open(path, mode, buffering=0)
            self._opened(path, f.fileno(), True)
        return RecordedFile(self, f)

    def pwrite(self, fd, data, pos):
        with self.lock:
            if _files.WINDOWS:
                os.lseek(fd, pos, os.SEEK_SET)
            n = os.write(fd, data) if _files.WINDOWS else os.pwrite(fd, data, pos)
            self.add("write", self.fds[fd], pos, bytes(data[:n]))
            return n

    def lseek(self, fd, pos, how):  # Windows では、位置を変えてから書く
        self.at[fd] = pos
        return os.lseek(fd, pos, how)

    def write(self, fd, data):
        with self.lock:
            n = os.write(fd, data)
            self.add("write", self.fds[fd], self.at[fd], bytes(data[:n]))
            self.at[fd] += n
            return n

    def ftruncate(self, fd, size):
        with self.lock:
            os.ftruncate(fd, size)
            self.add("truncate", self.fds[fd], size)

    def fsync(self, fd):
        with self.lock:
            node = self.fds.get(fd)
            self.add("fsync", node) if node is not None else self.add("dirsync")

    fdatasync = fsync

    def replace(self, a, b):
        with self.lock:
            _move(a, b)
            a, b = (os.path.relpath(x, self.root) for x in (a, b))
            self.names[b] = self.names.pop(a)
            self.add("rename", a, b)

    def remove(self, path):
        with self.lock:
            os.remove(path)
            name = os.path.relpath(path, self.root)
            self.names.pop(name)
            self.add("remove", name)


class RecordedFile:
    def __init__(self, rec, f):
        self.rec, self.f, self.pos = rec, f, 0

    def write(self, data):
        self.pos += self.rec.pwrite(self.f.fileno(), data, self.pos)

    def flush(self):
        pass

    def fileno(self):
        return self.f.fileno()

    def close(self):
        self.f.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def crashed(events, r: random.Random, ntfs: bool):
    """記録した操作の後に電源が落ちた場合の、フォルダの中身の例を1つ作る。"""
    data, unsynced = {}, collections.defaultdict(list)
    names, waiting = {}, []

    def apply(b: bytearray, e, tear):
        if e[0] == "truncate":
            if tear and r.random() < .5:
                return
            del b[e[2]:]
            b.extend(bytes(e[2] - len(b)))
            return
        _, _, pos, new = e
        i = 0
        whole = r.random()
        while i < len(new):
            n = min(PAGE - (pos + i) % PAGE, len(new) - i)
            if not tear or whole < .3 or whole < .8 and r.random() < .6:
                if len(b) < pos + i + n:
                    b.extend(bytes(pos + i + n - len(b)))  # 長さだけが伸び、中身が無いこともある
                b[pos + i:pos + i + n] = new[i:i + n]
            i += n

    def rename(d, e):
        if e[0] == "create":
            d[e[1]] = e[2]
        elif e[0] == "remove":
            d.pop(e[1], None)
        elif e[1] in d:
            d[e[2]] = d.pop(e[1])

    for e in events:
        if e[0] in ("write", "truncate"):
            unsynced[e[1]].append(e)
        elif e[0] == "fsync":
            for x in unsynced.pop(e[1], ()):
                apply(data.setdefault(e[1], bytearray()), x, False)
        elif e[0] in ("create", "remove", "rename"):
            waiting.append(e)
        if e[0] in ("fsync", "rename") if ntfs else e[0] == "dirsync":
            for x in waiting:
                rename(names, x)
            waiting = []
    left = waiting[:r.randrange(len(waiting) + 1)]
    if not ntfs and r.random() < .3:  # 削除だけは、順番が入れ替わる場合も試す
        left = [x for x in waiting if x in left or x[0] == "remove" and r.random() < .5]
    for x in left:
        rename(names, x)
    for node, es in unsynced.items():
        for x in es:
            apply(data.setdefault(node, bytearray()), x, True)
    return {n: bytes(data.get(node, b"")) for n, node in names.items()}


def record(root: str, r: random.Random, commits: int):
    path = os.path.join(root, "db")
    os.makedirs(path)
    rec = Recorder(path)
    saved = [(m, k, getattr(m, k, None)) for m in MODULES for k in ("os", "open")]
    for m in MODULES:
        m.os, m.open = rec, rec.builtin_open
    for m in (_files, _logindex):
        m.move = rec.replace
    full, _files._sync_device = _files._sync_device, lambda fd: False  # macOS でも、記録できる fsync を使う
    _engine.PART_BYTES = r.choice([2000, 1 << 25])
    _engine.UNSYNCED_SECONDS = r.choice([.01, 1])
    _state.BIG_ROW = r.choice([1, 4096])
    sync = r.random() < .7

    def reopen():
        return DeltaTraceDiskDatabase(path, compaction="thread", compact_bytes=r.choice([2000, 10_000, 1 << 30]),
                                      sync=sync)

    def die(name):
        """プロセスが途中で落ち、OS は動き続けた場合。書き切りを待っていないファイルが残る。"""
        if threading.current_thread() is threading.main_thread() and r.random() < .02:
            raise Abandoned

    try:
        d = reopen()
        d.create_index("c1", "g")
        rec.add("ack", 1)
        _files.fail_point = die
        while d.commit_id < commits:
            try:
                k = d.commit_id + 1
                rec.add("start", k)
                assert d.execute_query_object(kp.op(k)).is_success
                rec.add("ack", k)
                x = r.random()
                if r.random() < .05:
                    d.execute_query(kp.B.search_text("c1", "あ").build())
                if x < .03:
                    d.create_savepoint()
                elif x < .06 and not kp.undoes(k + 1):
                    d.purge_history()
                elif x < .09:
                    d.compact()
                elif x < .11:  # 大きな変更を途中まで書いてから失敗させる
                    q = kp.B.add(target="c1", raw_add_data=[{"id": 0, "t": "x" * 300}] * 40).build()
                    bad = kp.B.rename_field(target="c1", rename_before="none", rename_after="n").build()
                    assert not d.execute_query_object(TransactionQuery([q, bad])).is_success
            except Abandoned:
                died = True
            else:
                died = False
            if died:
                _files.fail_point = None
                d._e.closed = True
                while d._e._running:
                    time.sleep(.001)
                os.close(d._e._fd)
                d._e._dirlock.release()
                k, d = d.commit_id, reopen()
                assert k <= d.commit_id <= k + 1
                _files.fail_point = die
        d.close()
    finally:
        _files.fail_point = None
        for m in (_files, _logindex):
            m.move = _move
        _files._sync_device = full
        for m, k, v in saved:
            if v is None:
                delattr(m, k)
            else:
                setattr(m, k, v)
    return rec.events, sync


def main(seed: int, seconds: float) -> None:
    logging.disable(logging.CRITICAL)
    r = random.Random(seed)
    count: collections.Counter = collections.Counter()
    end = time.time() + seconds
    with tempfile.TemporaryDirectory() as root:
        while time.time() < end:
            work = os.path.join(root, "work")
            shutil.rmtree(work, ignore_errors=True)
            events, sync = record(work, r, COMMITS)
            count["recorded operations"] += len(events)
            model, states = kp.Model(), {0: {}, 1: {}}
            for k in range(2, COMMITS + 1):
                model.apply(k)
                states[k] = kp.content(model.to_dict())
            special = [i + 1 for i, e in enumerate(events) if e[0] in ("rename", "remove", "create", "truncate", "dirsync")]
            for _ in range(150):
                at = r.choice(special) if r.random() < .5 else r.randrange(len(events) + 1)
                ntfs = _files.WINDOWS or r.random() < .5  # Windows では、フォルダの書き切りを行わない
                files = crashed(events[:at], r, ntfs)
                acked = max((e[1] for e in events[:at] if e[0] == "ack"), default=0)
                started = max((e[1] for e in events[:at] if e[0] == "start"), default=1)
                path = os.path.join(work, "crash")
                shutil.rmtree(path, ignore_errors=True)
                os.makedirs(path)
                for n, b in files.items():
                    with open(os.path.join(path, n), "wb") as f:
                        f.write(b)
                try:
                    with DeltaTraceDiskDatabase(path, compaction="manual") as d:
                        c = d.commit_id
                        assert (acked if sync else 0) <= c <= started, ("lost", acked, c, started)
                        assert kp.content(d.to_dict()) == states[c], ("contents", c)
                        assert d.verify() == [], d.verify()
                        count["dropped bytes"] += d.stats()["dropped_bytes"] > 0
                        if r.random() < .3:
                            kp.check_caches(d)
                        d.execute_query(kp.B.add(target="c1", raw_add_data=[{"id": 1}]).build())
                except (AssertionError, CorruptedError, OSError):
                    print("seed", seed, "at", at, "ntfs" if ntfs else "posix", events[max(at - 12, 0):at] and [
                        x[:3] if x[0] != "write" else (x[0], x[1], x[2], len(x[3])) for x in events[max(at - 12, 0):at]],
                          {n: len(b) for n, b in files.items()})
                    raise
                count["power losses, " + ("ntfs" if ntfs else "posix")] += 1
    print(dict(count))


if __name__ == "__main__":
    main(int(sys.argv[1]), float(sys.argv[2]))
