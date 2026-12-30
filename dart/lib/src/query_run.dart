/// クエリの実行。
///
/// 条件判定、ソート、集計、CSV、マージの式は、delta_trace_db のものをそのまま使う。
/// ここが受け持つのは、必要な項目だけを読むことと、変更を [Tx] に積むことだけ。
library;

import 'dart:collection';
import 'dart:io' show IOException;
import 'dart:math' as math;
import 'dart:typed_data';

import 'package:collection/collection.dart';
import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db/src/db/util_duplicate.dart';
import 'package:delta_trace_db/src/db/util_mask.dart';
import 'package:delta_trace_db/src/db/util_non_finite.dart';
import 'package:delta_trace_db/src/db/util_result.dart';
import 'package:delta_trace_db/src/db/util_schema.dart';
import 'package:delta_trace_db/src/dsl/merge_source_index.dart';
import 'package:delta_trace_db/src/query/aggregate/util_group.dart';
import 'package:delta_trace_db/src/query/util_compare.dart';
import 'package:delta_trace_db/src/query/util_field.dart';
import 'package:delta_trace_db/src/query/util_warning.dart';

import 'errors.dart';
import 'format.dart';
import 'log_index.dart' show opSeqs;
import 'sizes.dart';
import 'state.dart';
import 'text.dart';

const DeepCollectionEquality _equality = DeepCollectionEquality();

bool isRead(Query q) => switch (q.type) {
  EnumQueryType.search ||
  EnumQueryType.searchOne ||
  EnumQueryType.getAll ||
  EnumQueryType.count ||
  EnumQueryType.aggregate ||
  EnumQueryType.getKeys ||
  EnumQueryType.getSchema ||
  EnumQueryType.searchText => true,
  _ => false,
};

List<Item> _copyItems(List<Item> items) =>
    (UtilCopy.jsonableDeepCopy(items) as List).cast<Item>().toList();

// ---------------------------------------------------------------- 使う項目を調べる
/// 項目の名前の集まり。null は、全ての項目が要ること。
typedef Fields = Set<String>?;

Fields _union(Iterable<Fields> sets) {
  final Set<String> out = {};
  for (final s in sets) {
    if (s == null) return null;
    out.addAll(s);
  }
  return out;
}

Fields topsOf(Fields fields) => fields?.map(topOf).toSet();

/// 比較のノードの項目。利用者が作った種類なら null
String? _fieldOf(QueryNode n) => switch (n.runtimeType) {
  const (FieldEquals) => (n as FieldEquals).field,
  const (FieldNotEquals) => (n as FieldNotEquals).field,
  const (FieldGreaterThan) => (n as FieldGreaterThan).field,
  const (FieldLessThan) => (n as FieldLessThan).field,
  const (FieldGreaterThanOrEqual) => (n as FieldGreaterThanOrEqual).field,
  const (FieldLessThanOrEqual) => (n as FieldLessThanOrEqual).field,
  const (FieldMatchesRegex) => (n as FieldMatchesRegex).field,
  const (FieldContains) => (n as FieldContains).field,
  const (FieldIn) => (n as FieldIn).field,
  const (FieldNotIn) => (n as FieldNotIn).field,
  const (FieldStartsWith) => (n as FieldStartsWith).field,
  const (FieldEndsWith) => (n as FieldEndsWith).field,
  _ => null,
};

/// 条件が見る項目。分からない種類のノードがあれば null
Fields nodeFields(QueryNode? n) {
  if (n == null) return {};
  if (n.runtimeType == AndNode) {
    return _union((n as AndNode).conditions.map(nodeFields));
  }
  if (n.runtimeType == OrNode) {
    return _union((n as OrNode).conditions.map(nodeFields));
  }
  if (n.runtimeType == NotNode) return nodeFields((n as NotNode).condition);
  final String? f = _fieldOf(n);
  return f == null ? null : {f};
}

Fields _sortFields(AbstractSort? s) {
  if (s == null) return {};
  if (s.runtimeType == MultiSort) {
    return _union((s as MultiSort).sortOrders.map(_sortFields));
  }
  return s.runtimeType == SingleSort ? {(s as SingleSort).field} : null;
}

// ---------------------------------------------------------------- 索引の使い方を決める
bool _usable(dynamic v) =>
    v == null || v is String || v is bool || v is num && !v.isNaN;

double _nextUp(double v) {
  if (v == double.infinity) return v;
  final d = ByteData(8)..setFloat64(0, v == 0 ? 0.0 : v);
  final int bits = d.getInt64(0);
  d.setInt64(0, bits >= 0 ? bits + 1 : bits - 1);
  return d.getFloat64(0);
}

double _nextDown(double v) => -_nextUp(-v);

const int _exact = 1 << 53;

/// 値 [k] と等しいとみなされうるキーの範囲。
/// Dart は、整数と小数を比べるときに整数を丸めるので、大きな数では前後の値も含める。
(Object?, Object?) _around(Object? k) {
  if (k is! num || k > -_exact && k < _exact) return (k, k);
  final double d = k.toDouble();
  return (indexKey(_nextDown(d)), indexKey(_nextUp(d)));
}

KeyRange _equalTo(String field, Object? k) {
  final (lo, hi) = _around(k);
  return KeyRange(field, lo, hi);
}

