import 'dart:convert';
import 'dart:io';
import 'dart:math';
import 'dart:typed_data';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:delta_trace_db_disk/src/crc32.dart';
import 'package:delta_trace_db_disk/src/files.dart' as files;
import 'package:delta_trace_db_disk/src/native.dart' as native;
import 'package:delta_trace_db_disk/src/format.dart' as format;
import 'package:delta_trace_db_disk/src/sizes.dart' as sizes;
import 'package:test/test.dart';

import 'helper.dart';
import 'split_compaction.dart';

typedef Db = DeltaTraceDiskDatabaseSync;
typedef Item = Map<String, dynamic>;

QueryResult add(Db db, List<Item> items, {String target = "c", String? key}) =>
    db.executeQuery(
      RawQueryBuilder.add(
        target: target,
        rawAddData: items,
        serialKey: key,
      ).build(),
    );

List<Item> find(Db db, QueryNode node, {String target = "c"}) => db
    .executeQuery<Item>(
      RawQueryBuilder.search(target: target, queryNode: node).build(),
    )
    .result;

void set(Db db, QueryNode node, Item data) {
  final r = db.executeQuery(
    RawQueryBuilder.update(
      target: "c",
      queryNode: node,
      overrideData: data,
    ).build(),
  );
  expect(r.isSuccess, true);
}

String fileOf(String path, String start) => Directory(path)
    .listSync()
    .map((f) => f.path)
    .firstWhere((f) => f.substring(path.length + 1).startsWith(start));

/// 指定した操作だけを失敗させる。
final class Faults extends IOOverrides {
  /// 失敗させるなら例外を返す。[what] は write、sync、open、rename、delete
  FileSystemException? Function(String what, String path) fault;

  Faults(this.fault);

  void check(String what, String path) {
    final e = fault(what, path);
    if (e != null) throw e;
  }

  @override
  File createFile(String path) => _File(this, super.createFile(path));
}

class _File implements File {
  final Faults o;
  final File f;

  _File(this.o, this.f);

  @override
  String get path => f.path;
  @override
  Directory get parent => f.parent;
  @override
  File get absolute => _File(o, f.absolute);
  @override
  bool existsSync() => f.existsSync();
  @override
  int lengthSync() => f.lengthSync();
  @override
  Uint8List readAsBytesSync() => f.readAsBytesSync();
  @override
  RandomAccessFile openSync({FileMode mode = FileMode.read}) {
    o.check("open", path);
    return _Open(o, f.openSync(mode: mode));
  }

  @override
  File renameSync(String to) {
    o.check("rename", path);
    return _File(o, f.renameSync(to));
  }

  @override
  void deleteSync({bool recursive = false}) {
    o.check("delete", path);
    f.deleteSync();
  }

  @override
  dynamic noSuchMethod(Invocation i) =>
      throw UnimplementedError("${i.memberName}");
}

class _Open implements RandomAccessFile {
  final Faults o;
  final RandomAccessFile f;

  _Open(this.o, this.f);

  @override
  String get path => f.path;
  @override
  void setPositionSync(int position) => f.setPositionSync(position);
  @override
  Uint8List readSync(int count) => f.readSync(count);
  @override
  int lengthSync() => f.lengthSync();
  @override
  void closeSync() => f.closeSync();
  @override
  void truncateSync(int length) => f.truncateSync(length);
  @override
  void writeFromSync(List<int> buffer, [int start = 0, int? end]) {
    try {
      o.check("write", path);
    } catch (_) {
      f.writeFromSync(buffer, start, (end ?? buffer.length) ~/ 2); // 途中まで書けた
      rethrow;
    }
    f.writeFromSync(buffer, start, end);
  }

  @override
  void flushSync() {
    o.check("sync", path);
    f.flushSync();
  }

  @override
  dynamic noSuchMethod(Invocation i) =>
      throw UnimplementedError("${i.memberName}");
}

FileSystemException error(String path, int code) =>
    FileSystemException("test", path, OSError("test", code));

