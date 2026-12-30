/// 非同期版の中身。データベースは、専用の isolate（worker）が1つだけで開き、呼び出し側は
/// 処理を関数として送り、結果を受け取る。呼び出し側の isolate（Flutter では画面）は止まらない。
///
/// クエリは、受け取った順に1つずつ実行する。時間のかかる処理（整理、複製、検査、書き出し）は、
/// さらに別の isolate（helper）で行うので、その間もクエリを実行できる。
library;

import 'dart:async';
import 'dart:collection';
import 'dart:isolate';

import 'package:logging/logging.dart';

import 'coded.dart';
import 'compact.dart';
import 'core.dart';
import 'engine.dart';
import 'errors.dart';
import 'jobs.dart' as jobs;

/// 開くときの設定。
class Options {
  final String path;
  final bool create, sync, autoCompact;
  final int compactBytes, cacheBlocks;
  final Duration lockTimeout;
  final Level logLevel;
  final Io io;

  Options({
    required this.path,
    required this.create,
    required this.sync,
    required this.autoCompact,
    required this.compactBytes,
    required this.cacheBlocks,
    required this.lockTimeout,
    required this.logLevel,
    required this.io,
  });
}

typedef Job = FutureOr<Object?> Function(Worker w);

/// worker への依頼。
class _Request {
  final int id;
  final Job job;
  final bool write; // 整理が追いつかないときは、待たせる

  _Request(this.id, this.job, this.write);
}

/// worker からの返事。
class _Reply {
  final int id;
  final Object? value;
  final Object? error;
  final String? stack;
  final List<String> changed;
  final int commitId;

  _Reply(
    this.id,
    this.value,
    this.error,
    this.stack,
    this.changed,
    this.commitId,
  );
}

class _Opened {
  final SendPort port;
  final String path;
  final int commitId;

  _Opened(this.port, this.path, this.commitId);
}

class _Log {
  final Level level;
  final String name, message;
  final String? error, stack;

  _Log(this.level, this.name, this.message, this.error, this.stack);
}

/// 呼び出し側の窓口。
class Client {
  final SendPort _port;
  final String path;
  int commitId;
  final void Function(List<String> changed) _onChanged;
  final Map<int, Completer<Object?>> _waiting = {};
  int _last = 0;
  bool _closed = false;
  Future<void>? _closing;

  Client._(_Opened o, this._onChanged)
    : _port = o.port,
      path = o.path,
      commitId = o.commitId;

  static Future<Client> open(
    Options options,
    void Function(List<String> changed) onChanged,
  ) async {
    final port = ReceivePort("delta_trace_db_disk");
    final opened = Completer<Client>();
    Client? client;
    port.listen((m) {
      switch (m) {
        case _Reply():
          client!._receive(m);
        case _Log():
          Logger(m.name).log(
            m.level,
            m.message,
            m.error,
            m.stack == null ? null : StackTrace.fromString(m.stack!),
          );
        case _Opened():
          opened.complete(client = Client._(m, onChanged));
        case (final Object error, final String stack): // 開けなかった
          opened.completeError(error, StackTrace.fromString(stack));
        case null: // worker が終わった
          port.close();
          client?._exited();
          if (!opened.isCompleted) {
            opened.completeError(
              DiskDatabaseException("The database stopped unexpectedly."),
            );
          }
      }
    });
    try {
      await Isolate.spawn(
        _main,
        (options, port.sendPort),
        onExit: port.sendPort,
        debugName: "delta_trace_db_disk",
      );
    } catch (_) {
      port.close();
      rethrow;
    }
    return opened.future;
  }

  /// [job] を worker で実行する。top-level か static の関数の中で作った関数を渡すこと
  /// （そうしないと、関係のないオブジェクトまで送ろうとして失敗することがある）。
  Future<T> run<T>(Job job, {bool write = false}) {
    if (_closed) {
      return Future.error(DiskDatabaseException("The database is closed."));
    }
    final int id = ++_last;
    _port.send(_Request(id, job, write));
    final c = _waiting[id] = Completer<Object?>();
    return c.future.then((v) => v as T);
  }

  void _receive(_Reply r) {
    commitId = r.commitId;
    if (r.changed.isNotEmpty) _onChanged(r.changed);
    final c = _waiting.remove(r.id)!;
    if (r.error == null) {
      c.complete(r.value);
    } else {
      c.completeError(r.error!, StackTrace.fromString(r.stack!));
    }
  }

  Future<void> close() {
    if (_closing != null) return _closing!;
    final f = run<void>(_close);
    _closed = true;
    return _closing = f;
  }