/// 条件を満たす要素を必ず含む範囲の組を、候補として並べて返す。どれか1つを使えばよい。
/// 索引で絞れなければ空のリスト。
List<List<KeyRange>> _plans(QueryNode n, List<String> indexed) {
  int wide(List<KeyRange> p) => p.where((r) => !r.isPoint).length;
  if (n.runtimeType == AndNode) {
    final List<List<KeyRange>> out = [];
    final Map<String, KeyRange> single = {};
    for (final c in (n as AndNode).conditions) {
      for (final p in _plans(c, indexed)) {
        if (p.length != 1) {
          out.add(p);
          continue;
        }
        // 同じ項目の範囲は重ねて狭める（a > 1 かつ a < 5 など）
        final KeyRange r = p[0];
        final KeyRange? s = single[r.field];
        single[r.field] = s == null ? r : _narrow(r, s);
      }
    }
    return [
      for (final r in single.values) [r],
      ...out,
    ];
  }
  if (n.runtimeType == OrNode) {
    final parts = [
      for (final c in (n as OrNode).conditions) _plans(c, indexed),
    ];
    if (parts.isEmpty || parts.any((p) => p.isEmpty)) return [];
    return [
      [for (final p in parts) ...p.reduce((a, b) => wide(b) < wide(a) ? b : a)],
    ];
  }
  final String? f = _fieldOf(n);
  if (f == null || !indexed.contains(f)) return [];
  if (n is FieldIn) {
    if (!n.values.every(_usable)) return [];
    return [
      [for (final v in n.values) _equalTo(f, indexKey(v))],
    ];
  }
  final (dynamic value, EnumValueType type) = switch (n) {
    FieldEquals() => (n.value, n.vType),
    FieldGreaterThan() => (n.value, n.vType),
    FieldGreaterThanOrEqual() => (n.value, n.vType),
    FieldLessThan() => (n.value, n.vType),
    FieldLessThanOrEqual() => (n.value, n.vType),
    _ => (null, EnumValueType.string_),
  };
  if (type != EnumValueType.auto_ || !_usable(value)) return [];
  final Object? k = indexKey(value);
  if (n is FieldEquals) {
    return [
      [_equalTo(f, k)],
    ];
  }
  if (k == null) return [];
  // 索引はコードポイント順、Dart の比較は UTF-16 の順。違いが出うる文字があれば、索引を使わない
  if (k is String && k.codeUnits.any((c) => c >= 0xD800)) return [];
  final Object first = k is String ? "" : double.negativeInfinity;
  final Object last = k is String ? maxKey : double.infinity;
  final (lo, hi) = _around(k);
  final bool exact = compareKeys(lo, hi) == 0;
  return [
    [
      switch (n) {
        FieldGreaterThan() => KeyRange(f, lo, last, lowIn: !exact),
        FieldGreaterThanOrEqual() => KeyRange(f, lo, last),
        FieldLessThan() => KeyRange(f, first, hi, highIn: !exact),
        _ => KeyRange(f, first, hi),
      },
    ],
  ];
}

KeyRange _narrow(KeyRange a, KeyRange b) {
  final int lo = compareKeys(a.low, b.low), hi = compareKeys(a.high, b.high);
  return KeyRange(
    a.field,
    lo >= 0 ? a.low : b.low,
    hi <= 0 ? a.high : b.high,
    lowIn: lo == 0 ? a.lowIn && b.lowIn : (lo > 0 ? a.lowIn : b.lowIn),
    highIn: hi == 0 ? a.highIn && b.highIn : (hi < 0 ? a.highIn : b.highIn),
  );
}

/// 索引で絞った番号（昇順）。走査するほうが速ければ null
List<int>? _candidates(Col c, QueryNode? node) {
  if (node == null) return null;
  final idx = [
    for (final f in c.indexes)
      if (!c.pending.containsKey(f)) f,
  ];
  if (idx.isEmpty) return null;
  int limit = c.length ~/ 8 + 100;
  Set<int>? best;
  final plans = _plans(node, idx);
  mergeSort(
    plans,
    compare: (a, b) => a
        .where((r) => !r.isPoint)
        .length
        .compareTo(b.where((r) => !r.isPoint).length),
  );
  for (final p in plans) {
    final Set<int> got = {};
    if (!p.every((r) => lookup(c, r, got, limit))) continue;
    best = got;
    limit = got.length;
    if (limit <= 100) break;
  }
  return best == null ? null : (best.toList()..sort());
}

// ---------------------------------------------------------------- 読み取り
Iterable<Chunk> _batches(
  Col c,
  List<int> seqs, {
  Fields fields,
  bool shared = false,
  bool exact = false,
}) sync* {
  for (int i = 0; i < seqs.length; i += batchRows) {
    final part = seqs.sublist(i, math.min(i + batchRows, seqs.length));
    final got = readRows(c, part, fields: fields, shared: shared, exact: exact);
    yield Chunk.of([
      for (final s in part)
        if (got[s] case final Item d) Row(s, d),
    ]);
  }
}

/// 条件に合う要素の番号と、必要な項目だけの辞書。[keep] が false なら、辞書は入れない。
Chunk match(
  Col c,
  QueryNode? node, {
  Fields extra = const {},
  bool one = false,
  bool keep = true,
}) {
  final List<int> outSeqs = [];
  final List<Item> outItems = [];
  final Fields fields = topsOf(_union([nodeFields(node), extra]));
  final List<int>? seqs = _candidates(c, node);
  final source = seqs == null
      ? scan(c, fields: fields)
      : _batches(c, seqs, fields: fields, shared: true);
  for (final chunk in source) {
    if (node == null) {
      outSeqs.addAll(chunk.seqs);
      if (keep) outItems.addAll(chunk.items);
      continue;
    }
    final List<Item> items = chunk.items;
    for (int i = 0; i < items.length; i++) {
      if (!node.evaluate(items[i])) continue;
      outSeqs.add(chunk.seqs[i]);
      if (keep) outItems.add(items[i]);
      if (one) return Chunk(outSeqs, outItems);
    }
  }
  return Chunk(outSeqs, outItems);
}

/// 要素の全体を、[seqs] の順に返す。
List<Item> bodies(Col c, List<int> seqs) => [
  for (final chunk in _batches(c, seqs)) ...chunk.items,
];

List<Item> _sorted(AbstractSort? s, List<Item> items) {
  if (s == null) return items;
  final out = [...items];
  mergeSort(out, compare: s.getComparator());
  return out;
}

/// 要素を、必要になった分だけ、少しずつ読むリスト。
class _Lazy extends ListBase<Item> {
  final Col c;
  final List<int> seqs;
  final Fields fields;
  int _start = 0;
  List<Item> _part = const [];
  int _size = 20;

  _Lazy(this.c, this.seqs, this.fields);

  @override
  int get length => seqs.length;

  @override
  set length(int _) => throw UnsupportedError("Read only.");

  @override
  Item operator [](int i) {
    if (i < _start || i >= _start + _part.length) {
      final bool back = i < _start || _part.isEmpty && i == length - 1;
      final int from = back ? math.max(i + 1 - _size, 0) : i;
      final int to = back ? i + 1 : math.min(i + _size, length);
      _part = [
        for (final chunk in _batches(
          c,
          seqs.sublist(from, to),
          fields: fields,
          shared: true,
          exact: true,
        ))
          ...chunk.items,
      ];
      _start = from;
      _size = math.min(_size * 4, batchRows);
    }
    return _part[i - _start];
  }

  @override
  void operator []=(int i, Item _) => throw UnsupportedError("Read only.");
}

/// 要素を [seqs] の順に読み、(返す分, maxResultBytes のために省いたか) を返す。
/// resultFields の項目だけを読む。
(List<Item>, bool) _rows(Query q, Col c, List<int> seqs) =>
    q.resultFields == null && q.maxResultBytes == null
    ? (bodies(c, seqs), false)
    : UtilResult.toRows(q, _Lazy(c, seqs, topsOf(q.resultFields?.toSet())));

