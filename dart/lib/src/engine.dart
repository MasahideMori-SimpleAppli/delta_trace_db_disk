/// 保存層。確定、復旧、整理、履歴。クエリの意味は知らない。
///
/// 1つの isolate の中だけで使う。途中で待つことは無いので、ロックは要らない。
/// 時間のかかる整理だけは、他の isolate で行い、結果を後で [install] できる。
library;

import 'dart:io';
import 'dart:math' as math;

import 'package:logging/logging.dart';

import 'coded.dart';
import 'compact.dart';
import 'errors.dart';
import 'files.dart';
import 'format.dart';
import 'log_index.dart';
import 'signs.dart';
import 'sizes.dart';
import 'state.dart';

final Logger _logger = Logger("delta_trace_db_disk");

const int _logIndexes = 200; // メモリに持つ、ログの目次の数

final RegExp _names = RegExp(
  r"^(MANIFEST|LOCK|log-\d{8}\.dt[lx]|data-\d{8}-[0-9a-f]+\.dt[ct]|savepoint-\d+\.dts)$",
);
final RegExp _temp = RegExp(
  r"^(MANIFEST\.[0-9a-f]+\.tmp|.*\.dtc\.tmp|.*\.dts\.tmp|.*\.dtx\.tmp)$",
);

/// 中にシンボリックリンクがあれば、名前によらずエラーにする。細工されたリンクから、フォルダの外のファイルに書かないため。
void _refuseLinks(String path) {
  for (final n in linksIn(path)) {
    throw DiskDatabaseException("$n must not be a symbolic link.");
  }
}

String savepointName(int commit) => "savepoint-$commit.dts";

final math.Random _random = math.Random.secure();

String newToken(int bytes) => [
  for (int i = 0; i < bytes; i++)
    _random.nextInt(256).toRadixString(16).padLeft(2, "0"),
].join();

/// Python 版と同じ形（UTC、マイクロ秒まで）。文字列のまま前後を比べられる。
String formatTime(DateTime t) {
  t = t.toUtc();
  if (t.year < 1 || t.year > 9999) {
    throw ArgumentError("Year must be between 1 and 9999.");
  }
  String two(int n) => n.toString().padLeft(2, "0");
  final int us = t.millisecond * 1000 + t.microsecond;
  return "${t.year.toString().padLeft(4, "0")}-${two(t.month)}-${two(t.day)}"
      "T${two(t.hour)}:${two(t.minute)}:${two(t.second)}"
      ".${us.toString().padLeft(6, "0")}+00:00";
}

/// ある時点のファイルの状態。バックアップなどを、他の isolate で行うために使う。
class Position {
  final String path;
  final Map<String, dynamic> manifest;
  final int log; // 書いている途中のログの番号
  final int size;
  final int commit;

  final Io io;

  Position(this.path, this.manifest, this.log, this.size, this.commit, this.io);
}

/// 整理の対象になる層の印。
class _Mark {
  final Token token;
  final int layers;
  final Map<String, Token> pending;

  _Mark(this.token, this.layers, this.pending);
}

/// 始めた整理。
class Compaction {
  final CompactArgs args;
  final Map<int, _Mark> _marks;
  final int _rows;

  Compaction._(this.args, this._marks, this._rows);
}

class Engine {
  final String path;
  final bool sync;
  final int compactBytes;
  final Cache<(String, int), Block> _blocks;
  final Cache<(String, int), (List<Object?>, List<int>)> _indexes;
  final Io io;
  final Signs _signs;
  final DirectoryLock _dirLock;
  final DbState state = DbState();
  late Map<String, dynamic> manifest;
  final Map<String, ReadFile> _data = {}; // データファイルの名前 -> 開いたファイル
  final Map<int, LogFile> _logs = {}; // まだ整理していないログ。最後のものに書く
  late int _log;
  late int _size;
  int _frozenBytes = 0; // まだ整理していない、書き終えたログの大きさ
  int _rows = 0; // 整理していない要素の数
  late int _rowLimit;
  int _durable = 0;
  final Stopwatch _sinceSync = Stopwatch()..start();
  String? _broken;
  bool closed = false;
  int droppedBytes = 0; // 開いたときに捨てた、書きかけの末尾の大きさ
  int _pins = 0; // 0 でなければ、使わなくなったファイルを消さない
  int _retryAt = 0;
  bool compacting = false;
  Map<String, dynamic> lastCompaction = {};
  final Cache<int, LogIndex> _logCache = Cache(_logIndexes);
  int _tailLog = 0;
  LogIndex _tail = LogIndex();

