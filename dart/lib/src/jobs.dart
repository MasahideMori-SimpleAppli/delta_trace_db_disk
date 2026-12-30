/// 本体の状態を使わずに、ファイルだけを読んで行う処理。他の isolate でも実行できる。
library;

import 'dart:io';
import 'dart:math' as math;
import 'dart:typed_data';

import 'package:delta_trace_db/delta_trace_db.dart';

import 'compact.dart';
import 'crc32.dart';
import 'engine.dart';
import 'errors.dart';
import 'files.dart';
import 'format.dart';
import 'log_index.dart';
import 'state.dart';

/// 別のフォルダに、開ける状態の複製を作る。
/// [commit] か [time] を指定すると、その時点の内容になる。
int copyTo(
  Position p,
  String dest, {
  int? commit,
  String? time,
  bool history = true,
}) {
  final Directory dir = Directory(dest).absolute;
  if (dir.existsSync() && namesIn(dir.path).isNotEmpty) {
    throw FileSystemException("The directory is not empty", dest);
  }
  final Map<int, Map<String, dynamic>> sps = savepointsOf(p.path, p.io);
  int last = p.log, stop = p.size;
  if (commit == null && time == null) {
    commit = p.commit;
  } else {
    (commit, last, stop) = _find(p, sps, commit, time);
  }
  final int until = commit;
  final Map<String, dynamic> start = (p.manifest["commit"] as int) <= until
      ? p.manifest
      : sps[sps.keys.where((c) => c <= until).reduce(math.max)]!;
  final Map<int, Map<String, dynamic>> keep = history
      ? {
          for (final e in sps.entries)
            if (e.key <= until) e.key: e.value,
        }
      : {start["commit"]: start};
  retry(() => dir.createSync(recursive: true));
  final String to = dir.path;
  for (final name in {
    for (final m in [start, ...keep.values])
      ...(m["files"] as Map<String, dynamic>).values,
  }) {
    _copy(p.path, name, to);
  }
  final int from = start["log"];
  final int first = keep.values
      .map((m) => m["log"] as int)
      .fold(from, math.min);
  for (int n = first; n <= math.max(last, from); n++) {
    if (n > last) {
      p.io.write(join(to, logName(n)), logHeader); // 起点の後に確定が無い
      continue;
    }
    _copy(p.path, logName(n), to, n == last ? _physical(p, n, stop) : null);
    if (n < last && exists(join(p.path, indexName(n)))) {
      _copy(p.path, indexName(n), to);
    }
  }
  keep.forEach(
    (c, m) => p.io.write(join(to, savepointName(c)), encodeManifest(m)),
  );
  p.io.write(join(to, "MANIFEST.0.tmp"), encodeManifest(start));
  syncDir(to);
  replaceFile(join(to, "MANIFEST.0.tmp"), join(to, "MANIFEST"));
  syncDir(dir.parent.path);
  return until;
}

/// ログの先頭から [size] バイトまでの分が、ファイルの中で占める大きさ。
int _physical(Position p, int n, int size) {
  final f = p.io.open(join(p.path, logName(n)), size);
  try {
    return f.physical(size);
  } finally {
    f.close();
  }
}

void _copy(String from, String name, String to, [int? size]) {
  final a = ReadFile(join(from, name));
  try {
    final RandomAccessFile b = File(
      join(to, name),
    ).openSync(mode: FileMode.write);
    try {
      final int end = size ?? a.length;
      for (int at = 0; at < end;) {
        final Uint8List data = a.read(at, math.min(end - at, 1 << 20));
        if (data.isEmpty) throw CorruptedException("$name is too short.");
        b.writeFromSync(data);
        at += data.length;
      }
      flushFile(b);
    } finally {
      b.closeSync();
    }
  } finally {
    a.close();
  }
}

/// 指定された時点の (確定の番号, ログの番号, その確定が終わる位置) を探す。
(int, int, int) _find(
  Position p,
  Map<int, Map<String, dynamic>> sps,
  int? commit,
  String? time,
) {
  if (sps.isEmpty) throw CorruptedException("Savepoint is missing.");
  final int oldest = sps.keys.first;
  if (commit != null && (commit < oldest || commit > p.commit)) {
    throw ArgumentError("commitId must be between $oldest and ${p.commit}.");
  }
  final String oldestAt = sps[oldest]!["at"];
  if (time != null && time.compareTo(oldestAt) < 0) {
    throw ArgumentError("The history before $oldestAt is not available.");
  }
  bool after(int c, String at) =>
      commit != null ? c > commit : at.compareTo(time!) > 0;
  final Map<String, dynamic> best = sps.entries
      .lastWhere((e) => !after(e.key, e.value["at"]))
      .value;
  int log = best["log"];
  (int, int, int) found = (best["commit"], log, logHeader.length);
  for (; log <= p.log; log++) {
    final f = p.io.open(
      join(p.path, logName(log)),
      log == p.log ? p.size : null,
    );
    try {
      final r = LogReader(f, log == p.log ? p.size : f.length);
      while (r.pos < r.size) {
        final Frame? fr = r.next();
        if (fr == null) {
          throw CorruptedException("${logName(log)} is damaged at ${r.pos}.");
        }
        if (!fr.isCommit) continue;
        final int id = fr.meta["id"];
        if (after(id, fr.meta["at"])) return found;
        found = (id, log, r.pos);
      }
    } finally {
      f.close();
    }
  }
  return found;
}