/// もう読んである要素の、(返す分, maxResultBytes のために省いたか)
(List<Item>, bool) _limited(Query q, List<Item> items) =>
    q.resultFields == null && q.maxResultBytes == null
    ? (items, false)
    : UtilResult.toRows(q, items);

/// getSchema が調べる要素。
class _Items extends ListBase<Item> {
  final Col c;
  List<int>? _seqs;
  late final Iterator<Chunk> _source = scan(c).iterator;
  int _start = 0;
  List<Item> _part = const [];

  _Items(this.c, int? limit) {
    // 一部だけを調べるときは、調べる要素だけを読む
    if (limit != null && limit >= 0 && limit * scanPerLookup < c.length) {
      _seqs = match(c, null, keep: false).seqs;
    }
  }

  @override
  int get length => c.length;

  @override
  set length(int _) => throw UnsupportedError("Read only.");

  /// 前から順に読むことだけができる。
  @override
  Item operator [](int i) {
    if (_seqs case final seqs?) {
      return readRows(c, [seqs[i]], shared: true)[seqs[i]]!;
    }
    while (i >= _start + _part.length) {
      _start += _part.length;
      _source.moveNext();
      _part = _source.current.items;
    }
    return _part[i - _start];
  }

  @override
  void operator []=(int i, Item _) => throw UnsupportedError("Read only.");
}

/// offset、startAfter、endBefore、limit を適用し、残った要素の番号を返す。
/// 結果は UtilPaging と同じ。ページの位置を決められなければ null
List<int>? _page(Query q, Col c, Chunk found) {
  List<int> seqs = found.seqs;
  List<Item> items = found.items;
  if (q.sortObj != null) {
    final order = List<int>.generate(seqs.length, (i) => i);
    final compare = q.sortObj!.getComparator();
    mergeSort(order, compare: (a, b) => compare(items[a], items[b]));
    seqs = [for (final i in order) seqs[i]];
    items = [for (final i in order) items[i]];
  }
  if (q.offset != null) {
    if (q.offset! > 0) seqs = seqs.skip(q.offset!).toList();
  } else {
    final bool after = q.startAfter != null;
    final Item? cursor = q.startAfter ?? q.endBefore;
    if (cursor != null && seqs.isNotEmpty) {
      int at = _indexOf(c, seqs, cursor);
      if (at >= 0) {
        if (after) at++;
      } else if (q.sortObj == null) {
        return null;
      } else {
        final compare = q.sortObj!.getComparator();
        at = items.indexWhere((d) {
          final int r = compare(d, cursor);
          return after ? r > 0 : r >= 0;
        });
        if (at < 0) at = seqs.length;
      }
      seqs = after ? seqs.sublist(at) : seqs.sublist(0, at);
    }
  }
  final int? limit = q.limit;
  if (limit != null) {
    if (limit < 0) throw ArgumentError("limit must be 0 or greater.");
    if (limit < seqs.length) {
      seqs = q.offset == null && q.startAfter == null && q.endBefore != null
          ? seqs.sublist(seqs.length - limit)
          : seqs.sublist(0, limit);
    }
  }
  return seqs;
}

/// [cursor] と同じ内容の、最初の要素の位置。無ければ -1
int _indexOf(Col c, List<int> seqs, Item cursor) {
  final encoded = UtilNonFinite.encode(cursor, strict: false);
  final bool finite = _equality.equals(encoded, cursor);
  int n = 0;
  for (final chunk in _batches(c, seqs)) {
    for (final d in chunk.items) {
      if (finite
          ? _equality.equals(d, cursor)
          : _equality.equals(UtilNonFinite.encode(d, strict: false), encoded)) {
        return n;
      }
      n++;
    }
  }
  return -1;
}

Item collectionDict(Col c) => {
  "className": Collection.className,
  "version": Collection.version,
  "data": <Item>[
    for (final chunk in scan(c))
      for (final d in chunk.items) UtilNonFinite.encode(d, strict: false),
  ],
  "serialNum": c.serial,
};

// ---------------------------------------------------------------- 書き込みの部品
Col newCollection(Tx tx, String name) {
  tx.run(["new", tx.nextCid, name]);
  return tx.col(name)!;
}

void append(Tx tx, String name, List<Item> items) {
  for (int i = 0; i < items.length; i += batchRows) {
    final part = items.sublist(i, math.min(i + batchRows, items.length));
    tx.put(name, SeqRange(tx.col(name)!.next, part.length), part);
  }
}

/// Collection.toDict の形式の辞書で、コレクションを丸ごと置き換える。
void replaceCollection(Tx tx, String name, Item src) {
  final dynamic data = src["data"] ?? const [], serial = src["serialNum"] ?? 0;
  if (data is! List || data.any((d) => d is! Item) || serial is! int) {
    throw FormatException(
      "Invalid format: data must be a list of maps, and serialNum must be an int.",
    );
  }
  if (tx.col(name) != null) tx.run(["drop", name]);
  newCollection(tx, name);
  if (serial != 0) tx.run(["serial", name, serial]);
  append(tx, name, _copyItems(UtilNonFinite.decodeItems(data)));
}

/// 言葉があり得ない塊を見分ける。印の無い塊には、検索の時間が2倍を超えない範囲で、印を付けていく。
class _Skip {
  final Files files;
  final List<Target> words;
  final Stopwatch _all = Stopwatch()..start();
  final Stopwatch _spent = Stopwatch();
  bool made = false;

  _Skip(this.files, this.words);

  bool _may(List<dynamic> ref) {
    final signs = files.signs!;
    final String path = files[ref[0]].path;
    Uint8List? mark = signs.get(path, ref[1]);
    if (mark == null) {
      if (signs.full ||
          _spent.elapsedMicroseconds > _all.elapsedMicroseconds / 2 + 10000) {
        return true;
      }
      _spent.start();
      mark = signature(_texts(files.block(ref).dicts(), null).map(normalize));
      signs.put(path, ref[1], mark);
      made = true;
      _spent.stop();
    }
    return mayMatch(words, mark);
  }

  bool call(List<dynamic> ref) =>
      !_may(ref) && !(ref[7] as List).any((p) => _may(p));
}

/// 要素ごとの、探す対象の文字列。
Iterable<String> _texts(List<Item> items, List<String>? fields) =>
    items.map((d) {
      final List<String> texts = [];
      if (fields == null) {
        collectText(d, texts);
      } else {
        for (final f in fields) {
          collectText(UtilField.getNestedFieldValue(d, f), texts);
        }
      }
      return texts.join("\n");
    });

