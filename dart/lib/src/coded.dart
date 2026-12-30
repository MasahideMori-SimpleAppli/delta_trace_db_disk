/// ファイルの読み書き。利用者の関数（encode、decode）で変換する場合と、しない場合を、同じ形で扱う。
///
/// 変換するファイルは、目印の後に「区切り」を並べたもの。区切りは、見出しと、元の chunkBytes バイト以下を
/// 変換したもの。上の層が使う位置と大きさは、全て変換する前のもの。形式は docs/FORMAT.md の10章にある。
library;

import 'dart:convert';
import 'dart:io';
import 'dart:math' as math;
import 'dart:typed_data';

import 'crc32.dart';
import 'errors.dart';
import 'files.dart';
import 'format.dart';
import 'sizes.dart';
import 'state.dart' show Cache;

/// (en) Converts bytes, for example to encrypt or decrypt them.
///
/// (ja) バイト列を変換する関数です。暗号化や復号などに使います。
typedef BytesConverter = Uint8List Function(Uint8List bytes);

final Uint8List codedMagic = ascii.encode("DTDBENC1");
const int _mark = 0x43525444; // DTRC
const int _head = 28; // 目印, 元の位置, 元の大きさ, 変換後の大きさ, 変換後の CRC, ここまでの CRC
const int _cached = 64; // 1つのファイルについて、元に戻したものを持つ区切りの数

/// テストで、関数を指定せずに開いたデータベースも変換するためのもの。
Io testIo = const Io();

Io ioOf(BytesConverter? encode, BytesConverter? decode) {
  if ((encode == null) != (decode == null)) {
    throw ArgumentError("Specify both encode and decode, or neither.");
  }
  return encode == null ? testIo : CodedIo(encode, decode!);
}

/// 変換しない。他の isolate に送れる。
class Io {
  const Io();

  /// MANIFEST が、この読み方で読めるものかを確かめる。
  void check(String path) {
    if (_startsWith(path, codedMagic)) {
      throw DecodeException(
        "This database was made with encode and decode. "
        "Pass them when you open it.",
      );
    }
  }

  /// 読むために開く。書いている途中のログでは、書き終えた大きさを [limit] に渡す。
  ReadFile open(String path, [int? limit]) => ReadFile(path);

  LogFile openLog(String path) => LogFile(path);

  Uint8List read(String path) => readFile(path);

  void write(String path, Uint8List data) => writeFile(path, data);

  /// ファイルの大きさ。変換したファイルでは、末尾の読めない部分を除く。
  int used(String path) => sizeOf(path);

  /// 続けて書くデータを変換するもの。変換しないなら null
  Packer? packer() => null;
}

bool _startsWith(String path, Uint8List magic) {
  final f = ReadFile(path);
  try {
    return _same(f.read(0, magic.length), magic);
  } finally {
    f.close();
  }
}

bool _same(Uint8List a, Uint8List b) =>
    a.length == b.length && indexOf(a, b) == 0;

/// 利用者の関数で変換する。
class CodedIo extends Io {
  final BytesConverter _encode, _decode;

  CodedIo(this._encode, this._decode) {
    final sample = Uint8List.fromList([
      ...codedMagic,
      for (int i = 0; i < 256; i++) i,
    ]);
    if (!_same(_decode(_encode(sample.sublist(0))), sample)) {
      throw ArgumentError(
        "decode must return the bytes that were passed to encode.",
      );
    }
  }

  @override
  void check(String path) {
    if (_startsWith(path, ascii.encode("DTDBMAN"))) {
      throw DecodeException(
        "This database was made without encode and decode. Open it without "
        "them, and use importDict to move the contents to a new database.",
      );
    }
    final f = CodedFile(path, this);
    try {
      if (f.used == 0 || f.length != f.used) {
        throw CorruptedException("MANIFEST is damaged.");
      }
      if (!_same(f.read(0, 7), ascii.encode("DTDBMAN"))) {
        throw f.intact(0)
            ? DecodeException(
                "decode returned wrong data for MANIFEST. The key may be wrong.",
              )
            : CorruptedException("MANIFEST is damaged.");
      }
    } finally {
      f.close();
    }
  }

  @override
  ReadFile open(String path, [int? limit]) =>
      CodedFile(path, this, limit: limit);

  @override
  LogFile openLog(String path) => CodedFile(path, this, mode: FileMode.append);

  @override
  Uint8List read(String path) {
    final f = CodedFile(path, this);
    try {
      final b = f.read(0, f.length);
      if (b.length != f.length) {
        throw CorruptedException("$path is damaged at ${b.length}.");
      }
      return b;
    } finally {
      f.close();
    }
  }

  @override
  void write(String path, Uint8List data) =>
      writeFile(path, concat([codedMagic, encode(data, 0).$1]));

