/// 速さと、Python 版と同じ検査のための JSON の読み書き。
library;

import 'dart:convert';
import 'dart:typed_data';

import 'package:delta_trace_db/src/db/util_non_finite.dart';

final _decoder = const Utf8Decoder().fuse(const JsonDecoder());

/// NaN と無限大を保存した印。値の中にこれが無ければ、変換しなくてよい。
final Uint8List _mark = ascii.encode(r'"$float"');

/// delta_trace_db の変換は、値の深さを100までに制限する。ログや履歴には、値の外側にも段があるので、その分を足した深さまで許す。
/// 値そのものの深さは、保存する前に確かめている。
const int _startDepth = -900;

/// 値の中の NaN と無限大を、JSON に書ける形にした複製。
dynamic markNonFinite(Object? v) =>
    UtilNonFinite.encode(v, strict: false, depth: _startDepth);

/// [markNonFinite] の逆。
dynamic unmark(Object? v) => UtilNonFinite.decode(v, depth: _startDepth);

/// マップの配列に対する [unmark]。一番外のマップは、必ずマップのまま残す。
List<Map<String, dynamic>> unmarkItems(List<dynamic> v) => [
  for (final d in v) UtilNonFinite.decodeMap(d, depth: _startDepth),
];

bool hasMark(Uint8List b) => indexOf(b, _mark) >= 0;

/// [b] の中で、[part] が最初に現れる位置。無ければ -1
int indexOf(Uint8List b, Uint8List part, [int from = 0]) {
  final int n = part.length, first = part[0], end = b.length - n;
  outer:
  for (int i = from; i <= end; i++) {
    if (b[i] != first) continue;
    for (int k = 1; k < n; k++) {
      if (b[i + k] != part[k]) continue outer;
    }
    return i;
  }
  return -1;
}

dynamic decodeJson(Uint8List b) => _decoder.convert(b);

/// 1つの要素
Map<String, dynamic> decodeItem(Uint8List b) {
  final Map<String, dynamic> v = decodeJson(b);
  return hasMark(b) ? UtilNonFinite.decodeMap(v, depth: _startDepth) : v;
}

/// 要素の配列
List<Map<String, dynamic>> decodeItems(Uint8List b) {
  final List<dynamic> v = decodeJson(b);
  return hasMark(b)
      ? unmarkItems(v)
      : [for (final d in v) d as Map<String, dynamic>];
}

/// 値の配列
List<dynamic> decodeValues(Uint8List b) {
  final List<dynamic> v = decodeJson(b);
  return hasMark(b) ? unmark(v) : v;
}

Uint8List encodeJson(Object? v) => (JsonWriter()..value(v)).take();

/// JSON を UTF-8 で書く。空白は入れない。NaN と無限大は `{"$float":"NaN"}` の形にする。
class JsonWriter {
  Uint8List _b = Uint8List(256);
  int length = 0;

  /// `$float` というキーを書いたか。読むと、書いた値とは別の値になることがある。
  bool marked = false;

  /// NaN か無限大を書いたか。
  bool nonFinite = false;

  Uint8List take() => Uint8List.sublistView(_b, 0, length);

  void _room(int n) {
    if (length + n <= _b.length) return;
    int size = _b.length * 2;
    while (size < length + n) {
      size *= 2;
    }
    _b = Uint8List(size)..setRange(0, length, _b);
  }

  void byte(int c) {
    _room(1);
    _b[length++] = c;
  }

  /// 最後に書いた1バイトを変える。
  void replaceLast(int c) => _b[length - 1] = c;

  void bytes(List<int> data) {
    _room(data.length);
    _b.setRange(length, length + data.length, data);
    length += data.length;
  }

  void _ascii(String s) {
    final int n = s.length;
    _room(n);
    final Uint8List b = _b;
    int at = length;
    for (int i = 0; i < n; i++) {
      b[at++] = s.codeUnitAt(i);
    }
    length = at;
  }

  static const int _maxDepth = 1000;

  void value(Object? v, [int depth = 0]) {
    if (depth > _maxDepth) {
      throw ArgumentError("JSON nesting depth exceeds $_maxDepth.");
    }
    if (v is String) {
      string(v);
    } else if (v is int) {
      _ascii(v.toString());
    } else if (v == null) {
      _ascii("null");
    } else if (v is bool) {
      _ascii(v ? "true" : "false");
    } else if (v is double) {
      if (v.isFinite) {
        _ascii(v.toString());
      } else {
        marked = nonFinite = true;
        _ascii('{"\$float":"$v"}');
      }
    } else if (v is Map<String, dynamic>) {
      byte(0x7B);
      bool first = true;
      v.forEach((k, e) {
        if (!first) byte(0x2C);
        first = false;
        if (k == r'$float') marked = true;
        string(k);
        byte(0x3A);
        value(e, depth + 1);
      });
      byte(0x7D);
    } else if (v is List) {
      byte(0x5B);
      for (int i = 0; i < v.length; i++) {
        if (i > 0) byte(0x2C);
        value(v[i], depth + 1);
      }
      byte(0x5D);
    } else {
      throw ArgumentError("Unsupported type for JSON: ${v.runtimeType}");
    }
  }

  static final Uint8List _hex = ascii.encode("0123456789abcdef");

  void string(String s) {
    final int n = s.length;
    _room(n * 6 + 2); // 1文字は、\u001f の6バイトまで
    final Uint8List b = _b;
    int at = length;
    b[at++] = 0x22;
    for (int i = 0; i < n; i++) {
      final int c = s.codeUnitAt(i);
      if (c < 0x80) {
        if (c >= 0x20 && c != 0x22 && c != 0x5C) {
          b[at++] = c;
          continue;
        }
        b[at++] = 0x5C;
        switch (c) {
          case 0x22:
          case 0x5C:
            b[at++] = c;
          case 0x08:
            b[at++] = 0x62;
          case 0x09:
            b[at++] = 0x74;
          case 0x0A:
            b[at++] = 0x6E;
          case 0x0C:
            b[at++] = 0x66;
          case 0x0D:
            b[at++] = 0x72;
          default:
            b[at++] = 0x75;
            b[at++] = 0x30;
            b[at++] = 0x30;
            b[at++] = _hex[c >> 4];
            b[at++] = _hex[c & 15];
        }
      } else if (c < 0x800) {
        b[at++] = 0xC0 | c >> 6;
        b[at++] = 0x80 | c & 0x3F;
      } else if (c < 0xD800 || c >= 0xE000) {
        b[at++] = 0xE0 | c >> 12;
        b[at++] = 0x80 | c >> 6 & 0x3F;
        b[at++] = 0x80 | c & 0x3F;
      } else {
        final int d = c < 0xDC00 && i + 1 < n ? s.codeUnitAt(i + 1) : 0;
        if (d < 0xDC00 || d >= 0xE000) {
          // UTF-8 で書けないので、他の実装が読めなくなる
          throw ArgumentError("The string has an unpaired surrogate.");
        }
        i++;
        final int p = 0x10000 + ((c & 0x3FF) << 10) + (d & 0x3FF);
        b[at++] = 0xF0 | p >> 18;
        b[at++] = 0x80 | p >> 12 & 0x3F;
        b[at++] = 0x80 | p >> 6 & 0x3F;
        b[at++] = 0x80 | p & 0x3F;
      }
    }
    b[at++] = 0x22;
    length = at;
  }
}
