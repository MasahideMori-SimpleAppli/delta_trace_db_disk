/// コレクションの状態。
///
/// base   : 変更しないファイルにある塊の一覧（MANIFEST の内容）
/// layers : base より後の変更。古い順に重なり、新しいものが優先される
library;

import 'dart:collection';
import 'dart:typed_data';

import 'package:delta_trace_db/delta_trace_db.dart' show FieldUpdate;

import 'errors.dart';
import 'files.dart';
import 'format.dart';
import 'log_index.dart' show opSeqs;
import 'signs.dart';
import 'sizes.dart';
import 'update.dart';

typedef Item = Map<String, dynamic>;

// ---------------------------------------------------------------- 要素の、読む前の値
// 層の中の要素は、Uint8List（JSON）、Located、Grown のどれか。null は削除。

/// ログの中にある要素。中身をメモリに持たない。
class Located {
  final ReadFile f;
  final int off;
  final int size;

  Located(this.f, this.off, this.size);
}

/// 塊の中の要素。ログから変更だけを読んだときの、変更する前の中身。
class Below {
  final Base base;
  final int seq;
  late final int size = encodeRow(load()).length;

  Below(this.base, this.seq);

  Item load() {
    final Item? d = readRows(Col(0, "")..base = base, [seq])[seq];
    if (d == null) {
      throw CorruptedException("The log changes an item that does not exist.");
    }
    return d;
  }
}

/// 元の中身と、その後の変更。大きな要素の一部だけを変えたときに、全体を書き直さないために使う。
/// 変更の列は、後の状態と共有する。自分の分は最初の n 個だけ。
class Grown {
  static const int _keep = 8; // 組み立てた要素を覚えておく数
  static final Queue<Grown> _recent = Queue();

  final Object base;
  final List<Object> edits;
  final int n;
  final int extra;
  Item? _item; // 組み立てたもの。共有するので、書き換えてはいけない

  Grown._(this.base, this.edits, this.n, this.extra);

  factory Grown(Object before, Object edit) {
    final int size = rowSize(edit);
    if (before is! Grown) return Grown._(before, [edit], 1, size);
    final List<Object> edits = before.edits.length == before.n
        ? before.edits
        : before.edits.sublist(0, before.n);
    edits.add(edit);
    return Grown._(before.base, edits, edits.length, before.extra + size);
  }

  /// おおよその大きさ。
  int get size => rowSize(base) + extra;

  Item load() {
    final Item d = loadRow(base);
    for (int i = 0; i < n; i++) {
      applyEdits(d, decodeValues(rowBytes(edits[i])));
    }
    return d;
  }

  Item peek() => _item ?? keep(load());

  Item keep(Item item) {
    _item = item;
    _recent.add(this);
    if (_recent.length > _keep) _recent.removeFirst()._item = null;
    return item;
  }
}

/// [cols] を読むのに使うファイル。
Set<ReadFile> heldBy(Iterable<Col> cols) {
  final Set<ReadFile> out = Set.identity();
  final Set<Base> bases = Set.identity();
  void base(Base b) {
    if (!bases.add(b)) return;
    for (final ref in b.blocks) {
      out.add(b.files![ref[0]]);
      for (final p in ref[7]) {
        out.add(b.files![p[0]]);
      }
    }
    for (final run in b.runs.values.expand((r) => r)) {
      for (final ref in run.blocks) {
        out.add(b.files![ref[0]]);
      }
    }
  }

  void row(Object? v) {
    switch (v) {
      case Located():
        out.add(v.f);
      case Below():
        base(v.base);
      case Grown():
        row(v.base);
        v.edits.forEach(row);
    }
  }

  for (final c in cols) {
    base(c.base);
    for (final l in c.layers) {
      l.rows.values.forEach(row);
    }
  }
  return out;
}

Uint8List rowBytes(Object v) =>
    v is Uint8List ? v : (v as Located).f.read(v.off, v.size);

