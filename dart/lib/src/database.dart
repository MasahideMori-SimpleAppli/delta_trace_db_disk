import 'dart:io';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:logging/logging.dart';

import 'coded.dart';
import 'core.dart';
import 'engine.dart';
import 'errors.dart';
import 'queries.dart';
import 'query_run.dart';
import 'worker.dart';

/// (en) A disk-based database that executes the same queries as
/// DeltaTraceDatabase of delta_trace_db.
///
/// All reading, writing and searching is done in another isolate, so the
/// screen of an application does not freeze. Queries are executed one by one in
/// the order of the calls. A change is on the disk when the returned future
/// completes with a successful result. A failed query or transaction changes
/// nothing. Only one object can open a database at a time. Open it once when
/// the application starts and share the object.
///
/// (ja) delta_trace_db の DeltaTraceDatabase と同じクエリを実行できる、
/// ディスク保存型のデータベースです。
///
/// 読み書きと検索は全て別の isolate で行うため、アプリの画面は止まりません。
/// クエリは、呼び出した順に1つずつ実行されます。成功の結果が返った時点で、変更はディスクに
/// 保存されています。失敗したクエリやトランザクションは、何も変更しません。
/// 同時に開けるのは1つのオブジェクトだけです。アプリの起動時に1回だけ開いて、共有してください。
class DeltaTraceDiskDatabase {
  final Client _client;
  final Listeners _listeners;

  DeltaTraceDiskDatabase._(this._client, this._listeners);

  /// (en) Opens the database in a directory. It is created if it does not
  /// exist.
  ///
  /// (ja) フォルダにあるデータベースを開きます。無ければ作成します。
  ///
  /// * [path] : The directory of the database. Use a folder used only for this
  /// database. In a Flutter application, make one in the folder returned by
  /// getApplicationSupportDirectory of the package path_provider.
  /// * [create] : If false, a PathNotFoundException is thrown if the database
  /// does not exist.
  /// * [sync] : If true, every commit waits until the data is written to the
  /// disk. If false, writes are faster, but the last commits may be lost when
  /// the OS stops or the power fails. The database itself stays consistent.
  /// * [compactBytes] : When the log becomes larger than this, it is compacted
  /// in the background. The changes in the log are also kept in memory.
  /// * [autoCompact] : If false, the log is compacted only when compact is
  /// called.
  /// * [cacheBlocks] : The number of blocks (up to 1000 items each) whose
  /// headers are kept in memory.
  /// * [lockTimeout] : How long to wait if the database is already open. The
  /// previous process may still be closing it when an application is restarted.
  /// * [encode] : Converts the data before it is written, for example to encrypt
  /// it. It must be specified together with [decode] when the database is
  /// created, and always after that. All files, backups and restored databases
  /// are converted, but exportFile is not. Replacing files with older ones is
  /// not detected, even if the functions detect changes of the data. The
  /// functions are copied to other isolates, so they must not capture objects
  /// that cannot be sent.
  /// * [decode] : Converts the result of [encode] back. It must throw if the
  /// data or the key is wrong.
  ///
  /// Throws on [DatabaseLockedException] if the database is already open, on
  /// [DecodeException] if it cannot be read with the specified functions, and on
  /// [CorruptedException] if a file is damaged.
  static Future<DeltaTraceDiskDatabase> open(
    String path, {
    bool create = true,
    bool sync = true,
    int compactBytes = 32 << 20,
    bool autoCompact = true,
    int cacheBlocks = 50000,
    Duration lockTimeout = const Duration(seconds: 3),
    BytesConverter? encode,
    BytesConverter? decode,
  }) async {
    final listeners = Listeners();
    final client = await Client.open(
      Options(
        path: path,
        create: create,
        sync: sync,
        compactBytes: compactBytes,
        autoCompact: autoCompact,
        cacheBlocks: cacheBlocks,
        lockTimeout: lockTimeout,
        logLevel: Logger.root.level,
        io: ioOf(encode, decode),
      ),
      listeners.notify,
    );
    return DeltaTraceDiskDatabase._(client, listeners);
  }

  /// (en) Returns whether there is a database in the directory.
  ///
  /// (ja) フォルダにデータベースがあるかどうかを返します。
  static bool exists(String path) =>
      File("$path${Platform.pathSeparator}MANIFEST").existsSync();