  Engine._(
    this.path,
    this.sync,
    this.compactBytes,
    int cacheBlocks,
    this._dirLock,
    this.io,
  ) : _signs = Signs(io),
      _blocks = Cache(cacheBlocks),
      _indexes = Cache(math.max(cacheBlocks ~/ 50, 64));

  factory Engine(
    String path, {
    required bool create,
    required bool sync,
    required int compactBytes,
    required int cacheBlocks,
    required Duration lockTimeout,
    required Io io,
  }) {
    final Directory dir = Directory(path).absolute;
    if (create) {
      retry(() => dir.createSync(recursive: true));
    } else if (!dir.existsSync()) {
      throw PathNotFoundException(path, OSError("The database does not exist"));
    }
    _refuseLinks(dir.path); // LOCK もリンクの先に作られるので、ロックより前に確かめる
    final e = Engine._(
      dir.path,
      sync,
      compactBytes,
      cacheBlocks,
      DirectoryLock(dir.path, lockTimeout),
      io,
    );
    try {
      e._open(create);
    } catch (_) {
      e._closeFiles();
      e._dirLock.release();
      rethrow;
    }
    return e;
  }

  String _p(String name) => join(path, name);

  // ------------------------------------------------------------ 開く、閉じる
  void _open(bool create) {
    final List<String> names = namesIn(path);
    if (!names.contains("MANIFEST")) _create(names, create);
    io.check(_p("MANIFEST"));
    manifest = decodeManifest(io.read(_p("MANIFEST")));
    state.load(manifest, _filesOf(manifest));
    _setRowLimit();
    for (int n = manifest["log"]; ; n++) {
      final String p = _p(logName(n));
      if (!exists(p)) throw CorruptedException("${logName(n)} is missing.");
      final bool last = !exists(_p(logName(n + 1)));
      LogFile f = _logs[n] = io.openLog(p);
      int size = f.length;
      if (!LogReader(f, size).headerOk()) {
        if (!last || f.used > logHeader.length) {
          throw CorruptedException("${logName(n)} is damaged.");
        }
        f.close();
        io.write(p, logHeader);
        f = _logs[n] = io.openLog(p);
        size = logHeader.length;
      }
      final (good, complete) = state.replayLog(f, size);
      if (!last) {
        if (!complete) throw CorruptedException("${logName(n)} is damaged.");
        _frozenBytes += size;
        continue;
      }
      _log = n;
      _size = good;
      if (good < size) {
        // 書きかけの末尾は捨てる。一度は書き切られていた部分なら、書きかけではなく破損
        LogReader(f, size).checkDecoded(good);
        if (LogReader(f, size).wasDurable(good)) {
          throw CorruptedException("${logName(n)} is damaged at $good.");
        }
        droppedBytes = size - good;
        _logger.warning(
          "Dropped $droppedBytes bytes of an unfinished commit at the end of $p.",
        );
        f.truncate(good);
      }
      // 前回のプロセスが書き切りを待たずに落ちていても、ここから先は確実に残るようにする
      f.sync();
      syncDir(path);
      _durable = good;
      break;
    }
    for (final c in state.cols.values) {
      for (final l in c.layers) {
        _rows += l.rows.length;
      }
    }
    collect();
  }

  void _create(List<String> names, bool create) {
    if (names.any(
      (n) =>
          n.startsWith("data-") ||
          n.startsWith("log-") && io.used(_p(n)) > logHeader.length,
    )) {
      throw CorruptedException("MANIFEST is missing.");
    }
    if (!create) {
      throw PathNotFoundException(path, OSError("The database does not exist"));
    }
    if (names.any((n) => !_names.hasMatch(n) && !_temp.hasMatch(n))) {
      throw DiskDatabaseException("The directory is not empty: $path");
    }
    final m = encodeManifest({
      "format": firstFormat,
      "id": newToken(16),
      "commit": 0,
      "at": formatTime(DateTime.now()),
      "log": 1,
      "next_cid": 1,
      "next_file": 1,
      "indexes": <String, dynamic>{},
      "files": <String, dynamic>{},
      "cols": <dynamic>[],
    });
    io.write(_p(logName(1)), logHeader);
    io.write(_p(savepointName(0)), m);
    io.write(_p("MANIFEST.0.tmp"), m);
    syncDir(path);
    replaceFile(_p("MANIFEST.0.tmp"), _p("MANIFEST"));
  }