  @override
  int used(String path) {
    final f = CodedFile(path, this);
    try {
      return f.used;
    } finally {
      f.close();
    }
  }

  @override
  Packer packer() => Packer._(this);

  /// (書くデータ, 区切りごとの (元の大きさ, 変換後の大きさ))
  (Uint8List, List<(int, int)>) encode(Uint8List data, int pos) {
    final out = BytesBuilder(copy: false);
    final List<(int, int)> sizes = [];
    for (int i = 0; i < data.length; i += chunkBytes) {
      final part = data.sublist(i, math.min(i + chunkBytes, data.length));
      final int n = part.length;
      final Uint8List b;
      try {
        b = _encode(part);
      } catch (e) {
        throw WriteFailedException(
          "The change was not saved, because encode failed: $e",
        );
      }
      final h = Uint8List(_head);
      final d = ByteData.sublistView(h)
        ..setUint32(0, _mark, Endian.little)
        ..setUint64(4, pos + i, Endian.little)
        ..setUint32(12, n, Endian.little)
        ..setUint32(16, b.length, Endian.little)
        ..setUint32(20, crc32(b), Endian.little);
      d.setUint32(24, crc32(Uint8List.sublistView(h, 0, 24)), Endian.little);
      out
        ..add(h)
        ..add(b);
      sizes.add((n, b.length));
    }
    return (out.takeBytes(), sizes);
  }

  Uint8List decode(Uint8List b) => _decode(b);
}

/// 続けて書くデータを、区切りの大きさにまとめて変換する。
class Packer {
  final CodedIo _io;
  final BytesBuilder _rest = BytesBuilder(copy: false);
  int _pos = 0;

  Packer._(this._io);

  /// [b] を加え、書けるようになった分を返す。[last] なら、残りも全て返す。
  Uint8List add(Uint8List b, {bool last = false}) {
    _rest.add(b);
    final int n = last ? _rest.length : _rest.length ~/ chunkBytes * chunkBytes;
    if (n == 0) return Uint8List(0);
    final all = _rest.takeBytes();
    if (n < all.length) _rest.add(all.sublist(n));
    final out = concat([
      if (_pos == 0) codedMagic,
      _io.encode(Uint8List.sublistView(all, 0, n), _pos).$1,
    ]);
    _pos += n;
    return out;
  }
}

/// 変換したファイル。どの位置がどの区切りにあるかを、必要になった所まで調べて覚える。
/// 見出しが壊れている所は、次の正しい見出しまでを「穴」とする。穴は読めない。
class CodedFile extends LogFile {
  final CodedIo _io;
  final int? _limit;
  final List<int> _starts = []; // 区切りごとの、元の位置
  final List<int> _sizes = []; // 元の大きさ
  final List<int> _at = []; // ファイルの中の位置。穴なら 0
  final List<int> _lens = []; // 変換後の大きさ
  final Cache<int, Uint8List> _chunks = Cache(_cached);
  int _size = 0;
  int _rest = 0; // 末尾の、区切りとして読めない部分の大きさ
  bool _done = false;

  CodedFile(String path, this._io, {int? limit, FileMode mode = FileMode.read})
    : _limit = limit,
      super(path, mode);

  // ------------------------------------------------------------ 区切りを調べる
  void _add(int n, int at, int m) {
    _starts.add(_size);
    _sizes.add(n);
    _at.add(at);
    _lens.add(m);
    _size += n;
  }

  /// 調べ終えた所の、ファイルの中の位置。何も無ければ 0
  int get _end => _at.isEmpty ? 0 : _at.last + _lens.last;

  /// 正しい見出しなら (元の位置, 元の大きさ, 変換後の大きさ)
  static (int, int, int)? _headAt(Uint8List b, int i) {
    if (i + _head > b.length || u32(b, i) != _mark) return null;
    final int n = u32(b, i + 12);
    if (n == 0 || n > chunkBytes) return null;
    final int crc = crc32(Uint8List.sublistView(b, i, i + 24));
    return crc == u32(b, i + 24) ? (u64(b, i + 4), n, u32(b, i + 16)) : null;
  }

  /// 元の位置で [until] まで（null なら最後まで）を調べる。
  void _scan([int? until]) {
    if (_done) return;
    final int total = super.length;
    while (!_done && (until == null || _size < until)) {
      int pos = _end;
      if (pos == 0) {
        if (!_same(super.read(0, codedMagic.length), codedMagic)) {
          _skip(0, total);
          continue;
        }
        pos = codedMagic.length;
      }
      final b = super.read(pos, 1 << 16);
      if (b.isEmpty) _done = true;
      for (int i = 0; i < b.length && !_done;) {
        if (i > 0 && i + _head > b.length) break; // 続きを読む
        final h = _headAt(b, i);
        final int at = pos + i + _head;
        if (h == null ||
            h.$1 != _size ||
            _size > (1 << 62) - h.$2 ||
            at + h.$3 > total) {
          _skip(pos + i, total);
          break;
        }
        _add(h.$2, at, h.$3);
        i += _head + h.$3;
        _done = _limit != null && _size >= _limit;
      }
    }
  }

