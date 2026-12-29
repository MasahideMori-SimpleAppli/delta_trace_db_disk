import 'dart:io';

import 'package:delta_trace_db/delta_trace_db.dart';

import 'coded.dart';
import 'core.dart';
import 'engine.dart';
import 'errors.dart';
import 'jobs.dart' as jobs;
import 'queries.dart';

/// テスト用。
Engine engineOf(DeltaTraceDiskDatabaseSync db) => db._e;

/// (en) The synchronous version of DeltaTraceDiskDatabase, for command line
/// tools and tests. Every method blocks the isolate until it finishes, and the
/// log is compacted during a query when it becomes large. Use
/// DeltaTraceDiskDatabase in an application with a screen.
///
/// (ja) DeltaTraceDiskDatabase の同期版で、コマンドラインのツールや試験のためのものです。
/// どのメソッドも、終わるまで isolate を止めます。ログが大きくなると、クエリの中で整理を行います。
/// 画面のあるアプリでは DeltaTraceDiskDatabase を使ってください。
class DeltaTraceDiskDatabaseSync {
  final Core _core;
  final bool _autoCompact;
  final Listeners _listeners = Listeners();

  /// (en) Opens the database in a directory.
  ///
  /// (ja) フォルダにあるデータベースを開きます。
  ///
  /// * [path] : The directory of the database.
  /// * [create] : If false, a PathNotFoundException is thrown if the database
  /// does not exist. If true, it is created.
  /// * [sync] : If true, every commit waits until the data is written to the
  /// disk. If false, writes are faster, but the last commits may be lost when
  /// the OS stops or the power fails. The database itself stays consistent.
  /// * [compactBytes] : When the log becomes larger than this, it is compacted.
  /// The changes in the log are also kept in memory.
  /// * [autoCompact] : If false, the log is compacted only when compact is
  /// called.
  /// * [cacheBlocks] : The number of blocks (up to 1000 items each) whose
  /// headers are kept in memory.
  /// * [lockTimeout] : How long to wait if the database is already open.
  /// * [encode] : Converts the data before it is written, for example to encrypt
  /// it. It must be specified together with [decode] when the database is
  /// created, and always after that. All files, backups and restored databases
  /// are converted, but exportFile is not. Replacing files with older ones is
  /// not detected, even if the functions detect changes of the data.
  /// * [decode] : Converts the result of [encode] back. It must throw if the
  /// data or the key is wrong.
  ///
  /// Throws on [DatabaseLockedException] if the database is already open, on
  /// [DecodeException] if it cannot be read with the specified functions, and on
  /// [CorruptedException] if a file is damaged.
  DeltaTraceDiskDatabaseSync(
    String path, {
    bool create = true,
    bool sync = true,
    int compactBytes = 32 << 20,
    bool autoCompact = true,
    int cacheBlocks = 50000,
    Duration lockTimeout = Duration.zero,
    BytesConverter? encode,
    BytesConverter? decode,
  }) : _autoCompact = autoCompact,
       _core = Core(
         Engine(
           path,
           create: create,
           sync: sync,
           compactBytes: compactBytes,
           cacheBlocks: cacheBlocks,
           lockTimeout: lockTimeout,
           io: ioOf(encode, decode),
         ),
       );

  Engine get _e => _core.e;

  /// 書き込みを行い、必要なら整理と通知を行う。
  T _write<T>(T Function() run) {
    _core.changed.clear();
    final T r = run();
    final List<String> changed = [..._core.changed];
    if (_autoCompact && _e.needsCompaction) {
      try {
        _e.compact();
      } catch (e, stack) {
        logger.warning(
          "Compaction failed. The data is safe in the log.",
          e,
          stack,
        );
      }
    }
    _listeners.notify(changed);
    return r;
  }

  /// (en) Closes the database.
  ///
  /// (ja) データベースを閉じます。
  void close() => _e.close();

  /// (en) The directory of the database.
  ///
  /// (ja) データベースのフォルダです。
  String get path => _e.path;

  /// (en) The number of the last commit. It is 0 if nothing has been written
  /// yet.
  ///
  /// (ja) 最後の確定の番号です。まだ何も書き込まれていなければ 0 です。
  int get commitId => _core.commitId;

  /// (en) Returns the names of all collections.
  ///
  /// (ja) 全てのコレクションの名前を返します。
  List<String> collectionNames() => _core.names();

