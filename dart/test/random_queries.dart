/// 同じランダムなクエリの列を、インメモリ版とディスク版に流して比べる。
///
/// クエリの結果、データベースの中身、リスナーの呼び出し、開き直した後の中身、過去の時点への復元、
/// 履歴の再実行、履歴の削除、複製を確かめる。
///
///     dart run test/random_queries.dart <最初の種> <秒数>
library;

import 'dart:convert';
import 'dart:io';
import 'dart:math';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:delta_trace_db_disk/src/sizes.dart' as sizes;
import 'package:logging/logging.dart';

import 'encoding.dart';
import 'split_compaction.dart';

typedef Item = Map<String, dynamic>;

const double nan = double.nan, inf = double.infinity;
const List<String> fields = ["a", "b", "o.x", "o.y.z", "id", "s"];
final List<dynamic> values = [
  ...[null, true, false, 0, 1, 1.0, 2, 3.5, -1, "", "a", "ab", "abc", "森", "1"],
  ...["10.50", "2025-01-02T03:04:05Z", "2025-01-02", 1 << 60, "true", "null"],
  ...["😀", "\uff21", "x" * 70, "${"x" * 70}y", 1e300, -0.0, "a\"\\\n"],
  ...[1e16, 1e-7, 1.7976931348623157e308, r"$float", nan, inf, -inf],
  ...[-1.5e16, 1.5e-5, -1e-6, 5e-324],
  ...["取消", "取り消しの森", "サーバ", "サーバー ABC", 9007199254740993, 9007199254740992.0],
  [1, 2],
  [true, 2],
  {"k": 1},
  {"k": true},
  [nan, 1],
  [inf],
  {"k": -inf},
  {r"$float": "x"},
  {
    "k": [
      123456789012345680000.0,
      1e21,
      {"k": -2.5e-7},
    ],
  },
];
const List<EnumValueType> valueTypes = [
  ...[EnumValueType.auto_, EnumValueType.auto_, EnumValueType.auto_],
  ...[EnumValueType.auto_, EnumValueType.auto_, EnumValueType.auto_],
  ...EnumValueType.values,
];

extension Pick on Random {
  T of<T>(List<T> from) => from[nextInt(from.length)];
  bool p(double rate) => nextDouble() < rate;
  int range(int from, int to) => from + nextInt(to - from);
}

/// 塊や索引の境目を多く踏むよう、大きさの上限を小さくする。
void smallSizes(Random r) {
  sizes.blockRows = r.of([3, 7, 40]);
  sizes.blockBytes = r.of([200, 1 << 20]);
  sizes.indexRows = r.of([2, 5]);
  sizes.smallRows = r.of([1, 2, 32]);
  sizes.maxShapes = r.of([2, 32]);
  sizes.keyPrefix = r.of([1, 64]);
  sizes.indexInMemory = r.of([0, 5, 1000]);
  sizes.bigRow = r.of([1, 60, 4096]);
  sizes.editRatio = r.of([1, 4]);
  sizes.manyTouches = r.of([1, 3, 64]);
  sizes.replayCost = r.of([5, 5, 5, 1 << 40]);
  sizes.sortRows = r.of([3, 1000]);
  sizes.maxRuns = r.of([2, 6]);
  sizes.maxPatches = r.of([1, 3, 8]);
  sizes.partBytes = r.of([100, 1 << 20]);
  sizes.batchRows = r.of([2, 5, 5000]);
  sizes.scanPerLookup = r.of([0, 1, 10]);
}

/// 同じ値を共有させない。
dynamic copy(dynamic v) => switch (v) {
  Map() => <String, dynamic>{for (final e in v.entries) e.key: copy(e.value)},
  List() => <dynamic>[for (final i in v) copy(i)],
  _ => v,
};

dynamic value(Random r) =>
    copy(r.p(.9) ? r.of(values) : r.of<dynamic>([nan, inf, -inf]));

Item item(Random r) {
  final Item d = {"id": -1};
  if (r.p(.9)) d["a"] = r.p(.8) ? r.nextInt(6) : value(r);
  if (r.p(.9)) d["b"] = value(r);
  if (r.p(.8)) {
    d["o"] = r.p(.8)
        ? <String, dynamic>{
            "x": value(r),
            "y": <String, dynamic>{"z": r.nextInt(5)},
          }
        : value(r);
  }
  if (r.p(.8)) d["s"] = "abcdef"[r.nextInt(6)] * r.range(1, 3);
  return r.p(.1)
      ? {for (final e in d.entries.toList().reversed) e.key: e.value}
      : d;
}