  /// (en) Closes the database after the queries that have already been called.
  /// A running automatic compaction is stopped, and is done again later.
  /// Operations that have already been requested, such as [compact] and
  /// [purgeHistory], are finished first. The changes are not lost even if
  /// the process ends without calling this.
  ///
  /// (ja) 既に呼び出したクエリが終わってから、データベースを閉じます。
  /// 実行中の自動の整理は中止され、後でやり直されます。
  /// [compact] や [purgeHistory] など、既に頼んだ処理は、終わるまで待ちます。
  /// これを呼ばずにプロセスが終わっても、保存済みの変更は失われません。
  Future<void> close() => _client.close();

  /// (en) The directory of the database.
  ///
  /// (ja) データベースのフォルダです。
  String get path => _client.path;

  /// (en) The number of the last commit when the last result was received. It is
  /// 0 if nothing has been written yet.
  ///
  /// (ja) 最後に結果を受け取った時点での、最後の確定の番号です。
  /// まだ何も書き込まれていなければ 0 です。
  int get commitId => _client.commitId;

  /// (en) Returns the names of all collections.
  ///
  /// (ja) 全てのコレクションの名前を返します。
  Future<List<String>> collectionNames() => _client.run((w) => w.core.names());

  // ------------------------------------------------------------ クエリ
  /// (en) Executes a query of any type.
  /// Server side, verify that the call is legitimate before making this call.
  ///
  /// (ja) 型を問わずにクエリを実行します。
  /// サーバーサイドでは、この呼び出しの前に正規の呼び出しであるかどうかの検証を行ってください。
  ///
  /// * [query] : Query, TransactionQuery, DryRunQuery, HistoryQuery, UndoQuery,
  /// or a Map made with toDict of one of them.
  /// * [collectionPermissions] : Collection level operation permissions for
  /// the executing user. If this is null then everything is allowed.
  /// * [allowHistory] : Whether HistoryQuery and UndoQuery are allowed when
  /// [collectionPermissions] is specified.
  ///
  /// Throws on [ArgumentError] if the [query] is unsupported type, and on
  /// [DiskDatabaseException] or [FileSystemException] if the files cannot be
  /// read or written.
  Future<QueryExecutionResult> executeQueryObject(
    Object query, {
    Map<String, Permission>? collectionPermissions,
    bool allowHistory = false,
  }) async {
    final QueryExecutionResult r = await _client.run(
      _object(query, collectionPermissions, allowHistory),
      write:
          query is! HistoryQuery &&
          query is! DryRunQuery &&
          !(query is Query && isRead(query)),
    );
    if (r is QueryResult) _dropListeners(r);
    return r;
  }

  static Job _object(Object q, Permissions p, bool allowHistory) =>
      (w) => w.core.executeQueryObject(q, p, allowHistory);

  /// (en) Executes a query.
  /// Server side, verify that the call is legitimate before making this call.
  ///
  /// (ja) クエリを実行します。
  /// サーバーサイドでは、この呼び出しの前に正規の呼び出しであるかどうかの検証を行ってください。
  ///
  /// * [q] : The query.
  /// * [collectionPermissions] : Collection level operation permissions for
  /// the executing user. If this is null then everything is allowed.
  ///
  /// Throws on [DiskDatabaseException] or [FileSystemException] if the files
  /// cannot be read or written. Other problems are returned as a result whose
  /// isSuccess is false.
  Future<QueryResult<T>> executeQuery<T>(
    Query q, {
    Map<String, Permission>? collectionPermissions,
  }) async {
    final QueryResult<T> r = await _client.run(
      _query<T>(q, collectionPermissions),
      write: !isRead(q),
    );
    _dropListeners(r);
    return r;
  }

  static Job _query<T>(Query q, Permissions p) =>
      (w) => w.core.executeQuery<T>(q, p);

  void _dropListeners(QueryResult r) {
    if (r.type == EnumQueryType.removeCollection && r.isSuccess) {
      _listeners.drop(r.target);
    }
  }

