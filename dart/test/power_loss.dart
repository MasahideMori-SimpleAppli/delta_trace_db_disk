/// 電源断の模擬。
///
/// ファイルへの操作を全て記録し、任意の時点で電源が落ちたときに起こりうるフォルダの状態を作って開く。
/// 書き切り（fsync）を待っていない書き込みは、4096 バイトごとに残ったり消えたりする。
///
/// 作成、改名、削除は、2通りの決まりで試す。
/// posix: フォルダの書き切りを待っていなければ、途中までしか残らない。
/// ntfs:  フォルダの書き切りは無い。操作は順に記録され、改名か、どれかのファイルの書き切りを待つと、
///        そこまでが残る（ntfs の動きの想定で、実機で確かめたものではない）。
///
///     dart run test/power_loss.dart <種> <秒数>
library;

import 'dart:io';
import 'dart:math';
import 'dart:typed_data';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:delta_trace_db_disk/src/files.dart' as files;
import 'package:delta_trace_db_disk/src/sizes.dart' as sizes;
import 'package:logging/logging.dart';

import 'crash_model.dart';
import 'random_queries.dart' show Count, Pick, add, content, difference;

const int page = 4096;
const int commits = 90; // 61 回目からは、取り消しも行う

sealed class Event {}

class Create extends Event {
  final String name;
  final int node;
  Create(this.name, this.node);
}

class Remove extends Event {
  final String name;
  Remove(this.name);
}

class Rename extends Event {
  final String from, to;
  Rename(this.from, this.to);
}

class Write extends Event {
  final int node, pos;
  final Uint8List data;
  Write(this.node, this.pos, this.data);
}

class Truncate extends Event {
  final int node, size;
  Truncate(this.node, this.size);
}

class Sync extends Event {
  final int node;
  Sync(this.node);
}

class SyncDir extends Event {}

class Mark extends Event {
  final bool started; // 偽なら、成功が返った
  final int commit;
  Mark(this.started, this.commit);
}

/// dart:io の操作を記録する。
final class Recorder extends IOOverrides {
  final String root;
  final List<Event> events = [];
  final Map<String, int> nodes = {};
  int _last = 0;

  /// プロセスが落ちた後。書き込みは何も起こさない。
  bool dead = false;

  Recorder(this.root);

  String? name(String path) => path.startsWith("$root${Platform.pathSeparator}")
      ? path.substring(root.length + 1)
      : null;

  int create(String name) {
    final int node = ++_last;
    nodes[name] = node;
    events.add(Create(name, node));
    return node;
  }

  @override
  File createFile(String path) =>
      _File(this, super.createFile(path), name(path));
}

class _File implements File {
  final Recorder r;
  final File f;
  final String? name;

  _File(this.r, this.f, this.name);

  @override
  String get path => f.path;

  @override
  Directory get parent => f.parent;

  @override
  File get absolute => r.createFile(f.absolute.path);

  @override
  bool existsSync() => f.existsSync();

  @override
  int lengthSync() => f.lengthSync();

  @override
  Uint8List readAsBytesSync() => f.readAsBytesSync();

  @override
  RandomAccessFile openSync({FileMode mode = FileMode.read}) {
    if (mode == FileMode.read || name == null) return f.openSync(mode: mode);
    if (r.dead) throw FileSystemException("dead", path);
    final bool old = r.nodes.containsKey(name);
    final o = f.openSync(mode: mode);
    final int node = old ? r.nodes[name]! : r.create(name!);
    if (old && mode == FileMode.write) r.events.add(Truncate(node, 0));
    return _Open(r, o, node);
  }

  @override
  File renameSync(String to) {
    if (r.dead) throw FileSystemException("dead", path);
    f.renameSync(to);
    final String n = r.name(to)!;
    r.nodes[n] = r.nodes.remove(name)!;
    r.events.add(Rename(name!, n));
    return r.createFile(to);
  }

  @override
  void deleteSync({bool recursive = false}) {
    if (r.dead) return;
    f.deleteSync();
    r.nodes.remove(name);
    r.events.add(Remove(name!));
  }

  @override
  dynamic noSuchMethod(Invocation i) =>
      throw UnimplementedError("${i.memberName}");
}

class _Open implements RandomAccessFile {
  final Recorder r;
  final RandomAccessFile f;
  final int node;

  _Open(this.r, this.f, this.node);

  @override
  String get path => f.path;

  @override
  void setPositionSync(int position) => f.setPositionSync(position);

  @override
  int positionSync() => f.positionSync();

  @override
  Uint8List readSync(int count) => f.readSync(count);

  @override
  int lengthSync() => f.lengthSync();

  @override
  void closeSync() => f.closeSync();

