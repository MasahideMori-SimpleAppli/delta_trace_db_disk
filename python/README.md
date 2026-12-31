# delta_trace_db_disk

(ja) 日本語版の説明は [README_JA.md](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_disk/blob/main/python/README_JA.md) です。

A disk-based database for servers that executes the same queries as
[delta_trace_db](https://pypi.org/project/delta-trace-db/).

- Queries, results, permissions, aggregation, CSV and merge are the same as `delta_trace_db`. Clients do not change.
- It is pure Python. No other database is needed, and the only dependency is `delta-trace-db`.
- A change is on the disk when the query returns a successful result.
- The history is kept, and the contents at any past commit can be restored.
- AIs can use it for their own work: search for the reasons of past changes, undo one change, update parts of an item,
  loose text search, an MCP server and a command.
- There is a Dart version for Flutter Desktop applications and command line tools. The files are the same, so either can open and
  continue a database made by the other.  
  → https://pub.dev/packages/delta_trace_db_disk

`delta-trace-db` 0.12.0 (only the tested version) and Python 3.12 or later are required. It works on Windows, macOS and Linux.

```sh
pip install delta-trace-db-disk
```

🤖 The [Agent Skill for Python](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_py/tree/main/delta_trace_db/.agents/skills/delta-trace-db-python) also covers this package.
This package includes a small skill that points to it, so it also works if `delta-trace-db` is not in the direct dependencies.
Run this in your project to install it:

```sh
uvx library-skills --claude
```

`--claude` is for Claude Code. You can omit it for other assistants.
With it, AI coding assistants can write code for both packages correctly without you explaining the API each time.

```python
from delta_trace_db import *
from delta_trace_db_disk import DeltaTraceDiskDatabase

with DeltaTraceDiskDatabase("/var/lib/myapp/db") as db:  # a directory, created if it does not exist
    db.import_dict(memory_db.to_dict())                  # move from the in-memory version
    db.create_index("users", "id")
    result = db.execute_query_object(json_from_client, collection_permissions=permissions)

    db.backup("/backup/today")                           # works while the database is in use
    db.restore_to("restored/before", commit_id=1200)     # or time=datetime
    sp = db.create_savepoint()
    db.purge_history(keep_from=sp)                       # delete the history before the savepoint
    db.purge_history()                                   # delete all history and the old values in the files
    db.verify()
```

[example/server.py](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_disk/blob/main/python/example/server.py) is a small server with FastAPI. It has permissions,
daily backups and deletion of old history.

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
  `text` can have up to 1000 characters, also in `HistoryQuery`.
- Items that were appended to the end of a list can be undone even if others have appended more after them.
- Changes in one transaction are undone together, so change things that belong together, such as details and their total,
  in one transaction.
- These queries can also be sent as JSON. `HistoryQuery` and `UndoQuery` can read old values, so with permissions they are
  only executed with `execute_query_object(q, permissions, allow_history=True)`.
- Do not write confidential information of a collection in the `cause` of an `UndoQuery`. If the undone transaction changed two or
  more collections, the `cause` is shown in the history of each of them, also to users who are only permitted to read one.
  The same applies to `copyCollection` and `merge`: their `cause` is shown in the history of the new collection, also to users
  who are not permitted to read the source collections.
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

## Encryption

By default, the data is saved without encryption. To encrypt all files, pass two functions that convert bytes:

```python
db = DeltaTraceDiskDatabase(path, encode=encrypt, decode=decrypt)
```

[example/encryption.py](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_disk/blob/main/python/example/encryption.py) shows AES-GCM with `cryptography`. Databases made with the examples of Python and Dart
can be opened by each other with the same key.

- Specify them when the database is created, and always after that. To encrypt an existing database, move the contents to a new one with
  `import_dict`. The history is not moved.
- Backups and restored databases are also encrypted. **`export_file` writes plain JSON.**
- If you lose the key, the database and its backups cannot be opened. Keep the key in another safe place.
- `decode` must fail if the key or the data is wrong, as AES-GCM does. A wrong key is reported as `DecodeError`, and nothing is changed.
- The names, the sizes and the number of commits can be seen from the files. Replacing files with older ones is not detected.
- The functions are called from multiple threads, so they must be thread-safe. Compaction is done in a thread of the same process, so
  queries can wait for a short time during it.
- The command `dtdb` cannot open such a database directly. Use `LocalServer` in the program that has opened it.

The history and backups also contain deleted and masked values, until the history is purged with `purge_history()` (backups made before
that still contain them). Limit the users who can read the directory, whether it is encrypted or not.

## Notes for servers

- The permissions of queries such as `update`, `patch` and `delete` also allow reading, by `returnData`.
- Do not allow `FieldMatchesRegex` in queries from untrusted users. A slow pattern can block the whole server.
  With `Permission([...], deny_regex=True)`, such queries (also `item_node` of `HistoryQuery`) are not permitted.

## Limits

- Searches without an index, sorting and aggregation take time in proportion to the number of items.
  Sorting and aggregation load the fields they use into memory.
- `search_text` reads all items that can contain the words, so it is slow for words that many items have.
- The history grows until it is purged. Undoing a change of a whole collection, such as `clear`, follows the history from the
  nearest savepoint.
- Reading an item reads all of its lists, even though appending to a long list only saves what was appended.

See the [changelog](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_disk/blob/main/CHANGELOG.md) (Japanese) for the changes, [docs/FORMAT.md](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_disk/blob/main/docs/FORMAT.md) (Japanese) for the file format, and [README_JA.md](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_disk/blob/main/python/README_JA.md) for the settings,
benchmarks and tests.

## Support

This package is developed and maintained by me personally as an open-source project.  
For bug reports and feature requests, please use GitHub Issues.

If you need **paid support, consulting, or custom development**  
(e.g. priority support, design advice, or implementation help),
please contact my company:

**SimpleAppli Inc.**  
https://simpleappli.com/en/index_en.html

## About version control

The version number is the same as that of the supported `delta_trace_db`. Updates of only this package have a suffix, such as
`0.11.3.post1` (Python) and `0.11.3+1` (Dart).

## License

This software is released under the Apache-2.0 License, see LICENSE file.

Copyright 2026 Masahide Mori

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.

## Trademarks

- “Dart” and “Flutter” are trademarks of Google LLC.  
  *This package is not developed or endorsed by Google LLC.*

- “Python” is a trademark of the Python Software Foundation.  
  *This package is not affiliated with the Python Software Foundation.*

- GitHub and the GitHub logo are trademarks of GitHub, Inc.  
  *This package is not affiliated with GitHub, Inc.*
