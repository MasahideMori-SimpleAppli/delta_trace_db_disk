/// Python の試験から Dart 版を動かすためのもの。1行の JSON を受け取り、1行の JSON を返す。
library;

import 'dart:convert';
import 'dart:io';
import 'dart:math';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db/src/db/util_non_finite.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:delta_trace_db_disk/src/sizes.dart' as sizes;
import 'package:logging/logging.dart';

import '../encoding.dart';
import '../random_queries.dart' show smallSizes;
import '../split_compaction.dart';

void main(List<String> args) {
  useEncoding(args);
  Logger.root.level = Level.OFF;
  final Map<int, DeltaTraceDiskDatabaseSync> open = {};
  final Map<int, List<String>> calls = {};
  final Map<int, SplitCompaction> compactions = {};
  final Random random = Random(1);
  int last = 0;
  while (true) {
    final String? line = stdin.readLineSync(encoding: utf8);
    if (line == null) break;
    final a = jsonDecode(line) as Map<String, dynamic>;
    dynamic run() {
      if (a["op"] == "open") {
        if (a["seed"] != null) {
          smallSizes(Random(a["seed"]));
          sizes.keyPrefix = 64; // 形式で決まっている大きさ。開くたびに変えてはいけない
        }
        open[++last] = DeltaTraceDiskDatabaseSync(
          a["path"],
          sync: a["sync"],
          compactBytes: a["compactBytes"],
          autoCompact: a["autoCompact"] ?? true,
        );
        calls[last] = [];
        compactions[last] = SplitCompaction(open[last]!);
        return last;
      }
      final int id = a["db"];
      final db = open[id]!;
      switch (a["op"]) {
        case "query":
          compactions[id]!.step(random);
        case "close" ||
            "createIndex" ||
            "dropIndex" ||
            "compact" ||
            "savepoint" ||
            "purge":
          random.nextBool()
              ? compactions[id]!.finish()
              : compactions[id]!.cancel();
      }
      return switch (a["op"]) {
        "close" => () {
          db.close();
          open.remove(id);
        }(),
        "query" => () {
          calls[id]!.clear();
          for (final n in a["listen"]) {
            db.addListener(n, () => calls[id]!.add(n), name: "t");
          }
          final Map<String, Permission>? allow =
              (a["allow"] as Map<String, dynamic>?)?.map(
                (k, v) => MapEntry(k, Permission.fromDict(v)),
              );
          final r = db.executeQueryObject(
            a["query"],
            collectionPermissions: allow,
            allowHistory: a["allowHistory"] ?? false,
          );
          for (final n in a["listen"]) {
            db.removeListener(n, () {}, name: "t");
          }
          return {
            "result": (r as dynamic).toDict(),
            "calls": calls[id],
            "commit": db.commitId,
          };
        }(),
        "commit" => db.commitId,
        "toDict" => db.toDict(),
        "names" => db.collectionNames(),
        "import" => db.importDict(a["src"]),
        "createIndex" => db.createIndex(a["collection"], a["field"]),
        "dropIndex" => db.dropIndex(a["collection"], a["field"]),
        "listIndexes" => db.listIndexes(),
        "compact" => db.compact(full: a["full"]),
        "savepoint" => db.createSavepoint(),
        "savepoints" => {
          for (final e in db.listSavepoints().entries)
            "${e.key}": e.value.toIso8601String(),
        },
        "purge" => db.purgeHistory(keepFrom: a["keepFrom"]),
        "verify" => db.verify(),
        "backup" => db.backup(a["dest"], history: a["history"]),
        "restore" => db.restoreTo(
          a["dest"],
          commitId: a["commit"],
          time: a["time"] == null ? null : DateTime.parse(a["time"]),
        ),
        "export" => db.exportFile(a["dest"]),
        "stats" => db.stats(),
        "lastChange" => db.lastChange(
          a["target"],
          QueryNode.fromDict(a["node"]),
        ),
        "history" => [
          for (final h in db.history(start: a["start"], end: a["end"]))
            {
              "commitId": h.commitId,
              "time": h.time.toIso8601String(),
              "query": (h.query as dynamic)?.toDict(),
              "kind": h.kind,
              "queryVersion": h.queryVersion,
              "undoOf": h.undoOf,
              "cause": h.cause?.toDict(),
            },
        ],
        _ => throw ArgumentError(a["op"]),
      };
    }

    Object? out;
    try {
      out = {"ok": run()};
    } catch (e, s) {
      out = {"error": "${e.runtimeType}", "message": "$e\n$s"};
    }
    stdout.writeln(jsonEncode(UtilNonFinite.encode(out, strict: false)));
  }
}
