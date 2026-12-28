# coding: utf-8
"""MCPサーバーとコマンド。本物のプロセスを起動して確かめる。"""
import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from delta_trace_db import EnumQueryType, Permission

from delta_trace_db_disk import DeltaTraceDiskDatabase, LocalServer
from delta_trace_db_disk._server import Client, runtime_dir, socket_path

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")


@pytest.fixture
def path(tmp_path, monkeypatch):
    os.chmod(tmp_path, 0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run")) if len(str(tmp_path)) < 60 else None
    (tmp_path / "run").mkdir(mode=0o700)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([SRC, *sys.path]))
    p = str(tmp_path / "db")
    yield p
    dtdb(p, "stop")


def dtdb(path, *args, input=None, actor="ann", level="write"):
    p = subprocess.run([sys.executable, "-m", "delta_trace_db_disk", "--db", path, "--as", actor, "--level", level, *args],
                       capture_output=True, text=True, input=input, timeout=60)
    return (json.loads(p.stdout) if p.stdout.startswith("{") else p.stdout) if p.returncode == 0 else p.stderr.strip()


@pytest.fixture
def call(tmp_path):
    """プロセスを分けずに、道具を直接呼ぶ。"""
    from delta_trace_db_disk._tools import Session, Tools
    with DeltaTraceDiskDatabase(tmp_path / "t", compaction="manual") as db:
        tools = Tools(db)

        def f(name, actor="ann", level="write", **args):
            text, bad = tools.call(name, args, Session(actor, level=level))
            return text if bad else json.loads(text)

        f.db, f.tools = db, tools
        yield f


# ---------------------------------------------------------------- 道具
def test_a_session_of_work(call):
    assert call("overview")["collections"] == []
    assert call("save", collection="notes", items=[{"title": "a", "body": "取り消しの設計"}, {"title": "b"}], why="残す") == {
        "commit": 1, "added": 2, "ids": [0, 1]}
    assert call("save", collection="notes", items=[{"title": "a", "done": True}, {"title": "c"}], match_keys=["title"],
                why="更新", actor="bob") == {"commit": 2, "added": 1, "updated": 1, "ids": [0, 2]}
    r = call("find", collection="notes", text="取消の設計")
    assert r["hits"] == 1 and r["items"][0]["id"] == 0 and r["items"][0]["body"] == "取り消しの設計"
    assert [d["id"] for d in call("find", collection="notes")["items"]] == [2, 1, 0]  # 新しい順
    assert [d["id"] for d in call("find", collection="notes", limit=2, offset=1)["items"]] == [1, 0]
    assert call("find", collection="notes", limit=2)["next_offset"] == 2
    assert [d["title"] for d in call("find", collection="notes", sort="title", fields=["title"])["items"]] == ["a", "b", "c"]
    assert call("find", collection="notes", condition={"type": "greaterThan", "field": "id", "value": 0})["hits"] == 2
    assert call("patch", collection="notes", where={"id": 1}, set={"o.x": 1}, append={"l": "x"}, why="追記") == {
        "commit": 3, "changed": 1, "item": {"id": 1, "title": "b"}}
    r = call("find", collection="notes", where={"id": 1})
    assert r["items"] == [{"id": 1, "title": "b", "o": {"x": 1}, "l": ["x"]}]
    assert (r["last_change"]["commit"], r["last_change"]["who"], r["last_change"]["why"]) == (3, "ann", "追記")
    h = call("history", collection="notes", where={"id": 0}, changes=True)["changes"]
    assert [(c["commit"], c["who"], c["why"]) for c in h] == [(2, "bob", "更新"), (1, "ann", "残す")]
    assert h[0]["changes"] == [{"collection": "notes", "id": 0, "changed": {"done": [None, True]}}]
    assert "made by bob" in call("undo", commit=2, why="x")
    assert call("undo", commit=2, by_others=True, why="x")["undone"] == [{"collection": "notes", "updated": 1, "deleted": 1}]
    r = call("delete", collection="notes", where={"id": 1}, why="要らない")
    assert r["deleted"] == 1 and r["items"][0]["title"] == "b"
    assert call("overview")["latest_changes"][0]["why"] == "要らない"
    r = call("query", query={"type": "aggregate", "target": "notes", "aggregations": [{"type": "count_", "alias": "n"}]})
    assert r["items"] == [{"n": 1}]