  /// (en) Executes a query of any type. See DeltaTraceDiskDatabase.
  ///
  /// (ja) 型を問わずにクエリを実行します。DeltaTraceDiskDatabase を参照してください。
  QueryExecutionResult executeQueryObject(
    Object query, {
    Map<String, Permission>? collectionPermissions,
    bool allowHistory = false,
  }) {
    final Object q = Core.parseQuery(query);
    if (q is Query) {
      final warnings = Core.unknownKeys(query, q);
      return Core.addWarnings(
        executeQuery<dynamic>(q, collectionPermissions: collectionPermissions),
        warnings,
      );
    }
    return _write(
      () => _core.executeQueryObject(q, collectionPermissions, allowHistory),
    );
  }

  /// (en) Executes a query. See DeltaTraceDiskDatabase.
  ///
  /// (ja) クエリを実行します。DeltaTraceDiskDatabase を参照してください。
  QueryResult<T> executeQuery<T>(
    Query q, {
    Map<String, Permission>? collectionPermissions,
  }) => _write(() {
    final r = _core.executeQuery<T>(q, collectionPermissions);
    if (q.type == EnumQueryType.removeCollection && r.isSuccess) {
      _listeners.drop(q.target);
    }
    return r;
  });

  /// (en) Executes a transaction query. See DeltaTraceDiskDatabase.
  ///
  /// (ja) トランザクションクエリを実行します。DeltaTraceDiskDatabase を参照してください。
  TransactionQueryResult executeTransactionQuery(
    TransactionQuery q, {
    Map<String, Permission>? collectionPermissions,
  }) => _write(() => _core.executeTransactionQuery(q, collectionPermissions));

  /// (en) See DeltaTraceDiskDatabase.executeDryRun.
  ///
  /// (ja) DeltaTraceDiskDatabase.executeDryRun を参照してください。
  DryRunResult executeDryRun(
    DryRunQuery q, {
    Map<String, Permission>? collectionPermissions,
  }) => _core.executeDryRun(q, collectionPermissions);

  /// (en) Registers a callback that is called after a change of the collection
  /// has been saved. See DeltaTraceDiskDatabase.
  ///
  /// (ja) コレクションの変更が保存された後に呼び出される、コールバックを登録します。
  /// DeltaTraceDiskDatabase を参照してください。
  void addListener(String target, void Function() cb, {String? name}) =>
      _listeners.add(target, cb, name);

  /// (en) Cancels a registered callback.
  ///
  /// (ja) 登録したコールバックを解除します。
  void removeListener(String target, void Function() cb, {String? name}) =>
      _listeners.remove(target, cb, name);

  /// (en) Creates an index of a field. See DeltaTraceDiskDatabase.
  ///
  /// (ja) 項目の索引を作成します。DeltaTraceDiskDatabase を参照してください。
  void createIndex(String collection, String field) {
    if (_core.createIndex(collection, field)) _e.compact();
  }

  /// (en) Removes an index.
  ///
  /// (ja) 索引を削除します。
  void dropIndex(String collection, String field) =>
      _core.dropIndex(collection, field);

  /// (en) Returns the indexed fields of each collection.
  ///
  /// (ja) コレクションごとの、索引のある項目を返します。
  Map<String, List<String>> listIndexes() => _core.listIndexes();

  /// (en) Returns a collection in the same format as the in-memory version, or
  /// null if it does not exist.
  ///
  /// (ja) コレクションを、インメモリ版と同じ形式で返します。存在しなければ null です。
  Map<String, dynamic>? collectionToDict(String name) =>
      _core.collectionToDict(name);

  /// (en) Replaces a collection with a dictionary made with collectionToDict.
  /// The listeners are kept.
  ///
  /// (ja) コレクションを、collectionToDict で作った辞書の内容に置き換えます。
  /// リスナーは維持されます。
  void collectionFromDict(String name, Map<String, dynamic> src) =>
      _write(() => _core.import({name: src}, "collection_from_dict"));

  /// (en) Returns the whole database in the same format as the in-memory
  /// version.
  ///
  /// (ja) データベース全体を、インメモリ版と同じ形式で返します。
  Map<String, dynamic> toDict() => _core.toDict();

  /// (en) Imports the collections of a dictionary made with toDict of the
  /// in-memory version in one commit.
  ///
  /// (ja) インメモリ版の toDict で作った辞書のコレクションを、1回の確定で取り込みます。
  void importDict(Map<String, dynamic> src) =>
      _write(() => _core.importDict(src));