List<Item> items(Random r, int n) => [for (int i = 0; i < n; i++) item(r)];

QueryNode node(Random r, [int depth = 0]) {
  if (depth < 2 && r.p(.35)) {
    final cs = [for (int i = r.range(1, 4); i > 0; i--) node(r, depth + 1)];
    return switch (r.nextInt(3)) {
      0 => AndNode(cs),
      1 => OrNode(cs),
      _ => NotNode(cs[0]),
    };
  }
  final String f = r.of(fields);
  final EnumValueType t = r.of(valueTypes);
  final dynamic v = r.p(.5) ? r.nextInt(6) : value(r);
  List<dynamic> some() => [for (int i = r.nextInt(4); i > 0; i--) value(r)];
  return switch (r.nextInt(14)) {
    < 3 => FieldEquals(f, value(r), vType: t),
    3 => FieldNotEquals(f, v, vType: t),
    4 => FieldGreaterThan(f, v, vType: t),
    5 => FieldLessThan(f, v, vType: t),
    6 => FieldGreaterThanOrEqual(f, v, vType: t),
    7 => FieldLessThanOrEqual(f, v, vType: t),
    8 => FieldIn(f, some()),
    9 => FieldNotIn(f, some()),
    10 => FieldContains(f, value(r)),
    11 =>
      r.p(.5)
          ? FieldStartsWith(f, r.of(["a", "1", "T", "t", "e"]))
          : FieldEndsWith(f, r.of(["a", "1", "T", "t", "e"])),
    12 => AndNode([
      FieldGreaterThan(f, r.of<Object>([0, 1, "a"])),
      FieldLessThanOrEqual(f, r.of<Object>([3, 4.5, "b"])),
    ]), // 範囲の重ね合わせ
    _ => FieldMatchesRegex(f, r.of(["a+", "^1", "森", r"^true$"])),
  };
}

AbstractSort? sort(Random r) {
  SingleSort one() => SingleSort(
    field: r.of(fields),
    reversed: r.p(.5),
    vType: r.p(.4) ? r.of(valueTypes) : EnumValueType.string_,
  );
  return r.p(.4)
      ? null
      : r.p(.7)
      ? one()
      : MultiSort([one(), one()]);
}

/// (offset, startAfter, endBefore, limit)
(int?, Item?, Item?, int?) paging(Random r, List<Item> prev) {
  if (r.p(.3)) return (null, null, null, null);
  if (prev.isNotEmpty && r.p(.3)) {
    // 真偽値と数値だけが違う要素は、見つからない
    prev = [
      for (final d in prev)
        {
          for (final e in d.entries)
            e.key: e.value == 1
                ? true
                : e.value == true
                ? 1
                : e.value,
        },
    ];
  }
  if (prev.isNotEmpty && r.p(.3)) {
    prev = [
      for (final d in prev)
        {
          ...d,
          r.of(["a", "b", "zz"]): value(r),
        },
    ]; // 更新や削除で、もう無い要素
  }
  final int? limit = r.p(.7) ? r.of([0, 1, 2, 3, 4, 5, 9, -1]) : null;
  final Item? at = prev.isEmpty ? null : r.of(prev);
  return switch (r.nextInt(3)) {
    0 => (r.nextInt(5), null, null, limit),
    1 => (null, at, null, limit),
    _ => (null, null, at, limit),
  };
}

List<String>? skipKeys(Random r) => r.p(.5)
    ? null
    : r.of([
        ["a"],
        ["b"],
        ["a", "s"],
        ["o.y.z"],
        ["o"],
        ["o.x", "b"],
        ["id"],
        ["zz"],
        ["a", "zz"],
        [],
      ]);

final List<String> names = [
  ...fields,
  ...["ab", "c", "o", "sx", "o.x.y", "ID", "s2"],
];
const List<String> words = [
  ...["森", "abc", "ab a", "取消", "取り消し", "サーバー|森", "取消|x サーバ", "true 1"],
  ...["、。", "", "10.50|無い", "a|b|", "2025-01"],
];