  static Future<void> _close(Worker w) => w.close();

  void _exited() {
    _closed = true;
    for (final c in _waiting.values) {
      c.completeError(
        DiskDatabaseException(
          "The database stopped unexpectedly. Open it again. "
          "The successful changes are saved.",
        ),
        StackTrace.current,
      );
    }
    _waiting.clear();
  }
}

/// 送れる形にする。
(Object, String) _portable(Object error, StackTrace stack) {
  final test = ReceivePort();
  try {
    test.sendPort.send(error);
    return (error, "$stack");
  } catch (_) {
    return (DiskDatabaseException("$error"), "$stack");
  } finally {
    test.close();
  }
}

void _main((Options, SendPort) args) {
  final (options, caller) = args;
  // この isolate のログを、呼び出し側のログとして出す
  Logger.root.level = options.logLevel;
  Logger.root.onRecord.listen(
    (r) => caller.send(
      _Log(
        r.level,
        r.loggerName,
        r.message,
        r.error?.toString(),
        r.stackTrace?.toString(),
      ),
    ),
  );
  final Engine e;
  try {
    e = Engine(
      options.path,
      create: options.create,
      sync: options.sync,
      compactBytes: options.compactBytes,
      cacheBlocks: options.cacheBlocks,
      lockTimeout: options.lockTimeout,
      io: options.io,
    );
  } catch (error, stack) {
    caller.send(_portable(error, stack));
    return;
  }
  final port = ReceivePort();
  final w = Worker._(Core(e), caller, port, options.autoCompact);
  port.listen((m) => w._receive(m as _Request));
  caller.send(_Opened(port.sendPort, e.path, e.state.commitId));
}

class Worker {
  final Core core;
  final SendPort _caller;
  final ReceivePort _port;
  final bool _autoCompact;
  final Queue<_Request> _queue = Queue();
  bool _busy = false;
  Future<void> _maintenance = Future.value(); // 整理と履歴の削除は、1つずつ行う
  Future<void>? _compaction; // 実行中の整理
  bool _planned = false; // 自動の整理が、順番を待っているか、実行中か
  bool _autoRunning = false; // 自動の整理が実行中か
  void Function()? _stopCompaction;
  int _jobs = 0;
  Completer<void>? _idle;
  bool _closing = false;

  Worker._(this.core, this._caller, this._port, this._autoCompact);

  Engine get e => core.e;

  void _receive(_Request r) {
    _queue.add(r);
    if (!_busy) _pump();
  }

  Future<void> _pump() async {
    _busy = true;
    while (_queue.isNotEmpty) {
      final r = _queue.removeFirst();
      if (r.write && e.isBehind) await _compaction;
      core.changed = [];
      try {
        final v = r.job(this);
        if (v is Future<Object?>) {
          _reply(r, v); // 待たずに、次の依頼へ進む
        } else {
          _send(r, v);
        }
      } catch (error, stack) {
        _fail(r, error, stack);
      }
      if (r.write) _compactLater();
    }
    _busy = false;
  }

  Future<void> _reply(_Request r, Future<Object?> value) async {
    try {
      _send(r, await value);
    } catch (error, stack) {
      _fail(r, error, stack);
    }
    if (e.closed) _port.close(); // これで、この isolate が終わる
  }

  void _send(_Request r, Object? value) {
    final changed = core.changed;
    core.changed = [];
    _caller.send(_Reply(r.id, value, null, null, changed, core.commitId));
  }

  void _fail(_Request r, Object error, StackTrace stack) {
    core.changed = [];
    final (er, st) = _portable(error, stack);
    _caller.send(_Reply(r.id, null, er, st, const [], core.commitId));
  }

  // ------------------------------------------------------------ 整理
  void _compactLater() {
    if (!_autoCompact || _planned || _closing || !e.needsCompaction) return;
    _planned = true;
    _exclusive(() async {
          if (_closing || !e.needsCompaction) return;
          _autoRunning = true;
          try {
            await _compact();
          } finally {
            _autoRunning = false;
          }
        }, background: true)
        .catchError((Object error, StackTrace stack) {
          if (_closing) return;
          logger.warning(
            "Compaction failed. The data is safe in the log.",
            error,
            stack,
          );
        })
        .whenComplete(() => _planned = false);
  }

  /// 前の整理や削除が終わってから行う。
  Future<T> _exclusive<T>(
    Future<T> Function() run, {
    bool background = false,
  }) {
    if (_closing) {
      return Future.error(DiskDatabaseException("The database is closed."));
    }
    final f = _maintenance.then((_) {
      if (background && _closing) {
        throw DiskDatabaseException("The database is closed.");
      }
      return run();
    });
    _maintenance = f.then((_) {}, onError: (_) {});
    return f;
  }

