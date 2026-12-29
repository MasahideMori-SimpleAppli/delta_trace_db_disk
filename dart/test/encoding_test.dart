import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:delta_trace_db_disk/src/coded.dart';
import 'package:test/test.dart';

import 'encoding.dart';
import 'helper.dart';
import 'power_loss.dart' as power;
import 'random_queries.dart' as queries;

typedef Db = DeltaTraceDiskDatabaseSync;
typedef Pair = (BytesConverter?, BytesConverter?);

const Pair plain = (null, null);

/// encode と decode を指定したデータベース。
void main() {
  final Pair k = functions();
  late String dir, path;

  Db open(String path, [Pair? f]) =>
      Db(path, autoCompact: false, encode: (f ?? k).$1, decode: (f ?? k).$2);

  void add(Db db, List<Map<String, dynamic>> items) {
    final r = db.executeQuery(
      RawQueryBuilder.add(target: "c", rawAddData: items).build(),
    );
    expect(r.isSuccess, true, reason: r.errorMessage);
  }

  int count(Db db) => db.toDict()["collections"]["c"]["data"].length;

  /// 塊、索引、書き終えたログ、書いている途中のログ、復元の起点の全てがあるデータベース。
  void prepare() {
    final db = open(path)..createIndex("c", "a");
    add(db, [
      for (int i = 0; i < 3000; i++) {"a": i, "t": "SECRET $i ${"x" * 50}"},
    ]);
    db.compact();
    add(db, [
      {"a": 3000, "t": "SECRET"},
    ]);
    db
      ..compact()
      ..createSavepoint();
    for (final a in [3001, 3002]) {
      add(db, [
        {"a": a, "t": "SECRET"},
      ]);
    }
    db
      ..executeQuery(
        RawQueryBuilder.searchText(target: "c", text: "SECRET 12").build(),
      )
      ..close();
  }

  List<File> filesOf(String path, [String end = ""]) => [
    for (final f in Directory(path).listSync().whereType<File>())
      if (f.path.endsWith(end) && !f.path.endsWith("LOCK")) f,
  ]..sort((a, b) => a.path.compareTo(b.path));

  setUp(() {
    dir = temp();
    path = "$dir/db";
  });

  test("everything is converted", () {
    prepare();
    final db = open(path);
    expect(count(db), 3003);
    expect(db.verify(), isEmpty);
    db
      ..backup("$dir/backup")
      ..restoreTo("$dir/restored", commitId: 3)
      ..exportFile("$dir/plain.json");
    expect(db.history().length, db.commitId);
    db.close();
    for (final (p, n) in [
      (path, 3003),
      ("$dir/backup", 3003),
      ("$dir/restored", 3001),
    ]) {
      for (final f in filesOf(p)) {
        final s = latin1.decode(f.readAsBytesSync());
        expect(s.startsWith("DTDBENC1"), true, reason: f.path);
        expect(s.contains("SECRET") || s.contains("commit"), false);
      }
      final db = open(p);
      expect(count(db), n);
      expect(db.verify(), isEmpty);
      db.close();
    }
    expect(File("$dir/plain.json").readAsStringSync(), contains("SECRET"));
  });

  test("wrong functions are reported and change nothing", () {
    prepare();
    final before = {for (final f in filesOf(path)) f.path: f.lengthSync()};
    Uint8List xor(Uint8List b) =>
        Uint8List.fromList([for (final x in b) x ^ 1]);
    Matcher decodeError(String text) => throwsA(
      isA<DecodeException>().having(
        (e) => e.message,
        "message",
        contains(text),
      ),
    );
    expect(() => open(path, plain), decodeError("Pass them"));
    expect(() => open(path, functions("other")), decodeError("key may be"));
    expect(() => open(path, (xor, xor)), decodeError("key may be"));
    expect({for (final f in filesOf(path)) f.path: f.lengthSync()}, before);
    open("$dir/plain", plain).close();
    expect(() => open("$dir/plain"), decodeError("without encode"));
    for (final Pair p in [(k.$1, null), (null, k.$2), (k.$1, (b) => b)]) {
      expect(() => open("$dir/new", p), throwsArgumentError);
    }
    expect(Directory("$dir/new").existsSync(), false);
  });

  test("a failing decode never drops commits", () {
    prepare();
    final log = filesOf(path, ".dtl").last;
    final int size = log.lengthSync();
    for (final wrong in [false, true]) {
      Uint8List decode(Uint8List b) {
        final out = k.$2!(b);
        // ログのフレームだけを読めなくする
        if (out[0] != 0x44 || out[2] != 0x43 && out[2] != 0x50) return out;
        if (!wrong) throw StateError("no key");
        return Uint8List(out.length);
      }

      expect(() => open(path, (k.$1, decode)), throwsA(isA<DecodeException>()));
      expect(log.lengthSync(), size);
    }
    final db = open(path);
    expect(count(db), 3003);
    db.close();
  });

  test("logs without the manifest are never overwritten", () {
    for (final (i, (made, opened)) in [
      (k, k),
      (k, plain),
      (plain, k),
      (plain, plain),
      (k, functions("other")),
    ].indexed) {
      final p = "$dir/$i";
      final db = open(p, made);
      add(db, [
        {"a": 1},
      ]);
      db.close();
      File("$p/MANIFEST").deleteSync();
      File("$p/savepoint-0.dts").deleteSync();
      final log = File("$p/log-00000001.dtl");
      final int size = log.lengthSync();
      expect(() => open(p, opened), throwsA(isA<CorruptedException>()));
      expect(log.lengthSync(), size);
    }
  });

  test("damage is detected", () {
    prepare();
    for (final f in [
      for (final end in ["MANIFEST", ".dtc", ".dtl", ".dts"])
        ...filesOf(path, end),
    ]) {
      final int size = f.lengthSync();
      for (final int at in {0, 9, 20, 30, 34, size ~/ 3, size ~/ 2, size - 1}) {
        final copy = "$dir/copy";
        copyDir(path, copy);
        final File g = File("$copy/${f.uri.pathSegments.last}");
        g.writeAsBytesSync(g.readAsBytesSync()..[at] ^= 0x10);
        Db? db;
        try {
          db = open(copy);
          if (db.verify().isEmpty) {
            // 最後のログの最後の確定だけは、書きかけと区別できない
            expect(g.path, endsWith(".dtl"));
            expect(db.stats()["dropped_bytes"], isPositive, reason: "$g $at");
            expect(count(db), 3002);
          }
        } on CorruptedException {
          // 検出された
        } finally {
          db?.close();
        }
        Directory(copy).deleteSync(recursive: true);
      }
    }
  });

  test("a torn log is repaired", () {
    prepare();
    final log = filesOf(path, ".dtl").last;
    log.writeAsBytesSync([
      ...ascii.encode("DTRC"),
      ...Uint8List(100),
    ], mode: FileMode.append);
    var db = open(path);
    expect(db.stats()["dropped_bytes"], 104);
    expect(count(db), 3003);
    add(db, [
      {"a": 3003},
    ]);
    db.close();
    final b = log.readAsBytesSync();
    log.writeAsBytesSync(b.sublist(0, b.length - 5));
    db = open(path);
    expect(count(db), 3003);
    expect(db.verify(), isEmpty);
    db.close();
  });

  test("a failing encode changes nothing", () {
    bool fail = false;
    final db = open(path, (
      (b) => fail ? throw StateError("no key") : k.$1!(b),
      k.$2,
    ));
    add(db, [
      {"a": 0},
    ]);
    fail = true;
    expect(
      () => add(db, [
        {"a": 1},
      ]),
      throwsA(isA<WriteFailedException>()),
    );
    fail = false;
    add(db, [
      {"a": 2},
    ]);
    expect(count(db), 2);
    db.close();
    final again = open(path);
    expect(count(again), 2);
    expect(again.stats()["dropped_bytes"], 0);
    again.close();
  });

  test("the asynchronous version converts in all isolates", () async {
    final (e, d) = functions();
    final db = await DeltaTraceDiskDatabase.open(
      path,
      compactBytes: 20000,
      encode: e,
      decode: d,
    );
    for (int i = 0; i < 300; i++) {
      final r = await db.executeQuery(
        RawQueryBuilder.add(
          target: "c",
          rawAddData: [
            {"a": i, "t": "SECRET" * 50},
          ],
        ).build(),
      );
      expect(r.isSuccess, true);
    }
    await db.compact();
    expect(await db.verify(), isEmpty);
    await db.backup("$dir/backup");
    await db.close();
    for (final p in [path, "$dir/backup"]) {
      for (final f in filesOf(p)) {
        expect(latin1.decode(f.readAsBytesSync()), isNot(contains("SECRET")));
      }
      final again = open(p);
      expect(count(again), 300);
      again.close();
    }
    await expectLater(
      DeltaTraceDiskDatabase.open(path),
      throwsA(isA<DecodeException>()),
    );
  });

  test("random queries and power losses", () {
    testIo = CodedIo(k.$1!, k.$2!);
    addTearDown(() => testIo = const Io());
    final queries.Count n = {};
    queries.run(2, 8, 1000, n);
    power.run(2, 3, n, losses: 40);
    expect(n["sequences"], isPositive, reason: "$n");
    expect(n["power losses (ntfs)"], isPositive, reason: "$n");
  }, timeout: const Timeout(Duration(minutes: 5)));
}
