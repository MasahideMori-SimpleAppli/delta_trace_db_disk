# パッケージを変更する人へ

使い方は、[Python版](../python/README_JA.md) と [Dart版](../dart/README_JA.md) の説明にあります。試験の動かし方も、それぞれの
「開発」にあります。

## `delta_trace_db` の新しい版に合わせるとき

- `HistoryQuery`、`HistoryResult`、`UndoQuery`、`UndoResult` は、`delta_trace_db` に無い、このパッケージだけのクラスです。
  消さずに残してください。
- それ以外のクエリの種類とクラスは、`delta_trace_db` のものを使います。次のファイルは、同じ結果を、ディスクから少しずつ読んで
  出すためのものです。`delta_trace_db` の変更に合わせてください。
  - Python: `python/src/delta_trace_db_disk/` の `_query.py`、`_text.py`、`_update.py`
  - Dart: `dart/lib/src/` の `query_run.dart`、`text.dart`、`update.dart`
- `maxResultBytes` の大きさと `resultFields` は、`delta_trace_db` の `UtilResult` が計算します。
- 公開テストの複製を、新しい版のものに入れ替えます。
  - Python: `python/tests/compat/`。`adapter.py` と `conftest.py` は残します。
  - Dart: `dart/test/compat/`。import を `adapter.dart` に替えます。`adapter.dart` と `listener_and_sort_test.dart` は残します。
- インメモリ版との比較（`random_queries`）と、Python版と Dart版の比較（`dart/test/cross/cross.py`）を行います。