FieldUpdate fieldUpdate(Random r) {
  final EnumFieldUpdateType t = r.of(EnumFieldUpdateType.values);
  final String f = r.of([
    ...["a", "b", "s", "o.x", "o.y.z", "o.n", "l", "o.l", "n.m.k"],
  ]);
  return switch (t) {
    EnumFieldUpdateType.append_ ||
    EnumFieldUpdateType.appendUnique_ ||
    EnumFieldUpdateType.removeValues_ => FieldUpdate(
      t,
      r.of(["l", "o.l", "b", f]),
      values: [for (int i = r.nextInt(3); i > 0; i--) value(r)],
    ),
    EnumFieldUpdateType.increment_ => FieldUpdate(
      t,
      r.of(["a", "o.y.z", "c", f]),
      value: r.of<num>([1, -2, 0.5, 1 << 62]),
    ),
    EnumFieldUpdateType.remove_ => FieldUpdate(t, f),
    EnumFieldUpdateType.set_ => FieldUpdate(t, f, value: value(r)),
  };
}

/// 0.11 で加わった種類。
Query newQuery(Random r, String t, [Cause? cause]) {
  final bool m = r.p(.5), rd = r.p(.5);
  final QueryNode n = r.p(.5) ? FieldEquals("a", r.nextInt(6)) : node(r);
  final updates = [for (int i = r.range(1, 4); i > 0; i--) fieldUpdate(r)];
  final QueryBuilder q = switch (r.nextInt(10)) {
    < 2 => RawQueryBuilder.patch(
      target: t,
      queryNode: n,
      updates: updates,
      returnData: rd,
      mustAffectAtLeastOne: m,
      cause: cause,
    ),
    < 4 => RawQueryBuilder.patchOne(
      target: t,
      queryNode: n,
      updates: updates,
      returnData: rd,
      mustAffectAtLeastOne: m,
      cause: cause,
    ),
    < 6 => RawQueryBuilder.upsert(
      target: t,
      rawAddData: items(r, r.nextInt(5)),
      matchKeys: r.of([
        ["a"],
        ["s"],
        ["a", "s"],
        ["b"],
        ["o.y.z"],
        ["o"],
        ["id"],
        ["zz"],
      ]),
      serialKey: r.of(["id", "id", null, "zz"]),
      returnData: rd,
      mustAffectAtLeastOne: m,
      cause: cause,
    ),
    < 9 => RawQueryBuilder.searchText(
      target: t,
      text: r.of(words),
      textFields: r.of([
        null,
        ["s"],
        ["b", "s"],
        ["o"],
      ]),
      queryNode: m ? n : null,
      sortObj: rd ? sort(r) : null,
      offset: r.of([null, 0, 1, 5, -1]),
      limit: r.of([null, 0, 1, 3, -1]),
    ),
    _ => RawQueryBuilder.getSchema(
      target: r.of(["*", t]),
      limit: r.of([null, null, 0, 1, 2, 5, -1]),
    ),
  };
  return q.build();
}

/// クエリに、0.11 で加わった指定を、時々加える。
Query query(Random r, List<Item> prev, [Cause? cause]) {
  final q = _query(r, prev, cause);
  if (r.p(.3)) q.withWarnings = true;
  if (r.p(.15)) {
    q.resultFields = ([...names]..shuffle(r)).sublist(0, r.range(1, 4));
  }
  if (r.p(.15)) {
    final int n = r.nextInt(600);
    q.maxResultBytes = r.of([0, 2, 30, 60, 100, 200, 500, 5000, n, n]);
  }
  return q;
}

