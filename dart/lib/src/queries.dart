/// delta_trace_db に無いクエリ。
///
/// 履歴を扱う HistoryQuery と UndoQuery。JSON の形は Python 版と同じ。
library;

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db/src/db/util_non_finite.dart';
import 'package:file_state_manager/file_state_manager.dart';

final RegExp _timeZone = RegExp(r"([zZ]|[+-]\d\d(:?\d\d)?)$");

/// [src] の [key] の値。種類が違えば、どこがどう違うかを伝える。
T? _value<T>(Map<String, dynamic> src, String key, String where, String kind) {
  final dynamic v = src[key];
  if (v is T?) return v;
  throw QueryFormatError(
    "$where.$key",
    null,
    [],
    "$where.$key: must be $kind.",
  );
}

/// (en) Searches the history: who changed what, when and why.
/// The conditions are combined with AND. The result is a HistoryResult.
/// With permissions, the cause of copyCollection and merge is also shown to
/// users who are not permitted to read the source collections. Do not write
/// confidential information of a collection in it.
///
/// (ja) 誰が、いつ、何を、なぜ変えたかを、履歴から探します。条件は全て満たすものを探します。
/// 結果は HistoryResult です。
/// 権限を指定しても、copyCollection と merge の cause は、元のコレクションの権限が無い人にも見えます。
/// 特定のコレクションの機密は書かないでください。
class HistoryQuery extends CloneableFile {
  static const String className = "HistoryQuery";
  static const String version = "1";

  String? target;
  QueryNode? itemNode;
  String? text;
  String? who;
  DateTime? since;
  DateTime? until;
  String? serial;
  int? commitId;
  int? beforeCommit;
  bool oldestFirst;
  bool withChanges;
  int maxChanges;
  int? limit;

  /// * [target] : Only the commits that changed this collection.
  /// * [itemNode] : Only the commits that changed the items that matched this
  /// condition at some time in the history, including items that have been
  /// deleted. Use a field that does not change, such as an ID.
  /// [target] is required.
  /// * [text] : Words to look for in the Cause (what, why, from and context),
  /// up to 1000 characters.
  /// All of the words are required. Upper and lower case, full and half width,
  /// and hiragana and katakana are not distinguished.
  /// * [who] : The id of the Actor in the Cause.
  /// * [since] : Only the commits at or after this time.
  /// * [until] : Only the commits before this time.
  /// * [serial] : Only the commit whose Cause has this serial, and those that
  /// have it as chainParentSerial.
  /// * [commitId] : Only this commit.
  /// * [beforeCommit] : Only the commits before this one (after it, if
  /// [oldestFirst]). Used to get the next page.
  /// * [oldestFirst] : If false, the newest commit is returned first.
  /// * [withChanges] : If true, the items before and after each commit are also
  /// returned. This takes longer.
  /// * [maxChanges] : The maximum number of items returned for each commit by
  /// [withChanges].
  /// * [limit] : The maximum number of commits to return.
  ///
  /// Throws on [ArgumentError] if the arguments are invalid.
  HistoryQuery({
    this.target,
    this.itemNode,
    this.text,
    this.who,
    this.since,
    this.until,
    this.serial,
    this.commitId,
    this.beforeCommit,
    this.oldestFirst = false,
    this.withChanges = false,
    this.maxChanges = 20,
    this.limit,
  }) {
    if (itemNode != null && target == null) {
      throw ArgumentError("target is required when itemNode is specified.");
    }
    for (final (String name, int? value, int least) in [
      ("commitId", commitId, 1),
      ("beforeCommit", beforeCommit, 0),
      ("maxChanges", maxChanges, 0),
      ("limit", limit, 1),
    ]) {
      if (value != null && value < least) {
        throw ArgumentError("$name must be an integer of $least or greater.");
      }
    }
  }

  /// (en) Restore this object from the dictionary.
  ///
  /// (ja) このオブジェクトを辞書から復元します。
  ///
  /// * [src] : A dictionary made with toDict of this class.
  factory HistoryQuery.fromDict(Map<String, dynamic> src) {
    T? value<T>(String key, String kind) =>
        _value<T>(src, key, className, kind);
    final node = value<Map<String, dynamic>>("itemNode", "a map");
    return HistoryQuery(
      target: value<String>("target", "a string"),
      itemNode: node == null ? null : QueryNode.fromDict(node),
      text: value<String>("text", "a string"),
      who: value<String>("who", "a string"),
      since: _time("since", src["since"]),
      until: _time("until", src["until"]),
      serial: value<String>("serial", "a string"),
      commitId: value<int>("commitId", "an integer"),
      beforeCommit: value<int>("beforeCommit", "an integer"),
      oldestFirst: value<bool>("oldestFirst", "true or false") ?? false,
      withChanges: value<bool>("withChanges", "true or false") ?? false,
      maxChanges: value<int>("maxChanges", "an integer") ?? 20,
      limit: value<int>("limit", "an integer"),
    );
  }

