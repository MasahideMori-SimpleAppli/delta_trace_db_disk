/// 公開しているクラスの中身。リスナーと、時間のかかる処理の進め方だけは、使う側（同期版と、
/// 別の isolate で動く非同期版）が受け持つ。
library;

import 'dart:io';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db/src/query/util_warning.dart';
import 'package:file_state_manager/file_state_manager.dart';
import 'package:logging/logging.dart';

import 'engine.dart';
import 'errors.dart';
import 'history.dart' as h;
import 'json.dart';
import 'queries.dart';
import 'query_run.dart';
import 'state.dart';

final Logger logger = Logger("delta_trace_db_disk");

typedef Permissions = Map<String, Permission>?;

/// (en) One commit in the history.
///
/// (ja) 履歴の中の、1回の確定です。
class HistoryEntry {
  /// (en) The number of the commit. It starts with 1 and increases by 1.
  ///
  /// (ja) 確定の番号です。1 から始まり、1 ずつ増えます。
  final int commitId;

  /// (en) The time of the commit (UTC).
  ///
  /// (ja) 確定の時刻（UTC）です。
  final DateTime time;

  /// (en) The executed Query or TransactionQuery, including the added data.
  /// It can be executed on the in-memory version. Null if the commit was not
  /// made by a query. Items skipped by skipDuplicateKeys are not included.
  ///
  /// (ja) 実行した Query か TransactionQuery で、追加したデータも含みます。
  /// インメモリ版でも実行できます。クエリによる確定でなければ null です。
  /// skipDuplicateKeys で追加されなかった要素は含みません。
  final Object? query;

  /// (en) "query", or the name of the method that made the commit.
  ///
  /// (ja) "query"、または確定を行ったメソッドの名前（Python 版での名前）です。
  final String kind;

  /// (en) The version of the Query class when the query was executed. If it is
  /// lower than Query.version, the conditions may match other items when the
  /// query is executed again. restoreTo does not execute queries, so it always
  /// restores the contents of that time.
  ///
  /// (ja) 実行したときの Query クラスのバージョンです。今の Query.version より小さい場合、
  /// 再実行したときに、条件に合う要素が当時と異なることがあります。restoreTo はクエリを
  /// 実行しないので、常に当時の内容に戻ります。
  final String? queryVersion;

  /// (en) The commit that this commit undid.
  ///
  /// (ja) この確定が取り消した確定の番号です。
  final int? undoOf;

  /// (en) The Cause of the query, or that of the UndoQuery.
  ///
  /// (ja) クエリ、または UndoQuery の Cause です。
  final Cause? cause;

  /// (en) Why [query] or [cause] could not be restored, although the commit
  /// has it. It is then null. This happens if the query was saved by an earlier
  /// version and has a value that the current delta_trace_db refuses. Check
  /// this before executing the queries again, or the change of this commit will
  /// be missing.
  ///
  /// (ja) 確定に [query] や [cause] があるのに、復元できなかった理由です。その場合、
  /// 復元できなかったものは null になります。以前の版が保存したクエリに、今の delta_trace_db
  /// では使えない値があると起こります。クエリを再実行する前に確かめてください。
  /// 確かめないと、この確定の変更が抜けます。
  final String? error;

  HistoryEntry({
    required this.commitId,
    required this.time,
    required this.query,
    required this.kind,
    this.queryVersion,
    this.undoOf,
    this.cause,
    this.error,
  });
}

/// この条件で検索できるか。denyRegex も含めて、search か searchOne のクエリと同じように調べる。
bool _maySearch(
  Map<String, Permission> permissions,
  String name,
  QueryNode? node,
) => [EnumQueryType.search, EnumQueryType.searchOne].any(
  (t) => UtilQuery.checkPermissions(
    Query(target: name, type: t, queryNode: node),
    permissions,
  ),
);

/// [what] ができるか。search は searchOne でもよい。
bool _may(
  Map<String, Permission> permissions,
  String name,
  EnumQueryType what,
) {
  final List<EnumQueryType>? allows = permissions[name]?.allows;
  return allows != null &&
      (allows.contains(what) ||
          what == EnumQueryType.search &&
              allows.contains(EnumQueryType.searchOne));
}

