/// ファイル形式。docs/FORMAT.md が仕様で、ここはその実装。
library;

import 'dart:collection';
import 'dart:convert';
import 'dart:typed_data';

import 'package:delta_trace_db/src/db/util_non_finite.dart';

import 'crc32.dart';
import 'errors.dart';
import 'files.dart';
import 'json.dart';
import 'sizes.dart';

export 'json.dart';

const int formatVersion = 4; // 扱える形式の版

/// 作成したときの版。NaN か無限大を初めて保存するときに 2、消した要素を元の位置に初めて戻すときに 3、
/// 大きな要素の一部だけを初めて書くときに 4 になる。
const int firstFormat = 1;
const Set<String> rowOps = {"put", "back", "edit"}; // 要素の部分を持つ操作

/// データファイルの名前。フォルダの外を指す名前を受け付けないために確かめる。
final RegExp _dataName = RegExp(r"^data-[0-9]{8}-[0-9a-f]+\.dtc$");

const int _maxFile = 99999999; // ログとデータファイルの番号の上限。ファイル名では8桁
const int maxColumns = 200; // 形式の一部ではない

int u32(Uint8List b, int at) =>
    b[at] | b[at + 1] << 8 | b[at + 2] << 16 | b[at + 3] << 24;

int u64(Uint8List b, int at) => u32(b, at) | u32(b, at + 4) << 32;

Uint8List u32Bytes(List<int> values) =>
    Uint32List.fromList(values).buffer.asUint8List();

Uint8List u64Bytes(List<int> values) =>
    Uint64List.fromList(values).buffer.asUint8List();

Uint8List concat(Iterable<Uint8List> parts) {
  final out = BytesBuilder(copy: false);
  parts.forEach(out.add);
  return out.takeBytes();
}

int sum(Iterable<dynamic> values) {
  int n = 0;
  for (final v in values) {
    n += v as int;
  }
  return n;
}

// ---------------------------------------------------------------- 追記ログ
final Uint8List logHeader = ascii.encode("DTDBLOG1");
const int frameSize = 16; // 目印, CRC32, 本体の長さ
const int commitMark = 0x4D435444; // DTCM。ここまでの変更を確定する
const int partMark = 0x54505444; // DTPT。大きな変更の途中。続く DTCM が無ければ無効

/// フレーム。
Uint8List makeFrame(int kind, Map<String, dynamic> meta, List<Uint8List> rows) {
  final Uint8List m = encodeJson(meta);
  int n = 4 + m.length;
  for (final r in rows) {
    n += r.length;
  }
  final out = Uint8List(frameSize + n);
  final d = ByteData.sublistView(out);
  d.setUint32(0, kind, Endian.little);
  d.setUint64(8, n, Endian.little);
  d.setUint32(frameSize, m.length, Endian.little);
  int at = frameSize + 4;
  out.setAll(at, m);
  at += m.length;
  for (final r in rows) {
    out.setAll(at, r);
    at += r.length;
  }
  d.setUint32(4, crc32(Uint8List.sublistView(out, frameSize)), Endian.little);
  return out;
}

/// 読んだフレーム。
class Frame {
  final int next; // 次のフレームの位置
  final int kind;
  final Uint8List raw; // 情報の JSON
  final int at; // 要素の位置
  late final Map<String, dynamic> meta = decodeJson(raw);

  Frame(this.next, this.kind, this.raw, this.at);

  bool get isCommit => kind == commitMark;
  List<dynamic> get ops => meta["ops"];
}

/// ログを1フレームずつ読む。大きなログでも、一度に持つのは1フレームだけ。
class LogReader {
  final ReadFile f;
  final int size;
  int pos = logHeader.length;

  LogReader(this.f, this.size);

  bool headerOk() {
    final b = f.peek(0, logHeader.length);
    return b.length == logHeader.length && indexOf(b, logHeader) == 0;
  }

