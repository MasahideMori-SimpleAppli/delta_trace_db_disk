import 'dart:convert';
import 'dart:io';

import "package:delta_trace_db/src/db/util_non_finite.dart";
import 'package:test/test.dart';

/// 試験が終わると消えるフォルダ。[inUse] が true なら、開いたままのファイルがあって消せなくてもよい。
String temp({bool inUse = false}) {
  final d = Directory.systemTemp.createTempSync("dtdb_test_");
  addTearDown(() {
    try {
      d.deleteSync(recursive: true);
    } on FileSystemException {
      if (!inUse || !Platform.isWindows) rethrow;
    }
  });
  return d.path;
}

void copyDir(String from, String to) {
  Directory(to).createSync(recursive: true);
  for (final f in Directory(from).listSync().whereType<File>()) {
    f.copySync("$to/${f.uri.pathSegments.last}");
  }
}

/// NaN なども書ける形の JSON
String encode(Object? v) => jsonEncode(UtilNonFinite.encode(v, strict: false));

/// 長い文字列を比べ、最初に違う所だけを表示する。
void expectSame(String actual, String expected) {
  if (actual == expected) return;
  int i = 0;
  while (i < actual.length && i < expected.length && actual[i] == expected[i]) {
    i++;
  }
  String part(String s) =>
      s.substring(i < 80 ? 0 : i - 80, i + 80 < s.length ? i + 80 : s.length);
  fail(
    "Differs at $i.\nactual  : ${part(actual)}\nexpected: ${part(expected)}",
  );
}