Query _query(Random r, List<Item> prev, [Cause? cause]) {
  final String t = r.of(r.p(.97) ? ["c1", "c2", "c3"] : ["c11", "cc", "zz"]);
  if (r.p(.2)) return newQuery(r, t, cause);
  final bool m = r.p(.5), rd = r.p(.5);
  final QueryBuilder q;
  switch (r.nextInt(20)) {
    case < 4:
      q = RawQueryBuilder.add(
        target: t,
        rawAddData: items(r, r.nextInt(9)),
        serialKey: r.of(["id", "id", "s", null]),
        returnData: rd,
        mustAffectAtLeastOne: m,
        skipDuplicateKeys: skipKeys(r),
        cause: cause,
      );
    case 4:
      q = RawQueryBuilder.update(
        target: t,
        queryNode: node(r),
        overrideData: {
          r.of(["a", "b", "o"]): value(r),
        },
        returnData: rd,
        sortObj: rd ? sort(r) : null,
        mustAffectAtLeastOne: m,
        cause: cause,
      );
    case 5:
      q = RawQueryBuilder.updateOne(
        target: t,
        queryNode: node(r),
        overrideData: {"a": value(r)},
        returnData: rd,
        mustAffectAtLeastOne: m,
        cause: cause,
      );
    case 6:
      q = RawQueryBuilder.delete(
        target: t,
        queryNode: AndNode([node(r), node(r)]),
        returnData: rd,
        sortObj: rd ? sort(r) : null,
        mustAffectAtLeastOne: m,
        cause: cause,
      );
    case 7:
      q = RawQueryBuilder.deleteOne(
        target: t,
        queryNode: node(r),
        returnData: rd,
        mustAffectAtLeastOne: m,
        cause: cause,
      );
    case 8 || 9 || 10:
      final (offset, after, before, limit) = paging(r, prev);
      q = RawQueryBuilder.search(
        target: t,
        queryNode: node(r),
        sortObj: sort(r),
        offset: offset,
        startAfter: after,
        endBefore: before,
        limit: limit,
      );
    case 11:
      q = RawQueryBuilder.searchOne(target: t, queryNode: node(r));
    case 12:
      final (offset, after, before, limit) = paging(r, prev);
      q = RawQueryBuilder.getAll(
        target: t,
        sortObj: sort(r),
        offset: offset,
        startAfter: after,
        endBefore: before,
        limit: limit,
      );
    case 13:
      q = switch (r.nextInt(4)) {
        0 => RawQueryBuilder.getKeys(target: t),
        1 => RawQueryBuilder.count(target: t),
        2 => RawQueryBuilder.mask(
          target: t,
          maskFields: ([
            "o.x",
            "b",
            "zz",
            "o",
            "a",
          ]..shuffle(r)).sublist(0, r.range(1, 3)),
          maskValue: r.of<dynamic>([
            "*",
            null,
            {"m": 1},
          ]),
          addMissingFields: rd,
          returnData: m,
          cause: cause,
        ),
        _ => RawQueryBuilder.copyCollection(
          target: t,
          copyTo: r.of(["c4", "c5"]),
          cause: cause,
        ),
      };
    case 14:
      q = switch (r.nextInt(3)) {
        0 => RawQueryBuilder.renameField(
          target: t,
          renameBefore: "s",
          renameAfter: "s2",
          returnData: rd,
          cause: cause,
        ),
        1 => RawQueryBuilder.renameField(
          target: t,
          renameBefore: "id",
          renameAfter: r.of(["s", "id2"]),
          returnData: rd,
          cause: cause,
        ),
        _ => RawQueryBuilder.conformToTemplate(
          target: t,
          template: {
            "id": 0,
            "a": 1,
            "n": {"q": []},
          },
          cause: cause,
        ),
      };
    case 15:
      q = switch (r.nextInt(4)) {
        0 => RawQueryBuilder.clear(target: t, resetSerial: m, cause: cause),
        1 => RawQueryBuilder.clear(
          target: t,
          resetSerial: m,
          mustAffectAtLeastOne: rd,
          cause: cause,
        ),
        2 => RawQueryBuilder.clearAdd(
          target: t,
          rawAddData: items(r, r.of([0, 4])),
          serialKey: "id",
          resetSerial: m,
          returnData: rd,
          mustAffectAtLeastOne: r.p(.5),
          cause: cause,
        ),
        _ => RawQueryBuilder.removeCollection(
          target: r.of(["c4", "c5", "m1", t]),
          cause: cause,
        ),
      };
    case 16:
      final String csv = r.of([
        "a,b\n1,2\n3,\"x,y\"\n",
        "a,a\n1,2\n",
        "a,b\n1\n",
        "s\n森\n",
        "",
      ]);
      q = r.p(.5)
          ? QueryBuilder.addCsv(
              target: t,
              csvText: csv,
              returnData: rd,
              mustAffectAtLeastOne: m,
              skipDuplicateKeys: skipKeys(r),
              cause: cause,
            )
          : QueryBuilder.clearAddCsv(
              target: t,
              csvText: csv,
              returnData: rd,
              cause: cause,
            );
    case 17:
      q = RawQueryBuilder.merge(
        mergeQueryParams: MergeQueryParams(
          base: t,
          source: [
            r.of(["c1", "c2"]),
          ],
          relationKey: r.of(["a", "b", "id", "o"]),
          sourceKeys: [
            r.of(["a", "b", "id", "o"]),
          ],
          output: r.of(["m1", "m2"]),
          dslTmp: {
            "x": "base.a",
            "y": r.of([
              ...["0.s", "0", "0", "popped.0[a]", "[0.a]", "[base.a, 0.b]"],
            ]),
            "k": r.of(["int(0)", "float(NaN)"]),
            "id": r.of(["int(0)", "base.b"]),
          },
          serialBase: r.of([null, null, "c1"]),
          serialKey: r.of([null, "id", "none"]),
        ),
        cause: cause,
      );
    case 18:
      q = RawQueryBuilder.aggregate(
        target: t,
        queryNode: r.of([null, node(r), FieldGreaterThan("j.a", 1)]),
        joins: [
          AggregateJoin(
            collection: r.of(["c1", "c2", "c9"]),
            localKey: "id",
            foreignKey: "id",
            alias: r.of(["j", "j", "a", "s"]),
          ),
        ],
        aggregations: [
          Aggregation(EnumAggregateType.count_),
          Aggregation(EnumAggregateType.max_, field: "j.id"),
        ],
        groupBy: m ? [AggregateGroupKey("j.s")] : null,
      );
    default:
      q = RawQueryBuilder.aggregate(
        target: t,
        queryNode: node(r),
        aggregations: [
          Aggregation(EnumAggregateType.count_),
          Aggregation(EnumAggregateType.sum_, field: "o.y.z"),
        ],
        groupBy: m ? [AggregateGroupKey("a")] : null,
        sortObj: m && rd ? SingleSort(field: "a") : null,
      );
  }
  return q.build();
}

