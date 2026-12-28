# coding: utf-8
"""
Python 版と Dart 版が、同じデータベースを同時に開けないことを確かめる。

    python dart/test/cross/lock.py <Dart の driver>
"""
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
sys.path.insert(0, os.path.join(ROOT, "python", "src"))

from delta_trace_db_disk import DatabaseLockedError, DeltaTraceDiskDatabase


def main(driver: str) -> None:
    def start():
        return subprocess.Popen([driver], stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def call(p, **args):
        p.stdin.write(json.dumps(args).encode() + b"\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "db")
        opening = {"op": "open", "path": path, "sync": True, "compactBytes": 1 << 20}
        dart = start()
        with DeltaTraceDiskDatabase(path):
            r = call(dart, **opening)
            assert "DatabaseLockedException" in json.dumps(r), r
        i = call(dart, **opening)["ok"]  # 閉じた後は、すぐに開ける
        for _ in range(2):
            try:
                DeltaTraceDiskDatabase(path).close()
            except DatabaseLockedError:
                pass
            else:
                raise AssertionError("Python opened a database that Dart is using.")
        assert "ok" in call(dart, op="close", db=i)
        DeltaTraceDiskDatabase(path).close()
        assert "ok" in call(dart, **opening)
        dart.kill()  # 強制終了しても、ロックは残らない
        dart.communicate()
        DeltaTraceDiskDatabase(path).close()
    print("OK")


if __name__ == "__main__":
    main(sys.argv[1])