  /// (en) Returns an in-memory database with the same contents.
  ///
  /// (ja) 同じ内容のインメモリ版のデータベースを返します。
  DeltaTraceDatabase toMemory() => _core.toMemory();

  /// (en) Writes the whole database to a JSON file in the format of toDict.
  ///
  /// (ja) データベース全体を、toDict の形式の JSON ファイルに書き出します。
  void exportFile(String path) {
    _e.checkOpen();
    jobs.exportState(_e.state, path);
  }

  /// (en) Returns the remaining history. See DeltaTraceDiskDatabase.
  ///
  /// (ja) 残っている履歴を返します。DeltaTraceDiskDatabase を参照してください。
  List<HistoryEntry> history({int? start, int? end, int? limit}) =>
      _core.history(start, end, limit);

  /// (en) Searches the history. See DeltaTraceDiskDatabase.
  ///
  /// (ja) 履歴を検索します。DeltaTraceDiskDatabase を参照してください。
  HistoryResult searchHistory(
    HistoryQuery q, {
    Map<String, Permission>? collectionPermissions,
    bool allowHistory = false,
  }) => _core.searchHistory(q, collectionPermissions, allowHistory);

  /// (en) Returns the last commit that changed the only item that matches the
  /// condition. See DeltaTraceDiskDatabase.
  ///
  /// (ja) 条件に合うただ1つの要素を、最後に変えた確定を返します。
  /// DeltaTraceDiskDatabase を参照してください。
  Map<String, dynamic>? lastChange(String target, QueryNode node) =>
      _core.lastChange(target, node);

  /// (en) Undoes the changes made by one commit. See DeltaTraceDiskDatabase.
  ///
  /// (ja) 1回の確定による変更だけを元に戻します。DeltaTraceDiskDatabase を参照してください。
  UndoResult undo(
    UndoQuery q, {
    Map<String, Permission>? collectionPermissions,
    bool allowHistory = false,
  }) => _write(() => _core.undo(q, collectionPermissions, allowHistory));

  /// (en) Creates a database with the contents at a past point in another
  /// directory. See DeltaTraceDiskDatabase.
  ///
  /// (ja) 過去のある時点の内容を持つデータベースを、別のフォルダに作成します。
  /// DeltaTraceDiskDatabase を参照してください。
  int restoreTo(String dest, {int? commitId, DateTime? time}) {
    if ((commitId == null) == (time == null)) {
      throw ArgumentError("Specify either commitId or time.");
    }
    return jobs.copyTo(
      _e.position,
      dest,
      commit: commitId,
      time: time == null ? null : formatTime(time),
    );
  }

  /// (en) Copies the database to another directory.
  ///
  /// (ja) データベースを別のフォルダに複製します。
  int backup(String dest, {bool history = true}) =>
      jobs.copyTo(_e.position, dest, history: history);

  /// (en) Makes a starting point of restoration, and returns its commitId.
  ///
  /// (ja) 復元の起点を作り、その commitId を返します。
  int createSavepoint() {
    _e.compact();
    return _e.pinSavepoint();
  }

  /// (en) Returns the starting points of restoration.
  ///
  /// (ja) 復元の起点を返します。
  Map<int, DateTime> listSavepoints() => _core.listSavepoints();

  /// (en) Deletes the history. See DeltaTraceDiskDatabase.
  ///
  /// (ja) 履歴を削除します。DeltaTraceDiskDatabase を参照してください。
  int purgeHistory({int? keepFrom}) {
    if (keepFrom == null) _e.compact(full: true);
    return _e.purge(keepFrom);
  }

  /// (en) Compacts the log now. If [full] is true, all data files are
  /// rewritten.
  ///
  /// (ja) ログの整理を今すぐ行います。[full] が true なら、全てのデータファイルを書き直します。
  void compact({bool full = false}) => _e.compact(full: full);

  /// (en) Reads all files and checks them. Returns a list of problems.
  ///
  /// (ja) 全てのファイルを読んで検査し、問題の一覧を返します。
  List<String> verify() => jobs.verify(_e.position);

  /// (en) Returns the file sizes and the state of the compaction.
  ///
  /// (ja) ファイルの大きさと、整理の状況を返します。
  Map<String, dynamic> stats() => _e.stats();

  /// (en) Returns whether there is a database in the directory.
  ///
  /// (ja) フォルダにデータベースがあるかどうかを返します。
  static bool exists(String path) =>
      File("$path${Platform.pathSeparator}MANIFEST").existsSync();
}