  /// 正しく読めなければ null
  Frame? frameAt(int pos) {
    if (pos + frameSize > size) return null;
    final h = f.peek(pos, frameSize);
    if (h.length < frameSize) return null;
    final int kind = u32(h, 0), n = u64(h, 8);
    if (kind != commitMark && kind != partMark ||
        n < 4 ||
        n > size - pos - frameSize) {
      return null;
    }
    final body = f.peek(pos + frameSize, n);
    if (body.length != n || crc32(body) != u32(h, 4)) return null;
    final int m = u32(body, 0);
    if (m > n - 4) return null;
    return Frame(
      pos + frameSize + n,
      kind,
      Uint8List.sublistView(body, 4, 4 + m),
      pos + frameSize + 4 + m,
    );
  }

  /// 次のフレームへ進む。読めなければ進まず、null を返す。
  Frame? next() {
    final Frame? fr = frameAt(pos);
    if (fr != null) pos = fr.next;
    return fr;
  }

  /// 読めなくなっている [pos] の内容が、書きかけではなく、decode の誤りによるものなら例外にする。
  void checkDecoded(int pos) {
    if (!f.intact(pos)) return;
    final h = f.peek(pos, 4);
    if (h.length == 4 && (u32(h, 0) == commitMark || u32(h, 0) == partMark)) {
      return;
    }
    throw DecodeException(
      "decode returned wrong data for ${f.path} at $pos, although the file is "
      "not damaged. Nothing was changed.",
    );
  }

  /// 読めなくなっている [pos] の内容が、一度はディスクに書き切られていたか。
  /// どのフレームも、書いた時点で書き切りが済んでいた位置 d を持つ。[pos] より先まで
  /// 書き切られていたと言うフレームが後ろにあれば、書きかけではなく破損。
  bool wasDurable(int pos) {
    const int step = 1 << 20;
    int at = pos;
    while (at < size) {
      final b = f.peek(at, step + 3);
      int after = at + step;
      for (int i = 0; i + 4 <= b.length && i < step; i++) {
        if (b[i] != 0x44 || b[i + 1] != 0x54 || at + i <= pos) continue;
        final int kind = u32(b, i);
        if (kind != commitMark && kind != partMark) continue;
        final Frame? fr = frameAt(at + i);
        if (fr == null) continue;
        if ((fr.meta["d"] as int) > pos) return true;
        after = fr.next; // 正しいフレームの中は調べなくてよい
        break;
      }
      at = after;
    }
    return false;
  }
}

// ---------------------------------------------------------------- MANIFEST
Uint8List encodeManifest(Map<String, dynamic> m) {
  final Uint8List body = encodeJson(m);
  final String crc = crc32(body).toRadixString(16).padLeft(8, "0");
  return concat([ascii.encode("DTDBMAN1 $crc\n"), body]);
}

Map<String, dynamic> decodeManifest(Uint8List b) {
  String head(int from, int to) => latin1.decode(b.sublist(from, to));
  if (b.length < 18 || head(0, 7) != "DTDBMAN") {
    throw CorruptedException("MANIFEST is damaged.");
  }
  if (head(7, 9) != "1 ") {
    throw UnsupportedFormatException(
      "The database was made by a newer version.",
    );
  }
  final body = Uint8List.sublistView(b, 18);
  if (head(9, 17) != crc32(body).toRadixString(16).padLeft(8, "0")) {
    throw CorruptedException("MANIFEST is damaged.");
  }
  final Map<String, dynamic> m;
  try {
    final dynamic raw = decodeJson(body);
    if (raw is! Map<String, dynamic>) {
      throw CorruptedException("MANIFEST is damaged.");
    }
    m = raw;
  } on FormatException {
    throw CorruptedException("MANIFEST is damaged.");
  }
  final dynamic format = m["format"];
  if (format is! int || format < 1) {
    throw CorruptedException("MANIFEST is damaged.");
  }
  if (format > formatVersion) {
    throw UnsupportedFormatException(
      "The database was made by a newer version.",
    );
  }
  final dynamic files = m["files"];
  final dynamic commit = m["commit"];
  bool isNumber(dynamic n) => n is int && n >= 1 && n <= _maxFile;
  if (commit is! int ||
      commit < 0 ||
      !isNumber(m["log"]) ||
      !isNumber(m["next_file"]) ||
      files is! Map<String, dynamic> ||
      (m.containsKey("cols") && m["cols"] is! List) ||
      (m.containsKey("indexes") && m["indexes"] is! Map<String, dynamic>) ||
      files.keys.any((k) => int.tryParse(k) == null || int.parse(k) < 0) ||
      files.values.any((n) => n is! String || !_dataName.hasMatch(n))) {
    throw CorruptedException("MANIFEST is damaged.");
  }
  return m;
}