List<dynamic>? _keyValues(Item item, List<String> keys) {
  final List<dynamic> values = [];
  for (final k in keys) {
    final v = UtilField.getNestedFieldValue(item, k);
    if (v == null) return null;
    values.add(v);
  }
  return values;
}

bool _hasNaN(dynamic v) => switch (v) {
  num() => v.isNaN,
  Map() => v.values.any(_hasNaN),
  List() => v.any(_hasNaN),
  _ => false,
};

// ---------------------------------------------------------------- 入口
/// クエリから見える状態。[tx] が null なら、読み取りだけ。
class View {
  final Col? Function(String name) col;

  /// 全てのコレクションの名前。
  final Iterable<String> Function() names;
  final Tx? tx;

  View.read(Map<String, Col> cols)
    : col = ((name) => cols[name]),
      names = (() => cols.keys),
      tx = null;

  View.write(Tx this.tx) : col = tx.col, names = (() => tx.names);
}

/// 許可された1つのクエリの実行。
class QueryRun<T> {
  final View view;
  final Query q;

  /// 内容が変わったコレクションの名前を加える。
  final List<String> changed;

  /// getSchema で返す範囲を決めるために使う。
  final Map<String, Permission>? permissions;

  QueryRun(this.view, this.q, this.changed, this.permissions);

  Tx get tx => view.tx!;

  Col? col(String name) => view.col(name);

  QueryResult<T> _result({
    List<Item> rows = const [],
    required int length,
    int updated = 0,
    int hit = 0,
    String? error,
    bool cut = false,
    int? next,
    List<double>? scores,
  }) => QueryResult<T>(
    isSuccess: error == null,
    target: q.target,
    type: q.type,
    result: [...rows],
    dbLength: length,
    updateCount: updated,
    hitCount: hit,
    errorMessage: error,
    isTruncated: cut,
    nextOffset: next,
    scores: scores,
  );

  QueryResult<T> run() {
    List<Item>? items = q.addData;
    if (q.type == EnumQueryType.addCsv || q.type == EnumQueryType.clearAddCsv) {
      try {
        items = UtilCsv.toItems(q.csvText!);
      } on CsvFormatError catch (e) {
        return _result(length: col(q.target)?.length ?? 0, error: e.toString());
      }
    }
    final QueryResult<T> r = _run(items);
    if (!isRead(q) &&
        r.isSuccess &&
        q.mustAffectAtLeastOne &&
        r.updateCount == 0) {
      int n = r.dbLength;
      if (q.type == EnumQueryType.merge) {
        n = q.target == q.mergeQueryParams!.output
            ? 0
            : col(q.target)?.length ?? 0;
      }
      return _result(
        length: n,
        hit: r.hitCount,
        error: "No data matched the condition (mustAffectAtLeastOne=true).",
      );
    }
    return r;
  }

  QueryResult<T> _run(List<Item>? items) {
    final Query q = this.q;
    switch (q.type) {
      case EnumQueryType.add:
      case EnumQueryType.addCsv:
        return _add(items!);
      case EnumQueryType.clearAdd:
      case EnumQueryType.clearAddCsv:
        return _clearAdd(items!);
      case EnumQueryType.upsert:
        return _upsert();
      case EnumQueryType.merge:
        return _merge();
      case EnumQueryType.getSchema:
        return _getSchema();
      default:
    }
    final Col? c = col(q.target);
    switch (q.type) {
      case EnumQueryType.removeCollection:
        if (c != null) tx.run(["drop", q.target]);
        return _result(length: 0, updated: c == null ? 0 : 1);
      case EnumQueryType.copyCollection:
        return _copyCollection(c);
      case EnumQueryType.aggregate:
        return _aggregate(c ?? Col(0, q.target));
      default:
    }
    if (c == null) {
      // 存在しないコレクションへのクエリの結果は、空のデータベースでの結果と同じ
      return DeltaTraceDatabase().executeQuery<T>(q);
    }
    final int n = c.length;
    QueryNode? node() => n == 0 ? q.queryNode : q.queryNode!;
    switch (q.type) {
      case EnumQueryType.count:
        return _result(length: n, hit: n);
      case EnumQueryType.search:
      case EnumQueryType.getAll:
        final found = match(
          c,
          q.type == EnumQueryType.search ? node() : null,
          extra: _sortFields(q.sortObj),
          keep: q.sortObj != null,
        );
        final page = _page(q, c, found);
        if (page == null) {
          final String name = q.startAfter != null ? "startAfter" : "endBefore";
          return _result(length: n, error: "The item of $name was not found");
        }
        final (rows, cut) = _rows(q, c, page);
        return _result(
          rows: rows,
          cut: cut,
          next: UtilResult.nextOffset(q, rows.length, found.length),
          length: n,
          hit: found.length,
        );
      case EnumQueryType.searchOne:
        final found = match(c, node(), one: true, keep: false);
        final (rows, cut) = _rows(q, c, found.seqs);
        return _result(rows: rows, cut: cut, length: n, hit: found.length);
      case EnumQueryType.searchText:
        return _searchText(c);
      case EnumQueryType.getKeys:
        final Set<String> keys = {};
        for (final chunk in scan(c)) {
          keys.addAll(UtilField.collectKeys(chunk.items));
        }
        return _result(
          rows: [
            {"keys": keys.toList()},
          ],
          length: n,
          hit: n,
        );
      case EnumQueryType.clear:
        tx.run(["clear", q.target]);
        if (q.resetSerial) tx.run(["serial", q.target, 0]);
        changed.add(q.target);
        return _result(length: 0, updated: n, hit: n);
      case EnumQueryType.update:
      case EnumQueryType.updateOne:
        return _update(c.copy(), node());
      case EnumQueryType.delete:
      case EnumQueryType.deleteOne:
        return _delete(c.copy(), node());
      case EnumQueryType.patch:
      case EnumQueryType.patchOne:
        return _patch(c.copy(), node());
      default:
        return _rewrite(c.copy());
    }
  }

  QueryResult<T> _add(List<Item> source) {
    final List<Item> addData = _copyItems(source);
    Col? c = col(q.target);
    final int n = c?.length ?? 0;
    final List<String>? skip = q.skipDuplicateKeys;
    if (skip != null && (skip.isEmpty || skip.contains(q.serialKey))) {
      return _result(
        length: n,
        error: "skipDuplicateKeys must not be empty or contain the serialKey.",
      );
    }
    final String? serialKey = q.serialKey;
    if (serialKey != null && addData.any((d) => !d.containsKey(serialKey))) {
      return _result(length: n, error: "The target serialKey does not exist.");
    }
    final List<Item> items = skip == null
        ? addData
        : UtilDuplicate.skipDuplicates(addData, [
            if (c != null)
              for (final chunk in _mayDuplicate(c, addData, skip))
                ...chunk.items,
          ], skip);
    c ??= newCollection(tx, q.target);
    _setSerials(items, c.serial, c.serial);
    append(tx, q.target, items);
    if (items.isNotEmpty) changed.add(q.target);
    final (rows, cut) = _limited(q, q.returnData ? items : const []);
    return _result(
      rows: rows,
      cut: cut,
      length: n + items.length,
      updated: items.length,
    );
  }

