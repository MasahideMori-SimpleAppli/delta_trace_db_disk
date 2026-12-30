/// delta_trace_db 0.11.4 の公開テストを、ディスク版の上でそのまま動かすための薄い覆い。
/// このフォルダのテストは、import の1行だけを、このファイルに差し替えた複製。
library;

import 'dart:io';

import 'package:delta_trace_db/delta_trace_db.dart' as memory;
import 'package:delta_trace_db/delta_trace_db.dart'
    show Collection, RawQueryBuilder;
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:test/test.dart' show addTearDown;

export 'package:delta_trace_db/delta_trace_db.dart' hide DeltaTraceDatabase;

class DeltaTraceDatabase extends DeltaTraceDiskDatabaseSync {
  static const String className = memory.DeltaTraceDatabase.className;
  static const String version = memory.DeltaTraceDatabase.version;

  DeltaTraceDatabase._(super.path) : super(sync: false);

  factory DeltaTraceDatabase() {
    final dir = Directory.systemTemp.createTempSync("dtdb_compat_");
    final db = DeltaTraceDatabase._("${dir.path}/db");
    addTearDown(() {
      db.close();
      dir.deleteSync(recursive: true);
    });
    return db;
  }

  factory DeltaTraceDatabase.fromDict(Map<String, dynamic> src) =>
      DeltaTraceDatabase()..importDict(src);

  DeltaTraceDatabase clone() => DeltaTraceDatabase.fromDict(toDict());

  Collection? findCollection(String name) {
    final d = collectionToDict(name);
    return d == null ? null : Collection.fromDict(d);
  }

  Collection collection(String name) {
    if (!collectionNames().contains(name)) {
      collectionFromDict(name, {"data": <dynamic>[], "serialNum": 0});
    }
    return findCollection(name)!;
  }

  void removeCollection(String name) =>
      executeQuery(RawQueryBuilder.removeCollection(target: name).build());

  Map<String, Collection> get raw => {
    for (final n in collectionNames()) n: findCollection(n)!,
  };

  @override
  Collection collectionFromDict(String name, Map<String, dynamic> src) {
    super.collectionFromDict(name, src);
    return findCollection(name)!;
  }

  Collection collectionFromDictKeepListener(
    String name,
    Map<String, dynamic> src,
  ) => collectionFromDict(name, src);
}
