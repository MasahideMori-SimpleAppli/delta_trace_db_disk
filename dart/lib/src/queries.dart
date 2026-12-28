/// delta_trace_db 0.10.1 に無いクエリ。
///
/// patch、patchOne、upsert、searchText は、Query の新しい種類。
/// HistoryQuery と UndoQuery は、履歴を扱う別のクラス。JSON の形は Python 版と同じ。
/// 当面はディスク保存版だけの機能で、delta_trace_db には入れない（2026-12-28 に決定）。
/// delta_trace_db の新しい版に合わせるときも、消さずに残す。
/// delta_trace_db に同じ種類が入ったら、ExtraQuery は不要になる。
library;

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db/src/db/util_non_finite.dart';
import 'package:file_state_manager/file_state_manager.dart';

import 'update.dart';

/// (en) The query types that delta_trace_db 0.10.1 does not have.
///
/// (ja) delta_trace_db 0.10.1 に無い、クエリの種類です。
enum EnumExtraQueryType {
  patch(EnumQueryType.update),
  patchOne(EnumQueryType.updateOne),
  upsert(EnumQueryType.add),
  searchText(EnumQueryType.search);

  /// (en) The closest type of delta_trace_db. Query.type and QueryResult.type
  /// have this value.
  ///
  /// (ja) delta_trace_db の、一番近い種類です。Query.type と QueryResult.type はこの値です。
  final EnumQueryType base;

  const EnumExtraQueryType(this.base);
}

void _strings(String name, List<String>? v) {
  if (v == null || v.isEmpty || v.any((e) => e.isEmpty)) {
    throw ArgumentError("$name must be a list of field names.");
  }
}

/// (en) A Query of the types in EnumExtraQueryType. Usually made with
/// ExtraQuery.patch, patchOne, upsert or searchText. It can also be put in a
/// TransactionQuery.
///
/// (ja) EnumExtraQueryType の種類の Query です。通常は ExtraQuery.patch、patchOne、
/// upsert、searchText で作ります。TransactionQuery にも入れられます。
class ExtraQuery extends Query {
  final EnumExtraQueryType extraType;
  final List<FieldUpdate>? updates;
  final List<String>? matchKeys;
  final String? text;
  final List<String>? textFields;

  ExtraQuery._(
    this.extraType, {
    required super.target,
    this.updates,
    this.matchKeys,
    this.text,
    this.textFields,
    super.addData,
    super.queryNode,
    super.sortObj,
    super.offset,
    super.limit,
    super.returnData,
    super.mustAffectAtLeastOne,
    super.serialKey,
    super.cause,
  }) : super(type: extraType.base) {
    switch (extraType) {
      case EnumExtraQueryType.patch:
      case EnumExtraQueryType.patchOne:
        if (updates == null || updates!.isEmpty) {
          throw ArgumentError(
            "updates (a list of FieldUpdate) is required for ${extraType.name}.",
          );
        }
        if (queryNode == null) {
          throw ArgumentError("queryNode is required for ${extraType.name}.");
        }
      case EnumExtraQueryType.upsert:
        _strings("matchKeys", matchKeys);
        if (addData == null || addData!.isEmpty) {
          throw ArgumentError("addData is required for upsert.");
        }
        if (matchKeys!.contains(serialKey)) {
          throw ArgumentError("matchKeys must not contain the serialKey.");
        }
      case EnumExtraQueryType.searchText:
        if (text == null || text!.trim().isEmpty) {
          throw ArgumentError("text is required for searchText.");
        }
        if (textFields != null) _strings("textFields", textFields);
    }
  }

  /// (en) Changes parts of all items that match the condition. If one of the
  /// updates cannot be applied to one of the items, the query fails and nothing
  /// is changed.
  ///
  /// (ja) 条件に合う全ての要素の、一部だけを変更します。1件でも変更できないものがあれば、
  /// クエリは失敗し、何も変わりません。
  ///
  /// * [target] : The collection name.
  /// * [queryNode] : The condition.
  /// * [updates] : The changes, applied in order.
  /// * [returnData] : If true, the changed items are returned.
  /// * [mustAffectAtLeastOne] : If true, the query fails if nothing matches.
  /// * [cause] : Who does it and why.
  ExtraQuery.patch({
    required String target,
    required QueryNode queryNode,
    required List<FieldUpdate> updates,
    bool returnData = false,
    bool mustAffectAtLeastOne = true,
    Cause? cause,
  }) : this._(
         EnumExtraQueryType.patch,
         target: target,
         updates: updates,
         queryNode: queryNode,
         returnData: returnData,
         mustAffectAtLeastOne: mustAffectAtLeastOne,
         cause: cause,
       );

