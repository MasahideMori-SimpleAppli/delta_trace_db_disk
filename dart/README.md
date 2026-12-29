# delta_trace_db_disk (Dart)

(ja) 日本語の説明は [README_JA.md](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_disk/blob/main/dart/README_JA.md) にあります。こちらのほうが詳しいです。

A disk-based database that executes the same queries as
[delta_trace_db](https://pub.dev/packages/delta_trace_db). It is made for Flutter Desktop
applications and command line tools.

- Queries, results, permissions, aggregation, CSV and merging are the same as those of `delta_trace_db`.
- Reading, writing and searching are done in another isolate, so the screen does not freeze.
- A change is on the disk when the query returns a successful result.
- The history is kept. You can restore any past point, or undo only one commit.
  `HistoryQuery` and `UndoQuery` are only available in this package, which keeps the history in the database.
  With `delta_trace_db`, the history can be read from the executed queries if your application or server saves them.
- The files are the same as those of the Python version. Either can open and continue a database made by the other.
- No other database or native library is needed.

Dart 3.8.1 or later and `delta_trace_db` 0.11.3 (only the tested version) are required. It works on Windows, macOS and Linux.
Android and iOS have not been tested. It does not work on the web.

```sh
dart pub add delta_trace_db delta_trace_db_disk
```

```dart
final dir = await getApplicationSupportDirectory(); // package:path_provider
final db = await DeltaTraceDiskDatabase.open("${dir.path}/my_db"); // open it once and share it
await db.executeQuery(
  RawQueryBuilder.add(target: "users", rawAddData: [{"id": -1, "age": 30}], serialKey: "id").build(),
);
final r = await db.executeQuery<Map<String, dynamic>>(
  RawQueryBuilder.search(target: "users", queryNode: FieldEquals("age", 30)).build(),
);
```

`patch`, `upsert`, `searchText`, `getSchema`, `DryRunQuery`, warnings and the limits of the result work in the same way as in
`delta_trace_db` 0.11. `text` of `searchText` and `HistoryQuery` can have up to 1000 characters.
With `Permission([...], denyRegex: true)`, queries with `FieldMatchesRegex` (also `itemNode` of `HistoryQuery`) are not permitted.

Use `DeltaTraceDiskDatabaseSync` in command line tools. See
[flutter_example](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_disk/tree/main/flutter_example) for an application.

## Encryption

The data is saved without encryption. The history and backups also contain deleted and masked values, until the history is
purged with `purgeHistory()` (backups made before that still contain them). If necessary, use disk encryption, and limit the users
who can read the directory.

## License

Apache License 2.0