int rowSize(Object v) => switch (v) {
  Uint8List() => v.length,
  Located() => v.size,
  Grown() => v.size,
  _ => (v as Below).size,
};

Item loadRow(Object v) => switch (v) {
  Grown() => v.load(),
  Below() => v.load(),
  _ => decodeItem(rowBytes(v)),
};

/// [loadRow] と同じ中身。呼び出し側は、書き換えることも、利用者に渡すこともできない。
Item peek(Object v) => v is Grown ? v.peek() : loadRow(v);

Uint8List encodeRow(Item item) => encodeJson(item);

// ---------------------------------------------------------------- 塊の一覧
/// 件数に上限のあるキャッシュ。
class Cache<K, V> {
  final LinkedHashMap<K, V> _d = LinkedHashMap();
  final int _limit;

  Cache(this._limit);

  V get(K key, V Function() make) {
    final V v = _d.remove(key) ?? make();
    _d[key] = v;
    if (_d.length > _limit) _d.remove(_d.keys.first);
    return v;
  }

  void removeWhere(bool Function(K key) test) =>
      _d.removeWhere((k, _) => test(k));
}

/// 番号からデータファイルを得る。
class Files {
  final Map<int, ReadFile> open;
  final Signs? signs;
  final Cache<(String, int), Block> blocks;
  final Cache<(String, int), (List<Object?>, List<int>)> indexes;

  Files(this.open, this.blocks, this.indexes, [this.signs]);

  ReadFile operator [](int id) => open[id]!;

  Block block(List<dynamic> ref) {
    final ReadFile f = this[ref[0]];
    return blocks.get((f.path, ref[1]), () => Block(f, ref[1], ref[2], ref[3]));
  }

  (List<Object?>, List<int>) index(IndexRun run, int i) {
    final b = run.blocks[i];
    return indexes.get((this[b[0]].path, b[1]), () => run.load(i));
  }
}

/// 変更しない塊の一覧。
/// blocks の1行: [ファイル, 位置, 大きさ, CRC, 最初の番号, 最後の番号, 件数, [パッチ...]]
/// パッチの1行 : [ファイル, 位置, 大きさ, CRC, 変更の数]  古い順
class Base {
  final Files? files;
  final List<List<dynamic>> blocks;
  final List<int> lasts;
  final Map<String, List<IndexRun>> runs;

  Base(this.files, this.blocks, this.runs)
    : lasts = [for (final b in blocks) b[5]];

  static final Base empty = Base(null, const [], const {});
}

class Layer {
  final Map<int, Object?> rows = {}; // 番号 -> 中身。null は削除
  final Map<String, Map<Object?, List<int>>> ix = {};
  bool shared = false; // true なら、もう変更しない

  bool get isEmpty => rows.isEmpty && ix.isEmpty;

  /// [own] が true なら、[other] はもう使われないので、中のリストをそのまま使う。
  void absorb(Layer other, {bool own = false}) {
    rows.addAll(other.rows);
    other.ix.forEach((f, d) {
      final mine = ix.putIfAbsent(f, HashMap.new);
      d.forEach((k, s) {
        final List<int>? now = mine[k];
        if (now != null) {
          now.addAll(s);
        } else {
          mine[k] = own ? s : [...s];
        }
      });
    });
  }
}

/// 確定した変更を重ねる。共有されている層は変更しない。
List<Layer> push(List<Layer> layers, Layer add) {
  if (layers.isEmpty) return [add];
  final Layer top = layers.last;
  if (!top.shared) {
    top.absorb(add, own: true);
    return layers;
  }
  return [...layers, add];
}

/// まだ作り終えていない索引と、中身が丸ごと置き換わっていないかを見分けるためのもの。
class Token {}