  Files _filesOf(Map<String, dynamic> m) => Files(
    {
      for (final e in (m["files"] as Map<String, dynamic>).entries)
        int.parse(e.key): _data[e.value] ??= _openData(e.value),
    },
    _blocks,
    _indexes,
    _signs,
  );

  ReadFile _openData(String name) {
    try {
      return io.open(_p(name));
    } on PathNotFoundException {
      throw CorruptedException("$name is missing.");
    }
  }

  void _setRowLimit() {
    _rowLimit = math.max(
      compactRows,
      sum([for (final c in state.cols.values) c.length]) ~/ 20,
    );
  }

  void _closeFiles() {
    for (final f in [..._data.values, ..._logs.values]) {
      f.close();
    }
    _data.clear();
    _logs.clear();
  }

  void close() {
    if (closed) return;
    closed = true;
    try {
      if (!sync && _broken == null) _logs[_log]!.sync();
    } finally {
      _closeFiles();
      _dirLock.release();
    }
  }

  void checkOpen() {
    if (closed) throw DiskDatabaseException("The database is closed.");
  }

  // ------------------------------------------------------------ 書き込み
  /// [run] を実行し、変更を1回で確定する。[run] は (戻り値, ログに残す情報) を返す。
  /// 情報が null、または例外のときは、何も変わらない。
  T write<T>(
    (T, Map<String, dynamic>?) Function(Tx tx) run, {
    void Function(int commit)? committed,
  }) {
    checkOpen();
    if (_broken != null) throw WriteFailedException(_broken!);
    final int start = _size;
    final Tx tx = state.begin(_spill);
    final T value;
    final Map<String, dynamic>? meta;
    try {
      (value, meta) = run(tx);
      if (meta == null || tx.ops.isEmpty && _size == start) {
        _abort(start);
        return value;
      }
    } catch (_) {
      _abort(start);
      rethrow;
    }
    _commit(tx, meta, start);
    return value;
  }

  void _abort(int start) {
    if (_size <= start) return; // 途中まで流した大きな変更を取り消す
    _size = start;
    try {
      _logs[_log]!
        ..truncate(start)
        ..sync();
      _durable = start;
    } on FileSystemException catch (e) {
      _broken = "Writing to the log failed. Open the database again: $e";
    }
  }

  /// ログの末尾に書き、位置を返す。書けなければ、確定前の位置まで戻す。
  int _append(int kind, Map<String, dynamic> meta, Tx tx, int start) {
    final frame = makeFrame(kind, meta, tx.rows);
    final int pos = _size;
    try {
      point("log_write");
      _logs[_log]!.write(frame, pos);
    } on WriteFailedException {
      _abort(start);
      rethrow;
    } on FileSystemException catch (e) {
      _size = pos + 1;
      _abort(start);
      throw WriteFailedException("The change was not saved: $e");
    }
    _size = pos + frame.length;
    return _size - tx.bytes; // 要素の位置
  }

  void _spill(Tx tx) {
    if (tx.bytes < partBytes) return;
    final int start = tx.start ??= _size;
    final Map<String, dynamic> meta = {
      "id": state.commitId + 1,
      "d": _durable,
      "ops": tx.ops,
    };
    int pos = _append(partMark, meta, tx, start);
    int k = 0;
    for (final op in tx.ops) {
      // 書いた要素は、メモリに持たずログの位置だけを覚える
      if (!rowOps.contains(op[0])) continue;
      final Map<int, Object?> mine =
          tx.cols[op[1]]?.layers.last.rows ?? const {};
      final List<int> seqs = opSeqs(op);
      for (int i = 0; i < seqs.length; i++) {
        final b = tx.rows[k++];
        if (identical(mine[seqs[i]], b)) {
          mine[seqs[i]] = Located(_logs[_log]!, pos, b.length);
        }
        pos += b.length;
      }
    }
    _rows += tx.rows.length;
    tx.ops = [];
    tx.rows = [];
    tx.bytes = 0;
  }