  /// (en) Executes a transaction query. If a query fails, nothing is changed.
  /// removeCollection, merge and copyCollection queries cannot be included.
  /// Server side, verify that the call is legitimate before making this call.
  ///
  /// (ja) トランザクションクエリを実行します。1つでも失敗した場合は、何も変更しません。
  /// removeCollection、merge、copyCollectionクエリは含められません。
  /// サーバーサイドでは、この呼び出しの前に正規の呼び出しであるかどうかの検証を行ってください。
  ///
  /// * [q] : The query.
  /// * [collectionPermissions] : Collection level operation permissions for
  /// the executing user. If this is null then everything is allowed.
  Future<TransactionQueryResult> executeTransactionQuery(
    TransactionQuery q, {
    Map<String, Permission>? collectionPermissions,
  }) => _client.run(_transaction(q, collectionPermissions), write: true);

  static Job _transaction(TransactionQuery q, Permissions p) =>
      (w) => w.core.executeTransactionQuery(q, p);

  /// (en) Returns what the query would change, without changing the database.
  /// The result is the same as that of the real execution. Listeners are not
  /// called, serial numbers are not consumed, and nothing is written to the
  /// disk. The same permissions as for the real execution are required. The
  /// changed items are returned only if the user can search the collection.
  /// A HistoryQuery or an UndoQuery cannot be checked.
  ///
  /// (ja) データベースを変えずに、クエリで何が変わるかを返します。
  /// 結果は、本当に実行した場合と同じです。リスナーは呼ばれず、連番も進まず、ディスクにも書きません。
  /// 必要な権限は、本当に実行する場合と同じです。変わる要素は、利用者がコレクションを検索できる
  /// 場合だけ返します。HistoryQuery と UndoQuery は、試し実行できません。
  ///
  /// * [q] : The query to check.
  /// * [collectionPermissions] : Collection level operation permissions for
  /// the executing user. If this is null, everything is allowed.
  Future<DryRunResult> executeDryRun(
    DryRunQuery q, {
    Map<String, Permission>? collectionPermissions,
  }) => _client.run(_dryRun(q, collectionPermissions));

  static Job _dryRun(DryRunQuery q, Permissions p) =>
      (w) => w.core.executeDryRun(q, p);

  // ------------------------------------------------------------ リスナー
  /// (en) Registers a callback that is called after a change of the collection
  /// has been saved. It is called in the isolate that called this method, before
  /// the future of the query completes. The collection does not have to exist.
  /// Listeners are not saved. In a Flutter widget, register it in initState and
  /// cancel it with removeListener in dispose.
  ///
  /// (ja) コレクションの変更が保存された後に呼び出される、コールバックを登録します。
  /// このメソッドを呼んだ isolate で、クエリの結果が返る前に呼び出されます。
  /// コレクションは、まだ存在しなくても構いません。リスナーは保存されません。
  /// Flutter のウィジェットでは、initState で登録し、dispose で removeListener を使って
  /// 解除してください。
  ///
  /// * [target] : The target collection name.
  /// * [cb] : The function to execute when the collection is changed.
  /// * [name] : If you set a non-null value, the listener is registered with
  /// that name.
  void addListener(String target, void Function() cb, {String? name}) =>
      _listeners.add(target, cb, name);

  /// (en) Cancels a registered callback.
  ///
  /// (ja) 登録したコールバックを解除します。
  ///
  /// * [target] : The target collection name.
  /// * [cb] : The function for which you want to cancel the notification.
  /// * [name] : The name used for the registration.
  void removeListener(String target, void Function() cb, {String? name}) =>
      _listeners.remove(target, cb, name);

  // ------------------------------------------------------------ 索引
  /// (en) Creates an index of a field. Searches by ==, <, <=, >, >= and FieldIn
  /// become faster. The results of queries do not change. The index is kept when
  /// the collection is removed, and is used when a collection with the same name
  /// is created again. Other queries are not blocked while the index of a large
  /// collection is being made.
  ///
  /// (ja) 項目の索引を作成します。==、<、<=、>、>= と FieldIn による検索が速くなります。
  /// クエリの結果は変わりません。索引の設定はコレクションを削除しても残り、
  /// 同じ名前のコレクションが再び作られたときに使われます。
  /// 大きなコレクションの索引を作る間も、他のクエリは止まりません。
  ///
  /// * [collection] : The collection name. It does not have to exist.
  /// * [field] : The field name. Nested fields can be specified with "."
  /// (e.g. address.city).
  ///
  /// Throws on [ArgumentError] if the index already exists.
  Future<void> createIndex(String collection, String field) =>
      _client.run(_createIndex(collection, field));