  Future<void> compact({bool full = false}) =>
      _exclusive(() => _compact(full: full));

  Future<void> _compact({bool full = false}) async {
    final c = e.beginCompaction(full: full);
    final done = Completer<void>();
    _compaction = done.future;
    try {
      e.install(c, await _runCompactor(c.args));
    } catch (error) {
      if (e.compacting) e.abandon(c, error);
      rethrow;
    } finally {
      _compaction = null;
      _stopCompaction = null;
      done.complete();
    }
  }

  Future<CompactResult> _runCompactor(CompactArgs args) async {
    final port = ReceivePort();
    final result = Completer<CompactResult>();
    port.listen((m) {
      switch (m) {
        case final SendPort control:
          _stopCompaction = () => control.send(null);
          if (_closing && _autoRunning) _stopCompaction!();
        case CompactResult():
          result.complete(m);
        case (final Object error, final String stack):
          result.completeError(error, StackTrace.fromString(stack));
        case null: // 終わった。ここまでに、ファイルは全て閉じられている
          port.close();
          if (!result.isCompleted) {
            result.completeError(DiskDatabaseException("Compaction stopped."));
          }
      }
    });
    try {
      await Isolate.spawn(
        _compactor,
        (args, port.sendPort),
        onExit: port.sendPort,
        debugName: "delta_trace_db_disk compaction",
      );
    } catch (_) {
      port.close();
      rethrow;
    }
    return result.future;
  }

  // ------------------------------------------------------------ 時間のかかる処理
  /// helper で、ファイルだけを読んで行う。その間、使っているファイルを消さない。
  Future<R> _job<R>(R Function() run) async {
    _jobs++;
    e.pin();
    try {
      return await Isolate.run(run, debugName: "delta_trace_db_disk job");
    } finally {
      e.unpin();
      if (--_jobs == 0) {
        _idle?.complete();
        _idle = null;
      }
    }
  }

  Future<int> copyTo(
    String dest, {
    int? commit,
    String? time,
    bool history = true,
  }) => _job(_copy(e.position, dest, commit, time, history));

  static int Function() _copy(
    Position p,
    String dest,
    int? commit,
    String? time,
    bool history,
  ) =>
      () => jobs.copyTo(p, dest, commit: commit, time: time, history: history);

  Future<List<String>> verify() => _job(_verify(e.position));

  static List<String> Function() _verify(Position p) =>
      () => jobs.verify(p);

  Future<void> exportFile(String path) => _job(_export(e.position, path));

  static void Function() _export(Position p, String path) =>
      () => jobs.export(p, path);

  Future<int> createSavepoint() => _exclusive(() async {
    await _compact();
    return e.pinSavepoint();
  });

  Future<int> purgeHistory(int? keepFrom) => _exclusive(() async {
    if (keepFrom == null) await _compact(full: true);
    // 整理の間の変更が、前のファイルを使っていれば、もう一度整理して使わないようにする
    for (int i = 0; i < 5 && e.holdsOldFiles; i++) {
      await _compact(full: keepFrom == null);
    }
    while (_jobs > 0) {
      await (_idle ??= Completer()).future; // 複製などが、消す予定のファイルを読んでいる
    }
    return e.purge(keepFrom);
  });

  // ------------------------------------------------------------ 閉じる
  Future<void> close() async {
    _closing = true;
    if (_autoRunning) _stopCompaction?.call(); // 中止した自動の整理は、後でやり直される
    await _maintenance;
    while (_jobs > 0) {
      await (_idle ??= Completer()).future;
    }
    e.close();
  }
}

Future<void> _compactor((CompactArgs, SendPort) args) async {
  final (compact, caller) = args;
  final control = ReceivePort();
  bool stopped = false;
  control.listen((_) => stopped = true);
  caller.send(control.sendPort);
  final job = Compactor(compact);
  try {
    final w = Stopwatch()..start();
    for (final _ in job.run()) {
      if (w.elapsedMilliseconds < 20) continue;
      await Future<void>.delayed(Duration.zero); // 中止の知らせを受け取る
      if (stopped) throw DiskDatabaseException("Compaction was canceled.");
      w.reset();
    }
    job.close();
    caller.send(job.result!);
  } catch (error, stack) {
    job.close();
    caller.send(_portable(error, stack));
  } finally {
    control.close();
  }
}
