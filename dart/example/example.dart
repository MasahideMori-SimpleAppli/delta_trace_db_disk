import 'dart:io';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';

Future<void> main() async {
  final Directory dir = Directory.systemTemp.createTempSync("dtdb_example_");
  final db = await DeltaTraceDiskDatabase.open("${dir.path}/db");
  await db.executeQuery(
    RawQueryBuilder.add(
      target: "users",
      rawAddData: [
        {"id": -1, "name": "Alice", "age": 30},
        {"id": -1, "name": "Bob", "age": 25},
      ],
      serialKey: "id",
    ).build(),
  );
  final r = await db.executeQuery<Map<String, dynamic>>(
    RawQueryBuilder.search(
      target: "users",
      queryNode: FieldGreaterThan("age", 26),
    ).build(),
  );
  print(r.result); // [{id: 0, name: Alice, age: 30}]

  // Undo the first commit. The items that it added are removed.
  await db.executeQueryObject(UndoQuery(1));
  final all = await db.executeQuery<Map<String, dynamic>>(
    RawQueryBuilder.getAll(target: "users").build(),
  );
  print(all.result); // []
  await db.close();
  dir.deleteSync(recursive: true);
}