class Col {
  int id;
  String name;
  int serial = 0;
  int next = 1; // 次に使う番号。番号は追加した順に増え、再利用しない
  int length = 0;
  Base base = Base.empty;
  List<Layer> layers = const [];
  List<String> indexes;
  Map<String, Token> pending = const {}; // まだ作り終えていない索引。次の整理が作る
  Token token = Token(); // 整理を始めた後に、中身が丸ごと置き換わっていないかを見分ける
  Set<int> back = const {}; // 一度消えて元の位置に戻った番号。塊に無いことがある

  Col(this.id, this.name, [List<dynamic> indexes = const []])
    : indexes = indexes.cast<String>().toList();

  Col copy() => Col(id, name)
    ..serial = serial
    ..next = next
    ..length = length
    ..base = base
    ..layers = layers
    ..indexes = indexes
    ..pending = pending
    ..token = token
    ..back = back;
}

dynamic nested(Item d, String path) {
  if (!path.contains(".")) return d[path];
  dynamic v = d;
  for (final k in path.split(".")) {
    if (v is! Map<String, dynamic>) return null;
    v = v[k];
  }
  return v;
}

String topOf(String field) {
  final int i = field.indexOf(".");
  return i < 0 ? field : field.substring(0, i);
}

Map<int, Object?> mergedRows(List<Layer> layers) {
  if (layers.isEmpty) return const {};
  if (layers.length == 1) return layers[0].rows;
  final Map<int, Object?> out = {};
  for (final l in layers) {
    out.addAll(l.rows);
  }
  return out;
}

// ---------------------------------------------------------------- 読み取り
/// 番号と要素の並び。
class Chunk {
  final List<int> seqs;
  final List<Item> items;

  Chunk(this.seqs, this.items);

  int get length => seqs.length;

  factory Chunk.of(List<Row> rows) =>
      Chunk([for (final r in rows) r.seq], [for (final r in rows) r.item]);
}

/// 塊にパッチを重ねたもの。
Chunk patched(
  Files files,
  List<dynamic> ref, [
  Set<String>? fields,
  bool exact = false,
]) {
  final Block b = files.block(ref);
  final List<Item> ds = b.dicts(fields, exact);
  final Set<int> gone = {};
  for (final p in ref[7]) {
    final Block pb = files.block(p);
    final List<Item> pd = pb.dicts(fields, exact);
    for (int i = 0; i < pb.n; i++) {
      final int j = b.find(pb.seqs[i]);
      if (j < 0) {
        throw CorruptedException(
          "A patch references an item that does not exist.",
        );
      }
      ds[j] = pd[i];
    }
    gone.addAll(pb.deleted);
  }
  if (gone.isEmpty) return Chunk(b.seqs, ds);
  final keep = [
    for (int i = 0; i < b.n; i++)
      if (!gone.contains(b.seqs[i])) i,
  ];
  return Chunk(
    [for (final i in keep) b.seqs[i]],
    [for (final i in keep) ds[i]],
  );
}

/// 塊の要素に、後の変更（番号 -> 中身）を重ねる。
List<Row> overlay(Chunk c, Map<int, Object?> hit) {
  final List<Row> out = [];
  int used = 0;
  for (int i = 0; i < c.length; i++) {
    final int s = c.seqs[i];
    final Object? v = hit[s];
    if (v != null) {
      out.add(Row(s, loadRow(v)));
      used++;
    } else if (hit.containsKey(s)) {
      used++;
    } else {
      out.add(Row(s, c.items[i]));
    }
  }
  if (used < hit.length) {
    // 消えて塊から無くなった後に、元の位置に戻った要素
    final Set<int> known = {...c.seqs};
    hit.forEach((s, v) {
      if (v != null && !known.contains(s)) out.add(Row(s, loadRow(v)));
    });
    out.sort((a, b) => a.seq.compareTo(b.seq));
  }
  return out;
}