  @override
  void lockSync([
    FileLock mode = FileLock.exclusive,
    int start = 0,
    int end = -1,
  ]) => f.lockSync(mode, start, end);

  @override
  void writeFromSync(List<int> buffer, [int start = 0, int? end]) {
    if (r.dead) return;
    final data = Uint8List.fromList(buffer.sublist(start, end));
    r.events.add(Write(node, f.positionSync(), data));
    f.writeFromSync(data);
  }

  @override
  void truncateSync(int length) {
    if (r.dead) return;
    f.truncateSync(length);
    r.events.add(Truncate(node, length));
  }

  @override
  void flushSync() {
    if (!r.dead) r.events.add(Sync(node));
  }

  @override
  dynamic noSuchMethod(Invocation i) =>
      throw UnimplementedError("${i.memberName}");
}

/// ファイルの中身。長さだけが伸びて、中身が無い（0 のままの）こともある。
class Data {
  Uint8List b = Uint8List(0);

  void resize(int n) {
    final c = Uint8List(n);
    c.setRange(0, min(n, b.length), b);
    b = c;
  }

  void apply(Event e, Random? tear) {
    if (e is Truncate) {
      if (tear == null || tear.p(.5)) resize(e.size);
      return;
    }
    e as Write;
    final double whole = tear?.nextDouble() ?? 0;
    for (int i = 0; i < e.data.length;) {
      final int at = e.pos + i;
      final int n = min(page - at % page, e.data.length - i);
      if (tear == null || whole < .3 || whole < .8 && tear.p(.6)) {
        if (b.length < at + n) resize(at + n);
        b.setRange(at, at + n, e.data, i);
      }
      i += n;
    }
  }
}

/// 記録した操作の後に電源が落ちた場合の、フォルダの中身の例を1つ作る。
Map<String, Uint8List> crashed(Iterable<Event> events, Random r, bool ntfs) {
  final Map<int, Data> data = {};
  final Map<int, List<Event>> unsynced = {};
  final Map<String, int> names = {};
  List<Event> waiting = [];
  Data of(int node) => data[node] ??= Data();
  void rename(Event e) {
    switch (e) {
      case Create():
        names[e.name] = e.node;
      case Remove():
        names.remove(e.name);
      case Rename():
        final int? node = names.remove(e.from);
        if (node != null) names[e.to] = node;
      default:
    }
  }

  void settle() {
    waiting.forEach(rename);
    waiting = [];
  }

  for (final e in events) {
    switch (e) {
      case Write(:final node) || Truncate(:final node):
        (unsynced[node] ??= []).add(e);
      case Sync():
        for (final x in unsynced.remove(e.node) ?? const <Event>[]) {
          of(e.node).apply(x, null);
        }
        if (ntfs) settle();
      case Create() || Remove():
        waiting.add(e);
      case Rename():
        waiting.add(e);
        if (ntfs) settle(); // MOVEFILE_WRITE_THROUGH
      case SyncDir():
        if (!ntfs) settle();
      case Mark():
    }
  }
  final int n = r.nextInt(waiting.length + 1);
  // 削除だけは、順番が入れ替わる場合も試す。ntfs は順に記録する
  final bool mixed = !ntfs && r.p(.3);
  for (int i = 0; i < waiting.length; i++) {
    if (i < n || mixed && waiting[i] is Remove && r.p(.5)) rename(waiting[i]);
  }
  unsynced.forEach((node, es) {
    for (final e in es) {
      of(node).apply(e, r);
    }
  });
  return {for (final e in names.entries) e.key: of(e.value).b};
}

class _Death implements Exception {}

