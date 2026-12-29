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
- 依存する版の範囲（`python/pyproject.toml`、`dart/pubspec.yaml`、`flutter_example/pubspec.yaml`、`encryption_example/pubspec.yaml`）を、新しい版だけに進めます
  （例: `>=0.11.3,<0.11.4`）。`delta_trace_db` の内部の処理も使うので、試験をした版だけに絞っています。README の「必要なもの」も直します。
  範囲を進めるまで、両方を使う人は `delta_trace_db` を更新できません。そのため、`delta_trace_db` を出すたびに、
  下の3つの OS での試験を通してから、このパッケージも出します。
- 版番号は、`python/pyproject.toml`、`python/src/delta_trace_db_disk/_server.py` の `VERSION`、`dart/pubspec.yaml` の3か所を揃えます。
  番号は `delta_trace_db` と同じにします。このパッケージだけを直したときは、Python版は `0.11.3.post1`、Dart版は `0.11.3+1` のように
  枝番を付けます（PyPI は `+1` の形を受け付けません）。新しい機能は、できるだけ `delta_trace_db` の次の版と一緒に出します。
  `CHANGELOG.md` と `dart/CHANGELOG.md`（pub.dev 用、英語）にも、その版の項目を足します。
- インメモリ版との比較（`random_queries`）と、Python版と Dart版の比較（`dart/test/cross/cross.py`）を行います。

## 3つの OS での試験

どちらのパッケージも、Windows、macOS、Linux の全てで試験を通してから取り込みます。

- **手元**: `python check.py` で、今の OS の試験をまとめて行います。`delta-trace-db` と `pytest`、Dart の試験には `dart` が要ります。
  片方だけなら `python check.py python` のように指定します。
- **GitHub**: Actions の「tests」を選び、「Run workflow」でブランチを選んで動かします。1つの OS だけを選ぶこともできます。
  時間がかかるので、push では動きません。

OS によって違うところは、次のファイルにまとめています。

- Python: `_files.py`（全ての OS）、`_windows.py`（Windows の API）、`_server.py`（コマンドとサーバーの通信）
- Dart: `files.dart`（全ての OS）、`native_posix.dart`（Linux と macOS）、`native_windows.dart`

変更するときの注意:

- ファイルを開く、消す、名前を変える、書き切る操作は、`_files.py` と `files.dart` の関数で行います。Windows では、他のプログラムが
  ファイルを短い間だけ開いていることがあり、やり直しが要ります。
- `LOCK` の取り方を、Python版と Dart版で変えないでください。同じデータベースを同時に開けないようにするためのものです
  （`dart/test/cross/lock.py` で確かめます）。
- Python の `os.open` には、`_files.BINARY` を付けます。付けないと、Windows で改行の文字が変わります。