def test_errors_say_how_to_fix_them(call):
    call("save", collection="notes", items=[{"title": "a", "status": "open"}, {"title": "b", "status": "open"}], why="x")
    e = lambda *a, **k: call(*a, **k)
    assert e("find", collection="note") == 'There is no collection "note". Collections: notes.'
    assert 'Did you mean "where"' in e("find", collection="notes", were={})
    assert 'needs "why"' in e("save", collection="notes", items=[{}])
    assert '"limit" must be an integer' in e("find", collection="notes", limit="3")
    assert "2 items matched" in e("patch", collection="notes", where={"status": "open"}, set={"x": 1}, why="x")
    assert '"open"' in e("patch", collection="notes", where={"status": "opened"}, set={"x": 1}, why="x")
    assert call("find", collection="notes", where={"stat": 1})["note"].startswith("No item has the field stat.")
    assert 'Did you mean "contains_"' in e("find", collection="notes", condition={"type": "contain", "field": "a", "value": 1})
    assert 'needs "value"' in e("find", collection="notes", condition={"type": "equals", "field": "a"})
    assert "id is assigned" in e("save", collection="notes", items=[{"id": 0}], why="x")
    assert 'Did you mean "status"' in call("patch", collection="notes", where={"id": 0}, set={"staus": 1}, why="x")["note"]
    assert 'Did you mean "search"' in e("query", query={"type": "serch", "target": "notes"})
    assert '"why" is required' in e("query", query={"type": "delete", "target": "notes", "queryNode": {"type": "equals_", "field": "id", "value": 0}})
    assert "not allowed" in e("query", query={"type": "clear", "target": "notes"}, why="x")
    assert e("query", query={"type": "clear", "target": "notes"}, why="x", level="all")["updated"] == 2
    assert call.db.commit_id == 3


def test_a_connection_that_can_only_read(call):
    call("save", collection="notes", items=[{"title": "a"}], why="x")
    from delta_trace_db_disk._tools import Session
    names = {t["name"]: t["annotations"]["readOnlyHint"] for t in call.tools.list(Session(level="read"))}
    assert names == {"overview": True, "find": True, "history": True, "query": True}
    assert "only read" in call("save", collection="notes", items=[{}], why="x", level="read")
    assert "only read" in call("query", query={"type": "delete", "target": "notes"}, why="x", level="read")
    call.tools.level = "read"  # サーバーの上限は、接続の指定では上げられない
    assert "only read" in call("undo", commit=1, why="x", level="all") and call.db.commit_id == 1


def test_a_dry_run_and_warnings_from_a_query(call):
    call("save", collection="notes", items=[{"title": "a", "n": 1}, {"title": "b", "n": 2.5}, {"title": "c"}], why="x")
    q = {"type": "delete", "target": "notes", "queryNode": {"type": "lessThan", "field": "id", "value": 2}}
    r = call("query", query={"className": "DryRunQuery", "query": q})
    assert r["dry_run"] and r["would_change"][0]["deleted"] == 2 and call.db.commit_id == 1
    r = call("query", query={"className": "DryRunQuery", "query": q}, level="read")
    assert call.db.commit_id == 1, r
    r = call("query", query={"type": "search", "target": "notes", "queryNode": {"type": "equals", "field": "titel", "value": "a"}})
    assert 'Did you mean "title"?' in json.dumps(r["warnings"], ensure_ascii=False).replace('\\"', '"')
    r = call("query", query={"type": "getSchema", "target": "*"})
    assert r["items"][0]["collection"] == "notes" and call.db.commit_id == 1


def test_sorting_integers_and_floats_together(call):
    """0.5.0 は、整数と小数が混ざった項目で並べ替えると「execute_query ArgumentError」だけを返していた。"""
    call("save", collection="c", items=[{"n": 2.5}, {"n": 1}, {"n": 3}], why="x")
    assert [d["n"] for d in call("find", collection="c", sort="n")["items"]] == [1, 2.5, 3]
    assert [d["n"] for d in call("find", collection="c", sort="-n")["items"]] == [3, 2.5, 1]