/// 追加した順に、塊ごとに返す。
/// [skip] が true を返した塊は読まず、その範囲の、後から変わった要素だけを返す。
Iterable<Chunk> scan(
  Col col, {
  Set<String>? fields,
  bool exact = false,
  bool Function(List<dynamic> ref)? skip,
}) sync* {
  final Map<int, Object?> rows = mergedRows(col.layers);
  final List<int> keys = rows.keys.toList()..sort();
  Chunk part(int from, int to) => Chunk.of([
    for (int i = from; i < to; i++)
      if (rows[keys[i]] case final Object v) Row(keys[i], loadRow(v)),
  ]);
  int k = 0;
  final Files? files = col.base.files;
  for (final ref in col.base.blocks) {
    final int e = lowerBound(keys, (ref[5] as int) + 1, k);
    if (skip != null && skip(ref)) {
      if (e > k) yield part(k, e);
      k = e;
      continue;
    }
    final Chunk c = patched(files!, ref, fields, exact);
    if (e > k) {
      yield Chunk.of(
        overlay(c, {for (int i = k; i < e; i++) keys[i]: rows[keys[i]]}),
      );
      k = e;
    } else {
      yield c;
    }
  }
  for (; k < keys.length; k += blockRows) {
    yield part(k, k + blockRows < keys.length ? k + blockRows : keys.length);
  }
}

/// 要素の、読む前の値。無ければ null
Object? current(Col col, int seq) {
  for (final l in col.layers.reversed) {
    final Object? v = l.rows[seq];
    if (v != null || l.rows.containsKey(seq)) return v;
  }
  return Below(col.base, seq);
}

/// 番号で要素を読む。無い番号は結果に含めない。[shared] が true なら、書き換えてはいけない辞書を返すことがある。
Map<int, Item> readRows(
  Col col,
  Iterable<int> seqs, {
  Set<String>? fields,
  bool shared = false,
  bool exact = false,
}) {
  final Map<int, Item> got = {};
  final Map<int, List<int>> groups = {};
  final Base base = col.base;
  next:
  for (final s in seqs) {
    for (int i = col.layers.length - 1; i >= 0; i--) {
      final rows = col.layers[i].rows;
      final Object? v = rows[s];
      if (v != null) {
        got[s] = shared ? peek(v) : loadRow(v);
        continue next;
      }
      if (rows.containsKey(s)) continue next;
    }
    final int i = lowerBound(base.lasts, s);
    if (i < base.blocks.length && (base.blocks[i][4] as int) <= s) {
      (groups[i] ??= []).add(s);
    }
  }
  groups.forEach((i, part) {
    final ref = base.blocks[i];
    final Files files = base.files!;
    if (part.length * 12 > (ref[6] as int)) {
      // 多ければ、塊ごと読むほうが速い
      final Chunk c = patched(files, ref, fields, exact);
      final Set<int> want = {...part};
      for (int k = 0; k < c.length; k++) {
        if (want.contains(c.seqs[k])) got[c.seqs[k]] = c.items[k];
      }
      return;
    }
    final List<Block> chain = [
      for (final p in (ref[7] as List).reversed) files.block(p),
    ];
    final Block b = files.block(ref);
    next:
    for (final s in part) {
      for (final p in chain) {
        final int j = p.find(s);
        if (j >= 0) {
          got[s] = p.row(j, fields);
          continue next;
        }
        if (p.isDeleted(s)) continue next;
      }
      final int j = b.find(s);
      if (j >= 0) got[s] = b.row(j, fields);
    }
  });
  return got;
}

/// 索引で調べる範囲。
class KeyRange {
  final String field;
  final Object? low, high;
  final bool lowIn, highIn;

  KeyRange(
    this.field,
    this.low,
    this.high, {
    this.lowIn = true,
    this.highIn = true,
  });

  bool get isPoint => compareKeys(low, high) == 0;
}