// ---------------------------------------------------------------- 要素の塊
/// 連続した番号の並び。
class SeqRange with ListMixin<int> implements List<int> {
  @override
  final int first;
  @override
  final int length;

  SeqRange(this.first, this.length);

  @override
  int operator [](int i) => first + i;
  @override
  void operator []=(int i, int v) => throw UnsupportedError("read only");
  @override
  set length(int n) => throw UnsupportedError("read only");
}

/// 要素の番号と中身。
class Row {
  final int seq;
  final Map<String, dynamic> item;

  Row(this.seq, this.item);
}

/// [value] より小さくない、最初の位置。
int lowerBound(List<int> a, int value, [int from = 0]) {
  int lo = from, hi = a.length;
  while (lo < hi) {
    final int mid = (lo + hi) >> 1;
    if (a[mid] < value) {
      lo = mid + 1;
    } else {
      hi = mid;
    }
  }
  return lo;
}

/// 値の列を、1つの JSON 配列と、各値の開始位置の表にする。
(Uint8List, Uint8List) _column(int n, Object? Function(int i) valueAt) {
  final w = JsonWriter()..byte(0x5B);
  final pos = Uint32List(n + 1);
  for (int i = 0; i < n; i++) {
    pos[i] = w.length;
    w
      ..value(valueAt(i))
      ..byte(0x2C);
  }
  pos[n] = w.length;
  if (n > 0) {
    w.replaceLast(0x5D);
  } else {
    w.byte(0x5D);
  }
  return (w.take(), pos.buffer.asUint8List());
}

/// [rows]（番号の昇順）を塊にする。項目ごとに値を並べるので、検索では必要な項目だけを読める。
/// [deleted] は、重ねる塊（パッチ）で「消えた」ことを表す番号。
Uint8List encodeBlock(List<Row> rows, [List<int> deleted = const []]) {
  final List<Uint8List> parts = [];
  int pos = 0;
  List<int> add(Uint8List b) {
    parts.add(b);
    pos += b.length;
    return [pos - b.length, b.length];
  }

  List<List<int>> column(Object? Function(int i) valueAt) {
    final (a, b) = _column(rows.length, valueAt);
    return [add(a), add(b)];
  }

  final int n = rows.length;
  final Map<String, dynamic> h = {"n": n};
  if (n > 0 && rows.last.seq - rows.first.seq + 1 == n) {
    h["first"] = rows.first.seq; // 番号が連続していれば、先頭だけを持つ
  } else if (n > 0) {
    h["seq"] = add(u64Bytes([for (final r in rows) r.seq]));
  }
  if (deleted.isNotEmpty) h["del"] = add(u64Bytes(deleted));

  bool columns = n >= smallRows;
  final List<List<String>> shapes = [];
  final Set<String> names = {};
  final ids = Uint8List(n);
  if (columns) {
    int last = 0;
    for (int i = 0; i < n && columns; i++) {
      final item = rows[i].item;
      if (shapes.isEmpty || !_isShape(item, shapes[last])) {
        last = shapes.indexWhere((s) => _isShape(item, s));
        if (last < 0) {
          last = shapes.length;
          shapes.add(item.keys.toList());
          names.addAll(item.keys);
        }
      }
      ids[i] = last;
      columns = shapes.length <= maxShapes && names.length <= maxColumns;
    }
    if (names.isEmpty) columns = false;
  }
  if (!columns) {
    h["rows"] = column((i) => rows[i].item);
  } else {
    h["shapes"] = shapes;
    if (shapes.length > 1) h["shape"] = add(ids);
    h["cols"] = <String, dynamic>{
      for (final k in names) k: column((i) => rows[i].item[k]),
    };
  }
  final Uint8List head = encodeJson(h);
  return concat([
    u32Bytes([head.length]),
    head,
    ...parts,
  ]);
}

