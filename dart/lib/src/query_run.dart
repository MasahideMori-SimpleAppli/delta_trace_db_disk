/// クエリの実行。
///
/// 条件判定、ソート、集計、CSV、マージの式は、delta_trace_db のものをそのまま使う。
/// ここが受け持つのは、必要な項目だけを読むことと、変更を [Tx] に積むことだけ。
library;

import 'dart:collection';
import 'dart:math' as math;
import 'dart:typed_data';

import 'package:collection/collection.dart';
import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db/src/db/util_duplicate.dart';
import 'package:delta_trace_db/src/db/util_mask.dart';
import 'package:delta_trace_db/src/db/util_non_finite.dart';
import 'package:delta_trace_db/src/dsl/merge_source_index.dart';
import 'package:delta_trace_db/src/query/aggregate/util_group.dart';
import 'package:delta_trace_db/src/query/util_field.dart';

import 'errors.dart';
import 'format.dart';
import 'queries.dart';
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
  EnumQueryType.getKeys => true,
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
}) sync* {
  for (int i = 0; i < seqs.length; i += batchRows) {
    final part = seqs.sublist(i, math.min(i + batchRows, seqs.length));
    final got = readRows(c, part, fields: fields, shared: shared);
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

/// offset、startAfter、endBefore、limit を適用し、残った要素だけを読む。
/// 結果は UtilPaging と同じ。ページの位置を決められなければ null
List<Item>? _page(Query q, Col c, Chunk found) {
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
  return bodies(c, seqs);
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
/// 1つのクエリの実行。[tx] が null なら、読み取りだけ。
class QueryRun<T> {
  final Col? Function(String name) col;
  final Tx? _tx;
  final Query q;

  /// 内容が変わったコレクションの名前を加える。
  final List<String> changed;

  QueryRun(this.col, this._tx, this.q, this.changed);

  Tx get tx => _tx!;

  QueryResult<T> _result({
    List<Item> rows = const [],
    required int length,
    int updated = 0,
    int hit = 0,
    String? error,
    List<double>? scores,
  }) => resultOf<T>(
    q,
    error: error,
    rows: rows,
    length: length,
    updated: updated,
    hit: hit,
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
    if (q is ExtraQuery) return _extra(q);
    switch (q.type) {
      case EnumQueryType.add:
      case EnumQueryType.addCsv:
        return _add(items!);
      case EnumQueryType.clearAdd:
      case EnumQueryType.clearAddCsv:
        return _clearAdd(items!);
      case EnumQueryType.merge:
        return _merge();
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
        return _result(rows: page, length: n, hit: found.length);
      case EnumQueryType.searchOne:
        final found = match(c, node(), one: true, keep: false);
        return _result(
          rows: bodies(c, found.seqs),
          length: n,
          hit: found.length,
        );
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
    return _result(
      rows: q.returnData ? items : const [],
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
    return _result(
      rows: q.returnData ? items : const [],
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
    return _result(
      rows: out,
      length: c.length,
      updated: seqs.length,
      hit: seqs.length,
    );
  }

  QueryResult<T> _delete(Col c, QueryNode? node) {
    final bool one = q.type == EnumQueryType.deleteOne;
    final List<int> seqs = match(c, node, one: one, keep: false).seqs;
    List<Item> out = const [];
    if (seqs.isNotEmpty) {
      if (q.returnData) {
        out = bodies(c, seqs);
        if (!one) out = _sorted(q.sortObj, out);
      }
      tx.run(["del", q.target, seqs]);
      changed.add(q.target);
    }
    return _result(
      rows: out,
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
    return _result(rows: out, length: n, updated: count, hit: count);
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
    // 自分自身とのマージでは、インメモリ版と同じく、同じオブジェクトどうしを比べる。
    // NaN を含むリストやマップは、同じオブジェクトのときだけ等しい
    final Col from = col(p.base)!.copy();
    final Iterable<List<Item>> base = rows.containsKey(p.base)
        ? rows[p.base]!.slices(batchRows)
        : scan(from).map((chunk) => chunk.items);
    newCollection(tx, p.output);
    final String? serialKey = p.serialBase == null ? p.serialKey : null;
    bool missing = false;
    for (final part in base) {
      final List<Item> out = [];
      for (final d in part) {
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
      return _result(
        rows: q.groupBy == null ? r : _sorted(q.sortObj, r),
        length: c.length,
        hit: found.length,
      );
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

  // ------------------------------------------------------------ 追加した種類
  QueryResult<T> _extra(ExtraQuery q) {
    if (q.extraType == EnumExtraQueryType.upsert) return _upsert(q);
    final Col? c = col(q.target);
    if (q.extraType == EnumExtraQueryType.searchText) {
      return c == null ? _result(length: 0, scores: []) : _searchText(q, c);
    }
    return c == null ? _result(length: 0) : _patch(q, c.copy());
  }

  QueryResult<T> _patch(ExtraQuery q, Col c) {
    final List<int> seqs = match(
      c,
      q.queryNode,
      one: q.extraType == EnumExtraQueryType.patchOne,
      keep: false,
    ).seqs;
    final List<Item> out = [];
    for (int i = 0; i < seqs.length; i += batchRows) {
      final part = seqs.sublist(i, math.min(i + batchRows, seqs.length));
      try {
        out.addAll(tx.patch(q.target, part, q.updates!, q.returnData));
      } on ArgumentError catch (e) {
        return _result(length: c.length, error: "${e.message}");
      }
    }
    if (seqs.isNotEmpty) changed.add(q.target);
    return _result(
      rows: out,
      length: c.length,
      updated: seqs.length,
      hit: seqs.length,
    );
  }

  QueryResult<T> _upsert(ExtraQuery q) {
    Col? c = col(q.target);
    final int n = c?.length ?? 0;
    final List<Item> items = _copyItems(q.addData!);
    final List<String> matchKeys = q.matchKeys!;
    final String? serialKey = q.serialKey;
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
    changed.add(q.target);
    return _result(
      rows: q.returnData ? done.values.toList() : const [],
      length: n + fresh.length,
      updated: old.length + fresh.length,
      hit: old.length,
    );
  }

  /// 言葉で探す。点は、条件に合う全ての要素の中での珍しさで決まる。
  QueryResult<T> _searchText(ExtraQuery q, Col c) {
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
    if ((q.offset ?? 0) < 0 || (q.limit ?? 0) < 0) {
      throw ArgumentError("offset and limit must be 0 or greater.");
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
    return _result(
      rows: bodies(c, [for (final r in page) seqs[r.$1]]),
      length: c.length,
      hit: ranked.length,
      scores: [for (final r in page) r.$2],
    );
  }
}

/// クエリの種類に合う結果のクラスを作る。
QueryResult<T> resultOf<T>(
  Query q, {
  String? error,
  List<Item> rows = const [],
  required int length,
  int updated = 0,
  int hit = 0,
  List<double>? scores,
}) => q is ExtraQuery
    ? ExtraQueryResult<T>(
        isSuccess: error == null,
        target: q.target,
        extraType: q.extraType,
        result: [...rows],
        dbLength: length,
        updateCount: updated,
        hitCount: hit,
        errorMessage: error,
        scores: scores,
      )
    : QueryResult<T>(
        isSuccess: error == null,
        target: q.target,
        type: q.type,
        result: [...rows],
        dbLength: length,
        updateCount: updated,
        hitCount: hit,
        errorMessage: error,
      );
