import 'dart:async';
import 'dart:convert';
import 'dart:io';

/// アプリを flutter run で動かし、hot restart をしても、データベースを開き直せることを確かめる。
///
///     dart integration_test/hot_restart.dart <windows か linux>
Future<void> main(List<String> args) async {
  final p = await Process.start("flutter", [
    "run",
    "-d",
    args[0],
    "integration_test/hot_restart_app.dart",
  ], runInShell: true);
  final List<int> opened = [];
  final done = Completer<void>();
  p.stderr.transform(utf8.decoder).listen(stderr.write);
  p.stdout.transform(utf8.decoder).transform(const LineSplitter()).listen((l) {
    stdout.writeln(l);
    final o = RegExp(r"OPENED (\d+)").firstMatch(l);
    if (o != null) opened.add(int.parse(o[1]!));
    if (!l.contains("SAVED")) return;
    if (opened.length < 4) {
      // 起動の直後は、まだ操作を受け付けないことがある
      Timer(const Duration(seconds: 5), () => p.stdin.write("R"));
    } else {
      done.complete();
    }
  });
  await done.future.timeout(const Duration(minutes: 6));
  p.stdin.write("q");
  await p.exitCode.timeout(const Duration(seconds: 30), onTimeout: () => 0);
  final bool ok = [
    for (int i = 1; i < opened.length; i++) opened[i] == opened[i - 1] + 1,
  ].every((x) => x);
  stdout.writeln("RESULT hot restart: ${ok ? "OK" : "FAILED"} $opened");
  exit(ok ? 0 : 1);
}