  static DateTime? _time(String name, dynamic value) {
    if (value == null) return null;
    final DateTime? t = value is String && _timeZone.hasMatch(value)
        ? DateTime.tryParse(value)
        : null;
    if (t == null) {
      throw ArgumentError(
        "$name must be a time with a time zone, "
        "such as 2026-01-31T09:00:00+09:00.",
      );
    }
    return t;
  }

  @override
  Map<String, dynamic> toDict() => {
    "className": className,
    "version": version,
    "target": target,
    "itemNode": itemNode?.toDict(),
    "text": text,
    "who": who,
    "since": since?.toUtc().toIso8601String(),
    "until": until?.toUtc().toIso8601String(),
    "serial": serial,
    "commitId": commitId,
    "beforeCommit": beforeCommit,
    "oldestFirst": oldestFirst,
    "withChanges": withChanges,
    "maxChanges": maxChanges,
    "limit": limit,
  };

  @override
  HistoryQuery clone() => HistoryQuery.fromDict(toDict());
}

/// (en) The result of a HistoryQuery. Each entry of [commits] is a map:
/// commitId, time, kind ("query", "undo", "import_dict" and so on),
/// operations (a list of type, target, added, updated and deleted), cause, and,
/// only if there is one, undoOf (the commit that this commit undid),
/// undoneBy (the commit that undid this commit), query (without the added data)
/// and changes (a list of target, before and after).
/// [hasMore] is true if there may be more commits.
///
/// (ja) HistoryQuery の結果です。[commits] の1件は、commitId、time、kind（"query"、"undo"
/// など）、operations（type、target、added、updated、deleted のリスト）、cause と、ある場合だけ
/// undoOf（この確定が取り消した確定）、undoneBy（この確定を取り消した確定）、query（追加した
/// データは除く）、changes（target、before、after のリスト）を持つマップです。
/// 続きがあるかもしれなければ、[hasMore] が true です。
class HistoryResult extends QueryExecutionResult {
  static const String className = "HistoryResult";
  static const String version = "1";

  List<Map<String, dynamic>> commits;
  bool hasMore;
  String? errorMessage;

  /// * [isSuccess] : A flag indicating whether the operation was successful.
  /// * [commits] : The commits found.
  /// * [hasMore] : True if there may be more commits.
  /// * [errorMessage] : A message that is added only if an error occurs.
  HistoryResult({
    required super.isSuccess,
    required this.commits,
    this.hasMore = false,
    this.errorMessage,
  });

  /// (en) Restore this object from the dictionary.
  ///
  /// (ja) このオブジェクトを辞書から復元します。
  ///
  /// * [src] : A dictionary made with toDict of this class.
  factory HistoryResult.fromDict(Map<String, dynamic> src) => HistoryResult(
    isSuccess: src["isSuccess"],
    commits: UtilNonFinite.decodeItems(src["commits"]),
    hasMore: src["hasMore"] ?? false,
    errorMessage: src["errorMessage"],
  );

  @override
  Map<String, dynamic> toDict() => {
    "className": className,
    "version": version,
    "isSuccess": isSuccess,
    "commits": UtilNonFinite.encode(commits, strict: false),
    "hasMore": hasMore,
    "errorMessage": errorMessage,
  };

  @override
  HistoryResult clone() => HistoryResult.fromDict(toDict());
}

/// (en) Undoes the changes made by one commit, and keeps all other changes.
/// This is a new commit, so it can be undone, too. If the same field of an item
/// (or an added or deleted item) was changed again by a later commit, the query
/// fails, nothing is changed, and the result has the conflicts.
/// The result is an UndoResult.
/// If the commit changed two or more collections, the cause of the undo is shown
/// in the history of each of them, also to users who are only permitted to read
/// one. Do not write confidential information of a collection in it.
///
/// (ja) 1回の確定による変更だけを元に戻します。他の変更はそのまま残ります。これも新しい確定に
/// なるので、取り消しの取り消しもできます。後の確定が、同じ要素の同じ項目（追加や削除をした要素なら、
/// その要素）を変えていた場合は失敗し、何も変えずに、重なった変更を結果に入れます。
/// 結果は UndoResult です。
/// 複数のコレクションを変えた確定を取り消すと、取り消しの cause は、その全てのコレクションの履歴に
/// 出ます。一部のコレクションの権限しかない人にも見えるので、特定のコレクションの機密は書かないでください。
class UndoQuery extends CloneableFile {
  static const String className = "UndoQuery";
  static const String version = "1";