  static Job _createIndex(String collection, String field) =>
      (w) => w.core.createIndex(collection, field) ? w.compact() : null;

  /// (en) Removes an index.
  ///
  /// (ja) 索引を削除します。
  ///
  /// * [collection] : The collection name.
  /// * [field] : The field name.
  ///
  /// Throws on [ArgumentError] if the index does not exist.
  Future<void> dropIndex(String collection, String field) =>
      _client.run(_dropIndex(collection, field));

  static Job _dropIndex(String collection, String field) => (w) {
    w.core.dropIndex(collection, field);
    return null;
  };

  /// (en) Returns the indexed fields of each collection.
  ///
  /// (ja) コレクションごとの、索引のある項目を返します。
  Future<Map<String, List<String>>> listIndexes() =>
      _client.run((w) => w.core.listIndexes());

  // ------------------------------------------------------------ 取り込み、書き出し
  /// (en) Returns a collection as a dictionary, in the same format as the
  /// in-memory version. Null is returned if it does not exist. All items are
  /// loaded into memory.
  ///
  /// (ja) コレクションを、インメモリ版と同じ形式の辞書で返します。
  /// 存在しない場合は null を返します。全ての要素をメモリに読み込みます。
  Future<Map<String, dynamic>?> collectionToDict(String name) =>
      _client.run(_collectionToDict(name));

  static Job _collectionToDict(String name) =>
      (w) => w.core.collectionToDict(name);

  /// (en) Replaces a collection with a dictionary made with collectionToDict.
  /// The listeners are kept.
  ///
  /// (ja) コレクションを、collectionToDict で作った辞書の内容に置き換えます。
  /// リスナーは維持されます。
  ///
  /// Throws on [FormatException] if the [src] is invalid format.
  Future<void> collectionFromDict(String name, Map<String, dynamic> src) =>
      _client.run(_collectionFromDict(name, src), write: true);

  static Job _collectionFromDict(String name, Map<String, dynamic> src) => (w) {
    w.core.import({name: src}, "collection_from_dict");
    return null;
  };

  /// (en) Returns the whole database in the same format as the in-memory
  /// version. All items are loaded into memory. Use exportFile for a large
  /// database.
  ///
  /// (ja) データベース全体を、インメモリ版と同じ形式の辞書で返します。
  /// 全ての要素をメモリに読み込みます。大きなデータベースでは exportFile を使ってください。
  Future<Map<String, dynamic>> toDict() => _client.run((w) => w.core.toDict());

  /// (en) Imports the collections of the dictionary made with toDict of the
  /// in-memory version (or this class) in one commit. Collections with the same
  /// names are replaced, and the others remain.
  ///
  /// (ja) インメモリ版（またはこのクラス）の toDict で作った辞書のコレクションを、
  /// 1回の確定で取り込みます。同じ名前のコレクションは置き換えられ、それ以外は残ります。
  ///
  /// Throws on [FormatException] if the [src] is invalid format.
  Future<void> importDict(Map<String, dynamic> src) =>
      _client.run(_importDict(src), write: true);

  static Job _importDict(Map<String, dynamic> src) => (w) {
    w.core.importDict(src);
    return null;
  };

  /// (en) Returns an in-memory database with the same contents.
  ///
  /// (ja) 同じ内容のインメモリ版のデータベースを返します。
  Future<DeltaTraceDatabase> toMemory() =>
      _client.run((w) => w.core.toMemory());

  /// (en) Writes the whole database to a JSON file in the format of toDict,
  /// without loading everything into memory. The in-memory version can read it
  /// with fromDict. Other queries are not blocked.
  ///
  /// (ja) データベース全体を、toDict の形式の JSON ファイルに書き出します。
  /// 全体をメモリに読み込みません。インメモリ版は fromDict で読み込めます。
  /// 他のクエリは止まりません。
  ///
  /// * [path] : The file to write. An existing file is replaced.
  Future<void> exportFile(String path) => _client.run(_export(path));

  static Job _export(String path) =>
      (w) => w.exportFile(path);