/// 全てのファイルの CRC と、履歴の連続を確かめる。問題の一覧を返す（空なら正常）。
List<String> verify(Position p) {
  final List<String> bad = [];
  final Map<int, Map<String, dynamic>> sps;
  try {
    sps = savepointsOf(p.path, p.io);
  } on FileSystemException catch (e) {
    return ["$e"];
  } on DiskDatabaseException catch (e) {
    return ["$e"];
  }
  if (sps.isEmpty) return ["Savepoint is missing."];
  final Map<String, ReadFile?> open = {};
  final Set<(String, int)> seen = {};
  try {
    for (final m in [...sps.values, p.manifest]) {
      for (final ref in allRefs(m)) {
        final String name = m["files"]["${ref[0]}"];
        if (!seen.add((name, ref[1]))) continue;
        try {
          final f = open.putIfAbsent(name, () => p.io.open(join(p.path, name)));
          final b = f!.read(ref[1], ref[2]);
          if (b.length != ref[2] || crc32(b) != ref[3]) {
            bad.add("$name: damaged at ${ref[1]}");
          }
        } on FileSystemException catch (e) {
          bad.add("$name: $e");
        } on DiskDatabaseException catch (e) {
          bad.add("$name: $e");
        }
      }
    }
  } finally {
    for (final f in open.values) {
      f?.close();
    }
  }
  int done = sps.keys.first;
  try {
    for (int n = sps[done]!["log"]; n <= p.log; n++) {
      final f = p.io.open(join(p.path, logName(n)), n == p.log ? p.size : null);
      try {
        final r = LogReader(f, n == p.log ? p.size : f.length);
        if (!r.headerOk()) bad.add("${logName(n)} is damaged at 0.");
        while (r.pos < r.size) {
          final int at = r.pos;
          final Frame? fr = r.next();
          if (fr == null) {
            bad.add("${logName(n)} is damaged at $at.");
            return bad;
          }
          final int id = fr.meta["id"];
          if (id <= done) continue;
          if (id != done + 1) {
            bad.add("Commit ${done + 1} is missing.");
            return bad;
          }
          if (fr.isCommit) done = id;
        }
      } finally {
        f.close();
      }
    }
  } on FileSystemException catch (e) {
    bad.add("$e");
  } on DecodeException catch (e) {
    bad.add("$e");
  }
  return bad;
}

/// データベース全体を、インメモリ版の toDict の形式の JSON ファイルに書き出す。
void exportState(DbState state, String path) {
  final String p = File(path).absolute.path;
  final f = retry(() => File("$p.tmp").openSync(mode: FileMode.write));
  try {
    void text(void Function(JsonWriter w) run) {
      final w = JsonWriter();
      run(w);
      f.writeFromSync(w.take());
    }

    void head(JsonWriter w, String className, String version) => w
      ..bytes('{"className":'.codeUnits)
      ..value(className)
      ..bytes(',"version":'.codeUnits)
      ..value(version);

    text((w) {
      head(w, DeltaTraceDatabase.className, DeltaTraceDatabase.version);
      w.bytes(',"collections":{'.codeUnits);
    });
    bool first = true;
    state.cols.forEach((name, c) {
      text((w) {
        if (!first) w.byte(0x2C);
        w
          ..value(name)
          ..byte(0x3A);
        head(w, Collection.className, Collection.version);
        w.bytes(',"data":['.codeUnits);
      });
      first = false;
      bool firstItem = true;
      for (final chunk in scan(c)) {
        text((w) {
          for (final d in chunk.items) {
            if (!firstItem) w.byte(0x2C);
            firstItem = false;
            w.value(d);
          }
        });
      }
      text((w) => w.bytes('],"serialNum":${c.serial}}'.codeUnits));
    });
    text((w) => w.bytes("}}".codeUnits));
    flushFile(f);
  } finally {
    f.closeSync();
  }
  replaceFile("$p.tmp", p);
}

/// [exportState] を、本体とは別の isolate で行うためのもの。その時点の状態を、ファイルから作り直す。
void export(Position p, String path) {
  final Map<int, ReadFile> open = {};
  final List<ReadFile> logs = [];
  try {
    (p.manifest["files"] as Map<String, dynamic>).forEach(
      (k, name) => open[int.parse(k)] = p.io.open(join(p.path, name)),
    );
    final state = DbState()
      ..load(
        p.manifest,
        Files(open, Cache(1000), Cache(1)),
        names: {for (final c in p.manifest["cols"]) c["name"]},
      );
    for (int n = p.manifest["log"]; n <= p.log; n++) {
      final f = p.io.open(join(p.path, logName(n)), n == p.log ? p.size : null);
      logs.add(f);
      final (_, complete) = state.replayLog(f, n == p.log ? p.size : f.length);
      if (!complete) throw CorruptedException("${logName(n)} is damaged.");
    }
    exportState(state, path);
  } finally {
    for (final f in [...open.values, ...logs]) {
      f.close();
    }
  }
}