/// 索引から候補の番号を [out] に集める。[limit] を超えたら false（走査のほうが速い）。
bool lookup(Col col, KeyRange r, Set<int> out, int limit) {
  final Base base = col.base;
  for (final run in base.runs[r.field] ?? const <IndexRun>[]) {
    for (int i = run.firstBlock(r.low); i < run.heads.length; i++) {
      if (compareKeys(run.heads[i], r.high) > 0) break;
      final (keys, seqs) = base.files!.index(run, i);
      final int a = r.lowIn ? lowerKey(keys, r.low) : upperKey(keys, r.low);
      final int b = r.highIn ? upperKey(keys, r.high) : lowerKey(keys, r.high);
      for (int k = a; k < b; k++) {
        out.add(seqs[k]);
      }
      if (out.length > limit) return false;
    }
  }
  final bool point = r.isPoint;
  for (final l in col.layers) {
    final d = l.ix[r.field];
    if (d == null) continue;
    if (point) {
      out.addAll(d[r.low] ?? const []);
      continue;
    }
    d.forEach((k, s) {
      final int a = compareKeys(k, r.low), b = compareKeys(k, r.high);
      if ((r.lowIn ? a >= 0 : a > 0) && (r.highIn ? b <= 0 : b < 0)) {
        out.addAll(s);
      }
    });
  }
  return out.length <= limit;
}

// ---------------------------------------------------------------- 変更
/// 1回の確定ぶんの変更。捨てれば何も変わらない。
/// ops と rows が、そのままログのフレームになる。
class Tx {
  final DbState state;
  final Map<String, Col?> cols = {};
  int nextCid;
  Map<String, List<String>> indexes;
  int format;
  List<List<dynamic>> ops = [];
  List<Uint8List> rows = [];
  int bytes = 0;
  int? start; // 途中まで流したときの、最初の位置
  final void Function(Tx tx)? spill; // 大きな変更を、確定の前にログへ流す関数

  Tx(this.state, this.spill)
    : nextCid = state.nextCid,
      indexes = state.indexes,
      format = state.format;

  Col? col(String name) =>
      cols.containsKey(name) ? cols[name] : state.cols[name];

  /// 全てのコレクションの名前。
  List<String> get names => [
    for (final n in {...state.cols.keys, ...cols.keys})
      if (col(n) != null) n,
  ];

  Col write(String name) {
    final Col? c = cols[name];
    if (c != null) return c;
    final Col a = state.cols[name]!;
    return cols[name] = a.copy()..layers = [...a.layers, Layer()];
  }

  void run(List<dynamic> op) {
    ops.add(op);
    apply(op);
  }

  /// 要素の中身を伴わない変更。ログの再生でも同じものを使う。
  void apply(List<dynamic> op) {
    switch (op[0]) {
      case "q": // トランザクションの何番目のクエリの変更か
        break;
      case "format": // ここから先に、この版の形式でしか正しく読めない値がある
        if ((op[1] as int) > formatVersion) {
          throw UnsupportedFormatException(
            "The database was made by a newer version.",
          );
        }
        format = op[1];
      case "new": // コレクションを作る
        cols[op[2]] = Col(op[1], op[2], indexes[op[2]] ?? const [])
          ..layers = [Layer()];
        nextCid = op[1] + 1;
      case "drop":
        cols[op[1]] = null;
      case "clear":
        write(op[1])
          ..base = Base.empty
          ..layers = [Layer()]
          ..length = 0
          ..token = Token()
          ..back = const {};
      case "serial":
        write(op[1]).serial = op[2];
      case "next": // 作り直したコレクションで、前に使った番号を再び使わないようにする
        write(op[1]).next = op[2];
      case "del":
        final Col c = write(op[1]);
        final List<dynamic> seqs = op[2];
        c.length -= seqs.length;
        for (final s in seqs) {
          c.layers.last.rows[s] = null;
        }
      case "copy": // 塊は変わらないので、一覧を共有するだけで複製できる
        final Col a = col(op[1])!;
        for (final l in a.layers) {
          l.shared = true;
        }
        final Col b = a.copy()
          ..id = op[3]
          ..name = op[2]
          ..token = Token()
          ..layers = [...a.layers, Layer()]
          ..indexes = []
          ..pending = const {}
          ..base = Base(a.base.files, a.base.blocks, const {});
        if (cols[op[1]] == a) a.layers = [...a.layers, Layer()];
        cols[op[2]] = b;
        nextCid = op[3] + 1;
        for (final f in indexes[op[2]] ?? const <String>[]) {
          _buildIndex(b, f);
        }
      case "index":
        indexes = {
          ...indexes,
          op[1]: [...?indexes[op[1]], op[2]],
        };
        if (col(op[1]) != null) _buildIndex(write(op[1]), op[2]);
      case "noindex":
        List<String> rest(List<String>? a) => [
          for (final f in a ?? const <String>[])
            if (f != op[2]) f,
        ];
        indexes = {...indexes, op[1]: rest(indexes[op[1]])};
        if (col(op[1]) != null) {
          final Col c = write(op[1]);
          c.indexes = rest(c.indexes);
          c.pending = {...c.pending}..remove(op[2]);
        }
      default:
        throw UnsupportedFormatException("Unknown operation: ${op[0]}");
    }
  }