def test_large_results_are_shortened(call):
    long = "前置き。" * 2000 + "ここに大事な結論がある。" + "後書き。" * 2000
    call("save", collection="notes", items=[{"t": long}, {"t": "結論"}, {"t": "x" * 9000}, {"l": list(range(5000))}], why="x")
    size = lambda r: len(json.dumps(r, ensure_ascii=False).encode())
    r = call("find", collection="notes", text="大事な結論")
    assert size(r) < 9000 and "ここに大事な結論がある" in r["items"][0]["t"] and "chars]" in r["items"][0]["t"]  # 見つかった場所を見せる
    r = call("find", collection="notes", where={"id": 3})
    assert size(r) < 9000 and r["items"][0]["l"][-1] == 4999 and "note" in r
    for q in (call("find", collection="notes", where={"id": 2}), call("query", query={"type": "getAll", "target": "notes"})):
        assert size(q) < 9500 and q["items"]
    assert len(call("find", collection="notes", where={"id": 0}, max_bytes=100000)["items"][0]["t"]) == len(long)
    # 短くした文章を、そのまま書き戻させない
    short = call("find", collection="notes", where={"id": 0})["items"][0]["t"]
    assert "shortened by find" in call("patch", collection="notes", where={"id": 0}, set={"t": short}, why="x")
    short = call("find", collection="notes", where={"id": 3})["items"][0]["l"]
    assert "shortened by find" in call("save", collection="n2", items=[{"l": short}], why="x")


def test_a_collection_with_its_own_ids(call):
    """アプリのデータには、勝手に id を付けない。"""
    call.db.import_dict({"collections": {"users": {"data": [{"uid": "u1", "name": "A"}], "serialNum": 0},
                                         "ids": {"data": [{"id": "x"}], "serialNum": 0}}})
    assert call("save", collection="users", items=[{"uid": "u2"}], why="x") == {"commit": 2, "added": 1}
    assert call("save", collection="ids", items=[{"id": "y"}], match_keys=["id"], why="x") == {"commit": 3, "added": 1, "updated": 0}
    assert call.db.to_dict()["collections"]["users"]["data"][1] == {"uid": "u2"}


def test_permissions(call):
    call("save", collection="a", items=[{"t": 1}], why="x")
    call("save", collection="b", items=[{"t": "secret"}], why="x")
    T = EnumQueryType
    call.tools.permissions = {"a": Permission([T.search, T.getAll, T.count, T.getKeys, T.add, T.update])}
    assert "secret" not in json.dumps(call("overview")) and [c["name"] for c in call("overview")["collections"]] == ["a"]
    assert "no collection" in call("find", collection="b") and "secret" not in json.dumps(call("history", collection="a"))
    assert "not permitted" in call("history") and "not permitted" in call("undo", commit=2, why="x")
    assert "not permitted" in call("query", query={"type": "getAll", "target": "b"})
    assert call("undo", commit=1, why="x") == "Operation not permitted."  # delete の権限が無い


# ---------------------------------------------------------------- プロセス
def test_commands_start_and_share_one_server(path):
    assert dtdb(path, "save", "notes", '[{"title":"a","n":0}]', "--why", "x") == {"commit": 1, "added": 1, "ids": [0]}
    out = []

    def work(name):
        for _ in range(5):
            out.append(dtdb(path, "patch", "notes", "-w", "id=0", "--increment", "n=1", "--append", f"l={name}", "--why", "数える", actor=name))

    ts = [threading.Thread(target=work, args=(n,)) for n in "abc"]
    [t.start() for t in ts], [t.join() for t in ts]
    d = dtdb(path, "find", "notes", "-w", "id=0")["items"][0]
    assert d["n"] == 15 and sorted(d["l"]) == sorted("abc" * 5) and len({r["commit"] for r in out}) == 15
    assert len(dtdb(path, "history", "--who", "b", "--limit", "9")["changes"]) == 5
    assert dtdb(path, "save", "notes", "-", "--why", "x", input='{"title": "stdin"}')["ids"] == [1]
    assert "not valid JSON" in dtdb(path, "save", "notes", "{a}", "--why", "x") and "no item" in dtdb(path, "delete", "notes", "-w", "id=9", "--why", "x").lower()
    dtdb(path, "patch", "notes", "-w", "id=1", "--append", "l=x", "--append", 'l=["y",[1]]', "--append", "m=2", "--why", "x")
    assert dtdb(path, "find", "notes", "-w", "id=1")["items"][0] == {"id": 1, "title": "stdin", "l": ["x", "y", [1]], "m": [2]}
    assert "given twice" in dtdb(path, "patch", "notes", "-w", "id=1", "--set", "a=1", "--set", "a=2", "--why", "x")
    assert os.stat(socket_path(path)).st_mode & 0o077 == 0 and os.stat(runtime_dir()).st_mode & 0o077 == 0
    with pytest.raises(Exception, match="already open"):
        DeltaTraceDiskDatabase(path)
    assert dtdb(path, "stop") == ""
    with DeltaTraceDiskDatabase(path) as db:  # 止めた後は、すぐに開ける
        assert db.verify() == [] and db.commit_id == 18
    assert "No server" in dtdb(path, "stop")