bool _isShape(Map<String, dynamic> item, List<String> shape) {
  if (item.length != shape.length) return false;
  int i = 0;
  for (final k in item.keys) {
    if (k != shape[i++]) return false;
  }
  return true;
}

/// 1つの塊を読む。最初に開くときに全体の CRC を確かめ、その後は必要な部分だけを読む。
class Block {
  final ReadFile f;
  final int base;
  final int end;
  final Map<String, dynamic> h;
  final int n;
  final List<int> seqs;
  final List<int> deleted;

  Block._(this.f, this.base, this.end, this.h, this.n, this.seqs, this.deleted);

  factory Block(ReadFile f, int off, int size, int crc) {
    final b = f.read(off, size);
    if (b.length != size || size < 4 || crc32(b) != crc) {
      throw CorruptedException("A block is damaged: ${f.path} at $off");
    }
    final int m = u32(b, 0);
    if (4 + m > size) {
      throw CorruptedException("A block is damaged: ${f.path} at $off");
    }
    final Map<String, dynamic> h;
    try {
      final dynamic raw = decodeJson(Uint8List.sublistView(b, 4, 4 + m));
      if (raw is! Map<String, dynamic> || raw["n"] is! int) {
        throw CorruptedException("A block is damaged: ${f.path} at $off");
      }
      h = raw;
    } on FormatException {
      throw CorruptedException("A block is damaged: ${f.path} at $off");
    }
    List<int> seqs(dynamic p) {
      final int p0 = p[0] as int, p1 = p[1] as int;
      final int from = 4 + m + p0;
      if (p0 < 0 || p1 < 0 || from + p1 > size || p1 % 8 != 0) {
        throw CorruptedException("A block is damaged: ${f.path} at $off");
      }
      return Uint8List.fromList(
        Uint8List.sublistView(b, from, from + p1),
      ).buffer.asUint64List();
    }

    final int n = h["n"];
    return Block._(
      f,
      off + 4 + m,
      off + size,
      h,
      n,
      h.containsKey("seq") ? seqs(h["seq"]) : SeqRange(h["first"] ?? 0, n),
      h.containsKey("del") ? seqs(h["del"]) : const [],
    );
  }

  Uint8List _part(dynamic p) {
    final int p0 = p[0] as int, p1 = p[1] as int;
    if (p0 < 0 || p1 < 0 || base + p0 + p1 > end) {
      throw CorruptedException("A block is damaged: ${f.path} at $base");
    }
    return f.read(base + p0, p1);
  }

  /// [seq] の行。無ければ -1
  int find(int seq) {
    final q = seqs;
    if (q is SeqRange) {
      final int i = seq - q.first;
      return i >= 0 && i < q.length ? i : -1;
    }
    final int i = lowerBound(q, seq);
    return i < q.length && q[i] == seq ? i : -1;
  }

  bool isDeleted(int seq) {
    final int i = lowerBound(deleted, seq);
    return i < deleted.length && deleted[i] == seq;
  }

  /// 全行の辞書。[fields]（一番外側の項目名）を指定すると、その項目だけを読む。
  /// [exact] が false なら、無い項目を null として入れてよい（条件判定、ソート、集計は両者を区別しない）。
  List<Map<String, dynamic>> dicts([Set<String>? fields, bool exact = false]) {
    if (h.containsKey("rows")) return decodeItems(_part(h["rows"][0]));
    final Map<String, dynamic> cols = h["cols"];
    final List<dynamic> shapes = h["shapes"];
    final Map<String, List<dynamic>> data = {
      for (final k in cols.keys)
        if (fields == null || fields.contains(k))
          k: decodeValues(_part(cols[k][0])),
    };
    if (shapes.length > 1 && (exact || fields == null)) {
      final List<List<MapEntry<String, List<dynamic>>>> use = [
        for (final s in shapes)
          [
            for (final k in s)
              if (data[k] != null) MapEntry(k as String, data[k]!),
          ],
      ];
      final ids = _part(h["shape"]);
      return [
        for (int i = 0; i < n; i++)
          {for (final e in use[ids[i]]) e.key: e.value[i]},
      ];
    }
    // 並び方が1つなら、元の項目の並び順
    final List<String> names = [
      for (final k in shapes.length == 1 ? shapes[0] : data.keys)
        if (data.containsKey(k)) k,
    ];
    final List<List<dynamic>> values = [for (final k in names) data[k]!];
    final int m = names.length;
    return List.generate(n, (i) {
      final Map<String, dynamic> d = {};
      for (int k = 0; k < m; k++) {
        d[names[k]] = values[k][i];
      }
      return d;
    });
  }

