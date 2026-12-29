// ignore_for_file: avoid_print
import 'dart:io';
import 'dart:math';
import 'dart:typed_data';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:encryption_example/aes_gcm.dart';

Uint8List newKey() {
  final random = Random.secure();
  return Uint8List.fromList([for (int i = 0; i < 32; i++) random.nextInt(256)]);
}

Future<DeltaTraceDiskDatabase> open(String path, Uint8List key) {
  final aes = aesGcm(key);
  return DeltaTraceDiskDatabase.open(
    path,
    encode: aes.encode,
    decode: aes.decode,
  );
}

Future<void> main() async {
  // 鍵を失うと、バックアップも含めて二度と開けない。データベースとは別の、安全な場所に保管すること。
  // Flutter のアプリなら、OS の鍵の保管場所（flutter_secure_storage など）を使う
  final Uint8List key = newKey();
  final folder = Directory.systemTemp.createTempSync("dtdb_encryption_");
  try {
    final String path = "${folder.path}/db";
    var db = await open(path, key);
    await db.executeQuery(
      RawQueryBuilder.add(
        target: "notes",
        rawAddData: [
          {"text": "secret"},
        ],
      ).build(),
    );
    await db.close();
    db = await open(path, key);
    print((await db.collectionToDict("notes"))!["data"]); // [{text: secret}]
    await db.close();
    try {
      await open(path, newKey());
    } on DecodeException catch (e) {
      print(e);
    }
  } finally {
    folder.deleteSync(recursive: true);
  }
}
