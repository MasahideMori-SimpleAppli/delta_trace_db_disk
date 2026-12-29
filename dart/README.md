# delta_trace_db_disk (Dart)

(ja) 日本語の説明は [README_JA.md](README_JA.md) にあります。こちらのほうが詳しいです。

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

Dart 3.8.1 or later and `delta_trace_db` 0.11.3 (below 0.12) are required. It works on Windows, macOS and Linux.
Android and iOS have not been tested. It does not work on the web.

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
`delta_trace_db` 0.11.

## Updating from older versions

The files are the same. From 0.6.0, only `delta_trace_db` 0.11.3 or later is required.

From 0.7.1, `text` of `searchText` and `HistoryQuery` can have up to 1000 characters. The query fails if it is longer.
With `Permission([...], denyRegex: true)`, queries with `FieldMatchesRegex` (also `itemNode` of `HistoryQuery`) are not permitted.

From 0.5.0, `ExtraQuery`, `ExtraQueryResult` and the `FieldUpdate` of this package were removed, because `delta_trace_db` has them
now: use `RawQueryBuilder.patch(...).build()` and so on, and `QueryResult`. `patch`, `patchOne`, `upsert` and `searchText` need their own
permissions. See [CHANGELOG.md](../CHANGELOG.md) (Japanese) for the fixed bugs.

Use `DeltaTraceDiskDatabaseSync` in command line tools. See [flutter_example](../flutter_example) for an application.

## License

Apache License 2.0
