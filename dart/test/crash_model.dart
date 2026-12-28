/// 異常終了の試験で使う、番号だけで決まる変更の列と、その手本。
library;

import 'dart:convert';
import 'dart:io';
import 'dart:math';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';

import 'random_queries.dart' show Pick, content;

/// [k] 回目が、直前の変更の取り消しかどうか。
bool undoes(int k) => k % 6 == 5 && k > 60;

/// [k] 回目の変更。必ず1回の確定になる。
Object op(int k) {
  final r = Random(k);
  if (undoes(k)) return UndoQuery(k - 1);
  if (k % 50 == 0) {
    return RawQueryBuilder.copyCollection(
      target: "c1",
      copyTo: "copy$k",
    ).build();
  }
  if (k % 50 == 7 && k > 50) {
    return RawQueryBuilder.removeCollection(target: "copy${k - 7}").build();
  }
  if (k % 97 == 0) {
    return RawQueryBuilder.mask(
      target: "c2",
      maskFields: ["t"],
      maskValue: "m$k",
    ).build();
  }
  if (k % 11 == 0) {
    return RawQueryBuilder.patch(
      target: "c1",
      queryNode: FieldGreaterThanOrEqual("k", k - 40),
      updates: [FieldUpdate(EnumFieldUpdateType.set_, "p", value: k)],
      mustAffectAtLeastOne: false,
    ).build();
  }
  return TransactionQuery(
    queries: [
      RawQueryBuilder.add(
        target: "c1",
        rawAddData: [
          for (int i = r.of([1, 1, 3, 200]); i > 0; i--)
            {"id": -1, "k": k, "g": r.nextInt(9), "t": "あ" * r.nextInt(60)},
        ],
        serialKey: "id",
      ).build(),
      if (k % 5 == 0)
        RawQueryBuilder.add(
          target: "c3",
          rawAddData: [
            for (final v in [double.nan, double.negativeInfinity, k]) {"g": v},
          ],
        ).build(),
      RawQueryBuilder.update(
        target: "c1",
        queryNode: FieldEquals("g", r.nextInt(9)),
        overrideData: {"u": k},
        mustAffectAtLeastOne: false,
      ).build(),
      RawQueryBuilder.delete(
        target: "c1",
        queryNode: AndNode([
          FieldEquals("g", r.nextInt(9)),
          FieldLessThan("k", k - 30),
        ]),
        mustAffectAtLeastOne: false,
      ).build(),
      RawQueryBuilder.add(
        target: "c2",
        rawAddData: [
          {"t": "$k"},
          {"t": "$k"},
        ],
        skipDuplicateKeys: ["t"],
      ).build(),
    ],
  );
}

/// インメモリ版に、直前の変更の取り消しだけを足した手本。
class Model {
  DeltaTraceDatabase db = DeltaTraceDatabase();
  Map<String, dynamic>? _before;

  void apply(int k) {
    if (undoes(k)) {
      final now = db.toDict()["collections"] as Map<String, dynamic>;
      final old = _before!["collections"] as Map<String, dynamic>;
      db = DeltaTraceDatabase.fromDict({
        "collections": <String, dynamic>{
          for (final e in old.entries)
            e.key: <String, dynamic>{
              ...e.value,
              "serialNum": max<int>(
                e.value["serialNum"],
                (now[e.key] ?? e.value)["serialNum"],
              ),
            },
        },
      });
      return;
    }
    _before = undoes(k + 1) ? db.toDict() : null;
    Object q = op(k);
    if (q is Query && q.type == EnumQueryType.patch) {
      // 同じ変更を、インメモリ版にもある種類で行う
      q = RawQueryBuilder.update(
        target: q.target,
        queryNode: q.queryNode!,
        overrideData: {for (final u in q.updates!) u.field: u.value},
        mustAffectAtLeastOne: false,
      ).build();
    }
    if (!db.executeQueryObject(q).isSuccess) throw StateError("model $k");
  }

  Map<String, String> get state => content(db.toDict());
}

/// 目次と印は、いつ落ちても、答えを変えない。[db] を閉じて開き直し、その新しいものを返す。
DeltaTraceDiskDatabaseSync checkCaches(DeltaTraceDiskDatabaseSync db) {
  final int c = db.commitId;
  final String path = db.path;
  final data = db.collectionToDict("c1")?["data"] as List?;
  if (data != null) {
    final found = db.executeQuery(
      RawQueryBuilder.searchText(target: "c1", text: "あ").build(),
    );
    final int want = data.where((d) => (d["t"] ?? "").contains("あ")).length;
    if (found.hitCount != want) {
      throw StateError("searchText: ${found.hitCount}, $want");
    }
  }
  String ask(DeltaTraceDiskDatabaseSync db) => jsonEncode([
    for (final q in [
      HistoryQuery(
        target: "c1",
        itemNode: FieldEquals("k", c - 3),
        withChanges: true,
      ),
      HistoryQuery(limit: 5, withChanges: true),
    ])
      db.searchHistory(q).toDict(),
  ]);
  final a = ask(db);
  db.close();
  for (final f in Directory(path).listSync()) {
    if (f.path.endsWith(".dtx")) f.deleteSync();
  }
  db = DeltaTraceDiskDatabaseSync(path, autoCompact: false);
  if (ask(db) != a) throw StateError("the history differs without the index");
  return db;
}
