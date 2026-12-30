/// 塊ごとの、文字の組の印。ゆるい検索で、言葉があり得ない塊を読まずに飛ばすためのもの。
///
/// データファイルの横に、同じ名前で拡張子が .dtt の控えを置く。中身は塊から作り直せるので、
/// 無くても、壊れていても、検索が遅くなるだけで結果は変わらない。利用者の文章は入れない。
library;

import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'coded.dart';
import 'crc32.dart';
import 'errors.dart';
import 'files.dart';
import 'format.dart';

final Uint8List _magic = ascii.encode("DTDBTXT2");
const int _head = 16; // 塊の位置, 大きさ, CRC
const int _maxMark = 1 << 15; // 1つの印の大きさの上限（signBits ~/ 8）
const int _limit = 256 << 20; // メモリに持つ印の大きさの上限。超えたら、それ以上は作らない

Uint8List _record(int off, Uint8List mark) {
  final b = Uint8List(12);
  ByteData.sublistView(b)
    ..setUint64(0, off, Endian.little)
    ..setUint32(8, mark.length, Endian.little);
  return concat([
    b,
    u32Bytes([crc32(mark, crc32(b))]), // 塊の位置と大きさも含めた CRC
    mark,
  ]);
}

String signName(String dataName) =>
    "${dataName.substring(0, dataName.length - 4)}.dtt";

class Signs {
  final Io io;
  final Map<String, Map<int, Uint8List>> _files = {}; // データファイルのパス -> {塊の位置: 印}
  final Map<String, List<int>> _new = {};
  final Map<String, int> _ends = {};
  int size = 0;

  Signs([this.io = const Io()]);

  Map<int, Uint8List> _load(String path) => _files[path] ??= () {
    final Map<int, Uint8List> d = {};
    Uint8List b;
    try {
      b = io.read(signName(path));
    } on FileSystemException {
      b = Uint8List(0);
    } on DiskDatabaseException {
      b = Uint8List(0);
    }
    int pos = b.length >= 8 && indexOf(b, _magic) == 0 ? 8 : 0;
    while (pos > 0 && pos + _head <= b.length) {
      final int off = u64(b, pos), n = u32(b, pos + 8);
      if (n == 0 ||
          n > _maxMark ||
          n & (n - 1) != 0 ||
          pos + _head + n > b.length) {
        break;
      }
      final mark = Uint8List.sublistView(b, pos + _head, pos + _head + n);
      final int crc = crc32(
        mark,
        crc32(Uint8List.sublistView(b, pos, pos + 12)),
      );
      if (crc != u32(b, pos + 12)) break;
      final prev = d[off];
      if (prev != null) size -= prev.length;
      d[off] = mark;
      size += n;
      pos += _head + n;
    }
    if (io is CodedIo && pos < b.length) {
      // 途中からは書き足せないので、作り直す
      for (final m in d.values) {
        size -= m.length;
      }
      d.clear();
      pos = 0;
    }
    _ends[path] = pos;
    return d;
  }();

  Uint8List? get(String path, int off) => _load(path)[off];

  void put(String path, int off, Uint8List mark) {
    final d = _load(path);
    if (d.containsKey(off)) return;
    d[off] = mark;
    size += mark.length;
    (_new[path] ??= []).add(off);
  }

  bool get full => size >= _limit;

  /// 新しく作った印を、控えのファイルに加える。書けなくても、検索には影響しない。
  void save() {
    _new.forEach((path, offs) {
      if (!exists(path)) return;
      final int end = _ends[path]!;
      final data = concat([
        if (end == 0) _magic,
        for (final off in offs..sort()) _record(off, _files[path]![off]!),
      ]);
      try {
        final f = io.openLog(signName(path));
        try {
          f
            ..truncate(end)
            ..write(data, end);
        } finally {
          f.close();
        }
        _ends[path] = end + data.length;
      } on FileSystemException {
        // 次に開いたときに、また作る
      } on DiskDatabaseException {
        // 次に開いたときに、また作る
      }
    });
    _new.clear();
  }

  void forget(String path) {
    for (final m in _files.remove(path)?.values ?? const <Uint8List>[]) {
      size -= m.length;
    }
    _ends.remove(path);
    _new.remove(path);
  }
}
