/// 速度の計測。python/bench/bench.py と同じ内容。
///
///     dart compile exe benchmark/benchmark.dart -o bench.exe
///     bench.exe <件数> [disk|async|memory]
library;

import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:math';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';

String pad(int v, int n) => "$v".padLeft(n, "0");

Map<String, dynamic> item(Random r, int i) => {
  "id": i,
  "name": "user${pad(r.nextInt(1000000000), 9)}",
  "age": r.nextInt(100),
  "score": r.nextDouble() * 1000,
  "city": ["東京", "大阪", "名古屋", "札幌", "福岡"][r.nextInt(5)],
  "active": r.nextBool(),
  "createdAt":
      "2026-${pad(r.nextInt(12) + 1, 2)}-${pad(r.nextInt(28) + 1, 2)}"
      "T${pad(r.nextInt(24), 2)}:00:00Z",
  "address": {
    "zip": pad(r.nextInt(10000000), 7),
    "line": "x" * (20 + r.nextInt(40)),
  },
  "tags": (["a", "b", "c", "d", "e"]..shuffle(r)).sublist(0, 2),
};

/// 開いて検索するだけのプロセスが使うメモリ。
Future<void> openAndScan(String path) async {
  final db = DeltaTraceDiskDatabaseSync(path);
  db.executeQuery(
    RawQueryBuilder.search(
      target: "c",
      queryNode: FieldEquals("score", 7),
    ).build(),
  );
  stdout.writeln(ProcessInfo.maxRss ~/ (1 << 20));
}

