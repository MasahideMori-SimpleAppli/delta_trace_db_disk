/// Windows でのロック。dart:io の lockSync は、isolate が途中で止められると（Flutter の hot restart など）、
/// ごみ集めが動くまで外れないので、isolate の終わりに必ず外れるものを自分で作る。
library;

import 'dart:ffi';
import 'dart:io';

final DynamicLibrary _k = DynamicLibrary.open("kernel32.dll");
final _alloc = _k
    .lookupFunction<
      Pointer<Uint8> Function(Uint32, Size),
      Pointer<Uint8> Function(int, int)
    >('LocalAlloc');
final _free = _k
    .lookupFunction<
      Pointer<Void> Function(Pointer<Uint8>),
      Pointer<Void> Function(Pointer<Uint8>)
    >('LocalFree');
final _createFile = _k
    .lookupFunction<
      Pointer<Void> Function(
        Pointer<Uint16>,
        Uint32,
        Uint32,
        Pointer<Void>,
        Uint32,
        Uint32,
        Pointer<Void>,
      ),
      Pointer<Void> Function(
        Pointer<Uint16>,
        int,
        int,
        Pointer<Void>,
        int,
        int,
        Pointer<Void>,
      )
    >('CreateFileW');
final _lockFile = _k
    .lookupFunction<
      Int32 Function(
        Pointer<Void>,
        Uint32,
        Uint32,
        Uint32,
        Uint32,
        Pointer<Uint8>,
      ),
      int Function(Pointer<Void>, int, int, int, int, Pointer<Uint8>)
    >('LockFileEx');
final _unlockFile = _k
    .lookupFunction<
      Int32 Function(Pointer<Void>, Uint32, Uint32, Uint32, Pointer<Uint8>),
      int Function(Pointer<Void>, int, int, int, Pointer<Uint8>)
    >('UnlockFileEx');
final _close = _k
    .lookupFunction<Int32 Function(Pointer<Void>), int Function(Pointer<Void>)>(
      'CloseHandle',
    );
final NativeFinalizer _closer = NativeFinalizer(
  _k.lookup<NativeFunction<Void Function(Pointer<Void>)>>('CloseHandle'),
);

const int _zeroed = 0x40; // LPTR
const int _readWrite = 0xC0000000; // GENERIC_READ | GENERIC_WRITE
const int _shareAll = 1 | 2 | 4; // 読み、書き、削除
const int _openAlways = 4;
const int _normal = 0x80;
const int _exclusiveNow = 2 | 1; // 排他、待たない
const int _all = 0xFFFFFFFF;

class _Lock implements Finalizable {
  final Pointer<Void> handle;

  _Lock(this.handle);
}

/// 260文字を超えるパスも使えるようにする。
String _long(String path) {
  if (path.length < 240) return path;
  final String p = Uri.file(
    File(path).absolute.path,
    windows: true,
  ).normalizePath().toFilePath(windows: true);
  if (p.startsWith(r"\\?\")) return p;
  return p.startsWith(r"\\") ? "\\\\?\\UNC${p.substring(1)}" : "\\\\?\\$p";
}

/// 取れなければ null
Object? lockFileWindows(String path) {
  final List<int> name = _long(path).codeUnits;
  final Pointer<Uint8> p = _alloc(_zeroed, name.length * 2 + 2);
  final Pointer<Void> h;
  try {
    p.cast<Uint16>().asTypedList(name.length).setAll(0, name);
    h = _createFile(
      p.cast(),
      _readWrite,
      _shareAll,
      nullptr,
      _openAlways,
      _normal,
      nullptr,
    );
  } finally {
    _free(p);
  }
  if (h.address == -1) {
    File(path).openSync(mode: FileMode.append).closeSync(); // 分かりやすい例外にする
    return null;
  }
  final Pointer<Uint8> overlapped = _alloc(_zeroed, 64);
  final int ok = _lockFile(h, _exclusiveNow, 0, _all, _all, overlapped);
  _free(overlapped);
  if (ok == 0) {
    _close(h);
    return null;
  }
  final lock = _Lock(h);
  _closer.attach(lock, h, detach: lock);
  return lock;
}

void unlockFileWindows(Object lock) {
  final Pointer<Void> h = (lock as _Lock).handle;
  _closer.detach(lock);
  // 閉じるだけだと、ロックが外れるまでに時間がかかることがある
  final Pointer<Uint8> overlapped = _alloc(_zeroed, 64);
  _unlockFile(h, 0, _all, _all, overlapped);
  _free(overlapped);
  _close(h);
}