  /// 1行だけを、位置の表を使って読む。
  Map<String, dynamic> row(int i, [Set<String>? fields]) {
    Uint8List cell(dynamic p) {
      final int idxOff = p[1][0] as int,
          dataOff = p[0][0] as int,
          dataLen = p[0][1] as int;
      final int pos = base + idxOff + 4 * i;
      if (idxOff < 0 || pos + 8 > end) {
        throw CorruptedException("A block is damaged: ${f.path} at $base");
      }
      final t = f.read(pos, 8);
      if (t.length != 8) {
        throw CorruptedException("A block is damaged: ${f.path} at $base");
      }
      final int a = u32(t, 0), b = u32(t, 4);
      if (b <= a ||
          dataOff < 0 ||
          b - 1 > dataLen ||
          base + dataOff + b - 1 > end) {
        throw CorruptedException("A block is damaged: ${f.path} at $base");
      }
      return f.read(base + dataOff + a, b - a - 1);
    }

    if (h.containsKey("rows")) return decodeItem(cell(h["rows"]));
    final int shape = h.containsKey("shape")
        ? f.read(base + (h["shape"][0] as int) + i, 1)[0]
        : 0;
    final w = JsonWriter()..byte(0x7B);
    bool first = true;
    for (final String k in h["shapes"][shape]) {
      if (fields != null && !fields.contains(k)) continue;
      if (!first) w.byte(0x2C);
      first = false;
      w
        ..string(k)
        ..byte(0x3A)
        ..bytes(cell(h["cols"][k]));
    }
    w.byte(0x7D);
    return decodeItem(w.take());
  }
}

// ---------------------------------------------------------------- 索引
/// 索引に入れない値（リスト、マップ、NaN）。
const Object noKey = Object();

/// どの文字列よりも後ろのキー。範囲の終わりに使う。
const Object maxKey = Object();

/// 索引での並び順は、null、数値、文字列。キーは null、num、String のどれかで表す。
/// 同じ大きさの数値は同じ形（64ビットに収まる整数なら int）に揃える。
Object? indexKey(Object? v) {
  if (v == null || v is String || v is int) return v;
  if (v is bool) return v ? 1 : 0;
  if (v is double) return v.isNaN ? noKey : _numKey(v);
  return noKey;
}

num _numKey(double v) =>
    v >= -9223372036854775808.0 &&
        v < 9223372036854775808.0 &&
        v == v.truncateToDouble()
    ? v.toInt()
    : v;

int _rank(Object? k) => switch (k) {
  null => 0,
  num() => 1,
  String() => 2,
  _ => 3,
};

/// キーの順番。Python 版と同じく、文字列はコードポイント順、数値は丸めずに比べる。
int compareKeys(Object? a, Object? b) {
  if (a is String && b is String) return compareCodePoints(a, b);
  if (a is num && b is num) {
    if (a is int && b is int) return a.compareTo(b);
    if (a is double && b is double) return a < b ? -1 : (a > b ? 1 : 0);
    final int c = a is int
        ? _compareIntDouble(a, b as double)
        : -_compareIntDouble(b as int, a as double);
    return c;
  }
  return _rank(a) - _rank(b);
}

/// [b] は [_numKey] の後の値なので、小数部があるか、64ビットの範囲の外。
int _compareIntDouble(int a, double b) {
  if (b >= 9223372036854775808.0) return -1;
  if (b < -9223372036854775808.0) return 1;
  final int t = b.floor(); // 小数部があるので、b より小さい
  return a <= t ? -1 : 1;
}

