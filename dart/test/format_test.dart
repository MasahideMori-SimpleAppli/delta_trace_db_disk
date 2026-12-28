import 'dart:convert';
import 'dart:io';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:test/test.dart';

import 'helper.dart';

/// Python 版が作った共通の試験データを読む。
void main() {
  final String data = "${Directory.current.parent.path}/format_data";
  String text(DeltaTraceDiskDatabaseSync db) => jsonEncode({
    "commit": db.commitId,
    "indexes": db.listIndexes(),
    "collections": db.toDict()["collections"],
  });
  dynamic read(String name) =>
      File("$data/expected$name.json").readAsStringSync().trim();

  for (final name in ["", "_non_finite", "_undo", "_edit"]) {
    test("a database made by the Python version: db$name", () {
      // 小数の書き方（1.5e-07 と 1.5e-7）だけは、言語によって違う
      final String expected = jsonEncode(jsonDecode(read(name)));
      final String path = "${temp()}/db";
      copyDir("$data/db$name", path);
      var db = DeltaTraceDiskDatabaseSync(path);
      expectSame(text(db), expected);
      expect(db.verify(), isEmpty);
      expect(db.stats()["dropped_bytes"] > 0, name == "");
      expectSame(
        jsonEncode(db.toMemory().toDict()["collections"]),
        jsonEncode(db.toDict()["collections"]),
      );
      db.compact(full: true);
      expectSame(text(db), expected);
      db.close();
      db = DeltaTraceDiskDatabaseSync(path);
      expectSame(text(db), expected);
      expect(db.verify(), isEmpty);
      db.close();
      // 仕様書だけから書いた読み取り側でも読める
      final p = Process.runSync(Platform.resolvedExecutable, [
        "$data/read.dart",
        path,
        "$data/expected$name.json",
      ]);
      expect(p.stdout, contains("OK"), reason: "${p.stderr}");
    });
  }

  test("a database made by 0.1.0", () {
    final List<String> states = [
      for (final s in jsonDecode(read("_0_1_0"))) jsonEncode(s),
    ];
    final String dir = temp();
    copyDir("$data/db_0_1_0", "$dir/db");
    final db = DeltaTraceDiskDatabaseSync("$dir/db");
    String cols(DeltaTraceDiskDatabaseSync db) =>
        jsonEncode(db.toDict()["collections"]);
    expectSame(cols(db), states.last);
    expect(db.verify(), isEmpty);
    for (int i = 0; i < states.length; i++) {
      db.restoreTo("$dir/r$i", commitId: i);
      final r = DeltaTraceDiskDatabaseSync("$dir/r$i");
      expectSame(cols(r), states[i]);
      if (i == 2) {
        // 0.1.0 が作った索引でも、新しい規則で検索する
        List<dynamic> q(Object v) => [
          for (final d
              in r
                  .executeQuery(
                    RawQueryBuilder.search(
                      target: "c",
                      queryNode: FieldEquals("v", v),
                    ).build(),
                  )
                  .result)
            d["id"],
        ];
        expect(q(1), [1, 2]);
        expect(q(true), [0]);
        expect(q([true]), [9]);
      }
      r.close();
    }
    expect(
      [for (final h in db.history()) h.queryVersion],
      ["10", null, "10", "10", "10"],
    );
    db.close();
  });
}
