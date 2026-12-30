/// ログの目次。どの確定が、どの要素を、どこに書いたかの表。
///
/// 履歴の検索と取り消しで、ログを始めから読まずに済ませるためのもの。中身はログから作り直せるので、
/// 無くても、壊れていても、結果は変わらない。利用者の値は入れない（コレクションの名前と、要素の番号だけ）。
library;

import 'dart:convert';
import 'dart:io' show ZLibCodec, FileSystemException;
import 'dart:math' as math;
import 'dart:typed_data';

import 'coded.dart';
import 'crc32.dart';
import 'errors.dart';
import 'files.dart';
import 'format.dart';
import 'sizes.dart';

final Uint8List _magic = ascii.encode("DTDBIDX2");
final ZLibCodec _zlib = ZLibCodec(level: 1);

const int kPut = 0, kDel = 1, kEdit = 2;
const Map<String, int> _kinds = {
  "put": kPut,
  "back": kPut,
  "del": kDel,
  "edit": kEdit,
};

final RegExp _logName = RegExp(r"^log-[0-9]{8}\.dtl$");

/// ログのファイル名なら、その番号を返す。
int? logNumber(String name) =>
    _logName.hasMatch(name) ? int.parse(name.substring(4, 12)) : null;

String logName(int n) => "log-${n.toString().padLeft(8, "0")}.dtl";
String indexName(int n) => "log-${n.toString().padLeft(8, "0")}.dtx";

/// 見出しの長さも含めた CRC
int _crc(int n, Uint8List body) => crc32(body, crc32(u32Bytes([n])));

class _BoundedSink implements Sink<List<int>> {
  final int limit;
  final BytesBuilder _out = BytesBuilder(copy: false);

  _BoundedSink(this.limit);

  @override
  void add(List<int> data) {
    if (_out.length + data.length > limit) {
      throw const FormatException("Index chunk is too large.");
    }
    _out.add(data);
  }

  @override
  void close() {}

  Uint8List takeBytes() => _out.takeBytes();
}

Uint8List _decompress(Uint8List b, int limit) {
  final sink = _BoundedSink(limit);
  final conv = _zlib.decoder.startChunkedConversion(sink);
  conv.add(b);
  conv.close();
  return sink.takeBytes();
}

void makeIndex(String path, int n, LogIndex index, int logSize, Io io) {
  final String p = join(path, indexName(n));
  io.write("$p.tmp", index.encode(logSize));
  point("log_indexed");
  rename("$p.tmp", p);
}

/// 操作が変えるコレクションの名前。
String? opName(List<dynamic> op) => switch (op[0]) {
  "q" || "format" => null,
  "new" || "copy" => op[2],
  _ => op[1],
};

/// 操作が書く、または消す要素の番号。
List<int> opSeqs(List<dynamic> op) => op[2] is int
    ? SeqRange(op[2], (op[3] as List).length)
    : (op[2] as List).cast<int>();

/// 1つの要素への変更。
class Touch {
  final int seq;
  final int op; // 操作の番号
  final int kind;
  final int off;
  final int size;

  Touch(this.seq, this.op, this.kind, this.off, this.size);
}

/// 1つのコレクションの要素への変更。[sort] の後は（番号、操作の順）に並ぶ。
class Touches {
  List<int> seq, op, off, size, kind;

  /// [操作の番号, 種類, 最小の番号, 最大の番号, フレームの位置, フレームの中の何番目の操作か]
  List<List<dynamic>> many;

  /// [操作の番号, 操作]  要素ごとではない変更
  List<List<dynamic>> special;
  bool _sorted;

  Touches()
    : seq = [],
      op = [],
      off = [],
      size = [],
      kind = [],
      many = [],
      special = [],
      _sorted = true;

  Touches._(
    this.seq,
    this.op,
    this.off,
    this.size,
    this.kind,
    this.many,
    this.special,
  ) : _sorted = true;

  void _add(int s, int o, int k, int at, int n) {
    if (_sorted && seq.isNotEmpty && s < seq.last) _sorted = false;
    seq.add(s);
    op.add(o);
    off.add(at);
    size.add(n);
    kind.add(k);
  }

  void sort() {
    if (_sorted) return;
    final order = List<int>.generate(seq.length, (i) => i)
      ..sort((a, b) {
        final int c = seq[a].compareTo(seq[b]);
        return c != 0 ? c : a.compareTo(b); // 操作の順は、もう揃っている
      });
    List<int> pick(List<int> a) => [for (final i in order) a[i]];
    seq = pick(seq);
    op = pick(op);
    off = pick(off);
    size = pick(size);
    kind = pick(kind);
    _sorted = true;
  }
}