def test_commands_right_after_stop_are_not_lost(path):
    """終わりかけのサーバーにつながって、途中で切れることが無い。"""
    n = 0
    for i in range(3):
        for _ in range(i + 1):
            n += 1
            assert dtdb(path, "save", "a", "{}", "--why", "x")["commit"] == n
        ts = [threading.Thread(target=dtdb, args=(path, "stop")) for _ in range(2)]
        ts[0].start()
        n += 1
        assert dtdb(path, "save", "a", "{}", "--why", "x")["commit"] == n  # 止めている最中
        ts[0].join()
        dtdb(path, "stop")


def rpc(p, i, method, **params):
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n")
    p.stdin.flush()
    return json.loads(p.stdout.readline())


@pytest.mark.parametrize("modern", [False, True])
def test_mcp_without_an_sdk(path, modern):
    p = subprocess.Popen([sys.executable, "-m", "delta_trace_db_disk", "--db", path, "mcp"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, text=True)
    try:
        more = {}
        if modern:
            k = "io.modelcontextprotocol/"
            meta = {k + "protocolVersion": "2026-07-28", k + "clientCapabilities": {}, k + "clientInfo": {"name": "app", "version": "1"}}
            more = {"_meta": meta}
            r = rpc(p, 1, "server/discover", **more)["result"]
            assert "2026-07-28" in r["supportedVersions"] and r["resultType"] == "complete"
            r = rpc(p, 2, "tools/list", _meta={**meta, k + "protocolVersion": "2099-01-01"})
            assert r["error"]["code"] == -32022
        else:
            assert rpc(p, 1, "server/discover")["error"]["code"] == -32601  # 古い方式へ切り替えてもらう
            r = rpc(p, 1, "initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "app", "version": "1"})
            assert r["result"]["protocolVersion"] == "2025-06-18" and "tools" in r["result"]["capabilities"]
            p.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        assert len(rpc(p, 3, "tools/list", **more)["result"]["tools"]) == 8
        r = rpc(p, 4, "tools/call", name="save", arguments={"collection": "n", "items": [{"t": "森"}], "why": "試す"}, **more)
        assert r["id"] == 4 and json.loads(r["result"]["content"][0]["text"])["ids"] == [0] and r["result"]["isError"] is False
        assert rpc(p, 5, "tools/call", name="none", arguments={}, **more)["result"]["isError"] is True
        assert rpc(p, 6, "nope", **more)["error"]["code"] == -32601
        assert dtdb(path, "history")["changes"][0]["who"] == "app"  # 名前の指定が無ければ、アプリの名前
        # サーバーが落ちても、次の呼び出しで起動し直してつながる
        for line in subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True).stdout.splitlines():
            if path in line and "serve" in line:
                os.kill(int(line.split()[0]), signal.SIGKILL)
        time.sleep(.2)
        r = rpc(p, 7, "tools/call", name="find", arguments={"collection": "n"}, **more)
        assert json.loads(r["result"]["content"][0]["text"])["items"] == [{"id": 0, "t": "森"}]
    finally:
        p.stdin.close()
        assert p.wait(10) == 0


def test_a_server_inside_an_application(path):
    """アプリが開いているデータベースを、そのまま AI にも使わせる。"""
    with DeltaTraceDiskDatabase(path) as db:
        r = dtdb(path, "overview")  # サーバーを始めていなければ、理由を伝える
        assert "already open" in r
        with LocalServer(db, level="read") as s:
            c = Client(path, {"actor": "ann", "level": "all"}, start=False)
            c.connect()
            assert c.call("overview", {})[1] is False and c.call("save", {"collection": "a", "items": [{}], "why": "x"})[1] is True
            assert s.connections == 1
            c.close()
            assert "Stop that application" in dtdb(path, "stop")
        assert not os.path.exists(socket_path(path))
        assert db.execute_query_object({"className": "HistoryQuery"}).is_success