/// コレクションの並び順だけを無視した中身。
Map<String, String> content(Map<String, dynamic> d) => {
  for (final e in (d["collections"] as Map<String, dynamic>).entries)
    e.key: jsonEncode([e.value["data"], e.value["serialNum"]]),
};

/// 違う所。同じなら null
String? difference(Map<String, String> a, Map<String, String> b) {
  for (final k in {...a.keys, ...b.keys}) {
    if (a[k] != b[k]) return "$k\n  ${a[k]}\n  ${b[k]}";
  }
  return null;
}

typedef Count = Map<String, int>;

void add(Count count, String what, [int n = 1]) =>
    count[what] = (count[what] ?? 0) + n;

class Checker {
  final int seed;

  Checker(this.seed);

  void call(bool ok, List<Object?> Function() why) {
    if (ok) return;
    final String s = why().join(" ");
    throw StateError("seed $seed: ${s.substring(0, min(3000, s.length))}");
  }

  void same(
    Map<String, String> a,
    Map<String, String> b,
    List<Object?> Function() why,
  ) {
    final String? d = difference(a, b);
    call(d == null, () => [...why(), d]);
  }
}

void oneSequence(int seed, String root, Count count, {int steps = 60}) {
  final r = Random(seed);
  smallSizes(r);
  final String path = "$root/db";
  final int compactBytes = r.of([300, 1500, 6000, 1 << 24]);
  DeltaTraceDiskDatabaseSync open(String path) =>
      DeltaTraceDiskDatabaseSync(path, sync: false, compactBytes: compactBytes);
  final check = Checker(seed);

  var m = DeltaTraceDatabase();
  var d = open(path);
  // 半分は、整理の間に他の操作が入る場合を試す
  final bool split = seed % 4 >= 2;
  var compaction = SplitCompaction(d);
  if (seed.isEven) {
    for (final f in ["a", "b", "o.x"]) {
      d.createIndex("c1", f);
    }
  }
  final Map<int, Map<String, String>> states = {0: {}};
  List<Item> prev = [];
  int first = 0;
  for (int step = 0; step < steps; step++) {
    Object q = query(r, prev);
    if (r.p(.15)) {
      q = TransactionQuery(queries: [q as Query, query(r, prev)]);
    }
    Map<String, dynamic> dict() => (q as dynamic).toDict();
    final before = m.toDict();
    Map<String, Permission>? allow;
    if (r.p(.1)) {
      allow = {
        for (final c in ["c1", "c2", "c3", "c4", "m1"])
          if (r.p(.9))
            c: Permission(
              ([...EnumQueryType.values]..shuffle(r)).sublist(0, 18),
            ),
      };
    }
    final List<String> ca = [], cb = [];
    for (final c in m.raw.keys.toList()) {
      m.addListener(c, () => ca.add(c), name: "test");
      d.addListener(c, () => cb.add(c), name: "test");
    }
    Object copied() => q is Query ? q.clone() : (q as TransactionQuery).clone();
    final int was = d.commitId;
    if (r.p(.3)) {
      final dry = DryRunQuery(
        copied() as dynamic,
        exampleLimit: r.of([0, 1, 3, 100]),
      );
      final a = m.executeDryRun(dry, collectionPermissions: allow);
      final b = d.executeDryRun(dry, collectionPermissions: allow);
      add(count, "dry runs");
      add(count, "dry runs with changes", a.changes.isEmpty ? 0 : 1);
      final aText = jsonEncode(a.toDict()), bText = jsonEncode(b.toDict());
      check(
        aText == bText,
        () => ["dry run", step, dry.toDict(), "\n", aText, "\n", bText],
      );
      check(
        d.commitId == was &&
            difference(content(d.toDict()), content(before)) == null,
        () => ["changed by a dry run", dict()],
      );
    }
    final a = m.executeQueryObject(copied(), collectionPermissions: allow);
    final b = d.executeQueryObject(copied(), collectionPermissions: allow);
    for (final c in (before["collections"] as Map).keys) {
      d.removeListener(c, () {}, name: "test");
    }
    add(count, "queries");
    add(count, "listeners called", ca.length);
    final aText = jsonEncode((a as dynamic).toDict());
    final bText = jsonEncode((b as dynamic).toDict());
    check(
      aText == bText,
      () => ["result", step, dict(), "\n", aText, "\n", bText],
    );
    if (!a.isSuccess) {
      add(count, "failed");
      check(d.commitId == was, () => ["a failed query made a commit", dict()]);
      check(cb.isEmpty, () => ["a failed query called a listener", dict()]);
      if (difference(content(m.toDict()), content(before)) != null) {
        add(count, "failed queries that changed the memory version");
        m = DeltaTraceDatabase.fromDict(before);
      }
    } else {
      check(
        "${ca..sort()}" == "${cb..sort()}",
        () => ["listeners", step, dict(), ca, cb],
      );
    }
    void same(String what) => check.same(
      content(m.toDict()),
      content(d.toDict()),
      () => [what, step, dict()],
    );
    same("contents");
    states[d.commitId] = content(m.toDict());
    if (a is QueryResult &&
        a.result.isNotEmpty &&
        (a.type == EnumQueryType.search || a.type == EnumQueryType.getAll)) {
      prev = [for (final i in a.result.take(5)) copy(i)];
    }
    if (split) {
      compaction.step(r);
      same("contents after a step of a compaction");
      add(count, "steps with a running compaction", compaction.running ? 1 : 0);
    }
    final double x = r.nextDouble();
    if (x >= .15) continue;
    if (x < .14) r.p(.8) ? compaction.finish() : compaction.cancel();
    if (x < .05) {
      d.close();
      d = open(path);
      compaction = SplitCompaction(d);
      add(count, "reopened");
    } else if (x < .08) {
      d.compact(full: r.p(.3));
      add(count, "compacted");
    } else if (x < .10) {
      d.createSavepoint();
      add(count, "savepoints");
    } else if (x < .11) {
      first = d.purgeHistory();
      check(first == d.commitId, () => ["purge"]);
      add(count, "purged");
    } else if (x < .12) {
      first = max(
        first,
        d.purgeHistory(keepFrom: r.range(first, d.commitId + 1)),
      );
      add(count, "purged to a savepoint");
    } else if (x < .14) {
      final String c = r.of(["c1", "c2", "c4"]), f = r.of(fields);
      if (d.listIndexes()[c]?.contains(f) ?? false) {
        d.dropIndex(c, f);
      } else {
        d.createIndex(c, f);
      }
      add(count, "index changes");
    } else {
      final Map<String, dynamic> src =
          m.collectionToDict("c1") ??
          {"data": <Map<String, dynamic>>[], "serialNum": 3};
      d.importDict({
        "collections": <String, dynamic>{"c2": src},
      });
      m.collectionFromDict("c2", {...Collection.fromDict(src).toDict()});
      add(count, "imports");
    }
    states[d.commitId] = content(m.toDict());
    same("contents after an operation $x");
  }
  compaction.finish();
  check.same(content(m.toDict()), content(d.toDict()), () => ["the end"]);
  final List<String> bad = d.verify();
  check(bad.isEmpty, () => ["verify", bad]);

  final history = d.history();
  check(
    "${[for (final h in history) h.commitId]}" ==
        "${[for (int i = first + 1; i <= d.commitId; i++) i]}",
    () => ["history"],
  );
  for (int i in {
    first,
    d.commitId,
    r.range(first, d.commitId + 1),
    r.range(first, d.commitId + 1),
  }) {
    final String dest = "$root/r$i";
    final int got;
    if (r.p(.5) && i > first) {
      final time = history[i - first - 1].time;
      got = d.restoreTo(dest, time: time);
      // Windows の時計は粗いので、同じ時刻の確定が続くことがある。そのときは最後のもの
      i = history.lastWhere((h) => h.time == time).commitId;
    } else {
      got = d.restoreTo(dest, commitId: i);
    }
    check(got == i, () => ["restored commit", got, i]);
    final e = open(dest);
    check(e.commitId == i, () => ["commitId"]);
    // 索引の作成などで作られた番号には、記録した中身が無い
    final int k = states.keys.where((j) => j <= i).reduce(max);
    check.same(content(e.toDict()), states[k]!, () => ["restored", i]);
    check(e.verify().isEmpty, () => ["verify of the restored"]);
    e.executeQuery(
      RawQueryBuilder.add(
        target: "new",
        rawAddData: [
          {"x": 1},
        ],
      ).build(),
    );
    e.close();
    add(count, "restored");
  }
  if (first == 0 && history.every((h) => h.kind != "import_dict")) {
    // 履歴のクエリを、インメモリ版で再実行する
    final k = DeltaTraceDatabase();
    for (final h in history) {
      if (h.query == null) continue;
      final r = k.executeQueryObject(h.query!);
      check(r.isSuccess, () => ["replay", h.commitId]);
    }
    check.same(content(k.toDict()), content(m.toDict()), () => ["replayed"]);
    add(count, "replayed");
  }
  d.backup("$root/backup", history: r.p(.5));
  d.exportFile("$root/export.json");
  check(
    File("$root/export.json").readAsStringSync() == jsonEncode(d.toDict()),
    () => ["export"],
  );
  d.close();
  for (final p in [path, "$root/backup"]) {
    final e = open(p);
    check.same(content(e.toDict()), content(m.toDict()), () => ["last", p]);
    e.close();
  }
  add(count, "sequences");
}