/// 1本のログの目次。
/// 操作には、ログの先頭からの通し番号を付ける。確定の番号は、それぞれの最初の操作の番号から分かる。
class LogIndex {
  int pos = logHeader.length; // ここまで調べた
  int first; // 最初の確定の番号
  List<int> frames = []; // 確定ごとの、最初のフレームの位置
  List<int> starts = []; // 確定ごとの、最初の操作の番号
  int ops = 0;
  List<List<dynamic>> undos = []; // [確定, 取り消した確定, 一部だけか]
  final Map<String, Touches> _names = {};
  final Map<String, Touches Function()> _packed = {};
  int _parts = 0;
  (int, int)? _frameKey;
  Map<int, (int, int)> _frame = const {};

  LogIndex([this.first = -1]);

  // ------------------------------------------------------------ 作る
  /// フレームを1つ加える。
  void add(Frame fr, int pos) {
    final Map<String, dynamic> meta = fr.meta;
    if (first < 0) first = meta["id"];
    if (_parts == 0) {
      frames.add(pos);
      starts.add(ops);
    }
    _parts++;
    int at = fr.at;
    int i = 0;
    for (final List<dynamic> op in fr.ops) {
      final String? name = opName(op);
      if (name != null) {
        final int? k = _kinds[op[0]];
        final Touches x = _names.putIfAbsent(name, Touches.new);
        if (k == null) {
          x.special.add([ops, op]);
        } else {
          final List<int> seqs = opSeqs(op);
          final int n = seqs.length;
          final List<int>? sizes = k == kDel ? null : (op[3] as List).cast();
          if (n > manyTouches) {
            final bool run = seqs is SeqRange;
            x.many.add([
              ops,
              k,
              run ? seqs[0] : seqs.reduce(math.min),
              run ? seqs[n - 1] : seqs.reduce(math.max),
              pos,
              i,
            ]);
            if (sizes != null) at += sum(sizes);
          } else {
            for (int j = 0; j < n; j++) {
              final int size = sizes?[j] ?? 0;
              x._add(seqs[j], ops, k, sizes == null ? 0 : at, size);
              at += size;
            }
          }
        }
      }
      ops++;
      i++;
    }
    if (fr.isCommit) {
      if (meta["kind"] == "undo") {
        undos.add([meta["id"], meta["undo"], meta["partial"] == true]);
      }
      _parts = 0;
      this.pos = fr.next;
    }
  }

  /// ログの、まだ調べていない所を加える。
  void extend(ReadFile f, int size) {
    if (pos >= size) return;
    final r = LogReader(f, size)..pos = pos;
    while (r.pos < size) {
      final int at = r.pos;
      final Frame? fr = r.next();
      if (fr == null) {
        throw CorruptedException("${f.path} is damaged at $at.");
      }
      add(fr, at);
    }
  }

  // ------------------------------------------------------------ 保存と読み込み
  Uint8List encode(int logSize) {
    final List<Uint8List> parts = [];
    int pos = 0;
    List<int> put(Uint8List b) {
      final z = _zlib.encode(b);
      parts.add(z is Uint8List ? z : Uint8List.fromList(z));
      pos += z.length;
      return [pos - z.length, z.length];
    }

    final Map<String, dynamic> h = {
      "first": first,
      "size": logSize,
      "ops": ops,
      "undos": undos,
      "frames": put(u64Bytes(frames)),
      "starts": put(u32Bytes(starts)),
      "names": <String, dynamic>{
        for (final MapEntry(key: name, value: x) in _names.entries)
          name: [
            put(
              concat([
                u64Bytes((x..sort()).seq),
                u32Bytes(x.op),
                u64Bytes(x.off),
                u32Bytes(x.size),
                Uint8List.fromList(x.kind),
              ]),
            ),
            x.seq.length,
            put(encodeJson([x.many, x.special])),
          ],
      },
    };
    final Uint8List head = encodeJson(h);
    final Uint8List body = concat([head, ...parts]);
    return concat([
      _magic,
      u32Bytes([_crc(head.length, body), head.length]),
      body,
    ]);
  }

