import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:isolate';
import 'dart:math';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:logging/logging.dart';
import 'package:test/test.dart';

import 'helper.dart';

Query add(String target, List<Map<String, dynamic>> items) =>
    RawQueryBuilder.add(
      target: target,
      rawAddData: items,
      serialKey: "id",
      returnData: true,
    ).build();

Query count(String target) => RawQueryBuilder.count(target: target).build();

Query find(String target, String field, Object? v) => RawQueryBuilder.search(
  target: target,
  queryNode: FieldEquals(field, v),
).build();

void main() {
  test("queries are executed in the order of the calls", () async {
    final db = await DeltaTraceDiskDatabase.open("${temp()}/db");
    expect(db.commitId, 0);
    final List<Future<QueryExecutionResult>> all = [];
    for (int i = 0; i < 200; i++) {
      all.add(
        db.executeQuery(
          add("a", [
            {"id": -1, "v": i},
          ]),
        ),
      );
      all.add(db.executeQuery(count("a")));
    }
    final r = (await Future.wait(all)).cast<QueryResult>();
    for (int i = 0; i < 200; i++) {
      expect(r[i * 2].result.single["id"], i);
      expect(r[i * 2 + 1].hitCount, i + 1);
    }
    expect(db.commitId, 200);
    final QueryResult<Map<String, dynamic>> typed = await db.executeQuery(
      find("a", "v", 7),
    );
    expect(typed.result.single["id"], 7);
    await db.close();
  });

  test("every kind of query and value goes through the isolate", () async {
    final db = await DeltaTraceDiskDatabase.open("${temp()}/db");
    final m = DeltaTraceDatabase();
    final items = [
      {
        "id": -1,
        "s": "日本語😀",
        "n": double.nan,
        "l": [1, 2.5, null, true],
        "m": {
          "x": [
            {"y": -0.0},
          ],
        },
      },
    ];
    final List<Object> queries = [
      add("a", items),
      TransactionQuery(queries: [add("a", items), count("a")]),
      RawQueryBuilder.search(
        target: "a",
        queryNode: AndNode([
          FieldMatchesRegex("s", "^日本"),
          NotNode(FieldEquals("id", 0)),
        ]),
        sortObj: MultiSort([SingleSort(field: "id", reversed: true)]),
      ).build(),
      find("a", "id", 1).toDict(),
      RawQueryBuilder.update(
        target: "a",
        queryNode: FieldEquals("id", 0),
        overrideData: {"s": "x"},
        returnData: true,
        cause: Cause(
          who: Actor(EnumActorType.human, "u"),
          when: TemporalTrace(nodes: []),
          what: "a",
          why: "b",
          from: "c",
        ),
      ).build(),
      RawQueryBuilder.aggregate(
        target: "a",
        aggregations: [Aggregation(EnumAggregateType.count_)],
      ).build(),
    ];
    for (final q in queries) {
      final a = await db.executeQueryObject(q);
      final b = m.executeQueryObject(q);
      expect(
        jsonEncode((a as dynamic).toDict()),
        jsonEncode((b as dynamic).toDict()),
      );
      expect(a.isSuccess, true);
    }
    expect(jsonEncode(await db.toDict()), jsonEncode(m.toDict()));
    final memory = await db.toMemory();
    expect(jsonEncode(memory.toDict()), jsonEncode(m.toDict()));

    final r = await db.executeQueryObject(
      RawQueryBuilder.patch(
        target: "a",
        queryNode: FieldEquals("id", 0),
        updates: [FieldUpdate(EnumFieldUpdateType.set_, "z", value: 1)],
      ).build(),
    );
    expect(r, isA<QueryResult>());
    final h = await db.searchHistory(HistoryQuery(target: "a", who: "u"));
    expect(h.commits.single["cause"]["what"], "a");
    expect((await db.undo(UndoQuery(db.commitId))).isSuccess, true);
    expect((await db.lastChange("a", FieldEquals("id", 1)))!["commitId"], 2);
    expect((await db.history()).length, db.commitId);
    expect((await db.history(start: 2, limit: 2)).map((h) => h.commitId), [
      2,
      3,
    ]);
    await db.close();
  });

  test("errors come back to the caller", () async {
    final String dir = temp();
    await expectLater(
      DeltaTraceDiskDatabase.open("$dir/none", create: false),
      throwsA(isA<PathNotFoundException>()),
    );
    final db = await DeltaTraceDiskDatabase.open("$dir/db");
    await expectLater(
      DeltaTraceDiskDatabase.open("$dir/db", lockTimeout: Duration.zero),
      throwsA(isA<DatabaseLockedException>()),
    );
    expect(
      () => DeltaTraceDiskDatabaseSync("$dir/db"),
      throwsA(isA<DatabaseLockedException>()),
    );
    await db.createIndex("a", "v");
    await expectLater(db.createIndex("a", "v"), throwsArgumentError);
    await expectLater(db.dropIndex("a", "w"), throwsArgumentError);
    await expectLater(
      db.executeQueryObject({"className": "x"}),
      throwsArgumentError,
    );
    await expectLater(db.importDict({}), throwsFormatException);
    await expectLater(
      db.restoreTo("$dir/r", commitId: 99),
      throwsArgumentError,
    );
    await expectLater(
      db.backup("$dir/db"),
      throwsA(isA<FileSystemException>()),
    );
    // JSON にできない値は、失敗の結果になる
    final r = await db.executeQuery(
      add("a", [
        {"id": -1, "v": DateTime(2026)},
      ]),
    );
    expect(r.isSuccess, false);
    expect(r.errorMessage, "executeQuery ArgumentError");
    expect(db.commitId, 1);
    await db.close();
    await expectLater(
      db.executeQuery(count("a")),
      throwsA(isA<DiskDatabaseException>()),
    );
    await db.close(); // 何度呼んでもよい
    final again = await DeltaTraceDiskDatabase.open("$dir/db");
    expect(await again.listIndexes(), {
      "a": ["v"],
    });
    await again.close();
  });

  test("logs of the isolate are sent to the caller", () async {
    final List<LogRecord> records = [];
    final s = Logger.root.onRecord.listen(records.add);
    addTearDown(s.cancel);
    final db = await DeltaTraceDiskDatabase.open("${temp()}/db");
    await db.executeQuery(
      add("a", [
        {"id": -1, "v": DateTime(2026)},
      ]),
    );
    await db.close();
    expect(records.single.loggerName, "delta_trace_db_disk");
    expect(records.single.level, Level.SEVERE);
  });

  test("listeners", () async {
    final db = await DeltaTraceDiskDatabase.open("${temp()}/db");
    final List<String> calls = [];
    void a() => calls.add("a");
    db.addListener("a", a);
    db.addListener("a", () => calls.add("named"), name: "n");
    db.addListener("a", () => throw StateError("ignored"), name: "z");
    final f = db
        .executeQuery(
          add("a", [
            {"id": -1},
          ]),
        )
        .then((_) => calls.add("done"));
    await f;
    expect(calls, ["a", "named", "done"]); // 結果が返る前に呼ばれる
    calls.clear();
    await db.executeQuery(count("a"));
    await db.executeQuery(find("a", "id", 0));
    await db.executeQuery(
      RawQueryBuilder.deleteOne(
        target: "a",
        queryNode: FieldEquals("id", 9),
      ).build(),
    );
    expect(calls, isEmpty);
    db.removeListener("a", a);
    db.removeListener("a", () {}, name: "z");
    await db.importDict({
      "collections": {
        "a": {
          "data": [
            {"x": 1},
          ],
          "serialNum": 1,
        },
      },
    });
    expect(calls, ["named"]);
    await db.executeQuery(
      RawQueryBuilder.removeCollection(target: "a").build(),
    );
    await db.executeQuery(
      add("a", [
        {"id": -1},
      ]),
    );
    expect(calls, ["named"]); // コレクションと共に消えた
    await db.close();
  });

  test("closing waits for the called queries, and reopening works", () async {
    final String path = "${temp()}/db";
    for (int k = 0; k < 5; k++) {
      final db = await DeltaTraceDiskDatabase.open(path, compactBytes: 2000);
      final all = [
        for (int i = 0; i < 100; i++)
          db.executeQuery(
            add("a", [
              {"id": -1, "v": i, "t": "x" * 50},
            ]),
          ),
      ];
      if (k.isEven) unawaited(db.compact(full: true).catchError((_) {}));
      await db.close();
      expect((await Future.wait(all)).every((r) => r.isSuccess), true);
    }
    final db = await DeltaTraceDiskDatabase.open(path);
    expect((await db.executeQuery(count("a"))).hitCount, 500);
    expect(await db.verify(), isEmpty);
    await db.close();
  });

  test("queries continue during compaction, backup and verify", () async {
    final String dir = temp();
    final db = await DeltaTraceDiskDatabase.open(
      "$dir/db",
      sync: false,
      compactBytes: 100000,
    );
    final m = DeltaTraceDatabase();
    final r = Random(1);
    final List<Future<void>> jobs = [];
    Future<void> both(Query q) async {
      final b = db.executeQuery(q);
      final a = m.executeQuery(q);
      expect(jsonEncode((await b).toDict()), jsonEncode(a.toDict()));
    }

    for (int i = 0; i < 400; i++) {
      await both(
        add("a", [
          for (int k = 0; k < 20; k++)
            {"id": -1, "v": r.nextInt(50), "t": "x" * r.nextInt(80)},
        ]),
      );
      if (i % 3 == 0) {
        await both(
          RawQueryBuilder.update(
            target: "a",
            queryNode: FieldEquals("v", r.nextInt(50)),
            overrideData: {"t": "$i"},
          ).build(),
        );
      }
      if (i % 7 == 0) {
        await both(
          RawQueryBuilder.delete(
            target: "a",
            queryNode: FieldEquals("v", r.nextInt(50)),
          ).build(),
        );
      }
      if (i == 50) jobs.add(db.createIndex("a", "v"));
      if (i % 80 == 10) {
        final expected = jsonEncode(m.toDict()["collections"]);
        jobs.add(
          db.backup("$dir/b$i").then((commit) async {
            final b = await DeltaTraceDiskDatabase.open("$dir/b$i");
            expect(jsonEncode((await b.toDict())["collections"]), expected);
            expect(b.commitId, commit);
            await b.close();
          }),
        );
        jobs.add(db.verify().then((v) => expect(v, isEmpty)));
        jobs.add(
          db.exportFile("$dir/$i.json").then((_) {
            final d = jsonDecode(File("$dir/$i.json").readAsStringSync());
            expect(jsonEncode(d["collections"]), expected);
          }),
        );
      }
      if (i == 150) jobs.add(db.createSavepoint());
      if (i == 250) jobs.add(db.purgeHistory());
      if (i == 300) jobs.add(db.compact(full: true));
    }
    await Future.wait(jobs);
    expect(jsonEncode(await db.toDict()), jsonEncode(m.toDict()));
    expect((await db.stats())["data_bytes"], isPositive);
    expect(await db.verify(), isEmpty);
    await db.close();
    final again = await DeltaTraceDiskDatabase.open("$dir/db");
    expect(jsonEncode(await again.toDict()), jsonEncode(m.toDict()));
    await again.close();
  });

  test("the calling isolate is not blocked", () async {
    final db = await DeltaTraceDiskDatabase.open("${temp()}/db", sync: false);
    await db.executeQuery(
      add("a", [
        for (int i = 0; i < 100000; i++)
          {"id": -1, "v": i % 1000, "s": "name $i"},
      ]),
    );
    int longest = 0;
    final w = Stopwatch()..start();
    final timer = Timer.periodic(const Duration(milliseconds: 4), (_) {
      longest = max(longest, w.elapsedMilliseconds);
      w.reset();
    });
    final all = Stopwatch()..start();
    await Future.wait([
      for (int i = 0; i < 5; i++)
        db.executeQuery(
          RawQueryBuilder.search(
            target: "a",
            queryNode: FieldMatchesRegex("s", "9$i\$"),
            sortObj: SingleSort(field: "v"),
          ).build(),
        ),
      db.compact(full: true),
    ]);
    timer.cancel();
    // 1フレーム（16ミリ秒）より十分に長い処理でも、呼び出し側は動き続ける
    expect(all.elapsedMilliseconds, greaterThan(100));
    expect(longest, lessThan(all.elapsedMilliseconds / 2));
    await db.close();
  });

  test("an isolate killed without closing releases the lock", () async {
    final String path = "${temp(inUse: true)}/db";
    final port = ReceivePort();
    // hot restart のときのように、開いたまま isolate が無くなる
    final isolate = await Isolate.spawn(_openAndWait, (path, port.sendPort));
    final exit = ReceivePort();
    isolate.addOnExitListener(exit.sendPort);
    await port.first;
    isolate.kill(priority: Isolate.immediate);
    await exit.first;
    final db = await DeltaTraceDiskDatabase.open(path);
    expect((await db.executeQuery(count("a"))).hitCount, 1);
    // 前の isolate が開いていたファイルは、Windows ではまだ消せないが、書き込みと整理は続けられる
    await db.executeQuery(
      add("a", [
        {"id": -1},
      ]),
    );
    await db.compact(full: true);
    await db.close();
    final again = await DeltaTraceDiskDatabase.open(path);
    expect((await again.executeQuery(count("a"))).hitCount, 2);
    await again.verify();
    await again.close();
  });

  test("close waits for earlier queued maintenance operations", () async {
    final String path = "${temp()}/db";
    final db = await DeltaTraceDiskDatabase.open(path, autoCompact: false);
    await db.executeQuery(
      add("a", [
        {"id": -1, "v": "x" * 200},
      ]),
    );
    final results = Future.wait<void>([
      db.compact(),
      db.createSavepoint(),
      db.purgeHistory(),
    ]);
    await db.close();
    await results; // どれも中止されない
  });
}

void _openAndWait((String, SendPort) a) {
  final db = DeltaTraceDiskDatabaseSync(a.$1);
  db.executeQuery(
    add("a", [
      {"id": -1},
    ]),
  );
  a.$2.send(null);
  ReceivePort().listen((_) => db.close());
}
