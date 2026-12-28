# coding: utf-8
"""
コマンド。

    python -m delta_trace_db_disk --db フォルダ 命令 ...

フォルダは、環境変数 DTDB_PATH でも指定できる。
"""
import argparse
import getpass
import json
import os
import signal
import sys
import threading
import time
from typing import Any, Dict, List, Optional

from delta_trace_db_disk._files import WINDOWS
from delta_trace_db_disk._server import Client, LocalServer, bridge
from delta_trace_db_disk._tools import LEVELS
from delta_trace_db_disk.errors import DiskDatabaseError


def _value(s: str) -> Any:
    """JSON として読めれば JSON、読めなければ文字列。"""
    try:
        return json.loads(s)
    except ValueError:
        return s


def _pairs(items: List[str], lists: bool = False) -> Dict[str, Any]:
    """field=value の並び。lists では、同じフィールドを何度も書くと、値が並ぶ。"""
    out: Dict[str, Any] = {}
    for x in items:
        k, eq, v = x.partition("=")
        if not eq:
            raise ValueError(f'"{x}" must be field=value.')
        v = _value(v)
        if lists:
            out.setdefault(k, []).extend(v if isinstance(v, list) else [v])
        elif k in out:
            raise ValueError(f"{k} is given twice.")
        else:
            out[k] = v
    return out


def _json(s: str) -> Any:
    if s == "-":
        s = sys.stdin.buffer.read().decode("utf-8-sig")  # Windows の PowerShell は、先頭に BOM を付けることがある
    try:
        return json.loads(s)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"not valid JSON: {e}") from None


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dtdb", description="Use a delta_trace_db_disk database from the command line.")
    p.add_argument("--db", default=os.environ.get("DTDB_PATH"), help="the database directory (or set DTDB_PATH)")
    p.add_argument("--as", dest="actor", default=os.environ.get("DTDB_ACTOR"), metavar="NAME",
                   help="who you are, saved in the history (or set DTDB_ACTOR). ai:NAME, human:NAME or system:NAME")
    p.add_argument("--level", choices=LEVELS, default="write", help="what this connection may do")
    sub = p.add_subparsers(dest="command", required=True)

    def add(name, help_):
        return sub.add_parser(name, help=help_)

    def condition(c):
        c.add_argument("-w", "--where", action="append", metavar="FIELD=VALUE", help="the field must be equal")
        c.add_argument("-c", "--condition", type=_json, metavar="JSON", help="other conditions")

    add("overview", "list the collections and the latest changes")
    c = add("find", "find items")
    c.add_argument("collection")
    c.add_argument("text", nargs="?")
    condition(c)
    c.add_argument("--sort")
    c.add_argument("--fields", type=lambda s: s.split(","))
    c.add_argument("--limit", type=int)
    c.add_argument("--offset", type=int)
    c.add_argument("--max-bytes", type=int)
    c = add("save", "add items, or update them with --match")
    c.add_argument("collection")
    c.add_argument("items", type=_json, help="an item or a list of items in JSON, or - to read it from stdin")
    c.add_argument("--match", dest="match_keys", type=lambda s: s.split(","))
    c.add_argument("--why", required=True)
    c = add("patch", "change parts of an item")
    c.add_argument("collection")
    condition(c)
    for k in ("set", "increment", "append", "append-unique", "remove-values"):
        c.add_argument("--" + k, action="append", metavar="FIELD=VALUE")
    c.add_argument("--remove", action="append", metavar="FIELD")
    c.add_argument("--many", action="store_true", default=None)
    c.add_argument("--why", required=True)
    c = add("delete", "delete items")
    c.add_argument("collection")
    condition(c)
    c.add_argument("--many", action="store_true", default=None)
    c.add_argument("--why", required=True)
    c = add("history", "show who changed what, when and why")
    c.add_argument("collection", nargs="?")
    c.add_argument("-w", "--where", action="append", metavar="FIELD=VALUE")
    for k in ("text", "who", "since", "until"):
        c.add_argument("--" + k)
    c.add_argument("--commit", type=int)
    c.add_argument("--before-commit", type=int)
    c.add_argument("--changes", action="store_true", default=None)
    c.add_argument("--limit", type=int)
    c = add("undo", "undo one commit")
    c.add_argument("commit", type=int)
    c.add_argument("--by-others", action="store_true", default=None)
    c.add_argument("--skip-conflicts", action="store_true", default=None)
    c.add_argument("--why", required=True)
    c = add("query", "run a DeltaTraceDB query in JSON")
    c.add_argument("query", type=_json)
    c.add_argument("--why")
    add("mcp", "serve MCP on stdin and stdout, for AI applications")
    add("stop", "stop the server of this database")
    c = add("serve", "open the database and wait for the other commands")
    c.add_argument("--idle-exit", type=int, default=0, metavar="SECONDS", help="stop after this time without connections")
    return p


def _serve(path: str, level: str, idle_exit: int) -> None:
    from delta_trace_db_disk.database import DeltaTraceDiskDatabase
    done = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT, *([signal.SIGBREAK] if WINDOWS else [])):
        signal.signal(s, lambda *_: done.set())
    with DeltaTraceDiskDatabase(path) as db:
        server = LocalServer(db, level)
        server.stop_requested = done
        with server:
            while not done.wait(0.5):
                if idle_exit and not server.connections and time.monotonic() - server.idle_since > idle_exit:
                    break


def main(argv: Optional[List[str]] = None) -> int:
    for f in (sys.stdout, sys.stderr):
        if WINDOWS and not f.isatty():  # ファイルや他のプログラムに渡すときも UTF-8 にする
            f.reconfigure(encoding="utf-8")
    a = _parser().parse_args(argv)
    try:
        if not a.db:
            raise ValueError("Specify the database with --db or DTDB_PATH.")
        if a.command == "serve":
            _serve(a.db, a.level, a.idle_exit)
            return 0
        kind, _, name = (a.actor or "").rpartition(":")
        mcp = a.command == "mcp"
        hello = {"actor": name or ("ai" if mcp else getpass.getuser()), "level": a.level,
                 "actor_type": kind or ("ai" if mcp or name else "human"), "source": "mcp" if mcp else "command"}
        client = Client(a.db, hello)
        if a.command == "stop":
            client.stop_server()
            return 0
        if mcp:
            bridge(client, bool(name))
            return 0
        skip = ("db", "actor", "level", "command")
        args = {k: v for k, v in vars(a).items() if k not in skip and v is not None}
        for k in ("where", "set", "increment", "append", "append_unique", "remove_values"):
            if k in args:
                args[k] = _pairs(args[k], k in ("append", "append_unique", "remove_values"))
        if a.command == "save" and isinstance(args["items"], dict):
            args["items"] = [args["items"]]
        text, bad = client.call(a.command, args)
        if sys.stdout.isatty() and not bad:
            text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
        print(text, file=sys.stderr if bad else sys.stdout)
        return int(bad)
    except (ValueError, OSError, DiskDatabaseError) as e:
        print(str(e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