  /// 無い、壊れている、別のログのもの、のどれかなら null
  static LogIndex? load(String path, int logSize, Io io) {
    final Uint8List b;
    try {
      b = io.read(path);
    } on FileSystemException {
      return null;
    } on DiskDatabaseException {
      return null;
    }
    if (b.length < 16 || indexOf(b, _magic) != 0) return null;
    final int n = u32(b, 12);
    final body = Uint8List.sublistView(b, 16);
    if (n > body.length || _crc(n, body) != u32(b, 8)) return null;
    try {
      final dynamic raw = decodeJson(Uint8List.sublistView(body, 0, n));
      if (raw is! Map<String, dynamic> ||
          raw["size"] != logSize ||
          raw["first"] is! int ||
          raw["ops"] is! int ||
          raw["undos"] is! List ||
          raw["names"] is! Map<String, dynamic>) {
        return null;
      }
      final Map<String, dynamic> h = raw;
      final int limit = math.max(logSize * 20, 4 << 20);
      Uint8List cut(dynamic p) {
        if (p is! List || p.length != 2 || p[0] is! int || p[1] is! int) {
          throw const FormatException("Index range is invalid.");
        }
        final int off = p[0] as int, len = p[1] as int;
        final int from = n + off;
        if (off < 0 || len < 0 || from + len > body.length) {
          throw const FormatException("Index range is out of bounds.");
        }
        return _decompress(
          Uint8List.sublistView(body, from, from + len),
          limit,
        );
      }

      final Uint8List fb = cut(h["frames"]), sb = cut(h["starts"]);
      if (fb.isEmpty ||
          fb.length % 8 != 0 ||
          sb.length % 4 != 0 ||
          fb.length ~/ 8 != sb.length ~/ 4) {
        return null;
      }
      final x = LogIndex(h["first"]);
      x.pos = logSize;
      x.ops = h["ops"];
      x.undos = (h["undos"] as List).cast();
      x.frames = fb.buffer.asUint64List();
      x.starts = sb.buffer.asUint32List();
      (h["names"] as Map<String, dynamic>).forEach((name, v) {
        x._packed[name] = () {
          try {
            if (v is! List ||
                v.length != 3 ||
                v[1] is! int ||
                (v[1] as int) < 0) {
              throw const FormatException("Index entry is invalid.");
            }
            final Uint8List c = cut(v[0]);
            final int m = v[1] as int;
            if (c.length != m * 25) {
              throw const FormatException("Index touch length is invalid.");
            }
            int at = 0;
            Uint8List next(int size) => Uint8List.fromList(
              Uint8List.sublistView(c, at, at += size * m),
            );
            final List<dynamic> rest = decodeJson(cut(v[2]));
            return Touches._(
              next(8).buffer.asUint64List(),
              next(4).buffer.asUint32List(),
              next(8).buffer.asUint64List(),
              next(4).buffer.asUint32List(),
              next(1),
              (rest[0] as List).cast(),
              (rest[1] as List).cast(),
            );
          } catch (e) {
            throw CorruptedException("Log index is damaged: $e");
          }
        };
      });
      return x;
    } catch (_) {
      return null;
    }
  }

  // ------------------------------------------------------------ 使う
  int get last => first + frames.length - 1;

  /// （番号、操作の順）に並んだ変更。
  Touches? touches(String name) {
    final make = _packed[name];
    if (make != null) {
      _names[name] = make(); // 壊れていれば、次に呼ばれたときも例外にする
      _packed.remove(name);
    }
    return _names[name]?..sort();
  }

  int commitOf(int op) => first + lowerBound(starts, op + 1) - 1;

  /// 確定の操作の番号の範囲。
  (int, int) opsOf(int commit) {
    final int i = commit - first;
    return (starts[i], i + 1 < starts.length ? starts[i + 1] : ops);
  }

  /// [seqs] の要素への変更。番号ごとに操作の順。
  Iterable<Touch> events(ReadFile f, String name, Iterable<int> seqs) sync* {
    final Touches? x = touches(name);
    if (x == null) return;
    for (final s in seqs) {
      final List<Touch> out = [];
      for (
        int i = lowerBound(x.seq, s);
        i < x.seq.length && x.seq[i] == s;
        i++
      ) {
        out.add(Touch(s, x.op[i], x.kind[i], x.off[i], x.size[i]));
      }
      final int few = out.length;
      for (final m in x.many) {
        if ((m[2] as int) <= s && s <= (m[3] as int)) {
          final r = _row(f, m[4], m[5], s);
          if (r != null) out.add(Touch(s, m[0], m[1], r.$1, r.$2));
        }
      }
      if (out.length > few) out.sort((a, b) => a.op.compareTo(b.op));
      yield* out;
    }
  }

  /// 多くの要素を書いた操作の中の、要素の (位置, 大きさ)。
  (int, int)? _row(ReadFile f, int pos, int i, int seq) {
    if (_frameKey != (pos, i)) {
      final Frame? fr = LogReader(f, 1 << 62).frameAt(pos);
      if (fr == null) {
        throw CorruptedException("${f.path} is damaged at $pos.");
      }
      int at = fr.at;
      for (final op in fr.ops.take(i)) {
        if (rowOps.contains(op[0])) at += sum(op[3]);
      }
      final List<dynamic> op = fr.ops[i];
      final bool gone = op[0] == "del";
      final Map<int, (int, int)> where = {};
      int k = 0;
      for (final s in opSeqs(op)) {
        final int n = gone ? 0 : op[3][k++];
        where[s] = (at, n);
        at += n;
      }
      _frame = where;
      _frameKey = (pos, i);
    }
    return _frame[seq];
  }
}
