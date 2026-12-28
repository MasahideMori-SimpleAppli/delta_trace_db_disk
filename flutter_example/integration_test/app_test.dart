import 'dart:io';
import 'dart:isolate';
import 'dart:math';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:delta_trace_db_disk_example/main.dart';
import 'package:material_ui/material_ui.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';
import 'package:path_provider/path_provider.dart';

/// 本物のデスクトップアプリの中で、画面の操作、保存、開き直しを確かめる。
void main() {
  IntegrationTestWidgetsFlutterBinding.ensureInitialized();
  late Directory dir;

  setUp(() async {
    final support = await getApplicationSupportDirectory();
    dir = Directory("${support.path}/試験_${DateTime.now().microsecond}");
  });
  tearDown(() => dir.deleteSync(recursive: true));

  testWidgets("add, search, change, undo and reopen", (tester) async {
    /// 画面が [ok] の状態になるまで待つ。
    Future<void> until(bool Function() ok) async {
      final w = Stopwatch()..start();
      while (!ok()) {
        if (w.elapsed > const Duration(seconds: 20)) {
          fail(
            "timeout: ${[for (final e in find.byType(Text).evaluate()) (e.widget as Text).data]}",
          );
        }
        await tester.pump(const Duration(milliseconds: 20));
      }
    }

    bool shown(String text) => find.text(text).evaluate().isNotEmpty;
    var db = await DeltaTraceDiskDatabase.open("${dir.path}/db");
    await tester.pumpWidget(MemoApp(db: db));
    await until(() => shown("メモ（0 件）"));
    for (final (i, t) in ["牛乳を買う", "本を返す"].indexed) {
      await tester.enterText(find.byKey(const Key("new")), t);
      await tester.tap(find.byTooltip("追加"));
      await until(() => shown("メモ（${i + 1} 件）") && shown(t));
    }
    await tester.enterText(find.byKey(const Key("search")), "牛乳");
    await until(() => !shown("本を返す"));
    expect(shown("牛乳を買う"), true);
    await tester.tap(find.byType(Checkbox));
    await until(() => tester.widget<Checkbox>(find.byType(Checkbox)).value!);
    await tester.tap(find.byTooltip("削除"));
    await until(() => shown("メモ（0 件）"));
    await tester.tap(find.byTooltip("元に戻す"));
    await until(() => shown("メモ（1 件）"));

    await tester.pumpWidget(const SizedBox());
    await db.close();
    db = await DeltaTraceDiskDatabase.open("${dir.path}/db");
    await tester.pumpWidget(MemoApp(db: db));
    await until(() => shown("メモ（2 件）"));
    expect(tester.widget<Checkbox>(find.byType(Checkbox).last).value, true);
    expect(await db.verify(), isEmpty);
    await tester.pumpWidget(const SizedBox());
    await db.close();
  });

  testWidgets("the screen keeps moving during heavy work", (tester) async {
    await tester.pumpWidget(
      const MaterialApp(home: Center(child: CircularProgressIndicator())),
    );
    String stage = "";

    /// [work] の間、画面を描き続け、1コマにかかった一番長い時間（ミリ秒）を返す。
    Future<int> longestFrame(String name, Future<void> Function() work) async {
      bool done = false;
      final all = Stopwatch()..start();
      final running = work().whenComplete(() => done = true);
      int longest = 0, frames = 0;
      String at = "";
      while (!done) {
        final w = Stopwatch()..start();
        final String now = stage;
        await tester.pump(const Duration(milliseconds: 1));
        frames++;
        if (w.elapsedMilliseconds <= longest) continue;
        longest = w.elapsedMilliseconds;
        at = now;
      }
      await running;
      // ignore: avoid_print
      print(
        "RESULT $name: $frames frames in ${all.elapsedMilliseconds} ms, "
        "the longest frame $longest ms${at.isEmpty ? "" : " ($at)"}",
      );
      expect(frames, greaterThan(20));
      return longest;
    }

    // 比べるためのもの。データベースを使わず、2つの isolate が計算だけをする
    stage = "";
    final int other = await longestFrame(
      "only calculation in 2 isolates",
      () => Future.wait([for (int i = 0; i < 2; i++) Isolate.run(_calculate)]),
    );

    final List<int> longest = [];
    for (int round = 1; round <= 3; round++) {
      final db = await DeltaTraceDiskDatabase.open("${dir.path}/db$round");
      longest.add(
        await longestFrame("the database, round $round", () async {
          for (int i = 0; i < 50; i++) {
            stage = "adding, $i";
            final r = await db.executeQuery(
              RawQueryBuilder.add(
                target: "a",
                rawAddData: [
                  for (int k = 0; k < 2000; k++) {"id": -1, "s": "name $k"},
                ],
                serialKey: "id",
              ).build(),
            );
            if (!r.isSuccess) throw StateError("add");
          }
          stage = "searches and a compaction";
          final heavy = [
            for (int i = 0; i < 5; i++)
              db.executeQuery(
                RawQueryBuilder.search(
                  target: "a",
                  queryNode: FieldMatchesRegex("s", "$i\$"),
                  sortObj: SingleSort(field: "s", reversed: true),
                  limit: 100,
                ).build(),
              ),
          ];
          await Future.wait([...heavy, db.compact(full: true)]);
        }),
      );
      await db.close();
    }
    // 他のプログラムの影響で1回だけ遅いことがあるので、真ん中の値で確かめる
    expect((longest..sort())[1], lessThan(500 + other));
  });
}

int _calculate() {
  final w = Stopwatch()..start();
  int n = 0;
  while (w.elapsedMilliseconds < 3000) {
    n += [for (int i = 0; i < 1000; i++) "$i"].length;
  }
  return n;
}
