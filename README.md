# delta_trace_db_disk

(ja) 日本語の説明は、下の[日本語](#日本語)にあります。

A disk-based version of DeltaTraceDB, for servers (Python) and for desktop applications (Dart). It executes the same queries as
[delta_trace_db](https://pypi.org/project/delta-trace-db/).

- `python/`: the Python package. See [python/README.md](python/README.md).
- `dart/`: the Dart package, for Flutter Desktop and command line tools. See [dart/README.md](dart/README.md).
  Both packages work on Windows, macOS and Linux, and read and write the same files.
- `flutter_example/`: a small Flutter application for Windows that uses the Dart package.
- `docs/FORMAT.md`: the file format (Japanese). It does not depend on a language.
- `format_data/`: sample databases and their expected contents, with small example readers in Python and Dart.
- `check.py`: runs the tests of both packages on Windows, macOS or Linux.
- `docs/UPDATING.md`: notes on updating from older versions (Japanese).
- `docs/DEVELOPMENT.md`: notes for people who change the packages (Japanese).

The version number is the same as that of the supported `delta_trace_db`. Updates of only this package have a suffix, such as
`0.11.3.post1` (Python) and `0.11.3+1` (Dart).

[CHANGELOG.md](CHANGELOG.md) lists the changes (Japanese).

## 日本語

DeltaTraceDB のディスク保存版です。サーバー（Python）と、デスクトップのアプリ（Dart）で使え、`delta_trace_db` と同じクエリを実行します。

- `python/`: Python のパッケージ。使い方は [python/README_JA.md](python/README_JA.md)
- `dart/`: Dart のパッケージ。Flutter Desktop とコマンドのプログラム用。使い方は [dart/README_JA.md](dart/README_JA.md)。
  どちらも Windows、macOS、Linux で使え、同じファイルを読み書きします
- `flutter_example/`: Dart のパッケージを使う、Windows 用の小さな Flutter アプリ
- `check.py`: Python版と Dart版の試験をまとめて行うもの。Windows、macOS、Linux で動きます
- `check_windows.bat`: Windows の PC で、Dart版と見本のアプリの試験をまとめて行うもの
- `docs/FORMAT.md`: ファイル形式の仕様書。言語に依存しません
- `format_data/`: 見本のデータベースと、読めるべき中身。Python と Dart の小さな読み取り例もあります
- `docs/UPDATING.md`: 前の版から更新するときの注意
- `docs/DEVELOPMENT.md`: パッケージを変更する人のための説明

版の番号は、対応する `delta_trace_db` と同じです。このパッケージだけの更新には、Python版は `0.11.3.post1`、Dart版は `0.11.3+1` のように枝番を付けます。変更点は [CHANGELOG.md](CHANGELOG.md) にあります。

## License

Apache License 2.0