  void _commit(Tx tx, Map<String, dynamic> meta, int start) {
    String at = formatTime(DateTime.now());
    if (at.compareTo(state.at) < 0) at = state.at; // 時計が戻っても、時刻は後戻りさせない
    try {
      _append(
        commitMark,
        {
          "id": state.commitId + 1,
          "d": _durable,
          "at": at,
          ...meta,
          "ops": tx.ops,
        },
        tx,
        start,
      );
    } on DiskDatabaseException {
      rethrow;
    } catch (_) {
      _abort(start); // JSON に書けない値
      rethrow;
    }
    point("log_written");
    if (sync || _sinceSync.elapsedMilliseconds > unsyncedMilliseconds) {
      try {
        _logs[_log]!.sync();
      } on FileSystemException catch (e) {
        // 書き切れたかどうかが分からない。続けると壊れるおそれがあるので止める
        _broken = "Writing to the disk failed. Open the database again: $e";
        throw WriteFailedException(_broken!);
      }
      _durable = _size;
      _sinceSync.reset();
    }
    point("log_synced");
    state.publish(tx);
    state.commitId++;
    state.at = at;
    _rows += tx.rows.length;
    for (final op in tx.ops) {
      if (op[0] == "del") _rows += (op[2] as List).length;
    }
  }

  // ------------------------------------------------------------ 整理
  /// 整理の間に複製したコレクションや、一部だけを変えた要素が、整理の前のファイルをまだ使っているか。
  /// それらは、次の整理で使わなくなる。
  bool holdsOldFiles = false;

  int get pendingBytes => _frozenBytes + _size - logHeader.length;

  /// 整理したほうがよいか。
  bool get needsCompaction =>
      _broken == null &&
      (pendingBytes >= compactBytes || _rows >= _rowLimit) &&
      pendingBytes >= _retryAt;

  /// 整理が追いつかず、書き込みを待たせたほうがよいか。
  bool get isBehind => compacting && _size > 8 * compactBytes;

  /// 整理を1回行い、終わるまで待つ。
  void compact({bool full = false}) {
    final c = beginCompaction(full: full);
    final job = Compactor(c.args);
    try {
      for (final _ in job.run()) {}
    } catch (e) {
      job.close();
      abandon(c, e);
      rethrow;
    }
    job.close();
    install(c, job.result!);
  }

  /// ここまでのログを閉じ、新しいログへ切り替える。整理の対象になる層に印を付ける。
  Compaction beginCompaction({bool full = false}) {
    checkOpen();
    if (_broken != null) throw WriteFailedException(_broken!);
    if (compacting) throw StateError("Another compaction is running.");
    if (_size > logHeader.length) {
      final int n = _log + 1;
      if (!sync) {
        _logs[_log]!.sync();
        _durable = _size;
      }
      io.write(_p(logName(n)), logHeader);
      syncDir(path);
      point("new_log");
      _logs[n] = io.openLog(_p(logName(n)));
      _frozenBytes += _size;
      _log = n;
      _size = _durable = logHeader.length;
    }
    final Map<int, _Mark> marks = {};
    for (final c in state.cols.values) {
      // 以後の変更は新しい層に入り、ここまでの層は変わらない
      if (c.layers.isNotEmpty && !c.layers.last.isEmpty) {
        c.layers = [...c.layers, Layer()];
      }
      marks[c.id] = _Mark(
        c.token,
        c.layers.isEmpty ? 0 : c.layers.length - 1,
        c.pending,
      );
    }
    compacting = true;
    point("frozen");
    return Compaction._(
      CompactArgs(path, _log - 1, newToken(6), full, io),
      marks,
      _rows,
    );
  }

  /// 整理が失敗したか、途中でやめた。データはログにあるので、失われない。
  void abandon(Compaction c, Object error) {
    compacting = false;
    lastCompaction = {"error": "$error"};
    _retryAt = pendingBytes + compactBytes; // ログが増えてから、もう一度試す
    if (closed) return;
    for (final n in namesIn(path)) {
      if (!n.contains(c.args.token)) continue;
      _data.remove(n)?.close();
      remove(_p(n)); // 途中まで書いたファイルを残さない
    }
  }

