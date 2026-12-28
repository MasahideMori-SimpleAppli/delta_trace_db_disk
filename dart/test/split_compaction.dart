import 'dart:math';

import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:delta_trace_db_disk/src/compact.dart';
import 'package:delta_trace_db_disk/src/database_sync.dart' show engineOf;
import 'package:delta_trace_db_disk/src/engine.dart';

/// 非同期版のように、整理をしている間に他の操作が入る状態を、決まった順で作る。
class SplitCompaction {
  final DeltaTraceDiskDatabaseSync db;
  Compaction? _c;
  Compactor? _job;
  Iterator<void>? _steps;

  SplitCompaction(this.db);

  bool get running => _c != null;

  /// クエリの合間に呼ぶ。始める、少し進める、終える、のどれかを行う。
  void step(Random r) {
    if (!running) {
      if (r.nextInt(5) == 0) begin(full: r.nextInt(4) == 0);
    } else if (r.nextInt(4) == 0) {
      finish();
    } else {
      for (int i = r.nextInt(4); i > 0; i--) {
        _steps!.moveNext();
      }
    }
  }

  void begin({bool full = false}) {
    _c = engineOf(db).beginCompaction(full: full);
    _job = Compactor(_c!.args);
    _steps = _job!.run().iterator;
  }

  void finish() {
    if (!running) return;
    while (_steps!.moveNext()) {}
    _job!.close();
    final c = _c!;
    _c = null;
    engineOf(db).install(c, _job!.result!);
  }

  /// 終わらないうちにやめる。
  void cancel() {
    if (!running) return;
    _job!.close();
    final c = _c!;
    _c = null;
    engineOf(db).abandon(c, "canceled");
  }
}
