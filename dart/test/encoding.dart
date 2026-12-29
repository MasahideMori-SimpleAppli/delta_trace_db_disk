import 'dart:math';
import 'dart:typed_data';

import 'package:delta_trace_db_disk/src/coded.dart';
import 'package:delta_trace_db_disk/src/crc32.dart';

final Random _random = Random();

/// 試験用の encode と decode。暗号に似た変換だが、安全ではないので、実際には使わないこと。
/// python/tests/encoding.py と同じ形。変換するたびに違うバイト列になり、鍵やデータが違うと decode が例外を出す。
(BytesConverter, BytesConverter) functions([String key = "key"]) {
  final k = Uint8List.fromList(key.codeUnits);
  Uint8List mix(Uint8List nonce, Uint8List b) {
    final pad = Uint8List(251);
    for (int i = 0; i < 251; i++) {
      pad[i] = i * i * 7 + k[i % k.length] + nonce[i % 12];
    }
    final out = Uint8List(b.length);
    for (int i = 0, j = 0; i < b.length; i++) {
      out[i] = b[i] ^ pad[j];
      if (++j == 251) j = 0;
    }
    return out;
  }

  int tag(Uint8List b) => crc32(b, crc32(k));
  return (
    (b) {
      final nonce = Uint8List(12);
      for (int i = 0; i < 12; i++) {
        nonce[i] = _random.nextInt(256);
      }
      final out = Uint8List(b.length + 16)
        ..setAll(0, nonce)
        ..setAll(12, mix(nonce, b));
      ByteData.sublistView(out).setUint32(
        b.length + 12,
        tag(Uint8List.sublistView(out, 0, b.length + 12)),
        Endian.little,
      );
      return out;
    },
    (b) {
      final int n = b.length - 4;
      if (tag(Uint8List.sublistView(b, 0, n)) !=
          ByteData.sublistView(b).getUint32(n, Endian.little)) {
        throw const FormatException("wrong key or data");
      }
      return mix(
        Uint8List.sublistView(b, 0, 12),
        Uint8List.sublistView(b, 12, n),
      );
    },
  );
}

/// 引数に encoded があれば、これから開く全てのデータベースを変換する。
void useEncoding(List<String> args) {
  if (!args.contains("encoded")) return;
  final (e, d) = functions();
  testIo = CodedIo(e, d);
}