  /// 整理の結果に切り替える。
  void install(Compaction c, CompactResult r) {
    checkOpen();
    final String tmp = _p(r.manifest);
    final Map<String, dynamic> m;
    final Map<int, Base> bases;
    try {
      m = decodeManifest(io.read(tmp));
      final Files files = _filesOf(m);
      bases = {for (final d in m["cols"]) d["id"]: DbState.baseOf(d, files)};
    } catch (e) {
      abandon(c, e);
      rethrow;
    }
    point("before_install");
    try {
      replaceFile(tmp, _p("MANIFEST"));
    } on FileSystemException catch (e) {
      // 改名は、行われたか、何も起きなかったかのどちらか。前のままなら、そのまま続けられる
      if (!_isCurrentManifest()) {
        _broken = "Compaction was interrupted. Open the database again: $e";
        compacting = false;
        rethrow;
      }
      abandon(c, e);
      throw WriteFailedException("Compaction failed. The data is safe: $e");
    }
    point("installed");
    final Map<String, Col> cols = {...state.cols};
    state.cols.forEach((name, old) {
      final _Mark? mark = c._marks[old.id];
      // 整理の間に作られた、または空にされた
      if (mark == null || !identical(mark.token, old.token)) return;
      cols[name] = old.copy()
        ..base = bases[old.id]!
        ..layers = old.layers.sublist(mark.layers)
        ..pending = {
          for (final e in old.pending.entries)
            if (!identical(mark.pending[e.key], e.value)) e.key: e.value,
        }
        ..back = const {}; // 整理で使うだけなので、持ち続けない
    });
    state.cols = cols;
    manifest = m;
    _frozenBytes = 0;
    _rows -= c._rows;
    _retryAt = 0;
    compacting = false;
    _setRowLimit();
    lastCompaction = {"written_bytes": r.written, "seconds": r.seconds};
    // もう使わないファイルを閉じる。Windows では、開いている間は消せない
    final Set<dynamic> used = {...(m["files"] as Map<String, dynamic>).values};
    final Set<ReadFile> held = heldBy(state.cols.values);
    holdsOldFiles = false;
    _data.removeWhere((name, f) {
      if (used.contains(name)) return false;
      if (held.contains(f)) {
        holdsOldFiles = true;
        return false;
      }
      f.close();
      _blocks.removeWhere((k) => k.$1 == f.path);
      _indexes.removeWhere((k) => k.$1 == f.path);
      return true;
    });
    _logs.removeWhere((n, f) {
      if (n >= (m["log"] as int)) return false;
      if (held.contains(f)) {
        holdsOldFiles = true;
        return false;
      }
      f.close();
      return true;
    });
    collect();
  }

  bool _isCurrentManifest() {
    try {
      final m = decodeManifest(io.read(_p("MANIFEST")));
      return m["log"] == manifest["log"] && m["commit"] == manifest["commit"];
    } catch (_) {
      return false;
    }
  }

  // ------------------------------------------------------------ 使わないファイルの削除
  Map<int, Map<String, dynamic>> savepoints() => savepointsOf(path, io);

  /// 他の isolate が読んでいる間、ファイルを消さないようにする。
  void pin() => _pins++;

  void unpin() {
    if (--_pins == 0 && !closed) collect();
  }

  /// 消せずに残ったファイルの名前を返す。残ったものは、次の機会に消す。
  List<String> collect({Duration limit = const Duration(milliseconds: 50)}) {
    final w = Stopwatch()..start(); // [limit] は、全部のファイルを合わせた待ち時間
    // 整理が作っている途中のファイルは、まだどこからも指されていないので、終わるまで待つ
    if (_broken != null || _pins > 0 || compacting) return const [];
    final List<Map<String, dynamic>> sps = [...savepoints().values, manifest];
    final Set<dynamic> keep = {
      for (final m in sps) ...(m["files"] as Map<String, dynamic>).values,
    };
    final int first = sps.map((m) => m["log"] as int).reduce(math.min);
    final List<String> left = [];
    for (final n in namesIn(path)) {
      final bool old =
          n.startsWith("data-") &&
              !keep.contains(n.replaceAll(".dtt", ".dtc")) ||
          n.startsWith("log-") &&
              _names.hasMatch(n) &&
              int.parse(n.substring(4, 12)) < first ||
          _temp.hasMatch(n);
      if (!old) continue;
      if (remove(_p(n), limit: limit - w.elapsed)) {
        _signs.forget(_p(n));
      } else {
        left.add(n);
      }
    }
    point("collected");
    return left;
  }