void main() {
  late String dir, path;
  setUp(() {
    dir = temp();
    path = "$dir/db";
  });

  test("open errors", () {
    expect(
      () => Db(path, create: false),
      throwsA(isA<PathNotFoundException>()),
    );
    expect(Directory(path).existsSync(), false);
    expect(Db.exists(path), false);
    Directory(path).createSync();
    File("$path/note.txt").writeAsStringSync("x");
    expect(() => Db(path), throwsA(isA<DiskDatabaseException>()));
    File("$path/note.txt").deleteSync();
    final db = Db(path);
    expect(Db.exists(path), true);
    expect(() => Db(path), throwsA(isA<DatabaseLockedException>()));
    db.close();
    db.close();
    expect(() => db.toDict(), throwsA(isA<DiskDatabaseException>()));
    expect(() => add(db, [{}]), throwsA(isA<DiskDatabaseException>()));
    Db(path, create: false).close();
  });

  test("a folder with a long and non-ASCII name", () {
    final p = "$dir/日本語 フォルダ😀/${"長い名前" * 15}/${"x" * 100}/db";
    var db = Db(p);
    add(db, [
      {"v": "値"},
    ]);
    db.compact();
    db.backup("$p-copy");
    db.close();
    for (final q in [p, "$p-copy"]) {
      db = Db(q);
      expect(find(db, FieldEquals("v", "値")).length, 1);
      db.close();
    }
  });

  test("values that cannot be saved change nothing", () {
    final db = Db(path);
    add(db, [
      {"a": 1},
    ]);
    for (final v in [
      DateTime(2026),
      "\ud800",
      {1: 2},
      {"\udc00": 1},
      Object(),
    ]) {
      for (final q in [
        RawQueryBuilder.add(
          target: "c",
          rawAddData: [
            {"a": 1},
            {"a": v},
          ],
        ).build(),
        RawQueryBuilder.update(
          target: "c",
          queryNode: FieldEquals("a", 1),
          overrideData: {"a": v},
        ).build(),
      ]) {
        final r = db.executeQuery(q);
        expect(r.isSuccess, false, reason: "$v");
        expect(r.errorMessage, startsWith("executeQuery"));
      }
    }
    expect(db.commitId, 1);
    expect(db.toDict()["collections"]["c"]["data"], [
      {"a": 1},
    ]);
    db.close();
  });

  test("the format changes only when it is needed", () {
    int version() => format.decodeManifest(
      File("$path/MANIFEST").readAsBytesSync(),
    )["format"];
    final db = Db(path);
    add(db, [
      {"a": 1},
    ]);
    db.compact();
    expect(version(), 1);
    add(db, [
      {"a": double.nan},
    ]);
    db.compact();
    expect(version(), 2);
    db.executeQuery(
      RawQueryBuilder.delete(
        target: "c",
        queryNode: FieldEquals("a", 1),
      ).build(),
    );
    expect(db.undo(UndoQuery(db.commitId)).isSuccess, true);
    db.compact();
    expect(version(), 3);
    add(db, [
      {"k": 1, "l": List.filled(3000, "x")},
    ]);
    db.executeQuery(
      RawQueryBuilder.patch(
        target: "c",
        queryNode: FieldEquals("k", 1),
        updates: [
          FieldUpdate(EnumFieldUpdateType.append_, "l", values: ["y"]),
        ],
      ).build(),
    );
    db.compact();
    expect(version(), 4);
    db.close();
  });

  test("appending to a large list writes only the change", () {
    final db = Db(path, autoCompact: false);
    add(db, [
      {"k": 1, "l": List.filled(20000, "xxxx")},
    ]);
    final int before = db.stats()["log_bytes"];
    for (int i = 0; i < 100; i++) {
      final r = db.executeQuery(
        RawQueryBuilder.patchOne(
          target: "c",
          queryNode: FieldEquals("k", 1),
          updates: [
            FieldUpdate(EnumFieldUpdateType.append_, "l", values: [i]),
          ],
          returnData: false,
        ).build(),
      );
      expect(r.isSuccess, true);
    }
    expect(db.stats()["log_bytes"] - before, lessThan(100 * 700));
    final want = [
      ...List.filled(20000, "xxxx"),
      for (int i = 0; i < 100; i++) i,
    ];
    expect(find(db, FieldEquals("k", 1)).single["l"], want);
    db.compact();
    expect(find(db, FieldEquals("k", 1)).single["l"], want);
    db.close();
  });

  test("changes during a compaction that use the files before it", () {
    final db = Db(path, autoCompact: false);
    add(db, [
      {"k": 1, "l": List.filled(20000, "xxxx")},
    ]);
    db.compact();
    add(db, [
      {"k": 2, "l": List.filled(20000, "yyyy")},
    ]);
    final c = SplitCompaction(db)..begin();
    for (final k in [1, 2]) {
      db.executeQuery(
        RawQueryBuilder.patchOne(
          target: "c",
          queryNode: FieldEquals("k", k),
          updates: [
            FieldUpdate(EnumFieldUpdateType.append_, "l", values: [k]),
          ],
        ).build(),
      );
    }
    db.executeQuery(
      RawQueryBuilder.copyCollection(target: "c", copyTo: "d").build(),
    );
    c.finish();
    void same() {
      for (final target in ["c", "d"]) {
        for (final (k, t) in [(1, "xxxx"), (2, "yyyy")]) {
          expect(find(db, FieldEquals("k", k), target: target).single["l"], [
            ...List.filled(20000, t),
            k,
          ]);
        }
      }
    }

    same();
    db.compact(); // ここで、前のファイルを使わなくなる
    same();
    db.purgeHistory();
    same();
    expect(db.verify(), isEmpty);
    db.close();
  });

  test("permissions", () {
    final db = Db(path);
    add(db, [
      {"k": 1},
    ]);
    bool ok(Object q, List<EnumQueryType> allows, {bool history = false}) => db
        .executeQueryObject(
          q,
          collectionPermissions: {"c": Permission(allows)},
          allowHistory: history,
        )
        .isSuccess;
    const search = EnumQueryType.search, update = EnumQueryType.update;
    const one = EnumQueryType.updateOne, append = EnumQueryType.add;
    final node = FieldEquals("k", 1);
    final ups = [FieldUpdate(EnumFieldUpdateType.set_, "v", value: 1)];
    Object q = RawQueryBuilder.search(target: "c", queryNode: node).build();
    expect(ok(q, [search]), true);
    expect(ok(q, [update]), false);
    q = RawQueryBuilder.search(target: "d", queryNode: node).build();
    expect(ok(q, [search]), false);
    // patch、patchOne、upsert、searchText には、それぞれの権限が要る
    final Map<EnumQueryType, Object> own = {
      EnumQueryType.patch: RawQueryBuilder.patch(
        target: "c",
        queryNode: node,
        updates: ups,
      ).build(),
      EnumQueryType.patchOne: RawQueryBuilder.patchOne(
        target: "c",
        queryNode: node,
        updates: ups,
      ).build(),
      EnumQueryType.upsert: RawQueryBuilder.upsert(
        target: "c",
        rawAddData: [
          {"k": 1},
        ],
        matchKeys: ["k"],
      ).build(),
      EnumQueryType.searchText: RawQueryBuilder.searchText(
        target: "c",
        text: "1x",
      ).build(),
    };
    own.forEach((type, q) {
      expect(ok(q, [type]), true, reason: type.name);
      expect(ok(q, [search, update, one, append]), false, reason: type.name);
    });
    q = HistoryQuery(target: "c");
    expect(ok(q, [search], history: true), true);
    expect(ok(q, [search]), false);
    expect(ok(q, [update], history: true), false);
    expect(ok(HistoryQuery(), [search], history: true), false);
    final deny = {
      "c": Permission([search], denyRegex: true),
    };
    for (final (item, expected) in [
      (node, true),
      (NotNode(FieldMatchesRegex("k", "1")), false),
    ]) {
      for (final Object i in [
        HistoryQuery(target: "c", itemNode: item),
        RawQueryBuilder.search(target: "c", queryNode: item).build(),
      ]) {
        final r = db.executeQueryObject(
          i,
          collectionPermissions: deny,
          allowHistory: true,
        );
        expect(r.isSuccess, expected);
        expect(ok(i, [search], history: true), true);
      }
    }
    q = UndoQuery(2);
    expect(ok(q, [search, update]), false);
    expect(ok(q, [search, append], history: true), false);
    expect(ok(q, [search, update], history: true), true);
    // 他のコレクションの変更は、同じ確定でも見せない
    db.executeQueryObject(
      TransactionQuery(
        queries: [
          for (final t in ["c", "secret"])
            RawQueryBuilder.add(target: t, rawAddData: [{}]).build(),
        ],
      ),
    );
    final r = db.executeQueryObject(
      HistoryQuery(target: "c"),
      collectionPermissions: {
        "c": Permission([search]),
      },
      allowHistory: true,
    );
    expect(
      jsonEncode((r as HistoryResult).toDict()),
      isNot(contains("secret")),
    );
    db.close();
  });

  test("an index is used and gives the same results", () {
    final db = Db(path, autoCompact: false);
    add(db, [
      for (int i = 0; i < 30000; i++) {"v": i % 3000, "s": "s${i % 700}"},
    ]);
    db.compact();
    final nodes = [
      FieldEquals("v", 77),
      FieldIn("v", [1, 2, 2999]),
      AndNode([FieldGreaterThan("v", 100), FieldLessThan("v", 103)]),
      FieldEquals("s", "s5"),
      FieldGreaterThanOrEqual("s", "s99"),
    ];
    final want = [for (final n in nodes) jsonEncode(find(db, n))];
    int measure() {
      final w = Stopwatch()..start();
      for (int i = 0; i < 20; i++) {
        find(db, nodes[0]);
      }
      return w.elapsedMicroseconds;
    }

    measure();
    final int slow = measure();
    db.createIndex("c", "v");
    db.createIndex("c", "s");
    expect([for (final n in nodes) jsonEncode(find(db, n))], want);
    measure();
    expect(measure() * 3, lessThan(slow));
    add(db, [
      {"v": 77, "s": "new"},
    ]);
    set(db, FieldEquals("v", 78), {"v": 77});
    expect(find(db, nodes[0]).length, 21);
    expect(find(db, FieldEquals("v", 78)), isEmpty);
    db.close();
  });

  test("restore by commit and by time", () {
    final db = Db(path);
    final List<DateTime> times = [];
    for (int i = 0; i < 6; i++) {
      add(db, [
        {"v": i},
      ]);
      sleep(const Duration(milliseconds: 2));
      times.add(DateTime.now());
      sleep(const Duration(milliseconds: 2));
      if (i == 3) db.compact();
    }
    for (int i = 0; i < 6; i++) {
      expect(db.restoreTo("$dir/c$i", commitId: i + 1), i + 1);
      expect(db.restoreTo("$dir/t$i", time: times[i]), i + 1);
      for (final n in ["c$i", "t$i"]) {
        final r = Db("$dir/$n");
        expect(r.toDict()["collections"]["c"]["data"].length, i + 1);
        r.close();
      }
    }
    expect(() => db.restoreTo("$dir/x"), throwsArgumentError);
    expect(() => db.restoreTo("$dir/x", commitId: 7), throwsArgumentError);
    expect(
      () => db.restoreTo("$dir/x", time: DateTime(2020)),
      throwsArgumentError,
    );
    expect(
      () => db.restoreTo("$dir/c1", commitId: 1),
      throwsA(isA<FileSystemException>()),
    );
    db.close();
  });

  test("purging removes old values from the files", () {
    final db = Db(path);
    add(db, [
      {"k": 1, "v": "SECRET-1"},
      {"k": 2, "v": "keep"},
    ]);
    db.compact();
    set(db, FieldEquals("k", 1), {"v": "SECRET-2"});
    db.createSavepoint();
    set(db, FieldEquals("k", 1), {"v": "new"});
    bool found() => Directory(path).listSync().whereType<File>().any(
      (f) =>
          !f.path.endsWith("LOCK") &&
          latin1.decode(f.readAsBytesSync()).contains("SECRET"),
    );
    expect(found(), true);
    expect(db.listSavepoints().keys, [0, 2]);
    expect(db.purgeHistory(keepFrom: 2), 2);
    expect(db.listSavepoints().keys, [2]);
    expect(() => db.purgeHistory(keepFrom: 1), throwsArgumentError);
    expect(db.purgeHistory(), 3);
    expect(found(), false);
    expect(db.history(), isEmpty);
    expect(db.undo(UndoQuery(3)).errorMessage, contains("purged"));
    db.close();
  });

  String prepared() {
    final db = Db(path);
    db.createIndex("c", "a");
    add(db, [
      for (int i = 0; i < 2000; i++) {"a": i, "t": "x"},
    ]);
    db.compact();
    for (int i = 0; i < 5; i++) {
      add(db, [
        {"a": -i, "t": "y"},
      ]);
    }
    final s = jsonEncode(db.toDict());
    db.close();
    return s;
  }

  test("damage in every file is detected", () {
    final r = Random(1);
    final want = prepared();
    const names = {
      "MANIFEST": 20,
      "data-": 60,
      "log-00000001.dtl": 30,
      "log-00000002.dtl": 60,
    };
    names.forEach((start, times) {
      final int size = File(fileOf(path, start)).lengthSync();
      for (int i = 0; i < times; i++) {
        final copy = "$dir/$start$i";
        copyDir(path, copy);
        final int pos = r.nextInt(size);
        final f = File(fileOf(copy, start));
        f.writeAsBytesSync(f.readAsBytesSync()..[pos] ^= 0x10);
        try {
          final db = Db(copy, autoCompact: false);
          try {
            final bad = db.verify();
            if (start == "log-00000002.dtl" && bad.isEmpty) {
              // 最後の確定だけは、書きかけと区別できない。捨てたことは分かる
              expect(db.stats()["dropped_bytes"], isPositive);
              expect(db.commitId, 6);
              continue;
            }
            expect(bad, isNotEmpty, reason: "$start $pos");
            if (start == "data-") {
              expect(jsonEncode(db.toDict()), want); // 索引側の破損
            }
          } finally {
            db.close();
          }
        } on CorruptedException {
          // 検出された
        }
      }
    });
  });

  test("missing files and newer formats are detected", () {
    prepared();
    for (final start in ["MANIFEST", "data-", "log-00000002.dtl"]) {
      copyDir(path, "$dir/$start");
      File(fileOf("$dir/$start", start)).deleteSync();
      expect(() => Db("$dir/$start"), throwsA(isA<CorruptedException>()));
    }
    final f = File("$path/MANIFEST");
    final m = format.decodeManifest(f.readAsBytesSync())..["format"] = 5;
    f.writeAsBytesSync(format.encodeManifest(m));
    expect(() => Db(path), throwsA(isA<UnsupportedFormatException>()));
  });

  test("names outside the directory are refused", () {
    Uint8List manifest(
      dynamic name, {
      dynamic commit = 0,
      dynamic log = 1,
      dynamic next = 2,
    }) => format.encodeManifest({
      "format": 1,
      "commit": commit,
      "log": log,
      "next_file": next,
      "files": {"1": name},
    });
    format.decodeManifest(manifest("data-00000001-0a.dtc"));
    for (final name in [
      "../data-00000001-0a.dtc",
      "/data-00000001-0a.dtc",
      "data-00000001-0a.dtc\n",
      1,
    ]) {
      expect(
        () => format.decodeManifest(manifest(name)),
        throwsA(isA<CorruptedException>()),
      );
    }
    const String ok = "data-00000001-0a.dtc";
    for (final b in [
      for (final c in ["x/../../evil", -1]) manifest(ok, commit: c),
      for (final n in [100000000, -1, "1"]) manifest(ok, log: n),
      for (final n in [100000000, 0]) manifest(ok, next: n),
    ]) {
      expect(
        () => format.decodeManifest(b),
        throwsA(isA<CorruptedException>()),
      );
    }
  });

  test("crafted dtx bomb, stray log name, deep JSON and out-of-range year", () {
    final String path = "${temp()}/db";
    final db = DeltaTraceDiskDatabaseSync(path, autoCompact: false);
    add(db, [
      {"k": 1},
    ]);
    db.compact();
    // 1) 巨大な展開になる細工された .dtx（zlib ボム）は破棄され、ログから正しく読める
    final int logSize = File("$path/log-00000001.dtl").lengthSync();
    final List<int> bomb = ZLibCodec(level: 1).encode(Uint8List(50 << 20));
    final Uint8List head = format.encodeJson({
      "first": 1,
      "size": logSize,
      "ops": 1,
      "undos": <dynamic>[],
      "frames": [0, bomb.length],
      "starts": [0, bomb.length],
      "names": <String, dynamic>{},
    });
    final Uint8List body = format.concat([head, Uint8List.fromList(bomb)]);
    final int crc = crc32(body, crc32(format.u32Bytes([head.length])));
    File("$path/log-00000001.dtx").writeAsBytesSync(
      format.concat([
        Uint8List.fromList("DTDBIDX2".codeUnits),
        format.u32Bytes([crc, head.length]),
        body,
      ]),
    );
    final r = db.searchHistory(HistoryQuery(target: "c"));
    expect(r.isSuccess, true);
    expect(r.commits.length, 1);
    // 2) 無関係な log-*.dtl があっても compact / stats が落ちない
    File("$path/log-bad.dtl").writeAsBytesSync(const []);
    db.compact();
    expect(db.stats()["commit_id"], 1);
    // 3) 深い入れ子の JSON は StackOverflowError ではなく ArgumentError
    Map<String, dynamic> deep = {};
    for (int i = 0; i < 2000; i++) {
      deep = {"a": deep};
    }
    expect(() => format.encodeJson(deep), throwsArgumentError);
    // 4) 範囲外の年は ArgumentError
    expect(
      () => db.searchHistory(HistoryQuery(until: DateTime.utc(10000, 1, 1))),
      throwsArgumentError,
    );
    db.close();
  });

  test("damaged log index, huge limit and deeply nested conditions", () {
    final String path = "${temp()}/db";
    var db = DeltaTraceDiskDatabaseSync(path, autoCompact: false);
    add(db, [
      {"k": 1},
    ]);
    db.compact();
    // 巨大な limit でも、limit なしと同じ結果になる
    for (final node in [null, FieldEquals("k", 1)]) {
      final r = db.searchHistory(
        HistoryQuery(target: "c", itemNode: node, limit: 0x7fffffffffffffff),
      );
      expect((r.isSuccess, r.commits.length, r.hasMore), (true, 1, false));
    }
    // 深い入れ子の条件でも、変更のクエリを実行できる
    QueryNode deep = FieldEquals("k", 1);
    for (int i = 0; i < 100; i++) {
      deep = AndNode([deep]);
    }
    expect(
      db
          .executeQuery(
            RawQueryBuilder.update(
              target: "c",
              queryNode: deep,
              overrideData: {"k": 2},
              returnData: false,
              mustAffectAtLeastOne: true,
            ).build(),
          )
          .isSuccess,
      true,
    );
    db.close();
    // 目次の中身が壊れていれば、何度調べても例外になる（2回目から「履歴なし」にしない）
    final f = File("$path/log-00000001.dtx");
    final Uint8List b = f.readAsBytesSync();
    final int n = format.u32(b, 12);
    final Map<String, dynamic> h = format.decodeJson(
      Uint8List.sublistView(b, 16, 16 + n),
    );
    h["names"]["c"][1] += 1;
    final Uint8List head = format.encodeJson(h);
    final Uint8List body = format.concat([
      head,
      Uint8List.sublistView(b, 16 + n),
    ]);
    f.writeAsBytesSync(
      format.concat([
        Uint8List.sublistView(b, 0, 8),
        format.u32Bytes([
          crc32(body, crc32(format.u32Bytes([head.length]))),
          head.length,
        ]),
        body,
      ]),
    );
    db = DeltaTraceDiskDatabaseSync(path, autoCompact: false);
    for (int i = 0; i < 2; i++) {
      expect(
        () => db.searchHistory(
          HistoryQuery(target: "c", itemNode: FieldEquals("k", 2)),
        ),
        throwsA(isA<CorruptedException>()),
      );
    }
    db.close();
  });

  test("symbolic links are refused", () {
    for (final name in [
      "LOCK",
      "MANIFEST",
      "manifest.0.tmp",
      "MANIFEST.0.tmp",
      "savepoint-0.dts",
      "log-00000001.dtl",
      "data-00000001-0a.dtt",
      "log-100000000.dtl",
      "other",
    ]) {
      Directory(path).createSync();
      Link("$path/$name").createSync("../victim");
      expect(
        () => Db(path),
        throwsA(
          isA<DiskDatabaseException>().having(
            (e) => e.message,
            "message",
            contains("symbolic link"),
          ),
        ),
      );
      expect(files.namesIn(path), [name]);
      expect(File("$dir/victim").existsSync(), isFalse);
      Directory(path).deleteSync(recursive: true);
    }
    prepared();
    Link("$dir/link").createSync(path); // フォルダ自体はリンクでもよい
    Db("$dir/link").close();
  }, skip: Platform.isWindows ? "Making links needs a privilege" : false);

  test("a full disk keeps the database usable", () {
    bool full = false;
    final faults = Faults(
      (what, p) => full && what == "write" ? error(p, 28) : null,
    );
    IOOverrides.runWithIOOverrides(() {
      final db = Db(path);
      add(db, [
        {"v": 1},
      ]);
      full = true;
      expect(
        () => add(db, [
          {"v": 2},
        ]),
        throwsA(isA<WriteFailedException>()),
      );
      expect(db.compact, throwsA(anything));
      expect(db.toDict()["collections"]["c"]["data"].length, 1);
      full = false;
      add(db, [
        {"v": 3},
      ]);
      expect(db.commitId, 2);
      db.compact();
      expect(db.verify(), isEmpty);
      db.close();
    }, faults);
    final db = Db(path);
    expect(find(db, FieldGreaterThan("v", 0)), [
      {"v": 1},
      {"v": 3},
    ]);
    db.close();
  });

  test("writes stop when it is unknown whether they were saved", () {
    bool broken = false;
    IOOverrides.runWithIOOverrides(() {
      final db = Db(path);
      add(db, [
        {"v": 1},
      ]);
      broken = true;
      for (int i = 0; i < 2; i++) {
        expect(
          () => add(db, [
            {"v": 2},
          ]),
          throwsA(isA<WriteFailedException>()),
        );
        broken = false;
      }
      expect(db.toDict()["collections"]["c"]["data"].length, 1);
      db.close();
    }, Faults((what, p) => broken && what == "sync" ? error(p, 5) : null));
    final db = Db(path);
    expect(db.verify(), isEmpty);
    add(db, [
      {"v": 3},
    ]);
    db.close();
  });

  test("writes go through the cache of the device (macOS)", () {
    final String path = temp();
    File("$path/a").writeAsStringSync("a");
    expect(native.syncDevice("$path/a"), isTrue);
    expect(native.syncDevice(path), isTrue); // フォルダにも使える
    expect(native.syncDevice("$path/none"), isFalse);
  }, testOn: "mac-os");

  test("files used by another program for a short time (Windows)", () {
    final bool was = files.isWindows;
    files.isWindows = true;
    addTearDown(() => files.isWindows = was);
    final r = Random(1);
    int left = 0, times = 0;
    bool held = false; // 消せないまま
    IOOverrides.runWithIOOverrides(
      () {
        var db = Db(path, compactBytes: 3000);
        for (int i = 0; i < 100; i++) {
          add(db, [
            {"v": i, "t": "x" * 100},
          ]);
        }
        held = true;
        db.compact();
        final int before = Directory(path).listSync().length;
        expect(db.purgeHistory, throwsA(isA<DiskDatabaseException>()));
        expect(db.toDict()["collections"]["c"]["data"].length, 100); // 使い続けられる
        held = false;
        db.compact(); // 残ったものは、次の機会に消える
        expect(Directory(path).listSync().length, lessThan(before));
        expect(db.verify(), isEmpty);
        db.close();
        db = Db(path);
        expect(db.toDict()["collections"]["c"]["data"].length, 100);
        db.close();
      },
      Faults((what, p) {
        if (held && what == "delete" && !p.contains("savepoint")) {
          return error(p, 32);
        }
        if (what != "open" && what != "rename" && what != "delete") return null;
        if (left > 0) {
          left--;
          times++;
          return error(p, r.nextBool() ? 5 : 32);
        }
        if (r.nextInt(5) == 0) left = r.nextInt(4);
        return null;
      }),
    );
    expect(times, greaterThan(10));
  }, timeout: const Timeout(Duration(minutes: 2)));

  test("a large transaction is written in parts", () {
    final int was = sizes.partBytes;
    sizes.partBytes = 10000;
    addTearDown(() => sizes.partBytes = was);
    var db = Db(path, autoCompact: false);
    final items = [
      for (int i = 0; i < 3000; i++) {"v": i},
    ];
    add(db, items);
    final bad = TransactionQuery(
      queries: [
        RawQueryBuilder.add(target: "c", rawAddData: items).build(),
        RawQueryBuilder.renameField(
          target: "c",
          renameBefore: "none",
          renameAfter: "x",
        ).build(),
      ],
    );
    final int size = db.stats()["log_bytes"];
    expect(db.executeTransactionQuery(bad).isSuccess, false);
    expect(db.stats()["log_bytes"], size);
    expect(db.commitId, 1);
    db.close();
    db = Db(path);
    expect(db.toDict()["collections"]["c"]["data"], items);
    db.close();
  });

  test("results do not share objects with the database", () {
    final db = Db(path);
    final Item item = {
      "l": [1],
    };
    add(db, [item]);
    (item["l"] as List).add(2);
    final a = find(db, FieldContains("l", 1));
    (a.single["l"] as List).add(3);
    expect(find(db, FieldContains("l", 1)).single["l"], [1]);
    db.close();
  });
}