  void _buildIndex(Col c, String field) {
    c.indexes = [...c.indexes, field];
    c.base = Base(c.base.files, c.base.blocks, {...c.base.runs}..remove(field));
    if (c.length > indexInMemory) {
      // 大きなコレクションの索引は、メモリを使い過ぎないよう、整理のときに区切って作る
      c.pending = {...c.pending, field: Token()};
      return;
    }
    final Map<Object?, List<int>> d = HashMap();
    for (final chunk in scan(c, fields: {topOf(field)})) {
      for (int i = 0; i < chunk.length; i++) {
        final Object? k = indexKey(nested(chunk.items[i], field));
        if (!identical(k, noKey)) (d[k] ??= []).add(chunk.seqs[i]);
      }
    }
    c.layers.last.ix[field] = d;
  }

  /// この版を扱えない実装が、間違って読まずに、開くときにエラーにするための印。
  void needFormat(int version) {
    if (format < version) run(["format", version]);
  }

  /// 今は無い番号の要素を戻す準備をする。中身は、この後に [setRow] で書く。
  static void putBack(Col c, List<int> seqs) {
    // c.next 以上の番号（作り直したコレクション）は、setRow が数える
    for (final s in seqs) {
      if (s < c.next) c.length++;
    }
    c.back = {...c.back, ...seqs};
  }

  /// [edited] は、変わった一番外側の項目。null なら全て。
  void setRow(Col c, int seq, Object value, [Item? item, Set<String>? edited]) {
    if (seq >= c.next) {
      c.next = seq + 1;
      c.length++;
    }
    final Layer layer = c.layers.last;
    layer.rows[seq] = value;
    for (final f in c.indexes) {
      if (edited != null && !edited.contains(topOf(f))) continue;
      final Object? k = indexKey(nested(item ??= peek(value), f));
      if (identical(k, noKey)) continue;
      ((layer.ix[f] ??= HashMap())[k] ??= []).add(seq);
    }
  }

  /// 要素を書く。[seqs] が [SeqRange] なら追加、リストなら既存の要素の置き換え。
  /// [back] が true なら、今は無い番号の要素を、その番号の位置に戻す。
  void put(String name, List<int> seqs, List<Item> items, {bool back = false}) {
    if (seqs.isEmpty) return;
    final Col c = write(name);
    final List<Uint8List> data = [];
    final List<Item> read = [...items];
    bool nonFinite = false;
    for (int i = 0; i < items.length; i++) {
      final w = JsonWriter()..value(items[i]);
      data.add(w.take());
      if (w.marked) {
        // 索引を、後で読んだときの値と同じ値で作る
        read[i] = decodeItem(data[i]);
        nonFinite =
            nonFinite ||
            w.nonFinite ||
            format < 2 && (JsonWriter()..value(read[i])).nonFinite;
      }
    }
    if (nonFinite) needFormat(2);
    if (back) needFormat(3);
    final List<int> sizes = [for (final b in data) b.length];
    final bool append = seqs is SeqRange && seqs.first >= c.next && !back;
    final List<dynamic> op = [
      back ? "back" : "put",
      name,
      append ? seqs.first : seqs.toList(),
      sizes,
    ];
    if (back) putBack(c, seqs);
    for (int i = 0; i < data.length; i++) {
      setRow(c, seqs[i], data[i], read[i]);
    }
    ops.add(op);
    rows.addAll(data);
    bytes += sum(sizes);
    spill?.call(this);
  }