  // ------------------------------------------------------------ 履歴と復元
  /// (en) Returns the remaining history from the oldest commit. The queries can
  /// be executed again on the in-memory version. The returned entries are loaded
  /// into memory, so specify [limit] for a long history.
  ///
  /// (ja) 残っている履歴を、古い順に返します。クエリは、インメモリ版でそのまま再実行できます。
  /// 結果はメモリに読み込むため、長い履歴では [limit] を指定してください。
  ///
  /// * [start] : The first commitId to return.
  /// * [end] : The last commitId to return.
  /// * [limit] : The maximum number of entries.
  Future<List<HistoryEntry>> history({int? start, int? end, int? limit}) =>
      _client.run(_history(start, end, limit));

  static Job _history(int? start, int? end, int? limit) =>
      (w) => w.core.history(start, end, limit);

  /// (en) Searches the history for who changed what, when and why.
  /// The history contains values that have been deleted or masked. So, if
  /// [collectionPermissions] is specified, it is refused unless [allowHistory]
  /// is true, target is specified, and the search (or searchOne) permission on
  /// it is given.
  ///
  /// (ja) 誰が、いつ、何を、なぜ変えたかを、履歴から探します。
  /// 履歴には、削除や mask をした値も残っています。そのため、[collectionPermissions] を
  /// 指定した場合は、[allowHistory] が真で、target の指定と、その search
  /// （または searchOne）の権限がなければ断ります。
  ///
  /// * [q] : The conditions.
  /// * [collectionPermissions] : Collection level operation permissions for
  /// the executing user.
  /// * [allowHistory] : Whether the user may read the history. Ignored if
  /// [collectionPermissions] is null.
  Future<HistoryResult> searchHistory(
    HistoryQuery q, {
    Map<String, Permission>? collectionPermissions,
    bool allowHistory = false,
  }) => _client.run(_searchHistory(q, collectionPermissions, allowHistory));

  static Job _searchHistory(HistoryQuery q, Permissions p, bool allowHistory) =>
      (w) => w.core.searchHistory(q, p, allowHistory);

  /// (en) Returns the last commit that changed the only item that matches the
  /// condition, in the form of HistoryResult.commits. Null if there is no such
  /// item, two or more items match, or the commit is no longer in the history.
  ///
  /// (ja) 条件に合うただ1つの要素を、最後に変えた確定を、HistoryResult.commits の要素の
  /// 形で返します。合う要素が無いか2つ以上のとき、または履歴に残っていないときは null です。
  ///
  /// * [target] : The collection.
  /// * [node] : The condition.
  Future<Map<String, dynamic>?> lastChange(String target, QueryNode node) =>
      _client.run(_lastChange(target, node));

  static Job _lastChange(String target, QueryNode node) =>
      (w) => w.core.lastChange(target, node);

  /// (en) Undoes the changes made by one commit, and keeps all other changes.
  /// If [collectionPermissions] is specified, it is refused unless
  /// [allowHistory] is true and the permissions for the changes it makes are
  /// given: add to put deleted items back, update to change items back, delete
  /// to delete added items, and removeCollection to make a whole collection
  /// again, or if the commit created the collection and the undo removes it.
  ///
  /// (ja) 1回の確定による変更だけを元に戻し、他の変更はそのまま残します。
  /// [collectionPermissions] を指定した場合は、[allowHistory] が真で、行う変更に応じた
  /// 権限がなければ断ります。消えた要素を戻すには add、変えた要素を戻すには update、
  /// 追加した要素を消すには delete、コレクションごと作り直すには removeCollection です。
  /// コレクションを新しく作った確定を取り消して、コレクションごと消えるときにも、removeCollection が必要です。
  ///
  /// * [q] : The commit to undo.
  /// * [collectionPermissions] : Collection level operation permissions for
  /// the executing user.
  /// * [allowHistory] : Whether the user may use the history. Ignored if
  /// [collectionPermissions] is null.
  Future<UndoResult> undo(
    UndoQuery q, {
    Map<String, Permission>? collectionPermissions,
    bool allowHistory = false,
  }) => _client.run(_undo(q, collectionPermissions, allowHistory), write: true);

  static Job _undo(UndoQuery q, Permissions p, bool allowHistory) =>
      (w) => w.core.undo(q, p, allowHistory);

