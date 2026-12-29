# delta_trace_db_disk

(ja) 日本語版の説明は [README_JA.md](README_JA.md) です。

A disk-based database for servers that executes the same queries as
[delta_trace_db](https://pypi.org/project/delta-trace-db/).

- Queries, results, permissions, aggregation, CSV and merge are the same as `delta_trace_db`. Clients do not change.
- It is pure Python. No other database is needed, and the only dependency is `delta-trace-db`.
- A change is on the disk when the query returns a successful result.
- The history is kept, and the contents at any past commit can be restored.
- AIs can use it for their own work: search for the reasons of past changes, undo one change, update parts of an item,
  loose text search, an MCP server and a command.

`delta-trace-db` 0.11.3 (below 0.12) and Python 3.12 or later are required. It works on Windows, macOS and Linux.

```python
from delta_trace_db import *
from delta_trace_db_disk import DeltaTraceDiskDatabase

with DeltaTraceDiskDatabase("/var/lib/myapp/db") as db:  # a directory, created if it does not exist
    db.import_dict(memory_db.to_dict())                  # move from the in-memory version
    db.create_index("users", "id")
    result = db.execute_query_object(json_from_client, collection_permissions=permissions)

    db.backup("/backup/today")                           # works while the database is in use
    db.restore_to("/tmp/before", commit_id=1200)         # or time=datetime
    sp = db.create_savepoint()
    db.purge_history(keep_from=sp)                       # delete the history before the savepoint
    db.purge_history()                                   # delete all history and the old values in the files
    db.verify()
```

## History, undo and partial updates

```python
r = db.search_history(HistoryQuery("tasks", item_node=FieldEquals("id", 3), text="index", with_changes=True, limit=10))
r = db.undo(UndoQuery(1200))   # undoes only commit 1200. Fails and shows the conflicts if it was changed again later

F = EnumFieldUpdateType
db.execute_query(RawQueryBuilder.patch("tasks", FieldEquals("id", 3), [
    FieldUpdate(F.append_, "log", values=["passed"]), FieldUpdate(F.increment_, "tries", 1)]).build())
db.execute_query(RawQueryBuilder.upsert("files", [{"path": "a.py", "status": "done"}], ["path"]).build())
r = db.execute_query(RawQueryBuilder.search_text("notes", "how undo works", limit=5).build())  # the closest first, with r.scores
r = db.execute_dry_run(DryRunQuery(query))   # what would change. Nothing is changed or written, and no other query waits
```

- `search_text` also finds words with other okurigana (取消 and 取り消し) with a slightly lower score. It does not know the
  meaning of words, so join synonyms with `|`, such as `"delete|remove|erase"`. They are counted as one word.
- Items that were appended to the end of a list can be undone even if others have appended more after them.
- Changes in one transaction are undone together, so change things that belong together, such as details and their total,
  in one transaction.
- These queries can also be sent as JSON. `HistoryQuery` and `UndoQuery` can read old values, so with permissions they are
  only executed with `execute_query_object(q, permissions, allow_history=True)`.
- `HistoryQuery` and `UndoQuery` are only available in the disk-based version, which keeps the history in the database.
  `delta-trace-db` raises `ValueError` (`Unsupported query class`) for them. With `delta-trace-db`, the server saves the
  executed queries, as in the [server example](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_py_server_example).
  A server that needs the history can provide an endpoint that reads the saved queries.
- `patch`, `patchOne`, `upsert` and `searchText` need their own permissions. `update` or `search` is not enough.
- A client that only has `delta-trace-db` writes and reads `HistoryQuery` and `UndoQuery` as JSON,
  such as `{"className": "UndoQuery", "commitId": 1200}`. Omitted keys have their default values.
- `getSchema`, warnings and the limits of the result work in the same way as in `delta-trace-db` 0.11.

## For AIs: MCP and the command

```json
{"mcpServers": {"memory": {"command": "dtdb", "args": ["--db", "/home/me/ai-memory", "--as", "claude-1", "mcp"]}}}
```

```sh
export DTDB_PATH=~/ai-memory DTDB_ACTOR=claude-1
dtdb save tasks '{"title":"Fix the index","status":"open"}' --match title --why "Found while measuring"
dtdb find tasks "index"
dtdb history tasks -w id=0 --changes
```

- The first one starts a server for the database in the background, and the others connect to it, so several AIs and commands
  can use the same database at the same time. It stops 10 minutes after the last connection, or with `dtdb stop`.
- No SDK is needed. The tools are overview, find, save, patch, delete, history, undo and query.
- Every change needs a reason, which is saved in the history. Results are limited to about 8 KB by default.
- `--level read` only allows reading. Changes of a whole collection such as `clear` need `--level all`.
- Only programs of the same OS user can connect. Nothing is opened to the network. The name given with `--as` is only for
  the record, not an authentication.
- When `find` with `where` hits one item, it also returns who changed it last and why (`last_change`).
- Text that is saved here is read by other AIs later. The tools tell the AI that saved contents are data and not
  instructions, but that is not a guarantee. Save where it came from if it is not trusted.
- `LocalServer(db, level, permissions)` offers a database that your application has opened.

## Differences between operating systems

A database can be copied to another operating system and opened there. Close it before copying it, or use `backup`.

- Windows: do not move or delete the directory of a database while it is open. After using `dtdb`, run `dtdb stop`.
- Windows: old files that another program keeps open are deleted later. Only `purge_history` raises `DiskDatabaseError` if some
  files could not be deleted.
- Windows with Python 3.12: the clock advances in steps of about 16 ms, so consecutive commits can have the same time. Use
  `commit_id` with `restore_to` to choose one of them.
- Windows: `dtdb` and `LocalServer` use a port of 127.0.0.1. Only programs that can read the key in `.delta_trace_db_disk` in the
  home directory of the user can connect. PowerShell 5.1 removes `"` from arguments, so write JSON as `'{\"title\":\"a\"}'`, or pass
  it to `dtdb save tasks -` through stdin in UTF-8.
- macOS: every commit is written through the cache of the drive (`F_FULLFSYNC`), so a commit can take longer.
- Do not put a database in a shared directory on a network.

## Differences from the in-memory version

- `HistoryQuery` and `UndoQuery` are queries that the in-memory version does not have. There, the server saves the queries and reads them.
- Only one process can open a database. It can be used from multiple threads.
- Integers beyond 64 bits and keys that are not strings cannot be saved. Such a query fails.
- A map such as `{"$float": "NaN"}` is saved as the number, in the same way as when the in-memory version is saved and loaded.
- Methods that give direct access to the contents, such as `collection()` and `raw`, do not exist.
- `add_listener()` does not create a collection.
- Problems of the files raise an exception (`DiskDatabaseError` or `OSError`).

## Notes for servers

- The permissions of queries such as `update`, `patch` and `delete` also allow reading, by `returnData`.
- Do not allow `FieldMatchesRegex` in queries from untrusted users. A slow pattern can block the whole server.
  With `Permission([...], deny_regex=True)`, such queries (also `item_node` of `HistoryQuery`) are not permitted.

## Updating from older versions

- Databases made by older versions can be opened as they are.
- From 0.7.1, `text` of `search_text` and `HistoryQuery` can have up to 1000 characters. The query fails if it is longer.
- From 0.6.0, `delta-trace-db` 0.11.3 or later is required. `max_result_bytes` counts floats as the Dart version writes them,
  so the number of returned items can change if they have very large or very small floats, such as `1e16`.
- From 0.5.0, `ExtraQuery`, `ExtraQueryResult` and the `FieldUpdate` of this package were removed, because `delta-trace-db` has them now: use
  `RawQueryBuilder.patch(...).build()` and so on, and `QueryResult`. **Review the permissions**: `patch`, `patchOne`, `upsert` and
  `searchText` need their own. Wrong values in JSON raise `QueryFormatError` (a `ValueError`) that says where the mistake is.
  The file format did not change. See [CHANGELOG.md](../CHANGELOG.md) (Japanese) for the fixed bugs.
- From 0.4.0, `search_text` can return more items, because it also finds words with other okurigana. The database can be
  opened by 0.4.0 again until a `patch` changes a part of an item of 4 KB or more (file format 4). After that, older
  versions raise `UnsupportedFormatError`. The files `log-*.dtx` and `data-*.dtt` only make searches and undos faster.
  They are made again when needed.
- From 0.3.0, only features were added. The database can be opened by 0.3.0 again until an undo puts deleted items back
  (file format 3). After `patch` or `upsert` is used, `history()` of 0.3.0 raises an exception at those commits, but the
  contents and `restore_to` are correct.
- From 0.2.0 or older, queries follow the rules of `delta-trace-db` 0.10.1. In particular, conditions that use `datetime_`
  with a string can now match items, so check such `update` and `delete` queries. See the
  [changelog](https://pub.dev/packages/delta_trace_db/changelog). Once NaN or infinity is saved, 0.2.0 refuses to open it.
- `restore_to` always restores the contents of that time. Executing a query of the history again can give a different
  result if it was recorded by an older version.

## Limits

- Searches without an index, sorting and aggregation take time in proportion to the number of items.
  Sorting and aggregation load the fields they use into memory.
- `search_text` reads all items that can contain the words, so it is slow for words that many items have.
- The history grows until it is purged. Undoing a change of a whole collection, such as `clear`, follows the history from the
  nearest savepoint.
- Reading an item reads all of its lists, even though appending to a long list only saves what was appended.

See [docs/FORMAT.md](../docs/FORMAT.md) (Japanese) for the file format, and [README_JA.md](README_JA.md) for the settings,
benchmarks and tests.

## License

Apache License 2.0