  /// 要素の一部だけを変える。大きな要素で、変わる所が少なければ、変わる所だけを書く。
  /// [want] が true なら、変えた後の要素を返す。
  List<Item> patch(
    String name,
    List<int> seqs,
    List<FieldUpdate> updates,
    bool want,
  ) {
    final Col before = write(name);
    final List<int> small = [];
    final Map<int, Object> big = {};
    for (final s in seqs) {
      final Object v = current(before, s)!;
      if (v is! Below && rowSize(v) >= bigRow) {
        big[s] = v;
      } else {
        small.add(s);
      }
    }
    final Map<int, Item> rest = readRows(before, small);
    final Map<int, Item> out = {}, puts = {};
    final List<(int, Uint8List, Object, Item, Set<String>)> edits = [];
    Set<String> tops(List<dynamic> e) => {for (final x in e) x[0][0]};
    for (final s in seqs) {
      final Object? v = big[s];
      if (v == null) {
        final (item, e) = applyUpdates(rest[s]!, updates);
        final w = JsonWriter()..value(e);
        final Uint8List b = w.take();
        // 塊の中の要素の大きさは、書いてみるまで分からない
        if (b.length * editRatio < bigRow &&
            !w.marked &&
            current(before, s) is Below) {
          final Uint8List row = encodeRow(item);
          if (row.length >= bigRow && row.length >= editRatio * b.length) {
            edits.add((s, b, row, item, tops(e)));
            continue;
          }
        }
        puts[s] = item;
      } else {
        var (item, e) = applyUpdates(peek(v), updates);
        final w = JsonWriter()..value(e);
        final Uint8List b = w.take();
        if (w.marked) {
          // 読んだときと同じ中身にする
          applyEdits(item = loadRow(v), decodeValues(b));
        }
        final int size = rowSize(v);
        if (b.length * editRatio > size ||
            v is Grown && v.extra + b.length > size - v.extra) {
          puts[s] = item;
        } else {
          final Grown g = Grown(v, b)..keep(item);
          edits.add((s, b, g, item, tops(e)));
        }
      }
    }
    if (puts.isNotEmpty) {
      put(name, puts.keys.toList(), puts.values.toList());
      if (want) {
        final Col c = write(name);
        for (final s in puts.keys) {
          out[s] = loadRow(c.layers.last.rows[s]!);
        }
      }
    }
    if (edits.isNotEmpty) {
      needFormat(4);
      final Col c = write(name);
      for (final (s, _, v, item, top) in edits) {
        setRow(c, s, v, item, top);
        if (want) out[s] = loadRow(v);
      }
      ops.add([
        "edit",
        name,
        [for (final e in edits) e.$1],
        [for (final e in edits) e.$2.length],
      ]);
      for (final e in edits) {
        rows.add(e.$2);
        bytes += e.$2.length;
      }
      spill?.call(this);
    }
    return want ? [for (final s in seqs) out[s]!] : const [];
  }
}

/// MANIFEST とログから作られる、データベース全体の状態。本体と整理が共に使う。
class DbState {
  Map<String, Col> cols = {};
  Map<String, List<String>> indexes = {};
  int nextCid = 1;
  int commitId = 0;
  String at = ""; // 最後の確定の時刻
  int format = firstFormat;

