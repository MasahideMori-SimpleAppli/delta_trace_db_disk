/// delta_trace_db 0.11 で加わった機能と、0.11.3 までに直された不具合のうち、ディスク保存版で確かめること。
/// 結果がインメモリ版と同じことは、compat/ の公開テストと random_queries.dart で確かめている。
library;

import 'dart:convert';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db/src/db/util_text.dart' as memory;
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:delta_trace_db_disk/src/text.dart' as disk;
import 'package:logging/logging.dart';
import 'package:test/test.dart';

import 'helper.dart';

typedef Item = Map<String, dynamic>;

void add(
  DeltaTraceDiskDatabaseSync db,
  List<Item> items, {
  String target = "c",
  String? serialKey,
}) => expect(
  db
      .executeQuery(
        RawQueryBuilder.add(
          target: target,
          rawAddData: items,
          serialKey: serialKey,
        ).build(),
      )
      .isSuccess,
  true,
);

void main() {
  Logger.root.level = Level.OFF;
  late DeltaTraceDiskDatabaseSync db;
  setUp(() {
    db = DeltaTraceDiskDatabaseSync("${temp()}/db", autoCompact: false);
    // フォルダを消す前に閉じる（Windows では、開いたままのファイルを消せない）
    addTearDown(db.close);
  });

  test("a long text does not take the square of its length", () {
    // 0.5.0 は、2万文字で数秒かかっていた
    const int n = 50000;
    for (final text in [
      "あ" * n,
      "漢" * n,
      "${"漢" * n}abc",
      "a" * n,
      "a|" * (n ~/ 2),
      "${"取り" * (n ~/ 2)}abc",
      "あ${"_" * n}あ",
      "${"ア" * n}漢",
      "a." * (n ~/ 2),
    ]) {
      final w = Stopwatch()..start();
      disk.splitWords(text);
      expect(
        w.elapsedMilliseconds,
        lessThan(2000),
        reason: text.substring(0, 5),
      );
    }
  });

  test("the words are the same as the memory version", () {
    for (final text in [
      ...["取り消し|undo", "a|b|", "|a|b", "a||b c", "取消｜キャンセル サーバー", "、。|x", "｜"],
      ...["漢字とカナ 取り消しの森abc", "漢り漢り漢", "あ__あ", "-a-b-", "ｻｰﾊﾞｰの取り消し処理"],
      ...["x 取り消し|取消|undo y", "_", "..", "a-", "漢-", "__あ.い--"],
    ]) {
      final a = disk.TextSearch(text), b = memory.TextSearch(text);
      expect(
        [for (final w in a.words) w.text],
        [for (final w in b.words) w.text],
      );
      for (final d in [
        ...[
          "取消",
          "取り消し",
          "undo a",
          "b",
          "サーバ",
          "漢字",
          "森 abc x",
          "",
          "カナ",
          text,
        ],
      ]) {
        expect(a.add(d), b.add(d));
      }
      expect(a.ranked(), b.ranked());
    }
  });

  test("importing NaN at the maximum depth", () {
    dynamic v = double.nan;
    for (int i = 0; i < 98; i++) {
      v = <dynamic>[v];
    }
    add(db, [
      {"v": v},
    ]);
    final String d = jsonEncode(db.toDict());
    db.importDict(jsonDecode(d));
    expect(jsonEncode(db.toDict()), d);
  });

  test("a dry run changes nothing and writes nothing", () {
    add(db, [
      for (int i = 0; i < 3; i++) {"id": -1, "v": i},
    ], serialKey: "id");
    int calls = 0;
    db.addListener("c", () => calls++);
    final int size = db.stats()["log_bytes"], commit = db.commitId;
    final String before = jsonEncode(db.toDict());
    final q = TransactionQuery(
      queries: [
        RawQueryBuilder.add(
          target: "c",
          rawAddData: [
            {"id": -1, "v": 9},
          ],
          serialKey: "id",
        ).build(),
        RawQueryBuilder.delete(
          target: "c",
          queryNode: FieldEquals("v", 0),
        ).build(),
        RawQueryBuilder.patch(
          target: "c",
          queryNode: FieldEquals("v", 1),
          updates: [FieldUpdate(EnumFieldUpdateType.set_, "x", value: 1)],
        ).build(),
        RawQueryBuilder.upsert(
          target: "new",
          rawAddData: [
            {"k": 1},
          ],
          matchKeys: ["k"],
        ).build(),
      ],
    );
    var r =
        db.executeQueryObject(jsonDecode(jsonEncode(DryRunQuery(q).toDict())))
            as DryRunResult;
    expect(r.isSuccess, true);
    expect(
      [
        for (final c in r.changes)
          [c["collection"], c["added"], c["changed"], c["deleted"]],
      ],
      [
        ["c", 1, 1, 1],
        ["new", 1, 0, 0],
      ],
    );
    expect(r.changes[0]["examples"], [
      {
        "before": {"id": 0, "v": 0},
        "after": null,
      },
      {
        "before": {"id": 1, "v": 1},
        "after": {"id": 1, "v": 1, "x": 1},
      },
      {
        "before": null,
        "after": {"id": 3, "v": 9},
      },
    ]);
    expect(db.stats()["log_bytes"], size);
    expect(db.commitId, commit);
    expect(jsonEncode(db.toDict()), before);
    expect(calls, 0);
    // 検索できない利用者には、数だけを返す
    final allow = {
      "c": Permission([EnumQueryType.delete]),
    };
    r = db.executeDryRun(
      DryRunQuery(q.queries[1]),
      collectionPermissions: allow,
    );
    expect(r.changes[0]["deleted"], 1);
    expect(r.changes[0]["examples"], isEmpty);
    r = db.executeDryRun(
      DryRunQuery(q.queries[0]),
      collectionPermissions: allow,
    );
    expect(r.isSuccess, false);
    expect(db.executeQueryObject(q).isSuccess, true);
    expect(calls, 1);
    expect(db.commitId, commit + 1);
  });

  test("only what fits is returned", () {
    add(db, [
      for (int i = 0; i < 1000; i++)
        {
          "id": i,
          "t": "x" * 50,
          "o": {"a": i, "b": 0},
        },
    ]);
    db.compact();
    final List<Item> seen = [];
    int? offset = 0;
    while (offset != null) {
      final q =
          RawQueryBuilder.search(
              target: "c",
              queryNode: FieldGreaterThanOrEqual("id", 0),
              offset: offset,
            ).build()
            ..resultFields = ["id", "o.a"]
            ..maxResultBytes = 2000;
      final r = db.executeQuery(q);
      expect(jsonEncode(r.result).length, lessThanOrEqualTo(2000));
      expect(r.isTruncated, r.nextOffset != null);
      seen.addAll(r.result);
      offset = r.nextOffset;
    }
    expect(seen, [
      for (int i = 0; i < 1000; i++)
        {
          "id": i,
          "o": {"a": i},
        },
    ]);
  });

  test("doubles are counted the same as in the Python version", () {
    // Python版の同じ名前の試験と、同じ値。塊に整理する前と後の両方で確かめる。
    final List<dynamic> values = [
      ...[1e16, -1.5e20, 1e21, 1.5e-5, 1e-6, -1e-7, -0.0],
      ...[double.nan, double.negativeInfinity],
      {
        "a": [
          1e16,
          {"b": 1.5e-10},
        ],
      },
      "1e16",
    ];
    const sizes = [19, 24, 5, 8, 8, 5, 4, 16, 22, 41, 6];
    add(db, [
      for (final v in values) {"v": v},
    ]);
    for (int k = 0; k < 2; k++) {
      int total = 2;
      for (int i = 0; i < sizes.length; i++) {
        total += sizes[i] + 6 + (i > 0 ? 1 : 0); // {"v":} と、区切り
        for (final (b, n) in [(total - 1, i), (total, i + 1)]) {
          final r = db.executeQuery(
            RawQueryBuilder.getAll(target: "c").setMaxResultBytes(b).build(),
          );
          final bool cut = n < values.length;
          expect(
            (r.result.length, r.isTruncated, r.nextOffset),
            (n, cut, cut && n > 0 ? n : null),
            reason: "${values[i]} $b",
          );
        }
      }
      db.compact();
    }
  });

  test("the schema and its permissions", () {
    add(db, [
      for (int i = 0; i < 1000; i++) {"k": i, "kind": "ab"[i % 2]},
    ]);
    add(db, [
      {"s": 1},
    ], target: "secret");
    db.compact();
    QueryResult schema(String target, [List<EnumQueryType>? allows, int? n]) =>
        db.executeQuery(
          RawQueryBuilder.getSchema(target: target, limit: n).build(),
          collectionPermissions: allows == null
              ? null
              : {"c": Permission(allows)},
        );
    expect([for (final c in schema("*").result) c["length"]], [1000, 1]);
    // 周期的に並ぶ値も、一部を調べるだけで見つかる
    final kinds = (schema("c", null, 10).result[0]["fields"] as List)
        .firstWhere((f) => f["name"] == "kind")["examples"];
    expect([...kinds]..sort(), ["a", "b"]);
    const get = EnumQueryType.getSchema;
    final r = schema("*", [get]);
    expect([for (final c in r.result) c["collection"]], ["c"]);
    expect(r.result[0]["fields"][0].containsKey("examples"), false);
    expect(schema("secret", [get]).isSuccess, false);
    final s = schema("c", [get, EnumQueryType.search]);
    expect(s.result[0]["fields"][0].containsKey("examples"), true);
  });

  test("a wrong value in the JSON of a history query", () {
    add(db, [
      {"v": 1},
    ]);
    for (final (Item src, String why) in [
      ({"className": "HistoryQuery", "withChanges": "false"}, "withChanges"),
      ({"className": "HistoryQuery", "oldestFirst": 0}, "oldestFirst"),
      ({"className": "HistoryQuery", "target": 1}, "target"),
      ({"className": "HistoryQuery", "itemNode": "x"}, "itemNode"),
      (
        {"className": "UndoQuery", "commitId": 1, "skipConflicts": "false"},
        "skipConflicts",
      ),
    ]) {
      expect(
        () => db.executeQueryObject(src),
        throwsA(
          isA<QueryFormatError>().having(
            (e) => e.where,
            "where",
            "${src["className"]}.$why",
          ),
        ),
      );
    }
    expect(db.commitId, 1);
    expect(
      db.executeQueryObject(<String, dynamic>{
        "className": "HistoryQuery",
        "maxChanges": null,
      }).isSuccess,
      true,
    );
  });

  test("the asynchronous version", () async {
    final a = await DeltaTraceDiskDatabase.open("${temp()}/db");
    try {
      await a.executeQuery(
        RawQueryBuilder.add(
          target: "users",
          rawAddData: [
            {"name": "a"},
          ],
        ).build(),
      );
      final dry = await a.executeDryRun(
        DryRunQuery(RawQueryBuilder.clear(target: "users").build()),
      );
      expect(dry.changes.single["deleted"], 1);
      expect(a.commitId, 1);
      final r = await a.executeQueryObject(<String, dynamic>{
        "className": "Query",
        "type": "search",
        "target": "user",
        "queryNode": FieldEquals("name", "a").toDict(),
        "withWarnings": true,
        "limt": 1,
      });
      expect(
        [for (final w in (r as QueryResult).warnings!) w["code"]],
        ["unknownKey", "unknownCollection"],
      );
      // 別の isolate で起きたエラーも、理由が分かる形で届く
      await expectLater(
        a.executeQueryObject(<String, dynamic>{
          "className": "Query",
          "type": "serch",
          "target": "users",
        }),
        throwsA(
          isA<QueryFormatError>().having((e) => e.candidates, "candidates", [
            "search",
          ]),
        ),
      );
    } finally {
      await a.close();
    }
  });

  test("the length of the text is limited", () {
    add(db, [
      {"t": "漢字"},
    ]);
    for (final c in ["漢", "ー", "😀"]) {
      for (final Object Function(String) q in [
        (t) => RawQueryBuilder.searchText(target: "c", text: t).build(),
        (t) => HistoryQuery(text: t),
      ]) {
        expect(db.executeQueryObject(q(c * 1000)).isSuccess, true);
        final r = db.executeQueryObject(q(c * 1001));
        expect(r.isSuccess, false);
        expect(
          r is HistoryResult ? r.errorMessage : (r as QueryResult).errorMessage,
          "text must be 1000 characters or less.",
        );
      }
    }
  });

  test("undo and history permissions prevent leaks and bypasses", () {
    Cause makeCause(String why) => Cause(
      who: Actor(EnumActorType.human, "admin"),
      when: TemporalTrace(
        nodes: [
          TimestampNode(timestamp: DateTime.now().toUtc(), location: "test"),
        ],
      ),
      what: "test",
      why: why,
      from: "test",
    );
    // 1) UndoQuery の衝突情報経由で権限外コレクションのデータや原因が漏れない
    add(db, [
      {"id": 1, "ssn": "123-45-6789", "role": "user"},
    ], target: "secret");
    db.executeQuery(
      RawQueryBuilder.update(
        target: "secret",
        queryNode: FieldEquals("id", 1),
        overrideData: {"role": "admin"},
        cause: makeCause("promote"),
      ).build(),
    );
    db.executeQuery(
      RawQueryBuilder.update(
        target: "secret",
        queryNode: FieldEquals("id", 1),
        overrideData: {"role": "owner"},
        cause: makeCause("owner-change"),
      ).build(),
    );
    final u1 = db.undo(
      UndoQuery(2),
      collectionPermissions: const {},
      allowHistory: true,
    );
    expect(u1.isSuccess, false);
    expect(u1.errorMessage, "Operation not permitted.");
    expect(u1.conflicts, isEmpty);
    expect(jsonEncode(u1.toDict()), isNot(contains("123-45-6789")));
    // 2) 空コレクション作成の取り消しで、権限なしに drop できない
    db.executeQuery(
      RawQueryBuilder.add(
        target: "empty_col",
        rawAddData: const [],
        mustAffectAtLeastOne: false,
      ).build(),
    );
    final int cEmpty = db.commitId;
    expect(
      db
          .undo(
            UndoQuery(cEmpty),
            collectionPermissions: const {},
            allowHistory: true,
          )
          .isSuccess,
      false,
    );
    expect(db.collectionNames(), contains("empty_col"));
    // 3) removeCollection 権限なしでは作成コミットの取り消しで削除できない
    add(db, [
      {"k": 1},
    ], target: "owned");
    final int cOwned = db.commitId;
    expect(
      db
          .undo(
            UndoQuery(cOwned),
            collectionPermissions: {
              "owned": Permission([EnumQueryType.search, EnumQueryType.delete]),
            },
            allowHistory: true,
          )
          .isSuccess,
      false,
    );
    expect(db.collectionNames(), contains("owned"));
    expect(
      db
          .undo(
            UndoQuery(cOwned),
            collectionPermissions: {
              "owned": Permission([
                EnumQueryType.search,
                EnumQueryType.delete,
                EnumQueryType.removeCollection,
              ]),
            },
            allowHistory: true,
          )
          .isSuccess,
      true,
    );
    expect(db.collectionNames(), isNot(contains("owned")));
    // 4) searchHistory で他コレクションの Cause や copyCollection 元が漏れない
    db.executeTransactionQuery(
      TransactionQuery(
        queries: [
          RawQueryBuilder.add(
            target: "secret",
            rawAddData: [
              {"v": 1},
            ],
            cause: makeCause("TOP_SECRET_WHY"),
          ).build(),
          RawQueryBuilder.add(
            target: "public",
            rawAddData: [
              {"v": 2},
            ],
          ).build(),
        ],
      ),
    );
    final perms = {
      "public": Permission([EnumQueryType.search]),
    };
    final h1 = db.searchHistory(
      HistoryQuery(target: "public", text: "TOP_SECRET_WHY"),
      collectionPermissions: perms,
      allowHistory: true,
    );
    expect(h1.isSuccess, true);
    expect(h1.commits, isEmpty);
    final h2 = db.searchHistory(
      HistoryQuery(target: "public"),
      collectionPermissions: perms,
      allowHistory: true,
    );
    expect(h2.isSuccess, true);
    expect(jsonEncode(h2.toDict()), isNot(contains("TOP_SECRET_WHY")));
    expect(jsonEncode(h2.toDict()), isNot(contains("secret")));
    db.executeQuery(
      RawQueryBuilder.copyCollection(
        target: "secret",
        copyTo: "pub_copy",
      ).build(),
    );
    final h3 = db.searchHistory(
      HistoryQuery(target: "pub_copy"),
      collectionPermissions: {
        "pub_copy": Permission([EnumQueryType.search]),
      },
      allowHistory: true,
    );
    expect(h3.isSuccess, true);
    expect(jsonEncode(h3.toDict()), isNot(contains("secret")));
    // 5) UndoQuery.fromDict で空の cause を受け付ける
    expect(
      UndoQuery.fromDict({"commitId": 1, "cause": <String, dynamic>{}}).cause,
      isNull,
    );
  });

  test(
    "history tracker multi-op transactions and patch returnData isolation",
    () {
      // 1) 未存在コレクションに add(不一致) + update(一致) を1トランザクションで実行
      db.executeTransactionQuery(
        TransactionQuery(
          queries: [
            RawQueryBuilder.add(
              target: "orders",
              rawAddData: [
                {"id": 1, "status": "draft"},
              ],
            ).build(),
            RawQueryBuilder.update(
              target: "orders",
              queryNode: FieldEquals("id", 1),
              overrideData: {"status": "paid"},
            ).build(),
          ],
        ),
      );
      final r1 = db.searchHistory(
        HistoryQuery(
          target: "orders",
          itemNode: FieldEquals("status", "paid"),
          withChanges: true,
        ),
      );
      expect(r1.isSuccess, true);
      expect(r1.commits.length, 1);
      expect(r1.commits[0]["changes"][0]["before"], isNull);
      expect(r1.commits[0]["changes"][0]["after"]["status"], "paid");
      // 2) 大要素の patch(一致) + delete
      add(db, [
        {"id": 10, "status": "draft", "pad": "x" * 5000},
      ], target: "big");
      db.executeTransactionQuery(
        TransactionQuery(
          queries: [
            RawQueryBuilder.patch(
              target: "big",
              queryNode: FieldEquals("id", 10),
              updates: [
                FieldUpdate(EnumFieldUpdateType.set_, "status", value: "paid"),
              ],
            ).build(),
            RawQueryBuilder.delete(
              target: "big",
              queryNode: FieldEquals("id", 10),
            ).build(),
          ],
        ),
      );
      final r2 = db.searchHistory(
        HistoryQuery(
          target: "big",
          itemNode: FieldEquals("status", "paid"),
          withChanges: true,
        ),
      );
      expect(r2.isSuccess, true);
      expect(r2.commits.length, 1);
      expect(r2.commits[0]["changes"][0]["after"], isNull);
      // 3) 大要素への2回 patch で二重適用されない
      add(db, [
        {
          "id": 20,
          "status": "draft",
          "tags": ["a"],
          "pad": "y" * 5000,
        },
      ], target: "big2");
      db.executeTransactionQuery(
        TransactionQuery(
          queries: [
            RawQueryBuilder.patch(
              target: "big2",
              queryNode: FieldEquals("id", 20),
              updates: [
                FieldUpdate(EnumFieldUpdateType.set_, "status", value: "paid"),
              ],
            ).build(),
            RawQueryBuilder.patch(
              target: "big2",
              queryNode: FieldEquals("id", 20),
              updates: [
                FieldUpdate(EnumFieldUpdateType.append_, "tags", values: ["b"]),
              ],
            ).build(),
          ],
        ),
      );
      final r3 = db.searchHistory(
        HistoryQuery(
          target: "big2",
          itemNode: FieldEquals("status", "paid"),
          withChanges: true,
        ),
      );
      expect(r3.isSuccess, true);
      expect(r3.commits[0]["changes"][0]["after"]["tags"], ["a", "b"]);
      // 4) patch(returnData: true) の戻り値を変更しても複製先キャッシュが壊れない
      add(db, [
        {
          "id": 1,
          "nested": {"x": 1},
          "v": 0,
          "pad": "a" * 5000,
        },
      ], target: "pa");
      db.executeQuery(
        RawQueryBuilder.patch(
          target: "pa",
          queryNode: FieldEquals("id", 1),
          updates: [FieldUpdate(EnumFieldUpdateType.set_, "v", value: 1)],
        ).build(),
      );
      db.executeQuery(
        RawQueryBuilder.copyCollection(target: "pa", copyTo: "pb").build(),
      );
      final pr = db.executeQuery(
        RawQueryBuilder.patch(
          target: "pa",
          queryNode: FieldEquals("id", 1),
          updates: [
            FieldUpdate(EnumFieldUpdateType.set_, "pad", value: "b" * 5000),
          ],
          returnData: true,
        ).build(),
      );
      expect(pr.isSuccess, true);
      (pr.result[0]["nested"] as Map)["x"] = 999;
      expect(db.collectionToDict("pb")!["data"][0]["nested"]["x"], 1);
    },
  );

  // 要素の深さの上限に、履歴の結果の外側の段は数えない
  test("the deepest data can be returned as history", () {
    dynamic v = double.infinity;
    for (int i = 0; i < 98; i++) {
      v = <String, dynamic>{"d": v};
    }
    add(db, [
      {"id": 1},
    ]);
    final u = db.executeQuery(
      RawQueryBuilder.update(
        target: "c",
        queryNode: FieldEquals("id", 1),
        overrideData: {"x": v},
      ).build(),
    );
    expect(u.isSuccess, true);
    final r = db.searchHistory(HistoryQuery(target: "c"));
    final String json = jsonEncode(r.toDict());
    expect(jsonEncode(HistoryResult.fromDict(jsonDecode(json)).toDict()), json);
    expect(db.undo(UndoQuery(db.commitId)).toDict()["isSuccess"], true);
  });

  // 以前の版は、今の delta_trace_db が断る値を保存できた。その確定だけを error にして、続きを返す
  test("history continues after a query that cannot be restored", () {
    add(db, [
      {"id": 1},
    ]);
    QueryNode node = FieldEquals("id", 1);
    for (int i = 0; i < 101; i++) {
      node = AndNode([node]);
    }
    final u = RawQueryBuilder.update(
      target: "c",
      queryNode: node,
      overrideData: {"x": 1},
    ).build();
    expect(db.executeQuery(u).isSuccess, true);
    add(db, [
      {"id": 2},
    ]);
    final h = db.history().toList();
    expect([for (final x in h) x.commitId], [1, 2, 3]);
    expect([for (final x in h) x.query == null], [false, true, false]);
    expect(h[1].error, contains("exceeded max allowed nesting depth"));
    expect([h[0].error, h[2].error], [null, null]);
  });
}