  int commitId;
  bool skipConflicts;
  Cause? cause;

  /// * [commitId] : The commit to undo.
  /// * [skipConflicts] : If true, what was changed by later commits is left as
  /// it is, and the rest is undone. Changes of a whole collection (clear,
  /// renameField and so on) cannot be undone partially.
  /// * [cause] : Who undoes it and why.
  ///
  /// Throws on [ArgumentError] if [commitId] is less than 1.
  UndoQuery(this.commitId, {this.skipConflicts = false, this.cause}) {
    if (commitId < 1) {
      throw ArgumentError("commitId must be an integer of 1 or greater.");
    }
  }

  /// (en) Restore this object from the dictionary.
  ///
  /// (ja) このオブジェクトを辞書から復元します。
  ///
  /// * [src] : A dictionary made with toDict of this class.
  factory UndoQuery.fromDict(Map<String, dynamic> src) {
    final cause = _value<Map<String, dynamic>>(
      src,
      "cause",
      className,
      "a map",
    );
    return UndoQuery(
      src["commitId"] is int ? src["commitId"] : 0,
      skipConflicts:
          _value<bool>(src, "skipConflicts", className, "true or false") ??
          false,
      cause: cause == null || cause.isEmpty ? null : Cause.fromDict(cause),
    );
  }

  @override
  Map<String, dynamic> toDict() => {
    "className": className,
    "version": version,
    "commitId": commitId,
    "skipConflicts": skipConflicts,
    "cause": cause?.toDict(),
  };

  @override
  UndoQuery clone() => UndoQuery.fromDict(toDict());
}

/// (en) The result of an UndoQuery. [commitId] is the new commit.
/// [changes] has, for each collection, target, added (deleted items that were
/// put back), updated and deleted. [conflicts] has target, commitId, time,
/// cause (the last later commit that changed the item), item (its current
/// contents, or null if it does not exist) and fields (the fields that could
/// not be undone, if only some of them). At most 10 conflicts are included, and
/// [conflictCount] is their number.
///
/// (ja) UndoQuery の結果です。[commitId] は新しい確定です。[changes] は、コレクションごとの
/// target、added（元に戻した、消えていた要素の数）、updated、deleted です。[conflicts] は、
/// target、commitId、time、cause（最後にその要素を変えた、後の確定）と、item（今の中身。無ければ
/// null）、fields（一部の項目だけなら、戻せなかった項目）です。最大10件で、全体の数は
/// [conflictCount] です。
class UndoResult extends QueryExecutionResult {
  static const String className = "UndoResult";
  static const String version = "1";

  int? commitId;
  List<Map<String, dynamic>> changes;
  List<Map<String, dynamic>> conflicts;
  int conflictCount;
  String? errorMessage;

  /// * [isSuccess] : A flag indicating whether the operation was successful.
  /// * [commitId] : The new commit.
  /// * [changes] : The number of changed items of each collection.
  /// * [conflicts] : The items that were changed again later.
  /// * [conflictCount] : The number of all conflicts.
  /// * [errorMessage] : A message that is added only if an error occurs.
  UndoResult({
    required super.isSuccess,
    this.commitId,
    this.changes = const [],
    this.conflicts = const [],
    this.conflictCount = 0,
    this.errorMessage,
  });

  /// (en) Restore this object from the dictionary.
  ///
  /// (ja) このオブジェクトを辞書から復元します。
  ///
  /// * [src] : A dictionary made with toDict of this class.
  factory UndoResult.fromDict(Map<String, dynamic> src) => UndoResult(
    isSuccess: src["isSuccess"],
    commitId: src["commitId"],
    changes: UtilNonFinite.decodeItems(src["changes"] ?? []),
    conflicts: UtilNonFinite.decodeItems(src["conflicts"] ?? []),
    conflictCount: src["conflictCount"] ?? 0,
    errorMessage: src["errorMessage"],
  );

  @override
  Map<String, dynamic> toDict() => {
    "className": className,
    "version": version,
    "isSuccess": isSuccess,
    "commitId": commitId,
    "changes": UtilNonFinite.encode(changes, strict: false),
    "conflicts": UtilNonFinite.encode(conflicts, strict: false),
    "conflictCount": conflictCount,
    "errorMessage": errorMessage,
  };

  @override
  UndoResult clone() => UndoResult.fromDict(toDict());
}