  /// [names] を指定すると、そのコレクションだけを、索引なしで読む。
  void load(Map<String, dynamic> m, Files files, {Set<String>? names}) {
    nextCid = m["next_cid"];
    commitId = m["commit"];
    at = m["at"];
    format = m["format"];
    if (names == null) {
      indexes = {
        for (final e in (m["indexes"] as Map<String, dynamic>).entries)
          e.key: (e.value as List).cast<String>(),
      };
    }
    for (final d in m["cols"]) {
      if (names != null && !names.contains(d["name"])) continue;
      final c = Col(
        d["id"],
        d["name"],
        names == null ? d["indexes"] : const [],
      );
      c.serial = d["serial"];
      c.next = d["next"];
      c.length = d["length"];
      c.base = baseOf(d, files, withRuns: names == null);
      cols[c.name] = c;
    }
  }

  static Base baseOf(dynamic d, Files files, {bool withRuns = true}) =>
      Base(files, (d["blocks"] as List).cast(), {
        if (withRuns)
          for (final e in (d["runs"] as Map<String, dynamic>).entries)
            e.key: [for (final r in e.value) IndexRun(files.open, r)],
      });

  Tx begin([void Function(Tx tx)? spill]) => Tx(this, spill);

  /// 変更を状態に反映する。
  void publish(Tx tx) {
    if (tx.cols.isNotEmpty) {
      final Map<String, Col> now = {...cols};
      tx.cols.forEach((name, c) {
        if (c == null) {
          now.remove(name);
          return;
        }
        final List<Layer> l = c.layers;
        c.layers = push(l.sublist(0, l.length - 1), l.last);
        now[name] = c;
      });
      cols = now;
    }
    nextCid = tx.nextCid;
    indexes = tx.indexes;
    format = tx.format;
  }

  /// ログを1本適用する。(最後に確定したフレームの終わり, 最後まで読めたか) を返す。
  /// 確定されていない PART は適用しない。[index] を渡すと、ログの目次も作る。
  (int, bool) replayLog(
    ReadFile f,
    int size, {
    void Function(Frame fr, int pos)? each,
  }) {
    final r = LogReader(f, size);
    int good = r.pos;
    Tx? tx;
    while (r.pos < size) {
      final int pos = r.pos;
      final Frame? fr = r.next();
      if (fr == null) return (good, false);
      each?.call(fr, pos);
      final int id = fr.meta["id"];
      if (id <= commitId) {
        good = r.pos; // MANIFEST に含まれている
        continue;
      }
      if (id != commitId + 1) {
        throw CorruptedException(
          "Commit ${commitId + 1} is missing in ${f.path}",
        );
      }
      tx ??= begin();
      replay(tx, fr.ops, f, fr.at);
      if (fr.isCommit) {
        publish(tx);
        commitId++;
        at = fr.meta["at"];
        good = r.pos;
        tx = null;
      }
    }
    return (good, tx == null);
  }

  /// ログの1フレームの変更を適用する。要素は、ログの中の位置だけを覚える。
  static void replay(Tx tx, List<dynamic> ops, ReadFile f, int pos) {
    for (final List<dynamic> op in ops) {
      if (!rowOps.contains(op[0])) {
        tx.apply(op);
        continue;
      }
      final Col c = tx.write(op[1]);
      final List<int> seqs = opSeqs(op);
      final List<dynamic> sizes = op[3];
      if (op[0] == "back") Tx.putBack(c, seqs);
      for (int i = 0; i < sizes.length; i++) {
        final int n = sizes[i];
        final e = Located(f, pos, n);
        pos += n;
        if (op[0] != "edit") {
          tx.setRow(c, seqs[i], e);
          continue;
        }
        final Object? prev = current(c, seqs[i]);
        if (prev == null) {
          throw CorruptedException(
            "The log changes an item that does not exist.",
          );
        }
        tx.setRow(c, seqs[i], Grown(prev, e), null, {
          if (c.indexes.isNotEmpty)
            for (final x in decodeValues(rowBytes(e))) x[0][0],
        });
      }
    }
  }
}