/// 履歴のクエリ辞書が参照するコレクションの名前。
List<String> _queryRefs(Map<String, dynamic> q) {
  final List<String> out = [];
  for (final k in const ["target", "copyTo"]) {
    final v = q[k];
    if (v is String && v.isNotEmpty) out.add(v);
  }
  final joins = q["joins"];
  if (joins is List) {
    for (final j in joins) {
      if (j is Map && j["collection"] is String) out.add(j["collection"]);
    }
  }
  final m = q["mergeQueryParams"];
  if (m is Map) {
    for (final k in const ["base", "output", "serialBase"]) {
      final v = m[k];
      if (v is String && v.isNotEmpty) out.add(v);
    }
    final src = m["source"];
    if (src is List) {
      for (final v in src) {
        if (v is String && v.isNotEmpty) out.add(v);
      }
    }
  }
  return out;
}

const Map<String, bool> _defaults = {
  "returnData": false,
  "resetSerial": false,
  "mustAffectAtLeastOne": true,
  "addMissingFields": true,
  "withWarnings": false,
};

/// ログに残すクエリ。既定値は省く。追加するデータは同じフレームにあるので、ここには持たない。
/// upsert だけは、渡されたデータと書いた要素が違うので、データを持つ。
Map<String, dynamic> slim(Query q) {
  final data = q.addData;
  final csv = q.csvText;
  final mask = q.maskFields, skip = q.skipDuplicateKeys;
  final bool has =
      (data != null || csv != null) && q.type != EnumQueryType.upsert;
  final Map<String, dynamic> d;
  try {
    if (has) q.addData = q.csvText = null; // データの写しを作らせない
    q
      ..maskFields = usedMaskFields(q)
      ..skipDuplicateKeys = usedSkipKeys(q);
    d = q.toDict();
  } finally {
    if (has) {
      q.addData = data;
      q.csvText = csv;
    }
    q
      ..maskFields = mask
      ..skipDuplicateKeys = skip;
  }
  d.removeWhere((k, v) => v == null || v is bool && _defaults[k] == v);
  if (has) d["addData"] = r"$rows";
  if (d["cause"] != null) d["cause"] = h.slimCause(d["cause"]);
  return d;
}

/// ログに残した形のクエリを、実行できる形に戻す。CSV の追加は、変換済みのデータの追加にする。
Query _full(Map<String, dynamic> d, List<Item> rows) {
  d = {..._defaults, ...d};
  if (d["addData"] == r"$rows") {
    d["addData"] = rows;
    d["type"] =
        const {"addCsv": "add", "clearAddCsv": "clearAdd"}[d["type"]] ??
        d["type"];
  }
  return Query.fromDict(d);
}

/// ログに残す形。
Map<String, dynamic> _logged(CloneableFile q) => q is Query
    ? slim(q)
    : {
        "className": TransactionQuery.className,
        "version": TransactionQuery.version,
        "queries": [for (final i in (q as TransactionQuery).queries) slim(i)],
      };

class Core {
  final Engine e;

  /// 直前の処理で、内容が変わったコレクション。受け取る側が空にする。
  List<String> changed = [];

  Core(this.e);

  int get commitId => e.state.commitId;

  Map<String, Col> get _cols {
    e.checkOpen();
    return e.state.cols;
  }

  List<String> names() => _cols.keys.toList();

  // ------------------------------------------------------------ クエリ
  QueryExecutionResult executeQueryObject(
    Object query,
    Permissions permissions,
    bool allowHistory,
  ) {
    final Object q = parseQuery(query);
    // DBの変更後に例外が出ないよう、警告は実行前に作る
    final warnings = unknownKeys(query, q);
    final QueryExecutionResult r = switch (q) {
      Query() => executeQuery<dynamic>(q, permissions),
      TransactionQuery() => executeTransactionQuery(q, permissions),
      DryRunQuery() => executeDryRun(q, permissions),
      HistoryQuery() => searchHistory(q, permissions, allowHistory),
      UndoQuery() => undo(q, permissions, allowHistory),
      _ => throw ArgumentError("Unsupported query type"),
    };
    return addWarnings(r, warnings);
  }

  /// Map を、クエリのオブジェクトに直す。
  static Object parseQuery(Object query) {
    if (query is! Map<String, dynamic>) return query;
    return switch (query["className"]) {
      "Query" => Query.fromDict(query),
      "TransactionQuery" => TransactionQuery.fromDict(query),
      "DryRunQuery" => DryRunQuery.fromDict(query),
      "HistoryQuery" => HistoryQuery.fromDict(query),
      "UndoQuery" => UndoQuery.fromDict(query),
      _ => throw ArgumentError("Unsupported query class"),
    };
  }

  /// Map で渡されたクエリの、使わないキーの警告。[q] は、それを直したもの。
  static List<Map<String, dynamic>> unknownKeys(Object query, Object q) =>
      query is Map<String, dynamic> && q is Query && q.withWarnings
      ? UtilWarning.unknownKeys(
          query,
          Query(target: "", type: q.type).toDict().keys,
        )
      : const [];