  /// [pos] から後の、次の正しい見出しを探す。
  void _skip(int pos, int total) {
    const int step = 1 << 20;
    for (int start = pos; start < total; start += step) {
      final b = super.read(start, step + _head - 1);
      for (int i = 0; i + _head <= b.length; i++) {
        if (b[i] != 0x44) continue;
        final h = _headAt(b, i);
        final int at = start + i + _head;
        if (h == null ||
            h.$1 <= _size ||
            h.$1 > (1 << 62) - h.$2 ||
            at + h.$3 > total) {
          continue;
        }
        _add(h.$1 - _size, 0, 0);
        _add(h.$2, at, h.$3);
        return;
      }
    }
    _rest = total - pos;
    _done = true;
  }

  @override
  int get length {
    _scan();
    return _size + _rest;
  }

  @override
  int get used {
    _scan();
    if (_size == 0 && _same(super.read(0, logHeader.length), logHeader)) {
      return _rest; // 変換していないログ。書きかけではない
    }
    return _size;
  }

  @override
  int physical(int size) {
    _scan(size);
    final int i = lowerBound(_starts, size) - 1;
    return _at[i] + _lens[i];
  }

  // ------------------------------------------------------------ 読む
  Uint8List _chunk(int i) {
    if (_at[i] == 0) {
      throw CorruptedException("$path is damaged at ${_starts[i]}.");
    }
    return _chunks.get(i, () {
      Object why;
      try {
        final b = _io.decode(super.read(_at[i], _lens[i]));
        if (b.length == _sizes[i]) return b;
        why = "${b.length} bytes were returned instead of ${_sizes[i]}.";
      } catch (e) {
        why = e;
      }
      final String where = "$path at ${_starts[i]}";
      throw _intact(i)
          ? DecodeException(
              "decode could not read $where, although it is not damaged. "
              "The key may be wrong: $why",
            )
          : CorruptedException("A file is damaged: $where");
    });
  }

  /// 変換後のデータが、書いたときのままか。
  bool _intact(int i) {
    if (_at[i] == 0) return false;
    final b = super.read(_at[i] - 8, _lens[i] + 8);
    return b.length == _lens[i] + 8 &&
        crc32(Uint8List.sublistView(b, 8)) == u32(b, 0);
  }

  @override
  bool intact(int pos) {
    _scan(pos + 1);
    return pos < _size && _intact(lowerBound(_starts, pos + 1) - 1);
  }

  Uint8List _read(int off, int size, bool loose) {
    if (off + size > _size) _scan(off + size);
    final int end = math.min(off + size, _size);
    if (off >= end) return Uint8List(0);
    final out = Uint8List(end - off); // 区切りを持ち続けないよう、いつも写す
    int at = off;
    for (int i = lowerBound(_starts, off + 1) - 1; at < end; i++) {
      final int start = _starts[i];
      final int stop = math.min(start + _sizes[i], end);
      try {
        out.setRange(at - off, stop - off, _chunk(i), at - start);
      } on CorruptedException {
        if (!loose) rethrow;
      }
      at = stop;
    }
    return out;
  }

  @override
  Uint8List read(int off, int size) => _read(off, size, false);

  @override
  Uint8List peek(int off, int size) => _read(off, size, true);

  // ------------------------------------------------------------ 書く
  /// 元の位置で [size] より後を忘れ、ファイルの中の位置を返す。[size] は、区切りの境目であること。
  int _cut(int size) {
    _scan();
    while (_size > size) {
      _chunks.removeWhere((k) => k == _starts.length - 1);
      _size = _starts.removeLast();
      _sizes.removeLast();
      _at.removeLast();
      _lens.removeLast();
    }
    if (_size != size) throw CorruptedException("$path is damaged at $size.");
    _rest = 0;
    return _end;
  }

  @override
  void write(Uint8List data, int pos) {
    final (Uint8List b, List<(int, int)> sizes) = _io.encode(data, pos);
    int at = _cut(pos);
    super.write(at == 0 ? concat([codedMagic, b]) : b, at);
    if (at == 0) at = codedMagic.length;
    for (final (n, m) in sizes) {
      _add(n, at + _head, m);
      at += _head + m;
    }
  }

  @override
  void truncate(int size) => super.truncate(_cut(size));
}
