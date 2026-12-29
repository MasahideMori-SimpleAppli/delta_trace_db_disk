# coding: utf-8
"""
書き込みの途中でプロセスを強制終了し、開き直して中身を確かめる。

成功を返した変更は全て残り、途中の変更は1つも見えないことを、終了のたびに確認する。

    python tests/kill_processes.py <種> <秒数>
"""
import collections
import json
import logging
import os
import random
import signal
import subprocess
import sys
import tempfile
import threading
import time

from delta_trace_db import *

import encoding
from delta_trace_db_disk import DeltaTraceDiskDatabase, DiskDatabaseError, \
    HistoryQuery, UndoQuery, _coded, _engine, _files, _state
from delta_trace_db_disk._state import Cache

encoding.install()
B = RawQueryBuilder
POINTS = ["log_write", "log_written", "log_synced", "new_log", "frozen", "log_indexed", "compact_mid", "compact_data",
          "compact_manifest", "before_install", "installed", "collected", "purge_pinned", "purge_mid", "torn", "random",
          "random", "random", "worker"]


KILL = getattr(signal, "SIGKILL", signal.SIGTERM)  # Windows では、どちらもすぐに終わらせる


def undoes(k: int) -> bool:
    """k 回目が、直前の変更の取り消しかどうか。"""
    return k % 6 == 5 and k > 60


def op(k: int):
    """k 回目の変更。k だけで決まり、必ず1回の確定になる。"""
    r = random.Random(k)
    if undoes(k):
        return UndoQuery(k - 1)
    if k % 50 == 0:
        return B.copy_collection(target="c1", copy_to=f"copy{k}").build()
    if k % 50 == 7 and k > 50:
        return B.remove_collection(target=f"copy{k - 7}").build()
    if k % 97 == 0:
        return B.mask(target="c2", mask_fields=["t"], mask_value=f"m{k}").build()
    if k % 11 == 0:
        return B.patch("c1", FieldGreaterThanOrEqual("k", k - 40), [FieldUpdate(EnumFieldUpdateType.set_, "p", k)],
                       must_affect_at_least_one=False).build()
    items = [{"id": -1, "k": k, "g": r.randrange(9), "t": "あ" * r.randrange(60)} for _ in
             range(r.choice([1, 1, 3, 200]))]
    return TransactionQuery([
        B.add(target="c1", raw_add_data=items, serial_key="id").build(),
        *([B.add(target="c3", raw_add_data=[{"g": v} for v in (float("nan"), -float("inf"), k)]).build()] if k % 5 == 0 else []),
        B.update(target="c1", query_node=FieldEquals("g", r.randrange(9)), override_data={"u": k},
                 must_affect_at_least_one=False).build(),
        B.delete(target="c1", query_node=AndNode([FieldEquals("g", r.randrange(9)), FieldLessThan("k", k - 30)]),
                 must_affect_at_least_one=False).build(),
        B.add(target="c2", raw_add_data=[{"t": str(k)}, {"t": str(k)}], skip_duplicate_keys=["t"]).build()])


class Model:
    """インメモリ版に、直前の変更の取り消しだけを足した手本。"""

    def __init__(self):
        self.db, self.before = DeltaTraceDatabase(), None

    def apply(self, k: int) -> bool:
        if undoes(k):
            now = self.db.to_dict()
            cols = {n: {**c, "serialNum": max(c["serialNum"], now["collections"].get(n, c)["serialNum"])}
                    for n, c in self.before["collections"].items()}
            self.db = DeltaTraceDatabase.from_dict({**now, "collections": cols})
            return True
        self.before = self.db.to_dict() if undoes(k + 1) else None
        q = op(k)
        if isinstance(q, Query) and q.type is EnumQueryType.patch:  # 同じ変更を、インメモリ版にもある種類で行う
            assert all(u.type is EnumFieldUpdateType.set_ for u in q.updates)
            q = B.update(target=q.target, query_node=q.query_node, override_data={u.field: u.value for u in q.updates},
                         must_affect_at_least_one=False).build()
        return self.db.execute_query_object(q).is_success

    def to_dict(self):
        return self.db.to_dict()


def check_caches(d) -> None:
    """目次と印は、いつ落ちても、答えを変えない。"""
    c = d.commit_id
    if "c1" in d.collection_names:
        found = d.execute_query(B.search_text("c1", "あ").build()).hit_count
        assert found == sum("あ" in x.get("t", "") for x in d.collection_to_dict("c1")["data"])
    ask = lambda: [d.search_history(q).to_dict() for q in (
        HistoryQuery("c1", item_node=FieldEquals("k", c - 3), with_changes=True), HistoryQuery(limit=5, with_changes=True))]
    a = ask()
    for n in os.listdir(d.path):
        if n.endswith(".dtx"):
            os.remove(os.path.join(d.path, n))
    d._e._logs = Cache(100)
    assert a == ask()


