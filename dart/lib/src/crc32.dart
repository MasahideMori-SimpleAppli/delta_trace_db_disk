import 'dart:typed_data';

/// 8バイトずつ計算するための表（slicing-by-8）。
final List<Uint32List> _t = _tables();

List<Uint32List> _tables() {
  final t = [for (int i = 0; i < 8; i++) Uint32List(256)];
  for (int i = 0; i < 256; i++) {
    int c = i;
    for (int k = 0; k < 8; k++) {
      c = c & 1 != 0 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1;
    }
    t[0][i] = c;
  }
  for (int i = 0; i < 256; i++) {
    for (int k = 1; k < 8; k++) {
      final int p = t[k - 1][i];
      t[k][i] = t[0][p & 0xFF] ^ (p >>> 8);
    }
  }
  return t;
}

/// CRC-32（zlib、gzip と同じもの）。[crc] を渡すと、前の続きから計算する。
int crc32(Uint8List b, [int crc = 0]) {
  final t0 = _t[0], t1 = _t[1], t2 = _t[2], t3 = _t[3];
  final t4 = _t[4], t5 = _t[5], t6 = _t[6], t7 = _t[7];
  final ByteData d = ByteData.sublistView(b);
  int c = crc ^ 0xFFFFFFFF;
  int i = 0;
  for (final int end = b.length - 7; i < end; i += 8) {
    final int x = d.getUint32(i, Endian.little) ^ c;
    final int y = d.getUint32(i + 4, Endian.little);
    c =
        t7[x & 0xFF] ^
        t6[(x >>> 8) & 0xFF] ^
        t5[(x >>> 16) & 0xFF] ^
        t4[x >>> 24] ^
        t3[y & 0xFF] ^
        t2[(y >>> 8) & 0xFF] ^
        t1[(y >>> 16) & 0xFF] ^
        t0[y >>> 24];
  }
  for (; i < b.length; i++) {
    c = t0[(c ^ b[i]) & 0xFF] ^ (c >>> 8);
  }
  return c ^ 0xFFFFFFFF;
}