  /// 今の MANIFEST を、履歴をたどる起点として残す。
  int pinSavepoint() {
    final int commit = manifest["commit"];
    final String name = savepointName(commit);
    io.write(_p("$name.tmp"), encodeManifest(manifest));
    replaceFile(_p("$name.tmp"), _p(name));
    return commit;
  }

  /// [keepFrom] より前の履歴を消す。null なら、先に全てを整理しておくこと。
  int purge(int? keepFrom) {
    checkOpen();
    final int first;
    if (keepFrom == null) {
      first = pinSavepoint();
    } else {
      final found = savepoints().keys.where((c) => c <= keepFrom);
      if (found.isEmpty) {
        throw ArgumentError("There is no savepoint at or before $keepFrom.");
      }
      first = found.reduce(math.max);
    }
    point("purge_pinned");
    for (final c in savepoints().keys) {
      if (c < first) {
        retry(() => File(_p(savepointName(c))).deleteSync());
        point("purge_mid");
      }
    }
    syncDir(path);
    final List<String> left = collect(limit: const Duration(seconds: 5));
    syncDir(path);
    if (left.isNotEmpty) {
      throw DiskDatabaseException(
        "The history was purged, but these files are used by another program "
        "and still remain: ${left.join(", ")}. They will be deleted by the "
        "next compaction, or when the database is opened again.",
      );
    }
    return first;
  }

  // ------------------------------------------------------------ 履歴
  Position get position {
    checkOpen();
    return Position(path, manifest, _log, _size, state.commitId, io);
  }

  /// もう開いているファイル。無ければ null
  ReadFile? openData(String name) => _data[name];
  ReadFile? openLog(int n) => _logs[n];

  /// ログの目次。書き終えたログのものはファイルから読み、無ければログから作る。
  LogIndex logIndex(int n, ReadFile f, int size) {
    if (n < _log) {
      return _logCache.get(
        n,
        () =>
            LogIndex.load(_p(indexName(n)), size, io) ??
            (LogIndex()..extend(f, size)),
      );
    }
    if (_tailLog != n || _tail.pos > size) {
      _tailLog = n;
      _tail = LogIndex();
    }
    return _tail..extend(f, size);
  }

  /// ファイルの大きさと、整理の状況。
  Map<String, dynamic> stats() {
    checkOpen();
    final Map<String, int> sizes = {};
    for (final n in namesIn(path)) {
      if (n == "LOCK") continue;
      try {
        sizes[n] = sizeOf(_p(n));
      } on FileSystemException {
        // 整理の一時ファイル
      }
    }
    final Set<dynamic> now = {
      ...(manifest["files"] as Map<String, dynamic>).values,
    };
    int total = 0, data = 0, active = 0;
    sizes.forEach((n, v) {
      total += v;
      if (now.contains(n)) data += v;
      if (n.length == 16 &&
          n.startsWith("log-") &&
          n.endsWith(".dtl") &&
          int.tryParse(n.substring(4, 12)) != null &&
          int.parse(n.substring(4, 12)) >= (manifest["log"] as int)) {
        active += v;
      }
    });
    return {
      "commit_id": state.commitId,
      "total_bytes": total,
      "data_bytes": data,
      "live_bytes": sum(liveBytes(manifest).values),
      "log_bytes": active,
      "history_bytes": total - data - active,
      "compaction_running": compacting,
      "last_compaction": {...lastCompaction},
      "dropped_bytes": droppedBytes,
    };
  }
}

Map<int, Map<String, dynamic>> savepointsOf(String path, Io io) {
  final Map<int, Map<String, dynamic>> out = {};
  for (final n in namesIn(path)) {
    if (!n.startsWith("savepoint-") || !n.endsWith(".dts")) continue;
    final m = decodeManifest(io.read(join(path, n)));
    out[m["commit"]] = m;
  }
  return {for (final c in out.keys.toList()..sort()) c: out[c]!};
}