def options(r):
    return {"compact_bytes": r.choice([3000, 20_000, 100_000])}


def child(path: str, seed: int, where: str) -> None:
    logging.disable(logging.CRITICAL)
    r = random.Random(seed)
    die = lambda: os.kill(os.getpid(), KILL)
    if where == "torn":
        left = [r.randrange(1, 30)]
        write = _coded.write_all

        def torn(fd, data, pos):
            left[0] -= 1
            if left[0] == 0:
                write(fd, data[:r.randrange(len(data))], pos)
                die()
            write(fd, data, pos)

        _coded.write_all = torn
    elif where not in ("random", "worker"):
        left = [r.randrange(1, 40 if where.startswith("log") else 4)]

        def hit(name):
            if name == where:
                left[0] -= 1
                if left[0] == 0:
                    die()

        _files.fail_point = hit
    _engine.PART_BYTES = r.choice([2000, 1 << 25])
    _state.BIG_ROW = r.choice([1, 4096])
    d = DeltaTraceDiskDatabase(path, compaction="process" if where in ("worker", "random") else "thread", **options(r))
    if "c1" not in d.list_indexes():
        d.create_index("c1", "g")  # 1回目の確定
    if where == "worker":
        def kill_worker():
            while True:
                p = d._e._proc
                if p is not None:
                    time.sleep(r.random() * .1)
                    p.kill()
                time.sleep(.001)

        threading.Thread(target=kill_worker, daemon=True).start()
    out = sys.stdout
    while True:
        k = d.commit_id + 1
        out.write(f"s{k}\n")
        out.flush()
        assert d.execute_query_object(op(k)).is_success and d.commit_id == k, k
        out.write(f"a{k}\n")
        out.flush()
        try:
            if r.random() < .01:
                d.create_savepoint()
            if r.random() < .05:
                d.execute_query(B.search_text("c1", "あ").build())
            if not undoes(k + 1) and r.random() < (.2 if where.startswith("purge") else .003):
                d.purge_history()
        except DiskDatabaseError:  # 整理用のプロセスが落ちた。本体は使い続けられる
            assert where == "worker"


def content(d):
    return {k: json.dumps([v["data"], v["serialNum"]], ensure_ascii=False) for k, v in d["collections"].items()}


def main(seed: int, seconds: float) -> None:
    r = random.Random(seed)
    logging.disable(logging.CRITICAL)
    end = time.time() + seconds
    count: collections.Counter = collections.Counter()
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "db")
        model, at = Model(), 1
        while time.time() < end:
            where = r.choice(POINTS)
            p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "child", path, str(r.randrange(1 << 30)),
                                  where], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)))
            timer = threading.Timer(.4 + (r.random() if where in ("random", "worker") else 2), p.kill)
            timer.start()
            out, err = p.communicate()
            timer.cancel()
            # Windows の終了コードは、自分で終わらせたときは KILL、外から止めたときは 1
            assert p.returncode == -KILL or os.name == "nt" and p.returncode in (KILL, 1) and not err, (where, err[-3000:])
            lines = out.split()
            started = max((int(x[1:]) for x in lines if x[0] == "s"), default=at)
            acked = max((int(x[1:]) for x in lines if x[0] == "a"), default=at)
            with DeltaTraceDiskDatabase(path, compaction="manual") as d:
                c = d.commit_id
                if c == 0:
                    assert acked <= 1 and d.to_dict()["collections"] == {}
                    continue
                assert acked <= c <= max(started, at), (where, acked, c, started)
                for k in range(at + 1, c + 1):
                    assert model.apply(k), k
                at = c
                assert content(d.to_dict()) == content(model.to_dict()), (where, c)
                assert d.verify() == [], d.verify()
                q = B.search(target="c1", query_node=FieldEquals("g", 3)).build()
                assert c < 2 or d.execute_query(q).to_dict() == model.db.execute_query(q).to_dict()
                count["dropped bytes"] += d.stats()["dropped_bytes"] > 0
                if r.random() < .5:
                    check_caches(d)
            left = [n for n in os.listdir(path) if n.endswith(".tmp")]
            if left and os.name == "nt":  # 整理用のプロセスが終わりかけで、まだ開いていることがある。次に開いたときに消える
                time.sleep(1)
                DeltaTraceDiskDatabase(path, compaction="manual").close()
                left = [n for n in os.listdir(path) if n.endswith(".tmp")]
            assert not left, left
            count[where] += 1
            count["kills"] += 1
    count["commits"] = at
    print(dict(count))


if __name__ == "__main__":
    if sys.argv[1] == "child":
        child(sys.argv[2], int(sys.argv[3]), sys.argv[4])
    else:
        main(int(sys.argv[1]), float(sys.argv[2]))