  QueryResult<T> _clearAdd(List<Item> source) {
    final List<Item> items = _copyItems(source);
    Col? c = col(q.target);
    final int n = c?.length ?? 0;
    final String? serialKey = q.serialKey;
    if (serialKey != null && items.any((d) => !d.containsKey(serialKey))) {
      return _result(length: n, error: "The target serialKey does not exist");
    }
    c ??= newCollection(tx, q.target);
    final int old = c.serial;
    tx.run(["clear", q.target]);
    _setSerials(items, q.resetSerial ? 0 : old, old);
    append(tx, q.target, items);
    changed.add(q.target);
    final (rows, cut) = _limited(q, q.returnData ? items : const []);
    return _result(
      rows: rows,
      cut: cut,
      length: items.length,
      updated: n + items.length,
      hit: n,
    );
  }

  /// 連番を付ける。[now] は、今の serialNum
  void _setSerials(List<Item> items, int serial, int now) {
    if (q.serialKey != null) {
      for (final d in items) {
        d[q.serialKey!] = serial++;
      }
    }
    if (serial != now) tx.run(["serial", q.target, serial]);
  }

  /// [items] と重複しうる既存の要素の、比べる項目だけの辞書。索引があれば走査しない。
  Iterable<Chunk> _mayDuplicate(Col c, List<Item> items, List<String> keys) {
    final List<QueryNode> nodes = [];
    for (final k in keys) {
      if (!c.indexes.contains(k)) continue;
      final values = {
        for (final d in items) ?UtilField.getNestedFieldValue(d, k),
      };
      if (values.every(_usable) && values.length * scanPerLookup <= c.length) {
        nodes.add(FieldIn(k, values.toList()));
      }
    }
    final Fields fields = topsOf(keys.toSet());
    final List<int>? seqs = nodes.isEmpty
        ? null
        : _candidates(c, AndNode(nodes));
    return seqs == null
        ? scan(c, fields: fields)
        : _batches(c, seqs, fields: fields);
  }

  QueryResult<T> _update(Col c, QueryNode? node) {
    final List<int> seqs = match(
      c,
      node,
      one: q.type == EnumQueryType.updateOne,
      keep: false,
    ).seqs;
    List<Item> out = [];
    if (seqs.isNotEmpty) {
      final Item over =
          UtilCopy.jsonableDeepCopy(q.overrideData!, depth: 1) as Item;
      final bool deep = over.values.any((v) => v is List || v is Map);
      for (final chunk in _batches(c, seqs)) {
        for (final d in chunk.items) {
          d.addAll(
            deep && q.returnData ? UtilCopy.jsonableDeepCopy(over) : over,
          );
        }
        tx.put(q.target, chunk.seqs, chunk.items);
        if (q.returnData) out.addAll(chunk.items);
      }
      out = _sorted(q.sortObj, out);
      changed.add(q.target);
    }
    final (rows, cut) = _limited(q, out);
    return _result(
      rows: rows,
      cut: cut,
      length: c.length,
      updated: seqs.length,
      hit: seqs.length,
    );
  }

  QueryResult<T> _delete(Col c, QueryNode? node) {
    final bool one = q.type == EnumQueryType.deleteOne;
    final List<int> seqs = match(c, node, one: one, keep: false).seqs;
    List<Item> out = const [];
    bool cut = false;
    if (seqs.isNotEmpty) {
      if (q.returnData) {
        (out, cut) = one || q.sortObj == null
            ? _rows(q, c, seqs)
            : _limited(q, _sorted(q.sortObj, bodies(c, seqs)));
      }
      tx.run(["del", q.target, seqs]);
      changed.add(q.target);
    }
    return _result(
      rows: out,
      cut: cut,
      length: c.length - seqs.length,
      updated: seqs.length,
      hit: seqs.length,
    );
  }

  /// 全ての要素を対象にする変更。塊ごとに読んで書くので、全件をメモリに載せない。
  QueryResult<T> _rewrite(Col c) {
    final int n = c.length;
    final List<Item> Function(List<Item> items) apply;
    if (q.type == EnumQueryType.renameField) {
      if (n > 0) {
        final String a = q.renameBefore!, b = q.renameAfter!;
        for (final chunk in scan(c, fields: {a, b}, exact: true)) {
          for (final d in chunk.items) {
            if (!d.containsKey(a)) {
              return _result(
                length: n,
                error: "The renameBefore key does not exist.",
              );
            }
            if (d.containsKey(b)) {
              return _result(
                length: n,
                error: "An existing key was specified as the new key",
              );
            }
          }
        }
      }
      apply = (items) {
        for (final d in items) {
          d[q.renameAfter!] = d.remove(q.renameBefore!);
        }
        return items;
      };
    } else if (q.type == EnumQueryType.mask) {
      if (n > 0) {
        final Set<String> left = {...q.maskFields!};
        for (final chunk in scan(c, fields: topsOf(left), exact: true)) {
          left.removeWhere(
            (f) => chunk.items.any((d) => UtilField.hasField(d, f)),
          );
          if (left.isEmpty) break;
        }
        if (left.isNotEmpty) {
          return _result(
            length: n,
            error:
                "The field specified in maskFields does not exist in any item: "
                "${left.first}",
          );
        }
      }
      apply = (items) => UtilMask.maskItems(
        items,
        q.maskFields!,
        q.maskValue,
        q.addMissingFields,
      );
      apply([]); // 値と項目の検査は、要素が無くても行われる
    } else {
      final Item template =
          UtilCopy.jsonableDeepCopy(q.template!, depth: 1) as Item;
      apply = (items) {
        for (final d in items) {
          d.removeWhere((k, _) => !template.containsKey(k));
          template.forEach((k, v) => d.putIfAbsent(k, () => v));
        }
        return items;
      };
    }
    int count = 0;
    final List<Item> out = [];
    for (final chunk in scan(c)) {
      final List<Item> done = apply(chunk.items);
      if (done.length == chunk.length) {
        tx.put(q.target, chunk.seqs, chunk.items);
      } else if (done.isNotEmpty) {
        final Set<Item> ids = Set.identity()..addAll(done);
        tx.put(q.target, [
          for (int i = 0; i < chunk.length; i++)
            if (ids.contains(chunk.items[i])) chunk.seqs[i],
        ], done);
      }
      count += done.length;
      if (q.returnData && q.type != EnumQueryType.conformToTemplate) {
        out.addAll(done);
      }
    }
    if (count > 0) changed.add(q.target);
    final (rows, cut) = _limited(q, out);
    return _result(rows: rows, cut: cut, length: n, updated: count, hit: count);
  }

