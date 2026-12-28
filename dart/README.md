# delta_trace_db_disk (Dart)

(ja) 日本語の説明は [README_JA.md](README_JA.md) にあります。こちらのほうが詳しいです。

A disk-based database that executes the same queries as
[delta_trace_db](https://pub.dev/packages/delta_trace_db). It is made mainly for Flutter Desktop
applications on Windows.

- Queries, results, permissions, aggregation, CSV and merging are the same as those of `delta_trace_db`.
- Reading, writing and searching are done in another isolate, so the screen does not freeze.
- A change is on the disk when the query returns a successful result.
- The history is kept. You can restore any past point, or undo only one commit.
  `HistoryQuery` and `UndoQuery` only exist in this version. With `delta_trace_db`, each server saves the queries by itself and can read the history from them.
- The files are the same as those of the Python version (0.5.0). Either can open and continue a database made by the other.
- No other database or native library is used.

Dart 3.8.1 and `delta_trace_db` 0.10.1 (below 0.11) or later are required. It was tested on Windows and Linux.
macOS, Android and iOS have not been tested. It does not work on the web.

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

Use `DeltaTraceDiskDatabaseSync` in command line tools. See [flutter_example](../flutter_example) for an application.

## License

Apache License 2.0
