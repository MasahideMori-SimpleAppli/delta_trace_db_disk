import 'dart:io';

import 'package:test/test.dart';

import 'kill_processes.dart' as kill;
import 'power_loss.dart' as power;
import 'random_queries.dart' as queries;
import 'helper.dart';

/// 乱数による試験の、短いもの。長く行うときは、それぞれのファイルを直接実行する。
void main() {
  const long = Timeout(Duration(minutes: 5));

  test("random queries give the same results as the memory version", () {
    final queries.Count count = {};
    queries.run(1, 15, 1000, count);
    // 時間で区切るので、回数はコンピューターの速さで変わる
    expect(count["sequences"], isPositive, reason: "$count");
  }, timeout: long);

  test("power losses", () {
    final queries.Count count = {};
    power.run(1, 5, count, losses: 60);
    expect(count["power losses (ntfs)"], isPositive, reason: "$count");
  }, timeout: long);

  test("killed processes", () async {
    final String exe = "${temp()}/kill.exe";
    final r = Process.runSync(Platform.resolvedExecutable, [
      ...["compile", "exe", "test/kill_processes.dart", "-o", exe],
    ]);
    expect(r.exitCode, 0, reason: "${r.stdout}${r.stderr}");
    final queries.Count count = {};
    await kill.run(1, 15, count, exe, []);
    expect(count["kills"], isPositive, reason: "$count");
  }, timeout: long);
}
