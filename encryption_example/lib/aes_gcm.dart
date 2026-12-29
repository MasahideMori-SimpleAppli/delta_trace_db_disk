import 'dart:async';
import 'dart:collection';
import 'dart:math';
import 'dart:typed_data';

import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:webcrypto/webcrypto.dart';

final Random _random = Random.secure();

/// encode と decode を作る。結果は、12バイトの nonce、暗号文、16バイトのタグ。
/// python/example/encryption.py と同じ形なので、同じ鍵で互いに開ける。
///
/// nonce は毎回乱数で作る。同じ鍵での暗号化は、約40億回（2の32乗）までにすること。
///
/// * [key] : 16バイトか32バイト。webcrypto は、24バイトの鍵を使えない。
({BytesConverter encode, BytesConverter decode}) aesGcm(Uint8List key) {
  final cipher = _now(() => AesGcmSecretKey.importRawKey(key));
  return (
    encode: (data) {
      final nonce = Uint8List.fromList([
        for (int i = 0; i < 12; i++) _random.nextInt(256),
      ]);
      final b = _now(() => cipher.encryptBytes(data, nonce));
      return Uint8List(12 + b.length)
        ..setAll(0, nonce)
        ..setAll(12, b);
    },
    decode: (data) => _now(
      () => cipher.decryptBytes(
        Uint8List.sublistView(data, 12),
        Uint8List.sublistView(data, 0, 12),
      ),
    ),
  );
}

/// Future を返す [run] を、その場で終わらせて結果を返す。
///
/// データベースは専用の isolate で読み書きするので、encode と decode は同期の関数である必要がある。
/// webcrypto 0.6.4 は、Web 以外では Future を返すだけで、中では待たないので、この方法で呼べる。
/// 本当に待つ処理だった場合は StateError になり、データは変わらない。
T _now<T>(Future<T> Function() run) {
  final tasks = Queue<void Function()>();
  T Function()? result;
  runZoned(
    () => run().then<void>(
      (v) => result = () => v,
      onError: (Object e, StackTrace s) =>
          result = () => Error.throwWithStackTrace(e, s),
    ),
    zoneSpecification: ZoneSpecification(
      scheduleMicrotask: (_, _, _, task) => tasks.add(task),
    ),
  );
  while (tasks.isNotEmpty) {
    tasks.removeFirst()();
  }
  if (result == null) throw StateError("The function did not finish at once.");
  return result!();
}