  /// (en) Creates a database with the contents at a past point in another
  /// directory, and returns the commitId of the restored contents. This database
  /// is not changed, and can be used while restoring.
  ///
  /// (ja) 過去のある時点の内容を持つデータベースを、別のフォルダに作成し、復元した内容の
  /// commitId を返します。このデータベースは変更されず、復元の間も使用できます。
  ///
  /// * [dest] : The new directory. It must not exist, or must be empty.
  /// * [commitId] : Restores the contents just after this commit.
  /// * [time] : Restores the contents after the last commit at or before this
  /// time.
  ///
  /// Throws on [ArgumentError] if the history of that point does not remain.
  Future<int> restoreTo(String dest, {int? commitId, DateTime? time}) {
    if ((commitId == null) == (time == null)) {
      throw ArgumentError("Specify either commitId or time.");
    }
    return _client.run(
      _copy(dest, commitId, time == null ? null : formatTime(time), true),
    );
  }

  /// (en) Copies the database to another directory, and returns the commitId of
  /// the copied contents. It can be used while copying. The copy can be opened
  /// as a database. Do not copy the files of an open database with other tools.
  ///
  /// (ja) データベースを別のフォルダに複製し、複製した内容の commitId を返します。
  /// 複製の間も使用できます。複製は、そのままデータベースとして開けます。
  /// 開いているデータベースのファイルを、他の方法でコピーしないでください。
  ///
  /// * [dest] : The new directory. It must not exist, or must be empty.
  /// * [history] : If false, only the current contents are copied.
  Future<int> backup(String dest, {bool history = true}) =>
      _client.run(_copy(dest, null, null, history));

  static Job _copy(String dest, int? commit, String? time, bool history) =>
      (w) => w.copyTo(dest, commit: commit, time: time, history: history);

  /// (en) Makes a starting point of restoration, and returns its commitId.
  /// Restoring a point after a savepoint is fast, and the history can be purged
  /// up to a savepoint. The data files of the savepoint are kept until then.
  ///
  /// (ja) 復元の起点を作り、その commitId を返します。
  /// 起点より後の時点への復元は速くなり、起点までの履歴を削除できるようになります。
  /// それまでの間、起点のデータファイルは残ります。
  Future<int> createSavepoint() => _client.run((w) => w.createSavepoint());

  /// (en) Returns the starting points of restoration: the commitId and its time.
  /// A restorable point is at or after the first one.
  ///
  /// (ja) 復元の起点（commitId と、その時刻）を返します。
  /// 最初の起点以降の時点に復元できます。
  Future<Map<int, DateTime>> listSavepoints() =>
      _client.run((w) => w.core.listSavepoints());

  /// (en) Deletes the history, and returns the oldest restorable commitId.
  /// If [keepFrom] is null, all history is deleted and the data files are
  /// rewritten, so that deleted or overwritten values do not remain in the files
  /// of the database.
  ///
  /// (ja) 履歴を削除し、復元できる最も古い commitId を返します。
  /// [keepFrom] が null の場合、全ての履歴を削除してデータファイルも書き直すため、
  /// 削除や上書きをした値はデータベースのファイルに残りません。
  ///
  /// * [keepFrom] : If specified, the history before the last savepoint at or
  /// before this commitId is deleted.
  ///
  /// Throws on [ArgumentError] if there is no such savepoint, and on
  /// [DiskDatabaseException] if a file could not be deleted because another
  /// program is using it.
  Future<int> purgeHistory({int? keepFrom}) => _client.run(_purge(keepFrom));

  static Job _purge(int? keepFrom) =>
      (w) => w.purgeHistory(keepFrom);

  // ------------------------------------------------------------ 保守
  /// (en) Compacts the log now. Other queries are not blocked. Normally you do
  /// not need to call this.
  ///
  /// (ja) ログの整理を今すぐ行います。他のクエリは止まりません。
  /// 通常は呼び出す必要はありません。
  ///
  /// * [full] : If true, all data files are rewritten.
  Future<void> compact({bool full = false}) => _client.run(_compact(full));

  static Job _compact(bool full) =>
      (w) => w.compact(full: full);

  /// (en) Reads all files and checks them. Returns a list of problems, which is
  /// empty if there are none.
  ///
  /// (ja) 全てのファイルを読んで検査します。問題の一覧を返し、問題が無ければ空です。
  Future<List<String>> verify() => _client.run((w) => w.verify());

  /// (en) Returns the file sizes and the state of the compaction.
  ///
  /// (ja) ファイルの大きさと、整理の状況を返します。
  Future<Map<String, dynamic>> stats() => _client.run((w) => w.e.stats());
}