  /// (en) The same as patch, but only the first item that matches is changed.
  ///
  /// (ja) patch と同じですが、条件に合う最初の1件だけを変更します。
  ExtraQuery.patchOne({
    required String target,
    required QueryNode queryNode,
    required List<FieldUpdate> updates,
    bool returnData = false,
    bool mustAffectAtLeastOne = true,
    Cause? cause,
  }) : this._(
         EnumExtraQueryType.patchOne,
         target: target,
         updates: updates,
         queryNode: queryNode,
         returnData: returnData,
         mustAffectAtLeastOne: mustAffectAtLeastOne,
         cause: cause,
       );

  /// (en) For each item, if there is an item whose values of all [matchKeys] are
  /// equal, its fields are overwritten with those of the given item (the
  /// [serialKey] is kept). Otherwise, the item is added. In the result, hitCount
  /// is the number of the overwritten items, and updateCount - hitCount is that
  /// of the added items. The query fails if a match key is missing or null, or
  /// if two or more items already match.
  ///
  /// (ja) 要素ごとに、[matchKeys] の値が全て等しい要素があれば、渡した項目で上書きします
  /// （[serialKey] は変えません）。無ければ追加します。結果の hitCount は上書きした数、
  /// updateCount - hitCount は追加した数です。[matchKeys] の項目が無いか null の場合と、
  /// 合う要素が既に2件以上ある場合は失敗します。
  ExtraQuery.upsert({
    required String target,
    required List<Map<String, dynamic>> addData,
    required List<String> matchKeys,
    String? serialKey,
    bool returnData = false,
    Cause? cause,
  }) : this._(
         EnumExtraQueryType.upsert,
         target: target,
         matchKeys: matchKeys,
         addData: addData,
         serialKey: serialKey,
         returnData: returnData,
         cause: cause,
       );

  /// (en) Searches by words, and returns the items from the closest one. Upper
  /// and lower case, full and half width, and hiragana and katakana are not
  /// distinguished. The words do not all have to be found. The result is an
  /// ExtraQueryResult with scores (1.0 if everything is found).
  /// "a|b" looks for either of them.
  ///
  /// (ja) 言葉で探し、近い順に返します。大文字と小文字、全角と半角、ひらがなとカタカナは
  /// 区別しません。全ての言葉が無くても見つかります。結果は ExtraQueryResult で、
  /// scores（全て見つかれば 1.0）が付きます。"取り消し|undo" のように、言い換えを並べられます。
  ///
  /// * [textFields] : The fields to look in. If null, all fields are used.
  /// * [queryNode] : The condition that the items must match.
  /// * [sortObj] : Used for items with the same score.
  ExtraQuery.searchText({
    required String target,
    required String text,
    List<String>? textFields,
    QueryNode? queryNode,
    AbstractSort? sortObj,
    int? offset,
    int? limit,
    Cause? cause,
  }) : this._(
         EnumExtraQueryType.searchText,
         target: target,
         text: text,
         textFields: textFields,
         queryNode: queryNode,
         sortObj: sortObj,
         offset: offset,
         limit: limit,
         cause: cause,
       );

  /// (en) Restore this object from the dictionary.
  ///
  /// (ja) このオブジェクトを辞書から復元します。
  ///
  /// * [src] : A dictionary made with toDict of this class.
  factory ExtraQuery.fromDict(Map<String, dynamic> src) {
    final EnumExtraQueryType type = EnumExtraQueryType.values.byName(
      src["type"],
    );
    final Query q = Query.fromDict({...src, "type": type.base.name});
    return ExtraQuery._(
      type,
      target: q.target,
      updates: (src["updates"] as List?)
          ?.map((e) => FieldUpdate.fromDict(e as Map<String, dynamic>))
          .toList(),
      matchKeys: (src["matchKeys"] as List?)?.cast<String>().toList(),
      text: src["text"],
      textFields: (src["textFields"] as List?)?.cast<String>().toList(),
      addData: q.addData,
      queryNode: q.queryNode,
      sortObj: q.sortObj,
      offset: q.offset,
      limit: q.limit,
      returnData: q.returnData,
      mustAffectAtLeastOne: q.mustAffectAtLeastOne,
      serialKey: q.serialKey,
      cause: q.cause,
    );
  }

  @override
  Map<String, dynamic> toDict() => {
    ...super.toDict(),
    "type": extraType.name,
    "updates": updates?.map((e) => e.toDict()).toList(),
    "matchKeys": matchKeys == null ? null : [...matchKeys!],
    "text": text,
    "textFields": textFields == null ? null : [...textFields!],
  };