  QueryResult<T> _copyCollection(Col? c) {
    final String? copyTo = q.copyTo;
    String? error;
    if (copyTo == null) {
      error = "Argument error";
    } else if (c == null) {
      error = "The target collection does not exist.";
    } else if (col(copyTo) != null) {
      error = "The copyTo collection already exists.";
    } else {
      tx.run(["copy", q.target, copyTo, tx.nextCid]);
      changed.add(copyTo);
    }
    return _result(
      length: c?.length ?? 0,
      updated: error == null ? 1 : 0,
      error: error,
    );
  }

  QueryResult<T> _merge() {
    final MergeQueryParams? p = q.mergeQueryParams;
    String? error;
    if (p == null) {
      error = "Argument error";
    } else if (col(p.base) == null) {
      error = "Base collection does not exist.";
    } else if (p.source.any((n) => col(n) == null)) {
      error = "Source collection does not exist.";
    } else if (p.serialBase != null && col(p.serialBase!) == null) {
      error = "Serial base collection does not exist.";
    } else if (p.source.length != p.sourceKeys.length) {
      error = "The relationKey or relationKeys setting is invalid.";
    } else if (col(p.output) != null) {
      error = "The output collection already exists.";
    }
    if (error != null) return _result(length: 0, error: error);
    try {
      return _mergeInto(p!);
    } on DiskDatabaseException {
      rethrow;
    } on IOException {
      rethrow;
    } on OutOfMemoryError {
      rethrow;
    } on Exception {
      return _result(length: 0, error: "Merge failed");
    } on Error {
      return _result(length: 0, error: "Merge failed");
    }
  }

  QueryResult<T> _mergeInto(MergeQueryParams p) {
    int serial = p.serialBase == null ? 0 : col(p.serialBase!)!.serial;
    final Map<String, List<Item>> rows = {
      for (final n in p.source.toSet())
        n: [for (final chunk in scan(col(n)!)) ...chunk.items],
    };
    final List<MergeSourceIndex> sources = [
      for (int i = 0; i < p.source.length; i++)
        MergeSourceIndex(rows[p.source[i]]!, p.sourceKeys[i]),
    ];
    final Col base = col(p.base)!.copy();
    newCollection(tx, p.output);
    final String? serialKey = p.serialBase == null ? p.serialKey : null;
    bool missing = false;
    for (final chunk in scan(base)) {
      final List<Item> out = [];
      for (final d in chunk.items) {
        final v = UtilField.getNestedFieldValue(d, p.relationKey);
        final Item row = UtilDslEvaluator.run(p.dslTmp, d, [
          for (final s in sources) s.find(v),
        ]);
        final Item copy = UtilCopy.jsonableDeepCopy(row, depth: 1);
        if (serialKey != null) {
          missing = missing || !copy.containsKey(serialKey);
          copy[serialKey] = serial++;
        }
        out.add(copy);
      }
      if (!missing) append(tx, p.output, out);
    }
    if (missing) {
      return _result(length: 0, error: "The target serialKey does not exist.");
    }
    if (serial != 0) tx.run(["serial", p.output, serial]);
    changed.add(p.output);
    final int n = tx.col(p.output)!.length;
    return _result(length: n, updated: n);
  }

  // ------------------------------------------------------------ 集計
  QueryResult<T> _aggregate(Col c) {
    final Fields fields = _union([
      {
        for (final g in q.groupBy ?? const <AggregateGroupKey>[]) g.field,
        for (final a in q.aggregations ?? const <Aggregation>[]) ...[
          ?a.field,
          ...?a.fields,
        ],
      },
      nodeFields(q.queryNode),
    ]);
    if (q.joins != null) return _join(c, fields);
    final found = match(c, q.queryNode, extra: fields).items;
    try {
      final r = UtilGroup.calculate(
        found,
        q.groupBy ?? [],
        q.aggregations ?? [],
      );
      final (rows, cut) = _limited(
        q,
        q.groupBy == null ? r : _sorted(q.sortObj, r),
      );
      return _result(rows: rows, cut: cut, length: c.length, hit: found.length);
    } on ArgumentError catch (e) {
      return _result(
        length: c.length,
        hit: found.length,
        error: "${e.message}",
      );
    }
  }

  /// 結合は delta_trace_db の処理に任せ、使う項目だけを渡す。
  QueryResult<T> _join(Col c, Fields fields) {
    final List<AggregateJoin> joins = q.joins!;
    final Map<String, AggregateJoin> byAlias = {
      for (final j in joins) j.alias: j,
    };
    final Map<String, Fields> need = {};
    for (final j in joins) {
      need[j.collection] = _union([
        need[j.collection] ?? {},
        {topOf(j.foreignKey)},
      ]);
    }
    // 別名も読むのは、同じ名前の項目が無いことを確かめるため
    Fields base = {...byAlias.keys};
    final Fields used = _union([
      fields,
      {for (final j in joins) j.localKey},
    ]);
    if (used == null) {
      base = null;
      need.updateAll((_, _) => null);
    } else {
      for (final f in used) {
        final String top = topOf(f);
        final AggregateJoin? j = byAlias[top];
        if (j == null) {
          base.add(top);
        } else {
          need[j.collection] = _union([
            need[j.collection],
            top == f ? null : {topOf(f.substring(top.length + 1))},
          ]);
        }
      }
    }
    List<Item> rows(Col c, Fields f) => [
      for (final chunk in scan(c, fields: f, exact: true)) ...chunk.items,
    ];
    return Collection.fromData(rows(c, base), 0).aggregate<T>(
      q,
      joinSources: {
        for (final e in need.entries)
          if (col(e.key) case final Col s) e.key: rows(s, e.value),
      },
    );
  }

  // ------------------------------------------------------------ 概要
  /// 値の例は、利用者がコレクションを検索できる場合だけ含める。
  QueryResult<T> _getSchema() {
    final p = permissions;
    final List<(String, Col)> cols = [
      for (final n in q.target == "*" ? [...view.names()] : [q.target])
        if (q.target != "*" ||
            p == null ||
            (p[n]?.allows.contains(EnumQueryType.getSchema) ?? false))
          if (col(n) case final Col c) (n, c),
    ];
    final (rows, cut) = UtilResult.toRows(q, [
      for (final (n, c) in cols)
        UtilSchema.collect(
          n,
          _Items(c, q.limit),
          q.limit,
          p == null || UtilQuery.canRead(n, p),
        ),
    ]);
    int length = 0;
    for (final (_, c) in cols) {
      length += c.length;
    }
    return _result(rows: rows, cut: cut, length: length, hit: length);
  }