/// 閉じ忘れたファイルが無いことを確かめる。
void noOpenFiles(String root) {
  if (!Platform.isLinux) return;
  final open = [
    for (final f in Directory("/proc/self/fd").listSync(followLinks: false))
      if (f is Link) try_(() => f.targetSync()) ?? "",
  ].where((p) => p.startsWith(root)).toList();
  if (open.isNotEmpty) throw StateError("Files are still open: $open");
}

T? try_<T>(T Function() f) {
  try {
    return f();
  } on FileSystemException {
    return null;
  }
}

void run(int seed, double seconds, int stride, Count count) {
  Logger.root.level = Level.OFF;
  final w = Stopwatch()..start();
  final tmp = Directory.systemTemp.createTempSync("dtdb_random_");
  try {
    while (w.elapsedMilliseconds < seconds * 1000) {
      final root = Directory("${tmp.path}/$seed")..createSync();
      oneSequence(seed, root.path, count);
      noOpenFiles(root.path);
      root.deleteSync(recursive: true); // Windows では、開いたままのファイルがあると失敗する
      seed += stride;
    }
  } catch (_) {
    print("seed $seed, ${tmp.path}"); // ignore: avoid_print
    rethrow;
  }
  tmp.deleteSync(recursive: true);
}

void main(List<String> args) {
  useEncoding(args);
  final Count count = {};
  run(int.parse(args[0]), double.parse(args[1]), 1000, count);
  // ignore: avoid_print
  print(count);
}
