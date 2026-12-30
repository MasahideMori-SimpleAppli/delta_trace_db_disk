/// OS とのやり取り。読み書き、書き切り、改名、削除、ロック。
library;

import 'dart:io';
import 'dart:typed_data';

import 'errors.dart';
import 'native.dart' as native;

/// テストが異常終了を起こす場所。通常は何もしない。
void Function(String name)? failPoint;

void point(String name) => failPoint?.call(name);

/// Windows で、他のプロセス（ウイルス対策ソフト、検索の索引作成、バックアップ）が、短い間ファイルを
/// 開いているときのエラー。少し待てば成功することが多い。
/// ERROR_ACCESS_DENIED, SHARING_VIOLATION, LOCK_VIOLATION, DELETE_PENDING, USER_MAPPED_FILE
const Set<int> _busy = {5, 32, 33, 303, 1224};

/// テストで、Windows でのやり直しを確かめるためのもの。
bool isWindows = Platform.isWindows;

bool isBusy(FileSystemException e) =>
    isWindows && _busy.contains(e.osError?.errorCode);

/// [run] を行う。Windows で他のプロセスに邪魔されたときは、[limit] までやり直す。
T retry<T>(T Function() run, {Duration limit = const Duration(seconds: 2)}) {
  Stopwatch? w;
  int wait = 1;
  while (true) {
    try {
      return run();
    } on FileSystemException catch (e) {
      w ??= Stopwatch()..start();
      if (!isBusy(e) || w.elapsed >= limit) rethrow;
      sleep(Duration(milliseconds: wait));
      if (wait < 64) wait *= 2;
    }
  }
}

String join(String dir, String name) => dir.endsWith(Platform.pathSeparator)
    ? "$dir$name"
    : "$dir${Platform.pathSeparator}$name";

List<FileSystemEntity> _entriesIn(String dir) =>
    retry(() => Directory(dir).listSync(followLinks: false));

String _nameOf(FileSystemEntity e) =>
    e.path.substring(e.path.lastIndexOf(Platform.pathSeparator) + 1);

/// フォルダの中のファイルの名前。
List<String> namesIn(String dir) => [
  for (final e in _entriesIn(dir)) _nameOf(e),
];

/// フォルダの中のシンボリックリンクの名前。
List<String> linksIn(String dir) => [
  for (final e in _entriesIn(dir).whereType<Link>()) _nameOf(e),
];

bool exists(String path) => File(path).existsSync();

/// ファイルの作成、改名、削除を確定させる。Windows にはこの操作が無く、改名は
/// MOVEFILE_WRITE_THROUGH（dart:io が指定する）、作成はファイルの書き切りで確定する。
void syncDir(String path) {
  onSyncDir?.call();
  if (!Platform.isWindows) native.syncDirectory(path);
}

/// 電源断を模擬する試験で、[syncDir] を記録するためのもの。
void Function()? onSyncDir;

/// 中身をディスクへ書き切る。
void flushFile(RandomAccessFile f) {
  f.flushSync();
  if (Platform.isMacOS || Platform.isIOS) native.syncDevice(f.path);
}

/// 書いて、ディスクへ書き切る。
void writeFile(String path, Uint8List data) {
  final f = retry(() => File(path).openSync(mode: FileMode.write));
  try {
    f.writeFromSync(data);
    flushFile(f);
  } finally {
    f.closeSync();
  }
}

Uint8List readFile(String path) => retry(() => File(path).readAsBytesSync());

int sizeOf(String path) => File(path).lengthSync();

void rename(String from, String to) =>
    retry(() => File(from).renameSync(to), limit: const Duration(seconds: 5));

void replaceFile(String tmp, String path) {
  rename(tmp, path);
  syncDir(File(path).parent.path);
}

/// 消す。既に無ければ何もしない。他に開いているものがあって消せなければ false
bool remove(String path, {Duration limit = const Duration(milliseconds: 50)}) {
  try {
    retry(() => File(path).deleteSync(), limit: limit);
    return true;
  } on PathNotFoundException {
    return true;
  } on FileSystemException catch (e) {
    if (isBusy(e)) return false;
    rethrow;
  }
}

/// 位置を指定して読むファイル。使い終えたら close する（Windows では、開いている間は消せない）。
class ReadFile {
  final String path;
  final RandomAccessFile _f;
  bool _closed = false;

  ReadFile(String path) : this._(path, FileMode.read);

  ReadFile._(this.path, FileMode mode)
    : _f = retry(() => File(path).openSync(mode: mode));

  Uint8List read(int off, int size) {
    if (size <= 0) return Uint8List(0);
    _f.setPositionSync(off);
    final Uint8List b = _f.readSync(size);
    if (b.length == size || b.isEmpty) return b;
    final BytesBuilder all = BytesBuilder(copy: false)..add(b);
    while (all.length < size) {
      final Uint8List more = _f.readSync(size - all.length);
      if (more.isEmpty) break;
      all.add(more);
    }
    return all.takeBytes();
  }

  /// [read] と同じ。ただし、変換したファイルの壊れている所は、エラーにせず 0 にする。
  Uint8List peek(int off, int size) => read(off, size);

  /// 大きさ。末尾の書きかけの部分も含む。
  int get length => _f.lengthSync();

  /// 大きさ。変換したファイルでは、末尾の読めない部分を除く。
  int get used => length;

  /// [pos] を含む区切りが、変換したファイルの中で壊れずに残っているか。変換しないファイルでは分からない。
  bool intact(int pos) => false;

  /// 先頭から [size] バイトまでの分が、ファイルの中で占める大きさ。
  int physical(int size) => size;

  void close() {
    if (_closed) return;
    _closed = true;
    _f.closeSync();
  }
}

/// 追記ログ。読むことと書くことの両方に、1つのハンドルを使う。
class LogFile extends ReadFile {
  LogFile(super.path, [super.mode = FileMode.append]) : super._();

  void write(Uint8List data, int pos) {
    _f.setPositionSync(pos);
    _f.writeFromSync(data);
  }

  /// 中身をディスクへ書き切る。
  void sync() => flushFile(_f);

  void truncate(int size) => _f.truncateSync(size);
}

/// フォルダを1つのプロセスの、1つのオブジェクトだけが開けるようにする。プロセスが落ちれば自動で外れる。
class DirectoryLock {
  final Object _lock;

  DirectoryLock._(this._lock);

  factory DirectoryLock(String path, Duration timeout) {
    final String name = join(path, "LOCK");
    // Windows では、強制終了したプロセスのロックが外れるまでに、少し時間がかかることがある
    if (Platform.isWindows && timeout < const Duration(milliseconds: 300)) {
      timeout = const Duration(milliseconds: 300);
    }
    final Stopwatch w = Stopwatch()..start();
    while (true) {
      final Object? lock = Platform.isWindows
          ? native.lockFileWindows(name)
          : native.lockFile(name);
      if (lock != null) return DirectoryLock._(lock);
      if (w.elapsed >= timeout) {
        throw DatabaseLockedException("The database is already open: $path");
      }
      sleep(const Duration(milliseconds: 20));
    }
  }

  void release() => Platform.isWindows
      ? native.unlockFileWindows(_lock)
      : native.unlockFile(_lock);
}