  static QueryExecutionResult addWarnings(
    QueryExecutionResult r,
    List<Map<String, dynamic>> warnings,
  ) {
    if (warnings.isNotEmpty && r is QueryResult) {
      r.warnings = [...warnings, ...?r.warnings];
    }
    return r;
  }

  QueryResult<T> executeQuery<T>(Query q, Permissions permissions) {
    if (isRead(q)) return _run<T>(View.read(_cols), q, permissions, changed);
    QueryResult<T> r;
    try {
      r = e.write((tx) {
        final r = _run<T>(View.write(tx), q, permissions, changed);
        return (r, r.isSuccess ? {"q": slim(q)} : null);
      });
    } on ArgumentError catch (e, stack) {
      r = _error(q, "executeQuery ArgumentError", e, stack); // ログに書けない値
    } on TypeError catch (e, stack) {
      r = _error(q, "executeQuery ArgumentError", e, stack);
    }
    if (!r.isSuccess) changed.clear();
    return r;
  }

  static QueryResult<T> _failed<T>(Query q, String message) => QueryResult<T>(
    isSuccess: false,
    target: q.target,
    type: q.type,
    result: [],
    dbLength: -1,
    updateCount: 0,
    hitCount: 0,
    errorMessage: message,
  );

  static QueryResult<T> _error<T>(
    Query q,
    String message,
    Object e,
    StackTrace s,
  ) {
    logger.severe(message, e, s);
    return _failed(q, UtilQuery.missingParameter(q) ?? message);
  }

  static QueryResult<T> _run<T>(
    View view,
    Query q,
    Permissions permissions,
    List<String> changed,
  ) {
    final List<Map<String, dynamic>> warnings = [];
    if (q.withWarnings) {
      // 更新で項目が増えたり、削除で無くなったりする前に調べる
      try {
        warnings.addAll(
          UtilQuery.checkPermissions(q, permissions)
              ? warningsOf(view, q, permissions)
              : UtilWarning.notPermitted(q, permissions ?? {}),
        );
      } on DiskDatabaseException {
        rethrow;
      } on IOException {
        rethrow;
      } on OutOfMemoryError {
        rethrow;
      } catch (e, stack) {
        logger.severe("Checking for warnings failed", e, stack);
      }
    }
    final QueryResult<T> r = _runOne<T>(view, q, permissions, changed);
    if (r.isTruncated && r.result.isEmpty) {
      warnings.add({
        "code": "resultTooLarge",
        "where": "maxResultBytes",
        "name": "maxResultBytes",
        "message":
            "Even the first item is larger than maxResultBytes. "
            "Select fields with resultFields, or use a larger value.",
      });
    }
    r.warnings = warnings.isEmpty ? null : warnings;
    return r;
  }

  static QueryResult<T> _runOne<T>(
    View view,
    Query q,
    Permissions permissions,
    List<String> changed,
  ) {
    try {
      if (!UtilQuery.checkPermissions(q, permissions)) {
        return _failed(q, "Operation not permitted.");
      }
      return QueryRun<T>(view, q, changed, permissions).run();
    } on DiskDatabaseException {
      rethrow; // 保存に関する問題は、クエリの失敗と区別する
    } on IOException {
      rethrow;
    } on OutOfMemoryError {
      rethrow;
    } on ArgumentError catch (e, stack) {
      return _error(q, "executeQuery ArgumentError", e, stack);
    } catch (e, stack) {
      return _error(q, "executeQuery Unexpected Error", e, stack);
    }
  }

  static TransactionQueryResult _transactionFailed([
    String message = "Transaction failed",
  ]) => TransactionQueryResult(
    isSuccess: false,
    results: [],
    errorMessage: message,
  );

  static bool _isForbidden(Query q) => const {
    EnumQueryType.removeCollection,
    EnumQueryType.merge,
    EnumQueryType.copyCollection,
  }.contains(q.type);

  static TransactionQueryResult _transaction(
    View view,
    TransactionQuery q,
    Permissions permissions,
    List<String> changed,
  ) {
    if (q.queries.any(_isForbidden)) {
      return _transactionFailed(
        "The query contains a type that is not permitted to be executed "
        "within a transaction.",
      );
    }
    final List<QueryResult> results = [];
    for (int k = 0; k < q.queries.length; k++) {
      final Query i = q.queries[k];
      // 何番目のクエリの変更かを記録し、履歴からクエリを組み立て直せるようにする
      if (!isRead(i)) view.tx!.run(["q", k]);
      final r = _run<dynamic>(view, i, permissions, changed);
      if (!r.isSuccess) {
        logger.severe("executeTransactionQuery: Transaction failed");
        return _transactionFailed();
      }
      results.add(r);
    }
    return TransactionQueryResult(isSuccess: true, results: results);
  }