  @override
  ExtraQuery clone() => ExtraQuery.fromDict(toDict());
}

/// (en) Restores a Query. The result is an ExtraQuery if the type is one of
/// EnumExtraQueryType.
///
/// (ja) Query を復元します。種類が EnumExtraQueryType のものなら ExtraQuery になります。
Query queryFromDict(Map<String, dynamic> src) =>
    EnumExtraQueryType.values.any((e) => e.name == src["type"])
    ? ExtraQuery.fromDict(src)
    : Query.fromDict(src);

/// (en) Restores a TransactionQuery that may contain ExtraQuery.
///
/// (ja) ExtraQuery を含むことのある TransactionQuery を復元します。
TransactionQuery transactionQueryFromDict(Map<String, dynamic> src) =>
    TransactionQuery(
      queries: [
        for (final i in src["queries"])
          queryFromDict(i as Map<String, dynamic>),
      ],
    );

/// (en) The result of an ExtraQuery. [scores] is set only for searchText.
///
/// (ja) ExtraQuery の結果です。[scores] は searchText のときだけ入ります。
class ExtraQueryResult<T> extends QueryResult<T> {
  final EnumExtraQueryType extraType;
  final List<double>? scores;

  ExtraQueryResult({
    required super.isSuccess,
    required super.target,
    required this.extraType,
    required super.result,
    required super.dbLength,
    required super.updateCount,
    required super.hitCount,
    super.errorMessage,
    this.scores,
  }) : super(type: extraType.base);

  /// (en) Restore this object from the dictionary.
  ///
  /// (ja) このオブジェクトを辞書から復元します。
  ///
  /// * [src] : A dictionary made with toDict of this class.
  factory ExtraQueryResult.fromDict(Map<String, dynamic> src) {
    final type = EnumExtraQueryType.values.byName(src["type"]);
    final r = QueryResult<T>.fromDict({...src, "type": type.base.name});
    return ExtraQueryResult<T>(
      isSuccess: r.isSuccess,
      target: r.target,
      extraType: type,
      result: r.result,
      dbLength: r.dbLength,
      updateCount: r.updateCount,
      hitCount: r.hitCount,
      errorMessage: r.errorMessage,
      scores: (src["scores"] as List?)
          ?.map((e) => (e as num).toDouble())
          .toList(),
    );
  }

  @override
  Map<String, dynamic> toDict() => {
    ...super.toDict(),
    "type": extraType.name,
    if (scores != null) "scores": [...scores!],
  };

  @override
  ExtraQueryResult<T> clone() => ExtraQueryResult<T>.fromDict(toDict());
}

final RegExp _timeZone = RegExp(r"([zZ]|[+-]\d\d(:?\d\d)?)$");

/// (en) Searches the history: who changed what, when and why.
/// The conditions are combined with AND. The result is a HistoryResult.
///
/// (ja) 誰が、いつ、何を、なぜ変えたかを、履歴から探します。条件は全て満たすものを探します。
/// 結果は HistoryResult です。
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
  /// * [text] : Words to look for in the Cause (what, why, from and context).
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
  factory HistoryQuery.fromDict(Map<String, dynamic> src) => HistoryQuery(
    target: src["target"],
    itemNode: src["itemNode"] != null
        ? QueryNode.fromDict(src["itemNode"])
        : null,
    text: src["text"],
    who: src["who"],
    since: _time("since", src["since"]),
    until: _time("until", src["until"]),
    serial: src["serial"],
    commitId: src["commitId"],
    beforeCommit: src["beforeCommit"],
    oldestFirst: src["oldestFirst"] ?? false,
    withChanges: src["withChanges"] ?? false,
    maxChanges: src["maxChanges"] ?? 20,
    limit: src["limit"],
  );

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
///
/// (ja) 1回の確定による変更だけを元に戻します。他の変更はそのまま残ります。これも新しい確定に
/// なるので、取り消しの取り消しもできます。後の確定が、同じ要素の同じ項目（追加や削除をした要素なら、
/// その要素）を変えていた場合は失敗し、何も変えずに、重なった変更を結果に入れます。
/// 結果は UndoResult です。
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
  factory UndoQuery.fromDict(Map<String, dynamic> src) => UndoQuery(
    src["commitId"] is int ? src["commitId"] : 0,
    skipConflicts: src["skipConflicts"] ?? false,
    cause: src["cause"] != null ? Cause.fromDict(src["cause"]) : null,
  );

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