Future<void> main(List<String> args) async {
  if (args[0] == "scan") return openAndScan(args[1]);
  final int n = int.parse(args[0]);
  final String kind = args.length > 1 ? args[1] : "disk";
  final r = Random(1);
  final Map<String, Object> out = {};
  final root = Directory.systemTemp.createTempSync("dtdb_bench_");
  final String path = "${root.path}/db";
  final memory = kind == "memory" ? DeltaTraceDatabase() : null;
  var disk = kind == "disk" ? DeltaTraceDiskDatabaseSync(path) : null;
  final async = kind == "async"
      ? await DeltaTraceDiskDatabase.open(path)
      : null;

  Future<void> run(QueryBuilder b) async {
    final q = b.build();
    final x = memory != null
        ? memory.executeQuery(q)
        : disk != null
        ? disk.executeQuery(q)
        : await async!.executeQuery(q);
    if (!x.isSuccess) throw StateError("${x.errorMessage}");
  }

  Future<void> ms(
    String name,
    Future<void> Function() f, [
    int times = 5,
  ]) async {
    final List<int> ts = [];
    for (int i = 0; i < times; i++) {
      final w = Stopwatch()..start();
      await f();
      ts.add(w.elapsedMicroseconds);
    }
    out[name] = (ts..sort())[times ~/ 2] / 1000;
  }

  final spent = Stopwatch();
  // 呼び出し側の isolate（アプリでは画面）が、続けて止まった一番長い時間
  double longest = 0;
  final gap = Stopwatch()..start();
  final timer = Timer.periodic(const Duration(milliseconds: 1), (_) {
    longest = max(longest, gap.elapsedMicroseconds / 1000);
    gap.reset();
  });
  Future<void> pause(String name, Future<void> Function() f) async {
    await Future<void>.delayed(const Duration(milliseconds: 5));
    longest = 0;
    await f();
    await Future<void>.delayed(const Duration(milliseconds: 5));
    out[name] = longest;
  }

  for (int i = 0; i < n; i += 10000) {
    final part = [for (int k = i; k < min(n, i + 10000); k++) item(r, k)];
    spent.start();
    await run(RawQueryBuilder.add(target: "c", rawAddData: part));
    spent.stop();
  }
  out["add all (10000 per query), s"] = spent.elapsedMilliseconds / 1000;

  Future<void> queries(String label) async {
    await ms(
      "${label}search ~1% (age == 7)",
      () => run(
        RawQueryBuilder.search(target: "c", queryNode: FieldEquals("age", 7)),
      ),
    );
    await ms(
      "${label}search_one, the last item",
      () => run(
        RawQueryBuilder.searchOne(
          target: "c",
          queryNode: FieldEquals("id", n - 1),
        ),
      ),
    );
    await ms(
      "${label}update_one by id",
      () => run(
        RawQueryBuilder.updateOne(
          target: "c",
          queryNode: FieldEquals("id", r.nextInt(n)),
          overrideData: {"score": 1.5},
        ),
      ),
      9,
    );
    await ms(
      "${label}add 1 item, skip duplicates by id",
      () => run(
        RawQueryBuilder.add(
          target: "c",
          rawAddData: [item(r, r.nextInt(n))],
          skipDuplicateKeys: ["id"],
          mustAffectAtLeastOne: false,
        ),
      ),
    );
  }

  disk?.compact();
  await async?.compact();
  if (async != null) {
    // 1000件ずつの追加。データを作る時間は含めない
    final parts = [
      for (int i = 0; i < 20; i++) [for (int k = 0; k < 1000; k++) item(r, k)],
    ];
    await pause("longest pause of the caller: adding 1000 items, ms", () async {
      for (final p in parts) {
        await run(RawQueryBuilder.add(target: "c3", rawAddData: p));
      }
    });
    await pause(
      "longest pause of the caller: searches, compaction, ms",
      () async {
        await Future.wait([
          for (int i = 0; i < 10; i++)
            run(
              RawQueryBuilder.search(
                target: "c",
                queryNode: FieldEquals("age", i),
                sortObj: SingleSort(field: "score"),
                limit: 100,
              ),
            ),
          async.compact(full: true),
        ]);
      },
    );
    await run(RawQueryBuilder.removeCollection(target: "c3"));
    await async.compact();
  }
  timer.cancel();
  await queries("");
  await ms(
    "search ~1%, sort, limit 50",
    () => run(
      RawQueryBuilder.search(
        target: "c",
        queryNode: FieldEquals("age", 7),
        sortObj: SingleSort(field: "score"),
        limit: 50,
      ),
    ),
  );
  if (n <= 100000) {
    await ms(
      "sort all, limit 50",
      () => run(
        RawQueryBuilder.getAll(
          target: "c",
          sortObj: SingleSort(field: "score"),
          limit: 50,
        ),
      ),
      1,
    );
  }
  await ms(
    "group by city, sum",
    () => run(
      RawQueryBuilder.aggregate(
        target: "c",
        aggregations: [Aggregation(EnumAggregateType.sum_, field: "score")],
        groupBy: [AggregateGroupKey("city")],
      ),
    ),
    3,
  );
  await ms(
    "add 1 item",
    () => run(RawQueryBuilder.add(target: "c2", rawAddData: [item(r, 1)])),
    51,
  );
  if (memory != null) {
    out["memory, MB"] = ProcessInfo.maxRss ~/ (1 << 20);
  } else {
    final w = Stopwatch()..start();
    for (final f in ["id", "age"]) {
      disk?.createIndex("c", f);
      await async?.createIndex("c", f);
    }
    out["create 2 indexes, s"] = w.elapsedMilliseconds / 1000;
    await queries("index: ");
    w.reset();
    disk?.backup("${root.path}/copy");
    await async?.backup("${root.path}/copy");
    out["backup, s"] = w.elapsedMilliseconds / 1000;
    final s = disk?.stats() ?? await async!.stats();
    out["data files, MB"] = s["data_bytes"] / 1e6;
    out["all files, MB"] = s["total_bytes"] / 1e6;
    disk?.close();
    await async?.close();
    w.reset();
    disk = DeltaTraceDiskDatabaseSync(path);
    out["open, ms"] = w.elapsedMicroseconds / 1000;
    disk.close();
    final bool jit = Platform.script.path.endsWith(".dart");
    final p = Process.runSync(Platform.resolvedExecutable, [
      if (jit) Platform.script.toFilePath(),
      ...["scan", path],
    ]);
    out["memory of a process that opens and scans, MB"] = int.parse(
      p.stdout.trim(),
    );
  }
  stdout.writeln("$kind $n ${const JsonEncoder.withIndent(" ").convert(out)}");
  root.deleteSync(recursive: true);
}