  TransactionQueryResult executeTransactionQuery(
    TransactionQuery q,
    Permissions permissions,
  ) {
    if (q.queries.any(_isForbidden) || q.queries.every(isRead)) {
      return _transaction(View.read(_cols), q, permissions, changed);
    }
    TransactionQueryResult r;
    try {
      r = e.write((tx) {
        final r = _transaction(View.write(tx), q, permissions, changed);
        if (!r.isSuccess ||
            tx.ops.every((op) => op[0] == "q") && tx.cols.isEmpty) {
          return (r, null);
        }
        return (r, {"q": _logged(q)});
      });
    } on ArgumentError catch (e, stack) {
      logger.severe("executeTransactionQuery: Transaction failed", e, stack);
      r = _transactionFailed();
    } on TypeError catch (e, stack) {
      logger.severe("executeTransactionQuery: Transaction failed", e, stack);
      r = _transactionFailed();
    }
    if (!r.isSuccess) changed.clear();
    return r;
  }

  /// 試し実行。変更は確定も保存もしない。
  DryRunResult executeDryRun(DryRunQuery q, Permissions permissions) {
    e.checkOpen();
    final Tx tx = e.state.begin(); // ログには流さない
    final query = q.query;
    QueryExecutionResult r = query is TransactionQuery
        ? _transaction(View.write(tx), query, permissions, [])
        : _run<dynamic>(View.write(tx), query as Query, permissions, []);
    if (r.isSuccess && tx.ops.isNotEmpty) {
      try {
        JsonWriter().value(_logged(query));
      } catch (e, stack) {
        // 本当に実行しても、ログに書けずに失敗する
        r = query is TransactionQuery
            ? _transactionFailed()
            : _error(query as Query, "executeQuery ArgumentError", e, stack);
      }
    }
    return DryRunResult(r, [
      if (r.isSuccess)
        for (final name in touchedNames(
          query is TransactionQuery ? query.queries : [query as Query],
        ))
          ?difference(
            tx,
            name,
            permissions == null || UtilQuery.canRead(name, permissions)
                ? q.exampleLimit
                : 0,
          ),
    ]);
  }

  // ------------------------------------------------------------ 索引
  /// 索引を登録し、使うために整理が要るなら true を返す。
  bool createIndex(String collection, String field) {
    if (field.isEmpty) throw ArgumentError("field must not be empty.");
    e.write((tx) {
      if (tx.indexes[collection]?.contains(field) ?? false) {
        throw ArgumentError("The index already exists: $collection, $field");
      }
      tx.run(["index", collection, field]);
      return (null, {"kind": "create_index"});
    });
    return e.state.cols[collection]?.pending.containsKey(field) ?? false;
  }

  void dropIndex(String collection, String field) => e.write((tx) {
    if (!(tx.indexes[collection]?.contains(field) ?? false)) {
      throw ArgumentError("The index does not exist: $collection, $field");
    }
    tx.run(["noindex", collection, field]);
    return (null, {"kind": "drop_index"});
  });

  Map<String, List<String>> listIndexes() {
    e.checkOpen();
    return {
      for (final i in e.state.indexes.entries)
        if (i.value.isNotEmpty) i.key: [...i.value],
    };
  }

  // ------------------------------------------------------------ 取り込み、書き出し
  Map<String, dynamic>? collectionToDict(String name) {
    final Col? c = _cols[name];
    return c == null ? null : collectionDict(c);
  }

  Map<String, dynamic> toDict() => {
    "className": DeltaTraceDatabase.className,
    "version": DeltaTraceDatabase.version,
    "collections": {
      for (final c in _cols.entries) c.key: collectionDict(c.value),
    },
  };

  DeltaTraceDatabase toMemory() => DeltaTraceDatabase.fromDict({
    "collections": <String, dynamic>{
      for (final c in _cols.entries) c.key: collectionDict(c.value),
    },
  });

  void importDict(Map<String, dynamic> src) {
    final cols = src["collections"];
    if (cols is! Map<String, dynamic> || cols.values.any((v) => v is! Item)) {
      throw FormatException(
        "Invalid format: 'collections' should be a Map<String, dynamic>.",
      );
    }
    import(cols, "import_dict");
  }

  void import(Map<String, dynamic> cols, String kind) {
    e.write((tx) {
      cols.forEach((name, d) => replaceCollection(tx, name, d));
      return (null, {"kind": kind});
    });
    changed.addAll(cols.keys);
  }

