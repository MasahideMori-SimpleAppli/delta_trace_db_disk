/// Linux と macOS での、フォルダの書き切りとロック。
library;

import 'dart:convert';
import 'dart:ffi';
import 'dart:io';

final DynamicLibrary _c = DynamicLibrary.process();
final _malloc = _c
    .lookupFunction<
      Pointer<Uint8> Function(Size),
      Pointer<Uint8> Function(int)
    >('malloc');
final _free = _c
    .lookupFunction<
      Void Function(Pointer<Uint8>),
      void Function(Pointer<Uint8>)
    >('free');
final _open = _c
    .lookupFunction<
      Int Function(Pointer<Uint8>, Int, VarArgs<(Int,)>),
      int Function(Pointer<Uint8>, int, int)
    >('open');
final _fsync = _c.lookupFunction<Int Function(Int), int Function(int)>('fsync');
final _flock = _c
    .lookupFunction<Int Function(Int, Int), int Function(int, int)>('flock');
final _fcntl = _c
    .lookupFunction<
      Int Function(Int, Int, VarArgs<(Int,)>),
      int Function(int, int, int)
    >('fcntl');
final _close = _c.lookupFunction<Int Function(Int), int Function(int)>('close');

/// isolate が途中で止められても、ロックが残らないようにする（close の引数は int なので、番号をそのまま渡せる）。
final NativeFinalizer _closer = NativeFinalizer(
  _c.lookup<NativeFunction<Void Function(Pointer<Void>)>>('close').cast(),
);

const int _rdonly = 0;
final bool _apple = Platform.isMacOS || Platform.isIOS;
const int _fullFsync = 51; // F_FULLFSYNC
final int _rdwrCreate = _apple
    ? 0x2 |
          0x200 |
          0x1000000 // O_RDWR | O_CREAT | O_CLOEXEC
    : 0x2 | 0x40 | 0x80000;
const int _lockExNb = 2 | 4; // LOCK_EX | LOCK_NB
const int _unlock = 8; // LOCK_UN

int _openPath(String path, int flags) {
  final List<int> b = utf8.encode(path);
  final Pointer<Uint8> p = _malloc(b.length + 1);
  try {
    p.asTypedList(b.length).setAll(0, b);
    p[b.length] = 0;
    return _open(p, flags, 0x1A4 /* 0644 */);
  } finally {
    _free(p);
  }
}

/// ファイルの作成、改名、削除を確定させる。
void syncDirectory(String path) {
  final int fd = _openPath(path, _rdonly);
  if (fd < 0) throw FileSystemException("Cannot open the directory", path);
  final int r = _apple && _fcntl(fd, _fullFsync, 0) != -1 ? 0 : _fsync(fd);
  _close(fd);
  if (r != 0) throw FileSystemException("Cannot sync the directory", path);
}

/// macOS と iOS の fsync（dart:io の flush が使う）は、装置の中の一時領域までしか保証しない。その先まで書き切る。
/// 使えない場所（ネットワーク上のフォルダなど）では、fsync までになり、false を返す。
bool syncDevice(String path) {
  final int fd = _openPath(path, _rdonly);
  if (fd < 0) return false;
  final int r = _fcntl(fd, _fullFsync, 0);
  _close(fd);
  return r != -1;
}

class _Lock implements Finalizable {
  final int fd;

  _Lock(this.fd);
}

/// Python 版と同じ flock。プロセスが落ちれば自動で外れる。取れなければ null
Object? lockFile(String path) {
  final int fd = _openPath(path, _rdwrCreate);
  if (fd < 0) throw FileSystemException("Cannot open the file", path);
  if (_flock(fd, _lockExNb) != 0) {
    _close(fd);
    return null;
  }
  final lock = _Lock(fd);
  _closer.attach(lock, Pointer.fromAddress(fd), detach: lock);
  return lock;
}

void unlockFile(Object lock) {
  final int fd = (lock as _Lock).fd;
  _closer.detach(lock);
  // 閉じるだけだと、ちょうど起動中の子プロセスが複製を持っている間、ロックが残る
  _flock(fd, _unlock);
  _close(fd);
}