  // ------------------------------------------------------------ patch、upsert、searchText
  QueryResult<T> _patch(Col c, QueryNode? node) {
    final List<FieldUpdate> updates = q.updates!;
    final List<int> seqs = match(
      c,
      node,
      one: q.type == EnumQueryType.patchOne,
      keep: false,
    ).seqs;
    final List<Item> out = [];
    for (int i = 0; i < seqs.length; i += batchRows) {
      final part = seqs.sublist(i, math.min(i + batchRows, seqs.length));
      try {
        out.addAll(tx.patch(q.target, part, updates, q.returnData));
      } on ArgumentError catch (e) {
        return _result(length: c.length, error: "${e.message}");
      }
    }
    if (seqs.isNotEmpty) changed.add(q.target);
    final (rows, cut) = _limited(q, out);
    return _result(
      rows: rows,
      cut: cut,
      length: c.length,
      updated: seqs.length,
      hit: seqs.length,
    );
  }

  QueryResult<T> _upsert() {
    Col? c = col(q.target);
    final int n = c?.length ?? 0;
    final List<String> matchKeys = q.matchKeys!;
    final String? serialKey = q.serialKey;
    final List<Item> items = _copyItems(q.addData!);
    if (serialKey != null && matchKeys.contains(serialKey)) {
      return _result(
        length: n,
        error: "matchKeys must not contain the serialKey.",
      );
    }
    if (serialKey != null && items.any((d) => !d.containsKey(serialKey))) {
      return _result(length: n, error: "The target serialKey does not exist");
    }
    HashMap<List<dynamic>, V> byKey<V>() =>
        HashMap(equals: _equality.equals, hashCode: _equality.hash);
    final first = byKey<int>();
    final List<List<dynamic>> keys = [];
    for (int i = 0; i < items.length; i++) {
      final k = _keyValues(items[i], matchKeys);
      if (k == null || _hasNaN(k)) {
        return _result(
          length: n,
          error:
              "addData[$i] must have a value for all of the matchKeys "
              "(${matchKeys.join(", ")}).",
        );
      }
      keys.add(k);
      first.putIfAbsent(k, () => i);
    }
    final Map<int, int> found = {}; // addData の位置 -> 既存の要素の番号
    if (c != null) {
      for (final chunk in _mayDuplicate(c, items, matchKeys)) {
        for (int i = 0; i < chunk.length; i++) {
          final k = _keyValues(chunk.items[i], matchKeys);
          final int? at = k == null ? null : first[k];
          if (at == null) continue;
          if (found.containsKey(at)) {
            return _result(
              length: n,
              error:
                  "Two or more items match the matchKeys of addData[$at]. "
                  "Delete the duplicates first, or use other matchKeys.",
            );
          }
          found[at] = chunk.seqs[i];
        }
      }
    }
    final Map<int, Item> old = found.isEmpty
        ? const {}
        : readRows(c!, found.values);
    c ??= newCollection(tx, q.target);
    int serial = c.serial;
    // 同じクエリの中で合うものは、同じ要素にまとめる
    final Map<int, Item> done = {};
    final List<Item> fresh = [];
    for (int i = 0; i < items.length; i++) {
      final int at = first[keys[i]]!;
      final Item? row = done[at] ?? old[found[at]];
      if (row == null) {
        if (serialKey != null) items[i][serialKey] = serial++;
        fresh.add(items[i]);
        done[at] = items[i];
        continue;
      }
      items[i].forEach((k, v) {
        if (k != serialKey) row[k] = v;
      });
      done[at] = row;
    }
    if (serial != c.serial) tx.run(["serial", q.target, serial]);
    if (old.isNotEmpty) {
      final seqs = old.keys.toList()..sort();
      tx.put(q.target, seqs, [for (final s in seqs) old[s]!]);
    }
    append(tx, q.target, fresh);
    if (done.isNotEmpty) changed.add(q.target);
    final (rows, cut) = _limited(
      q,
      q.returnData ? done.values.toList() : const [],
    );
    return _result(
      rows: rows,
      cut: cut,
      length: n + fresh.length,
      updated: old.length + fresh.length,
      hit: old.length,
    );
  }

  /// 言葉で探す。点は、条件に合う全ての要素の中での珍しさで決まる。
  QueryResult<T> _searchText(Col c) {
    if ((q.offset ?? 0) < 0 || (q.limit ?? 0) < 0) {
      throw ArgumentError("offset and limit must be 0 or greater.");
    }
    final String? error = tooLong(q.text!);
    if (error != null) return _result(length: c.length, error: error);
    final search = TextSearch(q.text!);
    if (search.words.isEmpty) {
      return _result(length: c.length, error: "text has no words to look for.");
    }
    final QueryNode? node = q.queryNode;
    final AbstractSort? sort = q.sortObj;
    final Fields keep = topsOf(_sortFields(sort));
    final Fields fields = topsOf(
      _union([nodeFields(node), q.textFields?.toSet(), keep]),
    );
    final List<int>? some = _candidates(c, node);
    _Skip? skip;
    if (some == null && node == null && c.base.files?.signs != null) {
      skip = _Skip(c.base.files!, search.words);
    }
    final source = some == null
        ? scan(c, fields: fields, skip: skip?.call)
        : _batches(c, some, fields: fields);
    final List<int> seqs = [];
    final List<Item> items = []; // 並べ替えに使う項目
    for (final chunk in source) {
      int i = -1;
      for (final String text in _texts(chunk.items, q.textFields)) {
        i++;
        if (node != null && !node.evaluate(chunk.items[i])) continue;
        if (!search.add(text)) continue;
        seqs.add(chunk.seqs[i]);
        if (sort != null) {
          final Item d = chunk.items[i];
          items.add(
            keep == null
                ? d
                : {
                    for (final k in keep)
                      if (d.containsKey(k)) k: d[k],
                  },
          );
        }
      }
    }
    if (skip != null) {
      search.count = c.length; // 飛ばした塊の要素も数える
      if (skip.made) skip.files.signs!.save();
    }
    final ranked = search.ranked();
    if (sort != null) {
      // 点が同じものだけを並べ替える
      final compare = sort.getComparator();
      mergeSort(ranked, compare: (a, b) => compare(items[a.$1], items[b.$1]));
      mergeSort(ranked, compare: (a, b) => b.$2.compareTo(a.$2));
    }
    final page = ranked
        .skip(q.offset ?? 0)
        .take(q.limit ?? ranked.length)
        .toList();
    final (rows, cut) = _rows(q, c, [for (final r in page) seqs[r.$1]]);
    return _result(
      rows: rows,
      cut: cut,
      next: UtilResult.nextOffset(q, rows.length, ranked.length),
      length: c.length,
      hit: ranked.length,
      scores: [for (final r in page.take(rows.length)) r.$2],
    );
  }
}