  // ------------------------------------------------------------ 履歴
  List<HistoryEntry> history(int? start, int? end, int? limit) {
    return [
      for (final (info, rows) in h.entries(e, start, end, limit))
        () {
          final q = info.meta["q"];
          final bool multi = q != null && q["queries"] != null;
          final cause = info.causes().firstOrNull;
          String? error;
          // 以前の版が保存した、今の delta_trace_db が断る値があると、復元できない
          T? restore<T>(T Function() f) {
            try {
              return f();
            } catch (e) {
              error ??= e.toString();
              return null;
            }
          }

          final Object? query = q == null
              ? null
              : restore<Object>(
                  () => multi
                      ? TransactionQuery(
                          queries: [
                            for (int k = 0; k < info.queries.length; k++)
                              _full(info.queries[k], rows[k] ?? []),
                          ],
                        )
                      : _full(q, rows[0] ?? []),
                );
          final Cause? restored = cause == null
              ? null
              : restore(() => Cause.fromDict(cause));
          return HistoryEntry(
            commitId: info.id,
            time: DateTime.parse(info.at),
            query: query,
            kind: info.kind,
            queryVersion: info.queries.firstOrNull?["version"],
            undoOf: info.undoOf,
            cause: restored,
            error: error,
          );
        }(),
    ];
  }

  HistoryResult searchHistory(
    HistoryQuery q,
    Permissions permissions,
    bool allowHistory,
  ) {
    if (permissions != null &&
        !(allowHistory &&
            q.target != null &&
            _maySearch(permissions, q.target!, q.itemNode))) {
      return HistoryResult(
        isSuccess: false,
        commits: [],
        errorMessage: "Operation not permitted.",
      );
    }
    final r = h.search(e, q, onlyTarget: permissions != null ? q.target : null);
    if (permissions != null) {
      bool can(String n) => _maySearch(permissions, n, null);
      // 1回の確定が、他のコレクションも変えていることがある
      for (final d in r.commits) {
        final ops = [
          for (final o in d["operations"] as List)
            if (o["target"] == q.target) o as Map<String, dynamic>,
        ];
        for (final o in ops) {
          if (o["copyOf"] is String && !can(o["copyOf"])) o.remove("copyOf");
        }
        d["operations"] = ops;
        final query = d["query"];
        if (query is Map<String, dynamic>) {
          if (query["queries"] is List) {
            query["queries"] = [
              for (final i in query["queries"] as List)
                if (i is Map<String, dynamic> &&
                    i["target"] == q.target &&
                    _queryRefs(i).every(can))
                  i,
            ];
          } else if (!_queryRefs(query).every(can)) {
            d.remove("query");
          }
        }
      }
    }
    return r;
  }

  Map<String, dynamic>? lastChange(String target, QueryNode node) {
    e.checkOpen();
    return h.lastChange(e, target, node);
  }

  UndoResult undo(UndoQuery q, Permissions permissions, bool allowHistory) {
    if (permissions != null && !allowHistory) {
      return UndoResult(
        isSuccess: false,
        errorMessage: "Operation not permitted.",
      );
    }
    final r = h.undo(
      e,
      q,
      (name, what) =>
          permissions == null ||
          _may(permissions, name, EnumQueryType.search) &&
              _may(permissions, name, what),
      changed,
    );
    if (!r.isSuccess) changed.clear();
    return r;
  }

  Map<int, DateTime> listSavepoints() {
    e.checkOpen();
    return {
      for (final s in e.savepoints().entries)
        s.key: DateTime.parse(s.value["at"]),
    };
  }
}

/// 登録されたコールバック。
class Listeners {
  final Map<String, Map<Object, void Function()>> _all = {}; // 名前が無ければ、鍵は関数

  void add(String target, void Function() cb, String? name) =>
      (_all[target] ??= {})[name ?? cb] = cb;

  void remove(String target, void Function() cb, String? name) =>
      _all[target]?.remove(name ?? cb);

  /// インメモリ版と同じく、リスナーもコレクションと共に消える。
  void drop(String target) => _all.remove(target);

  void notify(List<String> changed) {
    for (final name in changed.toSet()) {
      final all = [...?_all[name]?.entries];
      // インメモリ版と同じく、名前の無いものを先に呼び、途中で解除されたものは呼ばない
      for (final l in [
        ...all.where((l) => l.key is! String),
        ...all.where((l) => l.key is String),
      ]) {
        if (_all[name]?[l.key] != l.value) continue;
        try {
          l.value();
        } catch (e, stack) {
          logger.severe("Callback in listeners failed", e, stack);
        }
      }
    }
  }
}