/// UTF-16 の順番との違いは、サロゲートが U+E000 から U+FFFF より後になることだけ。
int compareCodePoints(String a, String b) {
  final int n = a.length < b.length ? a.length : b.length;
  for (int i = 0; i < n; i++) {
    int x = a.codeUnitAt(i), y = b.codeUnitAt(i);
    if (x == y) continue;
    if (x >= 0xD800 && y >= 0xD800) {
      if (x < 0xE000) x += 0x10000;
      if (y < 0xE000) y += 0x10000;
    }
    return x < y ? -1 : 1;
  }
  return a.length.compareTo(b.length);
}

int _codePoints(String s) {
  int n = s.length;
  for (int i = 0; i < s.length; i++) {
    if (s.codeUnitAt(i) & 0xFC00 == 0xDC00) n--;
  }
  return n;
}

class IndexEntry {
  final Object? key;
  final int seq;

  IndexEntry(this.key, this.seq);

  static int compare(IndexEntry a, IndexEntry b) {
    final int c = compareKeys(a.key, b.key);
    return c != 0 ? c : a.seq.compareTo(b.seq);
  }
}

Uint8List encodeIndexBlock(List<IndexEntry> entries) => encodeJson([
  [for (final e in entries) e.key],
  [for (final e in entries) e.seq],
]);

/// 塊の最初のキーを、MANIFEST に持つ形（文字列は先頭だけ）にする。
Object? indexHead(Object? key) {
  if (key is String && key.length > keyPrefix) {
    return String.fromCharCodes(key.runes.take(keyPrefix));
  }
  if (key is double && !key.isFinite) return {r"$float": "$key"};
  return key;
}

/// 並べ替え済みの索引1本。古い項目が残っていてもよい（候補は必ず条件で再判定される）。
class IndexRun {
  final Map<int, ReadFile> files;
  final Map<String, dynamic> ref;
  final List<Object?> heads;

  IndexRun(this.files, this.ref)
    : heads = [for (final h in ref["heads"]) indexKey(UtilNonFinite.decode(h))];

  int get n => ref["n"];
  List<dynamic> get blocks => ref["blocks"];

  (List<Object?>, List<int>) load(int i) {
    final ref = blocks[i];
    final ReadFile f = files[ref[0]]!;
    final b = f.read(ref[1], ref[2]);
    if (b.length != ref[2] || crc32(b) != ref[3]) {
      throw CorruptedException("An index is damaged: ${f.path} at ${ref[1]}");
    }
    final v = decodeValues(b);
    return ([for (final k in v[0]) indexKey(k)], (v[1] as List).cast<int>());
  }

  Iterable<IndexEntry> entries() sync* {
    for (int i = 0; i < heads.length; i++) {
      final (keys, seqs) = load(i);
      for (int k = 0; k < keys.length; k++) {
        yield IndexEntry(keys[k], seqs[k]);
      }
    }
  }

  /// [low] 以上の項目が現れうる最初の塊。
  int firstBlock(Object? low) {
    int i = lowerKey(heads, low) - 1;
    // 見出しが low の先頭部分と同じだけの場合、本当の先頭は low より後ろかもしれない。
    while (i > 0 && low is String) {
      final Object? h = heads[i];
      if (h is! String || _codePoints(h) < keyPrefix || !low.startsWith(h)) {
        break;
      }
      i--;
    }
    return i < 0 ? 0 : i;
  }
}

/// [key] より小さくない、最初の位置。
int lowerKey(List<Object?> keys, Object? key) => _bound(keys, key, 0);

/// [key] より大きい、最初の位置。
int upperKey(List<Object?> keys, Object? key) => _bound(keys, key, 1);

int _bound(List<Object?> keys, Object? key, int least) {
  int lo = 0, hi = keys.length;
  while (lo < hi) {
    final int mid = (lo + hi) >> 1;
    if (compareKeys(keys[mid], key) < least) {
      lo = mid + 1;
    } else {
      hi = mid;
    }
  }
  return lo;
}