/// 書き込みと整理を行い、全ての操作を記録する。
(List<Event>, bool) record(String path, Random r) {
  Directory(path).createSync(recursive: true);
  final rec = Recorder(path);
  final bool sync = r.p(.7);
  sizes.partBytes = r.of([2000, 1 << 25]);
  sizes.unsyncedMilliseconds = r.of([10, 1000]);
  sizes.bigRow = r.of([1, 4096]);
  files.onSyncDir = () {
    if (!rec.dead) rec.events.add(SyncDir());
  };
  IOOverrides.runWithIOOverrides(() {
    DeltaTraceDiskDatabaseSync open() => DeltaTraceDiskDatabaseSync(
      path,
      compactBytes: r.of([2000, 10000, 1 << 30]),
      sync: sync,
    );
    void die(String _) {
      if (!r.p(.02)) return;
      rec.dead = true; // 後始末も行われない
      throw _Death();
    }

    var db = open();
    db.createIndex("c1", "g");
    rec.events.add(Mark(false, 1));
    files.failPoint = die;
    while (db.commitId < commits) {
      final int k = db.commitId + 1;
      try {
        rec.events.add(Mark(true, k));
        if (!db.executeQueryObject(op(k)).isSuccess) throw StateError("$k");
        if (rec.dead) throw _Death(); // 整理の失敗は、確定の成否に影響しない
        rec.events.add(Mark(false, k));
        final double x = r.nextDouble();
        if (r.p(.05)) {
          db.executeQuery(ExtraQuery.searchText(target: "c1", text: "あ"));
        }
        if (x < .03) {
          db.createSavepoint();
        } else if (x < .06 && !undoes(k + 1)) {
          db.purgeHistory();
        } else if (x < .09) {
          db.compact();
        } else if (x < .11) {
          // 大きな変更を途中まで書いてから失敗させる
          final q = TransactionQuery(
            queries: [
              RawQueryBuilder.add(
                target: "c1",
                rawAddData: [
                  for (int i = 0; i < 40; i++) {"id": 0, "t": "x" * 300},
                ],
              ).build(),
              RawQueryBuilder.renameField(
                target: "c1",
                renameBefore: "none",
                renameAfter: "n",
              ).build(),
            ],
          );
          if (db.executeQueryObject(q).isSuccess) throw StateError("rename");
        }
      } catch (_) {
        if (!rec.dead) rethrow;
      }
      if (rec.dead) {
        // プロセスが途中で落ち、OS は動き続けた場合。書き切りを待っていないファイルが残る
        files.failPoint = null;
        final int c = db.commitId;
        try {
          db.close();
        } on DiskDatabaseException {
          // 落ちた後なので、どう閉じてもよい
        }
        rec.dead = false;
        db = open();
        if (db.commitId != c && db.commitId != c + 1) throw StateError("lost");
        files.failPoint = die;
      }
    }
    files.failPoint = null;
    db.close();
  }, rec);
  files.onSyncDir = null;
  return (rec.events, sync);
}

void run(int seed, double seconds, Count count, {int losses = 150}) {
  Logger.root.level = Level.OFF;
  final r = Random(seed);
  final w = Stopwatch()..start();
  final tmp = Directory.systemTemp.createTempSync("dtdb_power_");
  final List<Map<String, String>> states = [{}, {}];
  final model = Model();
  for (int k = 2; k <= commits; k++) {
    model.apply(k);
    states.add(model.state);
  }
  try {
    for (int round = 0; w.elapsedMilliseconds < seconds * 1000; round++) {
      final (events, sync) = record("${tmp.path}/$round", r);
      add(count, "recorded operations", events.length);
      final List<int> special = [
        for (int i = 0; i < events.length; i++)
          if (events[i] is! Write && events[i] is! Mark && events[i] is! Sync)
            i + 1,
      ];
      for (int i = 0; i < losses; i++) {
        final bool ntfs = r.p(.5);
        final int at = r.p(.5) ? r.of(special) : r.nextInt(events.length + 1);
        final before = events.take(at);
        int last(bool started, int first) => [
          first,
          for (final e in before)
            if (e is Mark && e.started == started) e.commit,
        ].last;
        final String path = "${tmp.path}/$round-$i";
        Directory(path).createSync();
        crashed(before, r, ntfs).forEach((n, b) {
          File("$path/$n").writeAsBytesSync(b);
        });
        final int acked = last(false, 0), started = last(true, 1);
        void check(bool ok, Object why) {
          if (!ok) throw StateError("$why");
        }

        try {
          var db = DeltaTraceDiskDatabaseSync(path, autoCompact: false);
          final int c = db.commitId;
          check(
            (sync ? acked : 0) <= c && c <= started,
            "lost: $acked, $c, $started",
          );
          final d = difference(content(db.toDict()), states[c]);
          check(d == null, "contents of $c: $d");
          final bad = db.verify();
          check(bad.isEmpty, bad);
          if (db.stats()["dropped_bytes"] > 0) add(count, "dropped bytes");
          if (r.p(.3)) db = checkCaches(db);
          db.executeQuery(
            RawQueryBuilder.add(
              target: "c1",
              rawAddData: [
                {"id": 1},
              ],
            ).build(),
          );
          db.close();
        } catch (e) {
          final list = [
            for (final f in Directory(path).listSync().whereType<File>())
              "${f.path} ${f.lengthSync()}",
          ];
          throw StateError(
            "seed $seed, round $round, at $at, ntfs $ntfs, sync $sync: $e\n"
            "${events.sublist(max(0, at - 12), at)}\n$list",
          );
        }
        Directory(path).deleteSync(recursive: true);
        add(count, ntfs ? "power losses (ntfs)" : "power losses (posix)");
      }
    }
  } finally {
    tmp.deleteSync(recursive: true);
  }
}

void main(List<String> args) {
  final Count count = {};
  run(int.parse(args[0]), double.parse(args[1]), count);
  // ignore: avoid_print
  print(count);
}
