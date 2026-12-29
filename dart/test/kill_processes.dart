/// 書き込みの途中でプロセスを強制終了し、開き直して中身を確かめる。
///
/// 成功を返した変更は全て残り、途中の変更は1つも見えないことを、終了のたびに確認する。
///
///     dart run test/kill_processes.dart <種> <秒数>
library;

import 'dart:async';
import 'dart:io';
import 'dart:math';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:delta_trace_db_disk/src/files.dart' as files;
import 'package:delta_trace_db_disk/src/sizes.dart' as sizes;
import 'package:logging/logging.dart';

import 'crash_model.dart';
import 'encoding.dart';
import 'random_queries.dart' show Count, Pick, add, content, difference;

const List<String> points = [
  ...["log_write", "log_written", "log_synced", "new_log", "frozen"],
  ...["log_indexed", "compact_mid", "compact_data", "compact_manifest"],
  ...["before_install", "installed", "collected", "purge_pinned", "purge_mid"],
  ...["random", "async", "async", "async", "async"],
];

/// 書いたことが、強制終了の後も残る記録。
class Record {
  final RandomAccessFile _f;

  Record(String path) : _f = File(path).openSync(mode: FileMode.append);

  void write(String s) => _f.writeStringSync("$s\n");
}

Never _die() {
  Process.killPid(pid, ProcessSignal.sigkill);
  while (true) {
    sleep(const Duration(seconds: 1));
  }
}

Future<void> child(String path, int seed, String where) async {
  final r = Random(seed);
  final record = Record("$path.log");
  final int compactBytes = r.of([3000, 20000, 100000]);
  if (where == "async") {
    // 裏で整理しながら書く。どこで止まるかは、親のプロセスが決める
    final db = await DeltaTraceDiskDatabase.open(
      path,
      compactBytes: compactBytes,
    );
    if (db.commitId == 0) await db.createIndex("c1", "g");
    int k = db.commitId;
    final List<Future<void>> waiting = [];
    while (true) {
      k++;
      final int n = k;
      record.write("s$n");
      waiting.add(
        db.executeQueryObject(op(n)).then((q) {
          if (!q.isSuccess) throw StateError("$n failed");
          record.write("a$n");
        }),
      );
      if (r.p(.01)) unawaited(db.createSavepoint());
      // 取り消しは、直前の確定の番号を使うので、履歴は残しておく
      if (waiting.length >= 5) {
        await Future.wait(waiting);
        waiting.clear();
      }
    }
  }
  if (where != "random") {
    int left = r.range(1, where.startsWith("log_w") ? 40 : 4);
    files.failPoint = (name) {
      if (name == where && --left == 0) _die();
    };
  }
  sizes.partBytes = r.of([2000, 1 << 25]);
  sizes.bigRow = r.of([1, 4096]);
  final db = DeltaTraceDiskDatabaseSync(path, compactBytes: compactBytes);
  if (db.commitId == 0) db.createIndex("c1", "g");
  while (true) {
    final int k = db.commitId + 1;
    record.write("s$k");
    if (!db.executeQueryObject(op(k)).isSuccess || db.commitId != k) {
      throw StateError("$k failed");
    }
    record.write("a$k");
    if (r.p(.01)) db.createSavepoint();
    if (r.p(.05)) {
      db.executeQuery(
        RawQueryBuilder.searchText(target: "c1", text: "あ").build(),
      );
    }
    if (!undoes(k + 1) && r.p(where.startsWith("purge") ? .2 : .003)) {
      db.purgeHistory();
    }
  }
}

/// [executable] と [arguments] に、子の引数を足したものが、子のプロセス。
Future<void> run(
  int seed,
  double seconds,
  Count count,
  String executable,
  List<String> arguments, {
  bool encoded = false,
}) async {
  final r = Random(seed);
  Logger.root.level = Level.OFF;
  final end = Stopwatch()..start();
  final tmp = Directory.systemTemp.createTempSync("dtdb_kill_");
  void check(bool ok, Object why) {
    if (!ok) throw StateError("seed $seed: $why");
  }

  try {
    final String path = "${tmp.path}/db";
    final model = Model();
    int at = 1;
    while (end.elapsedMilliseconds < seconds * 1000) {
      final String where = r.of(points);
      final record = File("$path.log")..writeAsStringSync("");
      final p = await Process.start(executable, [
        ...arguments,
        "child",
        path,
        "${r.nextInt(1 << 30)}",
        where,
        if (encoded) "encoded",
      ]);
      final err = StringBuffer();
      p.stdout.listen((_) {});
      p.stderr.transform(const SystemEncoding().decoder).listen(err.write);
      bool killed = false;
      final timer = Timer(
        Duration(
          milliseconds:
              600 +
              (where == "random" || where == "async" ? r.nextInt(900) : 2000),
        ),
        () => killed = p.kill(ProcessSignal.sigkill),
      );
      final int code = await p.exitCode;
      timer.cancel();
      check(
        err.isEmpty && (killed || (Platform.isWindows ? code != 0 : code < 0)),
        "$where: exit code $code\n$err",
      );
      final lines = record.readAsStringSync().trim().split("\n");
      int last(String kind) => [
        at,
        for (final l in lines)
          if (l.startsWith(kind)) int.parse(l.substring(1)),
      ].reduce(max);
      final int started = last("s"), acked = last("a");
      if (!DeltaTraceDiskDatabaseSync.exists(path)) continue;
      var db = DeltaTraceDiskDatabaseSync(
        path,
        autoCompact: false,
        lockTimeout: const Duration(seconds: 5),
      );
      final int c = db.commitId;
      if (c == 0) {
        check(acked <= 1 && db.collectionNames().isEmpty, "$where: empty");
        db.close();
        continue;
      }
      check(acked <= c && c <= started, "$where: $acked, $c, $started");
      for (; at < c; at++) {
        model.apply(at + 1);
      }
      final d = difference(content(db.toDict()), model.state);
      check(d == null, "$where: contents of $c: $d");
      final bad = db.verify();
      check(bad.isEmpty, "$where: $bad");
      final q = RawQueryBuilder.search(
        target: "c1",
        queryNode: FieldEquals("g", 3),
      ).build();
      check(
        "${db.executeQuery(q).toDict()}" ==
            "${model.db.executeQuery(q).toDict()}",
        "$where: search",
      );
      if (db.stats()["dropped_bytes"] > 0) add(count, "dropped bytes");
      if (r.p(.5)) db = checkCaches(db);
      db.close();
      final left = [
        for (final f in Directory(path).listSync())
          if (f.path.endsWith(".tmp")) f.path,
      ];
      check(left.isEmpty, "$where: $left");
      add(count, where);
      add(count, "kills");
    }
    count["commits"] = at;
  } finally {
    tmp.deleteSync(recursive: true);
  }
}

Future<void> main(List<String> args) async {
  useEncoding(args);
  if (args[0] == "child") {
    return child(args[1], int.parse(args[2]), args[3]);
  }
  final Count count = {};
  final bool jit = Platform.script.path.endsWith(".dart");
  await run(
    int.parse(args[0]),
    double.parse(args[1]),
    count,
    Platform.resolvedExecutable,
    [if (jit) Platform.script.toFilePath()],
    encoded: args.contains("encoded"),
  );
  // ignore: avoid_print
  print(count);
}