// ---------------------------------------------------------------- 警告
/// クエリの種類が使わないリストは検査されず、文字列でないものを含むことがある。読むとエラーになる。
List<String>? usedMaskFields(Query q) =>
    q.type == EnumQueryType.mask ? q.maskFields : null;

List<String>? usedSkipKeys(Query q) =>
    q.type == EnumQueryType.add || q.type == EnumQueryType.addCsv
    ? q.skipDuplicateKeys
    : null;

/// 警告のために調べる項目を、全て含む集まり。分からなければ null
Fields _named(Query q) {
  final Fields out = _union([
    {
      ...?usedSkipKeys(q),
      ...?q.matchKeys,
      ...?q.textFields,
      ...?usedMaskFields(q),
      ...?q.resultFields,
      ...?q.overrideData?.keys,
      ...?q.template?.keys,
      ?q.renameBefore,
      for (final u in q.updates ?? const <FieldUpdate>[]) u.field,
      for (final d in q.addData ?? const <Item>[]) ...d.keys,
      for (final j in q.joins ?? const <AggregateJoin>[]) j.localKey,
      for (final g in q.groupBy ?? const <AggregateGroupKey>[]) g.field,
      for (final a in q.aggregations ?? const <Aggregation>[]) ...[
        ?a.field,
        ...?a.fields,
      ],
    },
    nodeFields(q.queryNode),
    _sortFields(q.sortObj),
  ]);
  return out == null ? null : {...out, ...out.map(topOf)}; // 「.」を含む名前の項目もある
}

/// UtilWarning が調べる要素。名前が正しければ、始めの要素を読むだけで終わる。
class _Shown extends ListBase<Item> {
  final Col c;
  final Query q;
  bool _first = true;

  _Shown(this.c, this.q);

  @override
  int get length => c.length;

  @override
  set length(int _) => throw UnsupportedError("Read only.");

  @override
  Item operator [](int i) => throw UnsupportedError("Use the iterator.");

  @override
  void operator []=(int i, Item _) => throw UnsupportedError("Read only.");

  @override
  Iterator<Item> get iterator {
    // 1回目はクエリにある名前を探し、2回目（無い名前があったとき）は全ての名前を集める
    final Fields fields = _first ? _named(q) : null;
    _first = false;
    return scan(
      c,
      fields: fields,
      exact: true,
    ).expand((chunk) => chunk.items).iterator;
  }
}

class _Target extends Collection {
  @override
  final List<Item> raw;

  _Target(this.raw);
}

/// 許可されたクエリの警告。実行する前に呼ぶ。
List<Item> warningsOf(
  View view,
  Query q,
  Map<String, Permission>? permissions,
) {
  final Col? c = view.col(q.target);
  final empty = Collection();
  return UtilWarning.check(q, {
    for (final n in view.names())
      n: n == q.target && c != null ? _Target(_Shown(c, q)) : empty,
  }, permissions);
}

// ---------------------------------------------------------------- 試し実行
/// クエリが変えうるコレクションの名前。順番は、インメモリ版の試し実行と同じ。
Set<String> touchedNames(List<Query> queries) => {
  for (final q in queries) ...[
    q.target,
    for (final j in q.joins ?? const <AggregateJoin>[]) j.collection,
    ?q.copyTo,
    if (q.mergeQueryParams case final m?) ...[
      m.base,
      ...m.source,
      m.output,
      ?m.serialBase,
    ],
  ],
};

bool _isSame(Item a, Item b) {
  if (a.length != b.length) return false;
  for (final e in a.entries) {
    if (!b.containsKey(e.key)) return false;
    final dynamic v = e.value, w = b[e.key];
    if (!identical(v, w) &&
        !UtilCompare.equals(
          UtilNonFinite.encode(v, strict: false),
          UtilNonFinite.encode(w, strict: false),
        )) {
      return false;
    }
  }
  return true;
}

/// [tx] で起きた、1つのコレクションの違い。無ければ null
Item? difference(Tx tx, String name, int limit) {
  if (!tx.cols.containsKey(name)) return null;
  final Col? old = tx.state.cols[name], now = tx.cols[name];
  int added = 0, changed = 0, deleted = 0;
  final List<Item> examples = [];
  void example(Item? before, Item? after) {
    if (examples.length < limit) {
      examples.add({"before": before, "after": after});
    }
  }

  void every(Col? c, void Function(Item d) each) {
    if (c == null) return;
    for (final chunk in scan(c)) {
      if (examples.length >= limit) break;
      chunk.items.forEach(each);
    }
  }

  final ops = [
    for (final op in tx.ops)
      if (op.length > 1 && op[1] == name && op[0] != "q") op,
  ];
  if (old == null || now == null || ops.any((op) => op[0] == "clear")) {
    deleted = old?.length ?? 0;
    added = now?.length ?? 0;
    every(old, (d) => example(d, null));
    every(now, (d) => example(null, d));
  } else {
    final List<int> seqs = <int>{
      for (final op in ops)
        if (rowOps.contains(op[0]))
          ...opSeqs(op)
        else if (op[0] == "del")
          ...(op[2] as List).cast<int>(),
    }.toList()..sort();
    for (int i = 0; i < seqs.length; i += batchRows) {
      final part = seqs.sublist(i, math.min(i + batchRows, seqs.length));
      final x = readRows(old, part), y = readRows(now, part);
      for (final s in part) {
        final Item? a = x[s], b = y[s];
        if (a == null) {
          if (b == null) continue;
          added++;
        } else if (b == null) {
          deleted++;
        } else if (_isSame(a, b)) {
          continue;
        } else {
          changed++;
        }
        example(a, b);
      }
    }
  }
  final bool isCreated = old == null && now != null;
  final bool isRemoved = old != null && now == null;
  if (added + changed + deleted == 0 && !isCreated && !isRemoved) return null;
  return {
    "collection": name,
    "added": added,
    "changed": changed,
    "deleted": deleted,
    "isCreated": isCreated,
    "isRemoved": isRemoved,
    "examples": examples,
  };
}
