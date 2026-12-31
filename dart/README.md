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
- There is a Python version for servers. The files are the same, so either can open and continue a database made by the other.  
  → https://pypi.org/project/delta-trace-db-disk/
- No other database or native library is needed.

Dart 3.8.1 or later and `delta_trace_db` 0.12.0 (only the tested version) are required. It works on Windows, macOS and Linux.
Android and iOS have not been tested. It does not work on the web.

```sh
dart pub add delta_trace_db delta_trace_db_disk
```

🤖 The [Agent Skill for Dart](https://github.com/MasahideMori-SimpleAppli/delta_trace_db/tree/main/skills/delta-trace-db-dart) also covers this package.
This package includes a small skill that points to it, so it also works if `delta_trace_db` is not in the direct dependencies.
Run this in your project to install it:

```sh
dart run skills@ get
```

With it, AI coding assistants can write code for both packages correctly without you explaining the API each time.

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

By default, the data is saved without encryption. To encrypt all files, pass two functions that convert bytes:

```dart
final db = await DeltaTraceDiskDatabase.open(path, encode: encrypt, decode: decrypt);
```

[encryption_example](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_disk/tree/main/encryption_example) shows AES-GCM with `webcrypto` (Dart 3.13.3 or later). Databases made with the examples of Python and Dart
can be opened by each other with the same key.

- Specify them when the database is created, and always after that. To encrypt an existing database, move the contents to a new one with
  `importDict`. The history is not moved.
- Backups and restored databases are also encrypted. **`exportFile` writes plain JSON.**
- If you lose the key, the database and its backups cannot be opened. Keep the key in another safe place.
- `decode` must fail if the key or the data is wrong, as AES-GCM does. A wrong key is reported as `DecodeException`, and nothing is changed.
- The names, the sizes and the number of commits can be seen from the files. Replacing files with older ones is not detected.
- The functions must be synchronous. They are copied to other isolates, so they must not capture objects that cannot be sent.

The history and backups also contain deleted and masked values, until the history is purged with `purgeHistory()` (backups made before
that still contain them). Limit the users who can read the directory, whether it is encrypted or not.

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
